#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
pdf_to_md_lossless_v12.py

Conversión PDF -> Markdown priorizando fidelidad:
- extrae texto bloque a bloque con PyMuPDF,
- OCR de bloques rasterizados que contienen texto,
- OCR de bloques de texto con extracción rota,
- OCR de página/cuerpo completo solo como último rescate.

Cambios de v12:
- mantiene el enfoque lossless como salida maestra;
- deja Marker como herramienta secundaria opcional;
- mejora la eliminación de cabeceras/pies repetidos en dos capas:
  1) por posición real en la página;
  2) por líneas repetidas en el borde del texto ya extraído;
- mejora la normalización de encabezados/entradas partidas:
  1) "6.1" + salto + "SEGURIDAD PERSONAL..." -> "6.1 SEGURIDAD PERSONAL...";
  2) "FILTRADO DNS" + salto + "6.11.10" -> "6.11.10 FILTRADO DNS".
- mantiene la heurística conservadora para no degradar índices ni tablas.
- añade limpieza específica de bloques de firma/certificado en páginas legales iniciales;
- añade reparación más robusta de índices antiguos con numeraciones duplicadas y líneas huérfanas de puntos.
"""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import tempfile
import shlex
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

import fitz  # PyMuPDF

try:
    import pytesseract  # type: ignore
except Exception:  # pragma: no cover
    pytesseract = None


# -----------------------------
# Heurísticas heredadas (CLI / limpieza)
# -----------------------------

PREFIX_RE = r"(?:\s*(?:[-•]|[a-z]\)|\d+[\.\)]|[ivxlcdm]+[\.\)])\s+)?"

CLI_KEYWORDS = (
    "config", "set", "unset", "edit", "next", "end",
    "get", "execute", "diagnose", "show",
    "append", "delete", "rename", "insert", "move",
)

CLI_START_RE = re.compile(
    rf"^{PREFIX_RE}\s*(?:{'|'.join(CLI_KEYWORDS)})\b",
    re.IGNORECASE,
)

CONTINUATION_CLI_RE = re.compile(
    r"^\s*(tftp|ftp|scp|sftp|ping|traceroute|telnet|ssh|wget|curl)\b",
    re.IGNORECASE,
)

NOT_CLI_RE_LIST = [
    re.compile(r"^\s*insert\s+entropy-token\b", re.IGNORECASE),
    re.compile(r"^\s*please\s+insert\s+entropy-token\b", re.IGNORECASE),
    re.compile(r"^\s*warning:\b", re.IGNORECASE),
    re.compile(r"^\s*please\b", re.IGNORECASE),
]

CLI_HINT_RE = re.compile(
    r"\b("
    r"a\s+través\s+del\s+comando|"
    r"ejecutar\s+el\s+comando|"
    r"introducir\s+los\s+siguientes\s+comandos|"
    r"los\s+comandos\s+para|"
    r"los\s+comandos\s+son\s+los\s+siguientes|"
    r"para\s+ello,?\s+ejecutar|"
    r"para\s+ello,?\s+introducir|"
    r"comprobar.*a\s+través\s+del\s+comando"
    r")\b",
    re.IGNORECASE,
)

INLINE_TRIGGER_RE = re.compile(
    r"(:\s*$|:\s+|^\s*(?:el\s+comando|los\s+comandos|ejecutar\s+el\s+comando|"
    r"ejecutar|introducir|usar|utilizando)\b)",
    re.IGNORECASE,
)
INLINE_KEYWORD_RE = re.compile(rf"\b(?:{'|'.join(CLI_KEYWORDS)})\b", re.IGNORECASE)

OUTPUT_LIKE_RE = re.compile(
    r"^\s*("
    r"BUS\s+\d+\s+Device\s+\d+\b|"
    r"FIPS(?:-CC)?\s+mode:|"
    r"Warning:|Please\b|Error\b|Failed\b|Success\b|OK\b|"
    r"insert\s+entropy-token\b|"
    r"please\s+enter\b|"
    r"most\s+configuration\s+will\s+be\s+lost\b|"
    r"\(y/n\)|"
    r"[A-Za-z0-9_\-]+:\s+\S+|"
    r"\d{1,3}(\.\d{1,3}){3}|"
    r"[0-9a-f]{4}:[0-9a-f]{4}\b"
    r")",
    re.IGNORECASE,
)

NARRATIVE_TAIL_HINTS_RE = re.compile(
    r"\b("
    r"en\s+el|en\s+la|en\s+el\s+interfaz|en\s+la\s+interfaz|"
    r"del\s+interfaz|del\s+equipo|para\s+ello|por\s+ejemplo|"
    r"desde|para|donde|cuando|si\s+no|aunque|"
    r"se\s+debe|se\s+deberá|se\s+recomienda|consultar|"
    r"interfaz\s+web|GUI|CLI|en\s+cuestión"
    r")\b",
    re.IGNORECASE,
)

TRAILING_MARKERS = [
    " en el interfaz",
    " en la interfaz",
    " en cuestión",
    " en el ",
    " en la ",
    " para ",
    " desde ",
]

LSUSB_CMD_RE = re.compile(r"^\s*(?:diagnose)\s+hardware\s+lsusb\b", re.IGNORECASE)
POST_END_NEWBLOCK_RE = re.compile(rf"^{PREFIX_RE}\s*(get|diagnose|execute|show)\b", re.IGNORECASE)
QUERY_CMD_RE = re.compile(rf"^{PREFIX_RE}\s*(get|diagnose|execute|show)\b", re.IGNORECASE)

PRIVATE_USE_MAP = {
    "\ue001": "©",
    "\ue002": "• ",
    "\ue003": "©",
    "\ue005": "• ",
    "\ue006": "©",
}
PRIVATE_USE_RE = re.compile(r"[\uE000-\uF8FF]")


@dataclass
class PageItem:
    kind: str  # text | ocr
    rect: fitz.Rect
    content: str
    debug: str = ""


@dataclass
class RunningNoisePatterns:
    header_lines: Set[str]
    footer_lines: Set[str]
    header_counts: Dict[str, int]
    footer_counts: Dict[str, int]
    header_band: float
    footer_band: float


@dataclass
class EdgeNoisePatterns:
    header_lines: Set[str]
    footer_lines: Set[str]
    header_counts: Dict[str, int]
    footer_counts: Dict[str, int]
    edge_lines: int


# -----------------------------
# Limpieza
# -----------------------------

def normalize_private_use(s: str) -> str:
    for src, dst in PRIVATE_USE_MAP.items():
        s = s.replace(src, dst)
    return PRIVATE_USE_RE.sub("", s)


def strip_nonprintables(s: str) -> str:
    out = []
    for ch in s:
        oc = ord(ch)
        if ch in ("\n", "\t", "\r"):
            out.append(ch)
        elif oc >= 32 and oc != 127:
            out.append(ch)
    return "".join(out)


def normalize_quotes(s: str) -> str:
    return (
        s.replace("“", '"').replace("”", '"')
         .replace("‘", "'").replace("’", "'")
    )


def dehyphenate_lines(text: str) -> str:
    lines = text.splitlines()
    out = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.endswith("-"):
            if i + 1 < len(lines):
                nxt = lines[i + 1]
                if nxt and (nxt[0].isalnum() or nxt[0] in "<>"):
                    out.append(line + nxt)
                    i += 2
                    continue
            if i + 2 < len(lines):
                mid = lines[i + 1]
                nxt2 = lines[i + 2]
                if (not mid.strip()) and nxt2 and (nxt2[0].isalnum() or nxt2[0] in "<>"):
                    out.append(line + nxt2)
                    i += 3
                    continue
        out.append(line)
        i += 1
    return "\n".join(out) + ("\n" if text.endswith("\n") else "")


def normalize_common_joins(text: str) -> str:
    text = re.sub(r"\benableset\b", "enable\nset", text, flags=re.IGNORECASE)
    text = re.sub(r"\bdisableset\b", "disable\nset", text, flags=re.IGNORECASE)
    text = re.sub(
        r"\b(enable|disable)\s*(?=(set|unset|edit|next|end|get|execute|diagnose)\b)",
        r"\1\n",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"\bend\s*(?=config\b)", "end\n", text, flags=re.IGNORECASE)
    text = re.sub(r"(\bset\b[^\n]+?)\s*(?=\bset\b)", r"\1\n", text, flags=re.IGNORECASE)
    text = re.sub(r"\bnext\s*(?=edit\b)", "next\n", text, flags=re.IGNORECASE)
    return text


def normalize_line_glues(text: str) -> str:
    # Une numeraciones/encabezados pegados sin tocar referencias internas como 4.e) o 2.5.4.97
    text = re.sub(r"(^|\n)(\d{1,3}\.)\s*\n+(?=[A-Za-zÁÉÍÓÚÜÑáéíóúüñ])", r"\1\2 ", text)
    text = re.sub(r"(^|\n)(\d{1,3}\.)(?=[A-Za-zÁÉÍÓÚÜÑáéíóúüñ])", r"\1\2 ", text)
    text = re.sub(r"(^|\n)(\d+(?:\.\d+)+)(?=[A-ZÁÉÍÓÚÜÑ])", r"\1\2 ", text)
    text = re.sub(r"(^|\n)([a-z]\))\s*\n+(?=[A-Za-zÁÉÍÓÚÜÑáéíóúüñ])", r"\1\2 ", text)
    return text


SECTION_NUM_ONLY_RE = re.compile(r"^\d+(?:\.\d+){0,5}\.?$")
TOC_LEADER_RE = re.compile(r"\.{5,}\s*\d+\s*$")

ROMAN_PAGE_RE = re.compile(r"^(?=[ivxlcdmIVXLCDM]{1,8}$)[ivxlcdmIVXLCDM]+$")



def _heading_core(line: str) -> str:
    s = line.strip()
    s = TOC_LEADER_RE.sub("", s).strip()
    return s


def _looks_heading_title(line: str) -> bool:
    s = _heading_core(line)
    if len(s) < 4:
        return False
    if s.startswith(("http", "```", "#", "-", "•", "*", "|")):
        return False
    if "=" in s or "://" in s:
        return False
    letters = [c for c in s if c.isalpha()]
    if not letters:
        return False
    upper_ratio = sum(1 for c in letters if c.isupper()) / max(1, len(letters))
    return upper_ratio >= 0.72


def normalize_split_section_lines(text: str) -> str:
    lines = text.splitlines()
    out: List[str] = []
    i = 0
    while i < len(lines):
        curr = lines[i]
        curr_s = curr.strip()
        # "6.1" en una línea y el título en la siguiente.
        if SECTION_NUM_ONLY_RE.fullmatch(curr_s):
            j = i + 1
            while j < len(lines) and not lines[j].strip():
                j += 1
            if j < len(lines) and _looks_heading_title(lines[j]):
                out.append(f"{curr_s} {lines[j].strip()}")
                i = j + 1
                continue
        # El extractor a veces invierte el orden: primero el título, luego la numeración.
        if _looks_heading_title(curr):
            j = i + 1
            while j < len(lines) and not lines[j].strip():
                j += 1
            if j < len(lines) and SECTION_NUM_ONLY_RE.fullmatch(lines[j].strip()):
                out.append(f"{lines[j].strip()} {curr_s}")
                i = j + 1
                continue
        out.append(curr)
        i += 1
    return "\n".join(out)

NUMBERED_TITLE_DUP_RE = re.compile(r"^(\s*)(\d+(?:\.\d+)*\.?)[ \t]+(\d+(?:\.\d+)*\.?)[ \t]+(.+?)\s*$")


def _number_token_parts(token: str) -> List[str]:
    return [p for p in token.rstrip('.').split('.') if p]


def _number_is_prefix(shorter: str, longer: str) -> bool:
    a = _number_token_parts(shorter)
    b = _number_token_parts(longer)
    return len(a) <= len(b) and a == b[:len(a)]


def _looks_numbered_title_tail(tail: str, toc_like: bool) -> bool:
    s = tail.strip()
    if not s:
        return False
    if toc_like and TOC_LEADER_RE.search(s):
        return True
    return _looks_heading_title(s)


def normalize_duplicate_numbered_titles(text: str, toc_like: bool) -> str:
    out: List[str] = []
    for line in text.splitlines():
        m = NUMBERED_TITLE_DUP_RE.match(line)
        if not m:
            out.append(line)
            continue
        indent, n1, n2, tail = m.groups()
        if not _looks_numbered_title_tail(tail, toc_like=toc_like):
            out.append(line)
            continue
        chosen = n2
        if not toc_like:
            if _number_is_prefix(n2, n1) and len(_number_token_parts(n1)) > len(_number_token_parts(n2)):
                chosen = n1
            elif _number_is_prefix(n1, n2) and len(_number_token_parts(n2)) > len(_number_token_parts(n1)):
                chosen = n2
            else:
                chosen = n2
        out.append(f"{indent}{chosen} {tail.strip()}")
    return "\n".join(out)


def normalize_caption_spacing(text: str) -> str:
    out: List[str] = []
    for line in text.splitlines():
        line = re.sub(r"^((?:Figura|Tabla)\s+\d+(?:[-.]\d+)*:)(?=\S)", r"\1 ", line)
        out.append(line)
    return "\n".join(out)


def normalize_page_artifacts(text: str, toc_like: bool) -> str:
    text = normalize_duplicate_numbered_titles(text, toc_like=toc_like)
    text = normalize_caption_spacing(text)
    return text


def _toc_number_depth(token: str) -> int:
    return len(_number_token_parts(token))


def choose_preferred_toc_number(n1: str, n2: str) -> str:
    if _number_is_prefix(n1, n2):
        return n1
    if _number_is_prefix(n2, n1):
        return n2
    d1 = _toc_number_depth(n1)
    d2 = _toc_number_depth(n2)
    if d1 != d2:
        return n1 if d1 > d2 else n2
    return n2


def normalize_toc_noise(text: str) -> str:
    lines = text.splitlines()
    out: List[str] = []
    prev_nonempty = ""
    for line in lines:
        s = line.strip()
        if not s:
            out.append(line)
            continue
        if re.fullmatch(r"\.{5,}\s*\d+", s):
            continue
        if s.upper() == "ÍNDICE" and prev_nonempty.upper() == "ÍNDICE":
            continue
        m = NUMBERED_TITLE_DUP_RE.match(line)
        if m and _looks_numbered_title_tail(m.group(4), toc_like=True):
            indent, n1, n2, tail = m.groups()
            chosen = choose_preferred_toc_number(n1, n2)
            line = f"{indent}{chosen} {tail.strip()}"
            s = line.strip()
        line = re.sub(r"^(\s*)(\d+(?:\.\d+)*\.?)(?=[A-ZÁÉÍÓÚÜÑ])", r"\1\2 ", line)
        line = re.sub(r"(\.{5,})(?=\d)", r"\1 ", line)
        out.append(line)
        prev_nonempty = s

    # Segunda pasada: si una línea de índice queda duplicada como '1.1 1. TÍTULO', resolverla otra vez
    text2 = "\n".join(out)
    text2 = normalize_duplicate_numbered_titles(text2, toc_like=True)
    return text2


def strip_legal_signature_noise(text: str, page_index: int) -> str:
    # Solo en las primeras páginas, donde aparece el bloque de firma/certificado.
    if page_index > 2:
        return text
    lines = text.splitlines()
    cert_like_idx: Set[int] = set()
    cert_rx = [
        re.compile(r"\b(?:2\.5\.4\.97|2\.5\.4\.13)=[^\s]+", re.IGNORECASE),
        re.compile(r"\b(?:serialNumber|cn|ou|o|c)=", re.IGNORECASE),
        re.compile(r"^\s*\d{4}\.\d{2}\.\d{2}\s+\d{2}:\d{2}:\d{2}\s*[+-]\d{2}'\d{2}'\s*$"),
        re.compile(r"^\s*cpage\.mpr\.gob\.es\s*$", re.IGNORECASE),
        re.compile(r"^\s*https?://cpage\.mpr\.gob\.es\s*$", re.IGNORECASE),
        re.compile(r"^\s*SIGN\s*$", re.IGNORECASE),
        re.compile(r"^\s*[¤§•·]+\s*$"),
    ]
    for i, ln in enumerate(lines):
        s = ln.strip()
        if any(rx.search(s) for rx in cert_rx):
            cert_like_idx.add(i)

    # Línea en mayúsculas que suele ser el encabezado del certificado.
    for i, ln in enumerate(lines):
        s = re.sub(r"\s+", " ", ln.strip())
        if s in {"CENTRO CRIPTOLOGICO NACIONAL", "CENTRO CRIPTOLÓGICO NACIONAL"}:
            if any(abs(i - j) <= 3 for j in cert_like_idx):
                cert_like_idx.add(i)

    out: List[str] = []
    for i, ln in enumerate(lines):
        s = ln.strip()
        if i in cert_like_idx:
            continue
        if page_index <= 2 and s in {"SIGN", "¤", "©"}:
            continue
        ln = ln.replace("©Centro", "© Centro")
        ln = re.sub(r"\bNIPO:(?=\S)", "NIPO: ", ln)
        out.append(ln)

    cleaned = "\n".join(out)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def collapse_blank_lines(text: str) -> str:
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip() + "\n"


def canonical_running_text(s: str) -> str:
    s = normalize_private_use(s)
    s = re.sub(r"\s+", " ", s.strip())
    # Los números de página embebidos en cabeceras/pies no deben romper la detección.
    s = re.sub(r"^\d{1,3}\s+", "", s)
    s = re.sub(r"\s+\d{1,3}$", "", s)
    return s.casefold()


def _extract_raw_margin_lines(page: fitz.Page) -> List[Tuple[str, fitz.Rect]]:
    d = page.get_text("dict")
    out: List[Tuple[str, fitz.Rect]] = []
    for block in d.get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            txt = normalize_private_use("".join(span.get("text", "") for span in line.get("spans", []))).strip()
            if txt:
                out.append((txt, fitz.Rect(line["bbox"])))
    return out


def detect_running_noise_patterns(
    doc: fitz.Document,
    header_band: float,
    footer_band: float,
    min_ratio: float,
    min_pages: int,
) -> RunningNoisePatterns:
    n_pages = max(1, len(doc))
    header_pages: Dict[str, Set[int]] = {}
    footer_pages: Dict[str, Set[int]] = {}

    for page_idx in range(len(doc)):
        page = doc[page_idx]
        page_h = page.rect.height
        for txt, rect in _extract_raw_margin_lines(page):
            canon = canonical_running_text(txt)
            if not canon:
                continue
            if len(canon) > 140:
                continue
            if rect.y1 <= header_band:
                header_pages.setdefault(canon, set()).add(page_idx)
            if rect.y0 >= page_h - footer_band:
                footer_pages.setdefault(canon, set()).add(page_idx)

    threshold = max(min_pages, int((n_pages * min_ratio) + 0.999))
    header_lines = {k for k, pages in header_pages.items() if len(pages) >= threshold}
    footer_lines = {k for k, pages in footer_pages.items() if len(pages) >= threshold}

    return RunningNoisePatterns(
        header_lines=header_lines,
        footer_lines=footer_lines,
        header_counts={k: len(v) for k, v in header_pages.items() if k in header_lines},
        footer_counts={k: len(v) for k, v in footer_pages.items() if k in footer_lines},
        header_band=header_band,
        footer_band=footer_band,
    )




def detect_running_noise_from_items(
    doc: fitz.Document,
    all_page_items: List[List[PageItem]],
    header_band: float,
    footer_band: float,
    min_ratio: float,
    min_pages: int,
) -> RunningNoisePatterns:
    n_pages = max(1, len(doc))
    header_pages: Dict[str, Set[int]] = {}
    footer_pages: Dict[str, Set[int]] = {}

    for page_idx, items in enumerate(all_page_items):
        page = doc[page_idx]
        page_h = page.rect.height
        for item in items:
            is_header_zone = item.rect.y1 <= header_band
            is_footer_zone = item.rect.y0 >= page_h - footer_band
            if not (is_header_zone or is_footer_zone):
                continue
            for line in item.content.splitlines():
                canon = canonical_running_text(line)
                if not canon or len(canon) > 140:
                    continue
                if is_header_zone:
                    header_pages.setdefault(canon, set()).add(page_idx)
                if is_footer_zone:
                    footer_pages.setdefault(canon, set()).add(page_idx)

    threshold = max(min_pages, int((n_pages * min_ratio) + 0.999))
    header_lines = {k for k, pages in header_pages.items() if len(pages) >= threshold}
    footer_lines = {k for k, pages in footer_pages.items() if len(pages) >= threshold}
    return RunningNoisePatterns(
        header_lines=header_lines,
        footer_lines=footer_lines,
        header_counts={k: len(v) for k, v in header_pages.items() if k in header_lines},
        footer_counts={k: len(v) for k, v in footer_pages.items() if k in footer_lines},
        header_band=header_band,
        footer_band=footer_band,
    )


def merge_running_noise_patterns(*patterns_list: Optional[RunningNoisePatterns]) -> Optional[RunningNoisePatterns]:
    valid = [p for p in patterns_list if p is not None]
    if not valid:
        return None
    header_lines: Set[str] = set()
    footer_lines: Set[str] = set()
    header_counts: Dict[str, int] = {}
    footer_counts: Dict[str, int] = {}
    for p in valid:
        header_lines |= set(p.header_lines)
        footer_lines |= set(p.footer_lines)
        for k, v in p.header_counts.items():
            header_counts[k] = max(header_counts.get(k, 0), v)
        for k, v in p.footer_counts.items():
            footer_counts[k] = max(footer_counts.get(k, 0), v)
    return RunningNoisePatterns(
        header_lines=header_lines,
        footer_lines=footer_lines,
        header_counts=header_counts,
        footer_counts=footer_counts,
        header_band=max(p.header_band for p in valid),
        footer_band=max(p.footer_band for p in valid),
    )


def detect_edge_noise_from_page_texts(
    page_texts: List[str],
    edge_lines: int,
    min_ratio: float,
    min_pages: int,
) -> EdgeNoisePatterns:
    n_pages = max(1, len(page_texts))
    header_pages: Dict[str, Set[int]] = {}
    footer_pages: Dict[str, Set[int]] = {}

    for page_idx, text in enumerate(page_texts):
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        if not lines:
            continue
        for ln in lines[:edge_lines]:
            canon = canonical_running_text(ln)
            if canon and len(canon) <= 140:
                header_pages.setdefault(canon, set()).add(page_idx)
        for ln in lines[-edge_lines:]:
            canon = canonical_running_text(ln)
            if canon and len(canon) <= 140:
                footer_pages.setdefault(canon, set()).add(page_idx)

    threshold = max(min_pages, int((n_pages * min_ratio) + 0.999))
    header_lines = {k for k, pages in header_pages.items() if len(pages) >= threshold}
    footer_lines = {k for k, pages in footer_pages.items() if len(pages) >= threshold}
    return EdgeNoisePatterns(
        header_lines=header_lines,
        footer_lines=footer_lines,
        header_counts={k: len(v) for k, v in header_pages.items() if k in header_lines},
        footer_counts={k: len(v) for k, v in footer_pages.items() if k in footer_lines},
        edge_lines=edge_lines,
    )


def strip_edge_noise_from_text(text: str, patterns: Optional[EdgeNoisePatterns]) -> str:
    if patterns is None or not text.strip():
        return text

    lines = text.splitlines()
    indexed_nonempty = [(idx, ln) for idx, ln in enumerate(lines) if ln.strip()]
    if not indexed_nonempty:
        return text

    header_idx = {idx for idx, _ in indexed_nonempty[:patterns.edge_lines]}
    footer_idx = {idx for idx, _ in indexed_nonempty[-patterns.edge_lines:]}

    kept: List[str] = []
    for idx, ln in enumerate(lines):
        stripped = ln.strip()
        if not stripped:
            kept.append(ln)
            continue
        canon = canonical_running_text(stripped)
        if idx in header_idx and canon in patterns.header_lines:
            continue
        if idx in footer_idx and canon in patterns.footer_lines:
            continue
        if idx in footer_idx and ((stripped.isdigit() and len(stripped) <= 4) or ROMAN_PAGE_RE.fullmatch(stripped)):
            continue
        kept.append(ln)

    return "\n".join(kept).strip()


def strip_running_noise_from_item(
    item: PageItem,
    page: fitz.Page,
    patterns: Optional[RunningNoisePatterns],
) -> str:
    if patterns is None:
        return item.content

    page_h = page.rect.height
    is_header_zone = item.rect.y1 <= patterns.header_band
    is_footer_zone = item.rect.y0 >= page_h - patterns.footer_band
    if not (is_header_zone or is_footer_zone):
        return item.content

    kept: List[str] = []
    for line in item.content.splitlines():
        stripped = line.strip()
        canon = canonical_running_text(stripped)
        if not stripped:
            continue
        if is_header_zone and canon in patterns.header_lines:
            continue
        if is_footer_zone and canon in patterns.footer_lines:
            continue
        if is_footer_zone and ((stripped.isdigit() and len(stripped) <= 4) or ROMAN_PAGE_RE.fullmatch(stripped)):
            continue
        kept.append(line)
    return "\n".join(kept).strip()


def filtrar_lineas_repetidas(text: str, extra_patterns: Optional[List[str]] = None) -> str:
    patrones = ["Centro Criptológico Nacional", "SIN CLASIFICAR"]
    patrones_re = [
        re.compile(r"^\s*CCN-STIC[-\s]?\d+", re.IGNORECASE),
        re.compile(r"^\s*Guía de Seguridad de las TIC\s*$", re.IGNORECASE),
        re.compile(r"^\s*Manejo de información con clasificación", re.IGNORECASE),
        re.compile(r"^\s*Interconexión en el ENS\s*$", re.IGNORECASE),
    ]
    if extra_patterns:
        patrones.extend(extra_patterns)
    out = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            out.append(line)
            continue
        if any(p in line for p in patrones):
            continue
        if any(rx.match(stripped) for rx in patrones_re):
            continue
        if stripped.isdigit() and len(stripped) <= 3:
            continue
        out.append(line)
    return "\n".join(out)




# -----------------------------
# Marker (modo secundario opcional)
# -----------------------------

def marker_available(marker_bin: str) -> bool:
    return shutil.which(marker_bin) is not None


def default_marker_compare_path(output_md: Path) -> Path:
    return output_md.with_name(output_md.stem + "_marker_compare.md")


def default_marker_tables_path(output_md: Path) -> Path:
    return output_md.with_name(output_md.stem + "_marker_tables.md")


def _find_marker_markdown(output_dir: Path) -> Path:
    candidates = [p for p in output_dir.rglob("*.md") if p.is_file()]
    if not candidates:
        raise RuntimeError("Marker terminó pero no generó ningún .md en el directorio de salida.")
    return max(candidates, key=lambda p: p.stat().st_size)


def run_marker_cli(
    input_pdf: Path,
    marker_bin: str,
    timeout: int,
    force_ocr: bool,
    use_llm: bool,
    page_range: Optional[str],
    converter_cls: Optional[str],
    extra_args: str,
) -> str:
    if not marker_available(marker_bin):
        raise RuntimeError(
            f"No se encuentra '{marker_bin}' en PATH. Instala Marker ('pip install marker-pdf') "
            "y asegúrate de que la orden marker_single esté disponible."
        )

    with tempfile.TemporaryDirectory(prefix="marker_cli_") as td:
        out_dir = Path(td) / "out"
        out_dir.mkdir(parents=True, exist_ok=True)
        cmd = [
            marker_bin,
            str(input_pdf),
            "--output_format",
            "markdown",
            "--output_dir",
            str(out_dir),
            "--disable_image_extraction",
        ]
        if page_range:
            cmd.extend(["--page_range", page_range])
        if force_ocr:
            cmd.append("--force_ocr")
        if use_llm:
            cmd.append("--use_llm")
        if converter_cls:
            cmd.extend(["--converter_cls", converter_cls])
        if extra_args.strip():
            cmd.extend(shlex.split(extra_args))

        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if res.returncode != 0:
            stderr = (res.stderr or "").strip()
            stdout = (res.stdout or "").strip()
            details = stderr or stdout or "sin mensaje de error"
            raise RuntimeError(f"Marker falló: {details}")

        md_path = _find_marker_markdown(out_dir)
        return md_path.read_text(encoding="utf-8", errors="replace")


def maybe_run_marker_sidecars(
    input_pdf: Path,
    output_md: Path,
    args: argparse.Namespace,
) -> Tuple[Optional[Path], Optional[Path], Optional[str]]:
    compare_path: Optional[Path] = None
    tables_path: Optional[Path] = None
    table_text: Optional[str] = None

    need_compare = bool(args.marker_compare)
    need_tables = bool(args.marker_table_rescue or args.append_marker_table_rescue)
    if not (need_compare or need_tables):
        return compare_path, tables_path, table_text

    if need_compare:
        compare_md = run_marker_cli(
            input_pdf=input_pdf,
            marker_bin=args.marker_bin,
            timeout=args.marker_timeout,
            force_ocr=args.marker_force_ocr,
            use_llm=args.marker_use_llm,
            page_range=args.marker_page_range,
            converter_cls=None,
            extra_args=args.marker_extra_args,
        )
        compare_path = default_marker_compare_path(output_md)
        compare_path.write_text(compare_md, encoding="utf-8")

    if need_tables:
        table_text = run_marker_cli(
            input_pdf=input_pdf,
            marker_bin=args.marker_bin,
            timeout=args.marker_timeout,
            force_ocr=args.marker_force_ocr,
            use_llm=args.marker_use_llm,
            page_range=args.marker_page_range,
            converter_cls=args.marker_table_converter_cls,
            extra_args=args.marker_extra_args,
        )
        tables_path = default_marker_tables_path(output_md)
        tables_path.write_text(table_text, encoding="utf-8")

    return compare_path, tables_path, table_text


def append_marker_table_rescue_section(main_md: str, table_md: Optional[str]) -> str:
    if not table_md or not table_md.strip():
        return main_md
    cleaned = table_md.strip()
    return (
        main_md.rstrip()
        + "\n\n---\n## Apéndice opcional: tablas rescatadas con Marker\n---\n\n"
        + cleaned
        + "\n"
    )



# -----------------------------
# Segmentación CLI
# -----------------------------

def is_not_cli(line: str) -> bool:
    return any(rx.match(line) for rx in NOT_CLI_RE_LIST)


def is_cli_start(line: str) -> bool:
    if is_not_cli(line):
        return False
    return bool(CLI_START_RE.match(line))


def is_continuation_cli(line: str) -> bool:
    if is_not_cli(line):
        return False
    return bool(CONTINUATION_CLI_RE.match(line))


def looks_like_output(line: str) -> bool:
    if not line.strip():
        return False
    return bool(OUTPUT_LIKE_RE.match(line))


def split_cli_trailing(line: str) -> Optional[Tuple[str, str]]:
    raw = line.rstrip("\n")
    low = raw.lower()
    for marker in TRAILING_MARKERS:
        idx = low.find(marker)
        if idx > 0:
            cmd = raw[:idx].rstrip()
            tail = raw[idx:]
            if cmd and is_cli_start(cmd):
                return cmd, tail
    m = re.match(r"^(.*?)([.:;])\s*$", raw)
    if m:
        cmd = m.group(1)
        tail = m.group(2)
        if cmd and is_cli_start(cmd):
            return cmd, tail
    m2 = NARRATIVE_TAIL_HINTS_RE.search(raw)
    if m2:
        cut = m2.start()
        cmd = raw[:cut].rstrip()
        tail = raw[cut:]
        if cmd and is_cli_start(cmd):
            return cmd, tail
    return None


def find_inline_cli(line: str) -> Optional[Tuple[str, str, str]]:
    if not INLINE_KEYWORD_RE.search(line):
        return None
    if not INLINE_TRIGGER_RE.search(line):
        return None
    m = INLINE_KEYWORD_RE.search(line)
    if not m:
        return None
    cli_start = m.start()
    before = line[:cli_start].rstrip()
    cli_part = line[cli_start:].strip()
    if not is_cli_start(cli_part):
        return None
    return before, cli_part, ""


def next_nonempty_index(lines: List[str], start: int) -> Optional[int]:
    k = start
    while k < len(lines) and not lines[k].strip():
        k += 1
    return k if k < len(lines) else None


def split_text_into_segments(
    text: str,
    min_cli_lines: int = 2,
    include_output_after_cli: bool = True,
    max_output_lines: int = 30,
    inline_cli: bool = True,
    split_cli_trailing_enabled: bool = True,
    split_cli_output: bool = False,
    hint_single_cli_lines: int = 8,
    keep_lsusb_bus_in_cli: bool = True,
) -> List[Tuple[str, str]]:
    lines = text.splitlines()
    segments: List[Tuple[str, str]] = []
    buf: List[str] = []
    buf_kind: Optional[str] = None

    def flush() -> None:
        nonlocal buf, buf_kind
        if not buf:
            return
        segments.append((buf_kind or "text", "\n".join(buf)))
        buf = []

    def add_cli_line(ln: str) -> None:
        nonlocal buf_kind
        if buf_kind != "cli":
            flush()
            buf_kind = "cli"
        if split_cli_trailing_enabled:
            spl = split_cli_trailing(ln)
            if spl:
                cmd, tail = spl
                buf.append(cmd)
                flush()
                if tail.strip():
                    buf_kind = "text"
                    buf.append(tail)
                    flush()
                buf_kind = "cli"
                return
        buf.append(ln)

    def drain_output(idx_ref: List[int], is_lsusb: bool) -> None:
        nonlocal buf_kind
        out_taken = 0
        i = idx_ref[0]
        while include_output_after_cli and i < len(lines) and out_taken < max_output_lines:
            out_ln = lines[i]
            if not out_ln.strip():
                target_kind = "text" if split_cli_output else "cli"
                if is_lsusb:
                    target_kind = "cli"
                if buf_kind != target_kind:
                    flush()
                    buf_kind = target_kind
                buf.append(out_ln)
                i += 1
                out_taken += 1
                continue
            if looks_like_output(out_ln):
                if keep_lsusb_bus_in_cli and is_lsusb and out_ln.strip().upper().startswith("BUS "):
                    target_kind = "cli"
                else:
                    target_kind = "text" if split_cli_output else "cli"
                if buf_kind != target_kind:
                    flush()
                    buf_kind = target_kind
                buf.append(out_ln)
                i += 1
                out_taken += 1
                continue
            break
        idx_ref[0] = i

    i = 0
    pending_hint = 0
    while i < len(lines):
        line = lines[i]
        if CLI_HINT_RE.search(line):
            pending_hint = hint_single_cli_lines

        if inline_cli and not is_cli_start(line):
            inline = find_inline_cli(line)
            if inline:
                before, cli_part, _ = inline
                if before.strip():
                    if buf_kind != "text":
                        flush()
                        buf_kind = "text"
                    buf.append(before.rstrip())
                    flush()
                if is_cli_start(cli_part):
                    add_cli_line(cli_part.rstrip())
                    flush()
                    i += 1
                    pending_hint = max(pending_hint - 1, 0)
                    continue

        if is_cli_start(line):
            k = next_nonempty_index(lines, i + 1)
            if k is not None and is_continuation_cli(lines[k]):
                add_cli_line(line)
                for t in range(i + 1, k):
                    add_cli_line(lines[t])
                add_cli_line(lines[k])
                i = k + 1
                flush()
                continue

        if is_cli_start(line):
            j = i
            cli_count = 0
            saw_end = False
            while j < len(lines):
                ln = lines[j]
                ln_stripped = ln.strip()
                if saw_end and POST_END_NEWBLOCK_RE.match(ln):
                    break
                if is_cli_start(ln):
                    cli_count += 1
                    if ln_stripped.lower() == "end":
                        saw_end = True
                    j += 1
                    continue
                if j > i and is_continuation_cli(ln):
                    cli_count += 1
                    j += 1
                    continue
                if j > i and not ln_stripped:
                    j += 1
                    continue
                break

            if cli_count >= min_cli_lines:
                block_lines = lines[i:j]
                block_contains_lsusb = any(LSUSB_CMD_RE.match(ln.strip()) for ln in block_lines)
                if buf_kind != "cli":
                    flush()
                    buf_kind = "cli"
                for ln in block_lines:
                    if not ln.strip():
                        buf.append(ln)
                        continue
                    add_cli_line(ln)
                i = j
                ref = [i]
                drain_output(ref, is_lsusb=block_contains_lsusb)
                i = ref[0]
                pending_hint = max(pending_hint - 1, 0)
                continue

            if pending_hint > 0:
                add_cli_line(line)
                i += 1
                ref = [i]
                drain_output(ref, is_lsusb=bool(LSUSB_CMD_RE.match(line.strip())))
                i = ref[0]
                pending_hint = max(pending_hint - 1, 0)
                flush()
                continue

            if QUERY_CMD_RE.match(line):
                k = next_nonempty_index(lines, i + 1)
                if k is not None and looks_like_output(lines[k]):
                    add_cli_line(line)
                    i = i + 1
                    ref = [i]
                    drain_output(ref, is_lsusb=bool(LSUSB_CMD_RE.match(line.strip())))
                    i = ref[0]
                    flush()
                    continue

            k1 = next_nonempty_index(lines, i + 1)
            k2 = next_nonempty_index(lines, (k1 + 1) if k1 is not None else (i + 2))
            if k1 is not None and k2 is not None and looks_like_output(lines[k1]) and looks_like_output(lines[k2]):
                add_cli_line(line)
                i += 1
                ref = [i]
                drain_output(ref, is_lsusb=bool(LSUSB_CMD_RE.match(line.strip())))
                i = ref[0]
                flush()
                continue

        if buf_kind != "text":
            flush()
            buf_kind = "text"
        buf.append(line)
        i += 1
        pending_hint = max(pending_hint - 1, 0)

    flush()
    return segments


def write_text_segment(md_lines: List[str], content: str, plain_text: bool) -> None:
    if not content.strip():
        return
    if plain_text:
        md_lines.append(content.rstrip("\n"))
        md_lines.append("")
    else:
        md_lines.append("```text")
        md_lines.append(content.rstrip("\n"))
        md_lines.append("```")
        md_lines.append("")


def write_cli_segment(md_lines: List[str], content: str, normalize_cli_quotes: bool) -> None:
    if not content.strip():
        return
    if normalize_cli_quotes:
        content = normalize_quotes(content)
    md_lines.append("```bash")
    md_lines.append(content.rstrip("\n"))
    md_lines.append("```")
    md_lines.append("")


# -----------------------------
# OCR / extracción de bloques
# -----------------------------

def _available_ocr_backend(preferred: str = "auto") -> Optional[str]:
    if preferred == "none":
        return None
    if preferred in {"auto", "pytesseract"} and pytesseract is not None:
        return "pytesseract"
    if preferred in {"auto", "tesseract-cli"} and shutil.which("tesseract"):
        return "tesseract-cli"
    return None


def ocr_pixmap(pix: fitz.Pixmap, lang: str, psm: int, preferred_backend: str) -> str:
    backend = _available_ocr_backend(preferred_backend)
    if backend is None:
        raise RuntimeError(
            "Se ha necesitado OCR pero no hay backend disponible. "
            "Opciones: instala 'pytesseract' o asegúrate de tener el binario 'tesseract' en PATH."
        )

    if backend == "pytesseract":
        # Import local para no romper si Pillow no está instalado y no se usa este backend.
        try:
            from PIL import Image  # type: ignore
        except Exception as exc:  # pragma: no cover
            raise RuntimeError(
                "pytesseract está instalado pero falta Pillow. Instala 'Pillow' o usa --ocr-backend tesseract-cli."
            ) from exc
        if pix.alpha:
            img = Image.frombytes("RGBA", [pix.width, pix.height], pix.samples)
        else:
            img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
        txt = pytesseract.image_to_string(img, lang=lang, config=f"--psm {psm}")
        return normalize_private_use(txt.replace("\x0c", "")).strip()

    with tempfile.TemporaryDirectory(prefix="pdfocr_") as td:
        inp = Path(td) / "clip.png"
        pix.save(str(inp))
        cmd = [
            "tesseract",
            str(inp),
            "stdout",
            "-l",
            lang,
            "--psm",
            str(psm),
            "quiet",
        ]
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0:
            stderr = (res.stderr or "").strip()
            raise RuntimeError(f"Tesseract CLI falló: {stderr or 'sin mensaje de error'}")
        return normalize_private_use(res.stdout.replace("\x0c", "")).strip()


def ocr_rect(page: fitz.Page, rect: fitz.Rect, dpi: int, lang: str, psm: int = 6, preferred_backend: str = "auto") -> str:
    rect = rect & page.rect
    if rect.is_empty or rect.width <= 1 or rect.height <= 1:
        return ""
    pix = page.get_pixmap(matrix=fitz.Matrix(dpi / 72.0, dpi / 72.0), clip=rect, alpha=False)
    return ocr_pixmap(pix, lang=lang, psm=psm, preferred_backend=preferred_backend)


def render_clip(page: fitz.Page, rect: fitz.Rect, out_png: Path, dpi: int) -> None:
    rect = rect & page.rect
    out_png.parent.mkdir(parents=True, exist_ok=True)
    pix = page.get_pixmap(matrix=fitz.Matrix(dpi / 72.0, dpi / 72.0), clip=rect, alpha=False)
    pix.save(str(out_png))


def block_text_from_dict_block(block: dict) -> str:
    lines = []
    for line in block.get("lines", []):
        txt = "".join(span.get("text", "") for span in line.get("spans", []))
        lines.append(txt)
    return "\n".join(lines)


def looks_fragmented_text(text: str) -> bool:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if len(lines) < 4:
        return False
    short_mask = [(len(ln) <= 18 or len(ln.split()) <= 2) for ln in lines]
    short_ratio = sum(short_mask) / max(1, len(lines))
    run = 0
    best = 0
    for is_short in short_mask:
        if is_short:
            run += 1
            best = max(best, run)
        else:
            run = 0
    return short_ratio >= 0.45 and best >= 3


def rect_overlap_ratio(a: fitz.Rect, b: fitz.Rect) -> float:
    if not a.intersects(b):
        return 0.0
    inter = a & b
    area = a.get_area()
    return (inter.get_area() / area) if area > 0 else 0.0


def group_textlike_images(rects: List[fitz.Rect]) -> List[List[fitz.Rect]]:
    rects = sorted(rects, key=lambda r: (r.y0, r.x0))
    groups: List[List[fitz.Rect]] = []
    for r in rects:
        if not groups:
            groups.append([r])
            continue
        last = groups[-1]
        union = fitz.Rect(last[0])
        min_x = last[0].x0
        for x in last[1:]:
            union |= x
            min_x = min(min_x, x.x0)
        if r.y0 - union.y1 > 12:
            groups.append([r])
            continue
        if r.x0 <= union.x1 + 60 and r.x0 >= min_x - 50:
            last.append(r)
        else:
            groups.append([r])
    return groups


def is_toc_like_page(text: str) -> bool:
    up = text.upper()
    if ('ÍNDICE' in up) or ('INDICE' in up) or ('TABLE OF CONTENTS' in up):
        return True
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return False
    leader_lines = sum(1 for ln in lines if re.search(r"\.{5,}\s*\d+\s*$", ln))
    if leader_lines >= 4:
        return True
    return False


def ocr_text_is_garbage(text: str) -> bool:
    t = ' '.join(text.split())
    if not t:
        return True
    core = re.sub(r"[\s\d\.\-–—_:/]+", "", t)
    if len(core) >= 18 and re.search(r"(.)\1{5,}", core, flags=re.IGNORECASE):
        return True
    if len(core) >= 18:
        counts = Counter(core.lower())
        if counts and (max(counts.values()) / len(core) >= 0.42) and len(counts) <= 8:
            return True
    # OCR de baja calidad típico en índices: muchas mayúsculas/números pegados y muy pocos espacios
    if len(t) >= 10 and ' ' not in t and re.fullmatch(r"[0-9A-ZÁÉÍÓÚÜÑ\.]+", t):
        if any(ch.isdigit() for ch in t) and any(ch.isalpha() for ch in t):
            return True
    return False


def estimate_body_band(page: fitz.Page, d: dict, body_top_cutoff: float, body_bottom_margin: float) -> Tuple[float, float]:
    """
    Delimita la zona de "cuerpo" para decidir qué bloques participan en OCR/fallback.
    No filtra el texto final; solo evita que la lógica de rescate ignore líneas reales
    al principio de la página. El problema observado en v4/v5 era que un body_top=90
    recortaba líneas válidas a ~70-88 pt.
    """
    page_h = page.rect.height
    body_top = max(40.0, float(body_top_cutoff))
    body_bottom = page_h - float(body_bottom_margin)
    return body_top, body_bottom


def build_page_items(
    page: fitz.Page,
    page_index: int,
    ocr_dpi: int,
    ocr_lang: str,
    ocr_backend: str,
    fullpage_ocr_char_threshold: int,
    fullpage_ocr_image_block_threshold: int,
    enable_fullpage_ocr_fallback: bool,
    body_top_cutoff: float,
    body_bottom_margin: float,
    debug_extraction: bool,
) -> Tuple[List[PageItem], List[str]]:
    d = page.get_text("dict")
    page_h = page.rect.height
    page_area = page.rect.get_area()
    body_top, body_bottom = estimate_body_band(page, d, body_top_cutoff, body_bottom_margin)
    debug_notes: List[str] = []

    native_page_text_parts: List[str] = []
    for block in d.get("blocks", []):
        if block.get("type") != 0:
            continue
        txt0 = normalize_private_use(block_text_from_dict_block(block)).strip()
        if txt0:
            native_page_text_parts.append(txt0)
    native_page_text = "\n".join(native_page_text_parts)
    toc_like_page = is_toc_like_page(native_page_text)

    items: List[PageItem] = []
    body_text_rects: List[fitz.Rect] = []
    body_text_chars = 0

    for block in d.get("blocks", []):
        rect = fitz.Rect(block["bbox"])
        if block.get("type") != 0:
            continue
        txt = normalize_private_use(block_text_from_dict_block(block)).strip()
        if not txt:
            continue
        source = "native"
        if body_top < rect.y0 < body_bottom and looks_fragmented_text(txt) and not toc_like_page:
            ocr_txt = ocr_rect(
                page,
                fitz.Rect(rect.x0 - 4, rect.y0 - 3, rect.x1 + 4, rect.y1 + 3),
                dpi=ocr_dpi,
                lang=ocr_lang,
                preferred_backend=ocr_backend,
            )
            if (not ocr_text_is_garbage(ocr_txt)) and len(ocr_txt) >= max(12, int(len(txt.replace("\n", " ")) * 0.70)):
                txt = ocr_txt
                source = "ocr_replaced_fragmented_textblock"
        items.append(PageItem("text", rect, txt, source))
        if body_top < rect.y0 < body_bottom:
            body_text_rects.append(rect)
            body_text_chars += len(txt)

    image_rects = [
        fitz.Rect(block["bbox"])
        for block in d.get("blocks", [])
        if block.get("type") == 1 and body_top < block["bbox"][1] < body_bottom
    ]

    textlike_rects = [r for r in image_rects if r.height <= 28]
    groups = [] if (toc_like_page and body_text_chars >= 400) else group_textlike_images(textlike_rects)
    used_textlike: List[fitz.Rect] = []
    ocr_group_count = 0
    for group in groups:
        union = fitz.Rect(group[0])
        for r in group[1:]:
            union |= r
        if union.width < 35 and union.height < 20:
            continue
        if any(rect_overlap_ratio(union, trect) > 0.55 for trect in body_text_rects):
            continue
        ocr_txt = ocr_rect(
            page,
            fitz.Rect(union.x0 - 6, union.y0 - 4, union.x1 + 6, union.y1 + 4),
            dpi=ocr_dpi,
            lang=ocr_lang,
            preferred_backend=ocr_backend,
        )
        if len(ocr_txt) >= 6 and not ocr_text_is_garbage(ocr_txt):
            items.append(PageItem("ocr", union, ocr_txt, "ocr_image_group"))
            used_textlike.extend(group)
            body_text_chars += len(ocr_txt)
            ocr_group_count += 1

    figure_count = 0
    large_body_image_area = sum(
        r.get_area() for r in image_rects if r.height > 28
    )

    body_items = [it for it in items if body_top < it.rect.y0 < body_bottom and it.kind in {"text", "ocr"}]
    has_large_scan_like_image = (
        len(textlike_rects) >= fullpage_ocr_image_block_threshold
        or (len(image_rects) >= fullpage_ocr_image_block_threshold)
        or ((large_body_image_area / max(1.0, page_area)) > 0.60 and body_text_chars < 120)
    )
    body_chars_now = sum(len(it.content) for it in body_items)
    if enable_fullpage_ocr_fallback and body_chars_now < fullpage_ocr_char_threshold and has_large_scan_like_image:
        body_rect = fitz.Rect(0, body_top, page.rect.width, body_bottom)
        full_ocr = ocr_rect(page, body_rect, dpi=ocr_dpi, lang=ocr_lang, preferred_backend=ocr_backend)
        if len(full_ocr) > max(body_chars_now + 120, int(body_chars_now * 1.35)):
            items = [it for it in items if not (body_top < it.rect.y0 < body_bottom and it.kind in {"text", "ocr"})]
            items.append(PageItem("ocr", body_rect, full_ocr, "full_body_ocr_fallback"))
            debug_notes.append(
                f"full_body_ocr página={page_index + 1} prev_chars={body_chars_now} new_chars={len(full_ocr)}"
            )

    items.sort(key=lambda it: (it.rect.y0, it.rect.x0, 0 if it.kind in {"text", "ocr"} else 1))
    if debug_extraction:
        debug_notes.append(
            f"page={page_index + 1} native_text_blocks={sum(1 for b in d.get('blocks', []) if b.get('type') == 0)} "
            f"image_blocks={len(image_rects)} ocr_groups={ocr_group_count} figures={figure_count} body_chars={body_text_chars} "
            f"toc_like={toc_like_page} ocr_backend={_available_ocr_backend(ocr_backend) or 'none'}"
        )
    return items, debug_notes


# -----------------------------
# Documento -> Markdown
# -----------------------------

def apply_text_cleanups(text: str, args: argparse.Namespace) -> str:
    text = normalize_private_use(text)
    if args.normalize_quotes:
        text = normalize_quotes(text)
    if args.dehyphenate:
        text = dehyphenate_lines(text)
    if args.fix_joins:
        text = normalize_common_joins(text)
    text = normalize_split_section_lines(text)
    text = normalize_line_glues(text)
    if args.drop_nonprintables:
        text = strip_nonprintables(text)
    text = collapse_blank_lines(text)
    return text


def flush_text_buffer(buffer: List[str], md_lines: List[str], args: argparse.Namespace) -> None:
    if not buffer:
        return
    text = "\n\n".join(part.strip("\n") for part in buffer if part.strip("\n"))
    buffer.clear()
    if not text.strip():
        return
    text = apply_text_cleanups(text, args)
    segments = split_text_into_segments(
        text,
        min_cli_lines=args.min_cli_lines,
        split_cli_output=args.split_cli_output,
        hint_single_cli_lines=args.hint_single_cli_lines,
        keep_lsusb_bus_in_cli=args.keep_lsusb_bus_in_cli,
    )
    for kind, content in segments:
        if kind == "cli":
            write_cli_segment(md_lines, content, normalize_cli_quotes=args.normalize_quotes)
        else:
            write_text_segment(md_lines, content, plain_text=args.plain_text)


def build_markdown(doc: fitz.Document, pdf_path: Path, out_path: Path, args: argparse.Namespace) -> str:
    positional_patterns: Optional[RunningNoisePatterns] = None
    extracted_patterns: Optional[RunningNoisePatterns] = None
    edge_patterns: Optional[EdgeNoisePatterns] = None

    page_states: List[Tuple[fitz.Page, List[PageItem], List[str]]] = []
    all_items: List[List[PageItem]] = []

    for page_index in range(len(doc)):
        page = doc[page_index]
        items, debug_notes = build_page_items(
            page=page,
            page_index=page_index,
            ocr_dpi=args.ocr_dpi,
            ocr_lang=args.ocr_lang,
            ocr_backend=args.ocr_backend,
            fullpage_ocr_char_threshold=args.fullpage_ocr_char_threshold,
            fullpage_ocr_image_block_threshold=args.fullpage_ocr_image_block_threshold,
            enable_fullpage_ocr_fallback=args.enable_fullpage_ocr_fallback,
            body_top_cutoff=args.body_top_cutoff,
            body_bottom_margin=args.body_bottom_margin,
            debug_extraction=args.debug_extraction,
        )
        page_states.append((page, items, debug_notes))
        all_items.append(items)

    patterns: Optional[RunningNoisePatterns] = None
    if args.strip_running_headers:
        positional_patterns = detect_running_noise_patterns(
            doc,
            header_band=args.running_header_band,
            footer_band=args.running_footer_band,
            min_ratio=args.running_noise_min_ratio,
            min_pages=args.running_noise_min_pages,
        )
        extracted_patterns = detect_running_noise_from_items(
            doc,
            all_page_items=all_items,
            header_band=args.running_header_band,
            footer_band=args.running_footer_band,
            min_ratio=args.running_noise_min_ratio,
            min_pages=args.running_noise_min_pages,
        )
        patterns = merge_running_noise_patterns(positional_patterns, extracted_patterns)

    page_texts: List[str] = []
    for page, items, _ in page_states:
        parts: List[str] = []
        for item in items:
            content = strip_running_noise_from_item(item, page, patterns)
            if content:
                parts.append(content)
        page_texts.append("\n\n".join(part.strip("\n") for part in parts if part.strip("\n")).strip())

    if args.strip_running_headers:
        edge_patterns = detect_edge_noise_from_page_texts(
            page_texts,
            edge_lines=args.running_edge_lines,
            min_ratio=args.running_noise_min_ratio,
            min_pages=args.running_noise_min_pages,
        )
        page_texts = [strip_edge_noise_from_text(text, edge_patterns) for text in page_texts]

    md_lines: List[str] = []
    md_lines.append("# Conversión PDF → Markdown (lossless v12)")
    md_lines.append("")
    md_lines.append(f"- Fuente: `{pdf_path.name}`")
    md_lines.append(f"- Páginas: {len(doc)}")
    md_lines.append(f"- ocr-lang: {args.ocr_lang}")
    md_lines.append(f"- ocr-dpi: {args.ocr_dpi}")
    md_lines.append(f"- strip-running-headers: {args.strip_running_headers}")
    md_lines.append(f"- ocr-backend: {_available_ocr_backend(args.ocr_backend) or 'none'}")
    md_lines.append(f"- body-top-cutoff: {args.body_top_cutoff}")
    md_lines.append(f"- body-bottom-margin: {args.body_bottom_margin}")
    md_lines.append(f"- strip-legal-signature-noise: {args.strip_legal_signature_noise}")
    md_lines.append(f"- marker-compare: {args.marker_compare}")
    md_lines.append(f"- marker-table-rescue: {args.marker_table_rescue}")
    md_lines.append(f"- append-marker-table-rescue: {args.append_marker_table_rescue}")
    if patterns is not None:
        md_lines.append(f"- running-header-band: {patterns.header_band}")
        md_lines.append(f"- running-footer-band: {patterns.footer_band}")
        md_lines.append(f"- running-edge-lines: {args.running_edge_lines}")
        md_lines.append(f"- running-noise-lines: {len(patterns.header_lines) + len(patterns.footer_lines)}")
    if edge_patterns is not None:
        md_lines.append(f"- edge-noise-lines: {len(edge_patterns.header_lines) + len(edge_patterns.footer_lines)}")
    md_lines.append("")

    for page_index, ((page, items, debug_notes), page_text) in enumerate(zip(page_states, page_texts)):
        md_lines.append("---")
        md_lines.append(f"## Página {page_index + 1}")
        md_lines.append("---")
        md_lines.append("")
        if args.debug_extraction and debug_notes:
            for note in debug_notes:
                md_lines.append(f"<!-- extracción: {note} -->")
            if patterns is not None and page_index == 0:
                sample_h = sorted(list(patterns.header_counts.items()), key=lambda kv: (-kv[1], kv[0]))[:8]
                sample_f = sorted(list(patterns.footer_counts.items()), key=lambda kv: (-kv[1], kv[0]))[:8]
                md_lines.append(f"<!-- running_header_noise: {sample_h} -->")
                md_lines.append(f"<!-- running_footer_noise: {sample_f} -->")
            if edge_patterns is not None and page_index == 0:
                sample_eh = sorted(list(edge_patterns.header_counts.items()), key=lambda kv: (-kv[1], kv[0]))[:8]
                sample_ef = sorted(list(edge_patterns.footer_counts.items()), key=lambda kv: (-kv[1], kv[0]))[:8]
                md_lines.append(f"<!-- edge_header_noise: {sample_eh} -->")
                md_lines.append(f"<!-- edge_footer_noise: {sample_ef} -->")
            md_lines.append("")

        if page_text.strip():
            toc_like_page = is_toc_like_page(page_text)
            if args.strip_legal_signature_noise:
                page_text = strip_legal_signature_noise(page_text, page_index)
            page_text = normalize_page_artifacts(page_text, toc_like=toc_like_page)
            if toc_like_page:
                page_text = normalize_toc_noise(page_text)
            flush_text_buffer([page_text], md_lines, args)
        elif args.keep_empty_pages:
            md_lines.append("[Página sin texto extraíble]")
            md_lines.append("")

    whole = "\n".join(md_lines).rstrip() + "\n"
    return whole


# -----------------------------
# CLI
# -----------------------------

def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Convierte PDF a Markdown priorizando fidelidad (OCR de bloques rasterizados, limpieza final de índices y páginas legales, sin exportar figuras).")
    ap.add_argument("input_pdf", type=Path)
    ap.add_argument("output_md", type=Path)
    ap.add_argument("--plain-text", action="store_true", help="No encapsula texto normal en fences; solo usa code fences para CLI.")
    ap.add_argument("--fix-joins", action="store_true")
    ap.add_argument("--drop-nonprintables", action="store_true")
    ap.add_argument("--split-cli-output", action="store_true")
    ap.add_argument("--dehyphenate", action="store_true")
    ap.add_argument("--normalize-quotes", action="store_true")
    ap.set_defaults(strip_running_headers=True, strip_legal_signature_noise=True)
    ap.add_argument("--strip-running-headers", dest="strip_running_headers", action="store_true", help="Elimina cabeceras/pies repetidos (activado por defecto).")
    ap.add_argument("--keep-running-headers", dest="strip_running_headers", action="store_false", help="Conserva cabeceras/pies repetidos.")
    ap.add_argument("--keep-empty-pages", action="store_true")
    ap.add_argument("--strip-legal-signature-noise", dest="strip_legal_signature_noise", action="store_true", help="Elimina ruido de firma digital/certificado y OCR legal en las primeras páginas (activado por defecto).")
    ap.add_argument("--keep-legal-signature-noise", dest="strip_legal_signature_noise", action="store_false", help="Conserva el ruido de firma/certificado de las páginas legales iniciales.")
    ap.add_argument("--debug-extraction", action="store_true")
    ap.add_argument("--ocr-lang", default="spa+eng")
    ap.add_argument("--ocr-dpi", type=int, default=300)
    ap.add_argument("--ocr-backend", choices=["auto", "pytesseract", "tesseract-cli", "none"], default="auto")
    ap.add_argument("--enable-fullpage-ocr-fallback", action="store_true", help="Activa OCR del cuerpo completo solo como último rescate.")
    ap.add_argument("--fullpage-ocr-char-threshold", type=int, default=350)
    ap.add_argument("--fullpage-ocr-image-block-threshold", type=int, default=8)
    ap.add_argument("--body-top-cutoff", type=float, default=65.0, help="Límite superior de la zona de cuerpo usada para OCR/fallback. v4/v5 usaban 90 y recortaban líneas válidas al inicio de página.")
    ap.add_argument("--body-bottom-margin", type=float, default=35.0, help="Margen inferior excluido de la zona de cuerpo usada para OCR/fallback.")
    ap.add_argument("--running-header-band", type=float, default=110.0, help="Altura superior en puntos donde detectar cabeceras repetidas.")
    ap.add_argument("--running-footer-band", type=float, default=70.0, help="Altura inferior en puntos donde detectar pies repetidos.")
    ap.add_argument("--running-noise-min-ratio", type=float, default=0.45, help="Fracción mínima de páginas en las que debe repetirse una línea marginal para ser eliminada.")
    ap.add_argument("--running-noise-min-pages", type=int, default=3, help="Número mínimo absoluto de páginas para considerar una línea como ruido repetido.")
    ap.add_argument("--running-edge-lines", type=int, default=4, help="Número de primeras/últimas líneas no vacías por página que se consideran para la segunda pasada de ruido repetido.")
    ap.add_argument("--marker-compare", action="store_true", help="Genera un Markdown secundario con Marker para comparar con la salida lossless principal.")
    ap.add_argument("--marker-table-rescue", action="store_true", help="Genera un Markdown secundario con Marker usando TableConverter para rescatar tablas.")
    ap.add_argument("--append-marker-table-rescue", action="store_true", help="Añade al final del Markdown principal un apéndice con las tablas rescatadas por Marker.")
    ap.add_argument("--marker-bin", default="marker_single", help="Ejecutable de Marker a invocar.")
    ap.add_argument("--marker-timeout", type=int, default=1800, help="Timeout en segundos para cada llamada a Marker.")
    ap.add_argument("--marker-page-range", default=None, help="Rango de páginas opcional que se reenviará a Marker (ej. 0,5-10,20).")
    ap.add_argument("--marker-force-ocr", action="store_true", help="Pasa --force_ocr a Marker.")
    ap.add_argument("--marker-use-llm", action="store_true", help="Pasa --use_llm a Marker.")
    ap.add_argument("--marker-extra-args", default="", help="Argumentos extra literales para marker_single.")
    ap.add_argument("--marker-table-converter-cls", default="marker.converters.table.TableConverter", help="Clase de converter de Marker para el rescate de tablas.")
    ap.add_argument("--min-cli-lines", type=int, default=2)
    ap.add_argument("--hint-single-cli-lines", type=int, default=8)
    ap.add_argument("--keep-lsusb-bus-in-cli", action="store_true", default=True)
    return ap.parse_args()


def main() -> None:
    args = parse_args()
    doc = fitz.open(str(args.input_pdf))
    out_text = build_markdown(doc, args.input_pdf, args.output_md, args)

    compare_path, tables_path, table_text = maybe_run_marker_sidecars(
        input_pdf=args.input_pdf,
        output_md=args.output_md,
        args=args,
    )
    if args.append_marker_table_rescue:
        out_text = append_marker_table_rescue_section(out_text, table_text)

    args.output_md.parent.mkdir(parents=True, exist_ok=True)
    args.output_md.write_text(out_text, encoding="utf-8")

    if compare_path is not None:
        print(f"[marker] comparación guardada en: {compare_path}")
    if tables_path is not None:
        print(f"[marker] tablas guardadas en: {tables_path}")


if __name__ == "__main__":
    main()
