# PDF to Markdown Converter

A Python command-line script for converting PDF files into Markdown while preserving as much of the original document structure and text fidelity as possible.

The converter is designed for technical, administrative, legal, and security-guidance PDFs where the output needs to remain readable, page-aware, and suitable for later review, search, or processing.

It combines native PDF text extraction with optional OCR, conservative cleanup rules, repeated header/footer removal, command-line block detection, and optional Marker-based sidecar outputs for comparison or table rescue.

## Main usage

The usual way to run the script is:

```bash
python3 pdf_to_md_lossless_v12.py "laguiaquesea.pdf" "laguiaquesea.md" \
  --plain-text \
  --fix-joins \
  --drop-nonprintables \
  --split-cli-output \
  --dehyphenate \
  --normalize-quotes
```

General form:

```bash
python3 pdf_to_md_lossless_v12.py INPUT.pdf OUTPUT.md \
  --plain-text \
  --fix-joins \
  --drop-nonprintables \
  --split-cli-output \
  --dehyphenate \
  --normalize-quotes
```

Where:

- `INPUT.pdf` is the source PDF.
- `OUTPUT.md` is the Markdown file to generate.
- The remaining flags enable the recommended cleanup mode for most documents.

## What this command does

The recommended command produces a Markdown file that:

- keeps normal text as plain Markdown instead of wrapping every paragraph in code fences;
- keeps detected CLI commands in fenced `bash` blocks;
- attempts to separate command output from command blocks when appropriate;
- fixes common line-joining issues caused by PDF extraction;
- removes non-printable characters;
- repairs words split with hyphenation across lines;
- normalizes curly quotes into standard quotes;
- removes repeated running headers and footers by default;
- removes noisy legal-signature/certificate fragments from the first pages by default.

## Installation

Create and activate a virtual environment:

```bash
python3 -m venv .venv
source .venv/bin/activate
```

Install the required Python dependency:

```bash
pip install PyMuPDF
```

For OCR support, install either `pytesseract` with Pillow or make sure the `tesseract` binary is available on your system:

```bash
pip install pytesseract Pillow
```

You also need the relevant Tesseract language packs for the OCR languages you plan to use. The default OCR language setting is:

```text
spa+eng
```

That means Spanish and English OCR data should be available when OCR is needed.

## Basic examples

Convert a PDF using the recommended cleanup profile:

```bash
python3 pdf_to_md_lossless_v12.py "input.pdf" "output.md" \
  --plain-text \
  --fix-joins \
  --drop-nonprintables \
  --split-cli-output \
  --dehyphenate \
  --normalize-quotes
```

Convert using a different OCR language:

```bash
python3 pdf_to_md_lossless_v12.py "input.pdf" "output.md" \
  --plain-text \
  --fix-joins \
  --drop-nonprintables \
  --split-cli-output \
  --dehyphenate \
  --normalize-quotes \
  --ocr-lang eng
```

Force the use of the Tesseract CLI backend:

```bash
python3 pdf_to_md_lossless_v12.py "input.pdf" "output.md" \
  --plain-text \
  --fix-joins \
  --drop-nonprintables \
  --split-cli-output \
  --dehyphenate \
  --normalize-quotes \
  --ocr-backend tesseract-cli
```

Enable full-page/body OCR fallback as a last-resort rescue mode:

```bash
python3 pdf_to_md_lossless_v12.py "input.pdf" "output.md" \
  --plain-text \
  --fix-joins \
  --drop-nonprintables \
  --split-cli-output \
  --dehyphenate \
  --normalize-quotes \
  --enable-fullpage-ocr-fallback
```

## Recommended flags explained

| Flag | Purpose |
|---|---|
| `--plain-text` | Writes normal extracted prose as regular Markdown text. CLI blocks are still fenced as `bash`. |
| `--fix-joins` | Repairs common extraction joins, especially around CLI commands such as `enable`, `set`, `end`, and repeated `set` lines. |
| `--drop-nonprintables` | Removes non-printable characters that often appear in extracted PDF text. |
| `--split-cli-output` | Separates detected command output from command blocks when the script identifies output-like lines. |
| `--dehyphenate` | Joins words split across line breaks with trailing hyphens. |
| `--normalize-quotes` | Converts curly quotes into standard straight quotes. |

## Default behavior

Some cleanup features are enabled by default even if they are not passed explicitly:

| Behavior | Default |
|---|---|
| Remove repeated running headers and footers | Enabled |
| Remove legal-signature/certificate noise from initial pages | Enabled |
| OCR backend selection | Automatic |
| OCR language | `spa+eng` |
| OCR DPI | `300` |
| Full-page/body OCR fallback | Disabled unless `--enable-fullpage-ocr-fallback` is used |

To keep repeated headers and footers:

```bash
--keep-running-headers
```

To keep legal-signature or certificate noise from the first pages:

```bash
--keep-legal-signature-noise
```

## Output structure

The generated Markdown starts with a small metadata section, including:

- source PDF filename;
- page count;
- OCR language;
- OCR DPI;
- selected cleanup options;
- OCR backend detected at runtime.

Then each PDF page is emitted as a separate Markdown section:

```markdown
---
## Página 1
---
```

This page-by-page layout makes it easier to compare the Markdown output with the original PDF.

## OCR strategy

The script does not blindly OCR the whole document by default. Its extraction strategy is conservative:

1. Extract native text blocks with PyMuPDF.
2. Detect fragmented or broken text blocks and optionally replace them with OCR output.
3. Detect small rasterized text-like image blocks and OCR them.
4. Use full-page/body OCR only if `--enable-fullpage-ocr-fallback` is explicitly enabled and the page looks like it needs rescue.

This approach tries to preserve native PDF text whenever possible while still recovering text embedded in images or broken extraction blocks.

## Header, footer, and page-noise cleanup

The script removes repeated running noise using two layers:

1. Position-based detection from real page coordinates.
2. Edge-line detection from the first and last extracted lines of each page.

This is useful for documents with repeated classification labels, guide names, institutional headers, page numbers, or recurring footers.

The script also includes targeted cleanup for legal-signature and certificate artifacts that often appear in the first pages of official PDFs.

## CLI command detection

The converter includes heuristics for detecting command-line snippets, especially in technical documents.

Detected commands are written as fenced `bash` blocks:

```bash
config system global
set hostname example
end
```

The detection covers common command starters such as:

- `config`
- `set`
- `unset`
- `edit`
- `next`
- `end`
- `get`
- `execute`
- `diagnose`
- `show`
- `append`
- `delete`
- `rename`
- `insert`
- `move`

The script also tries to avoid false positives for narrative or warning text that happens to begin with command-like words.

## Optional Marker sidecar outputs

Marker is not the primary conversion engine. The main Markdown output is generated by the script's own lossless-oriented extraction flow.

If Marker is installed and available as `marker_single`, it can be used to generate optional sidecar files:

```bash
--marker-compare
```

Creates a secondary Markdown file for comparison.

```bash
--marker-table-rescue
```

Creates a secondary Markdown file focused on table extraction.

```bash
--append-marker-table-rescue
```

Appends the Marker table-rescue output to the end of the main Markdown file as an optional appendix.

Additional Marker options include:

| Option | Purpose |
|---|---|
| `--marker-bin` | Marker executable name. Default: `marker_single`. |
| `--marker-timeout` | Timeout in seconds for each Marker call. Default: `1800`. |
| `--marker-page-range` | Optional page range passed to Marker. |
| `--marker-force-ocr` | Passes `--force_ocr` to Marker. |
| `--marker-use-llm` | Passes `--use_llm` to Marker. |
| `--marker-extra-args` | Extra literal arguments passed to Marker. |

## Useful advanced options

| Option | Default | Purpose |
|---|---:|---|
| `--ocr-lang` | `spa+eng` | OCR language string passed to Tesseract. |
| `--ocr-dpi` | `300` | DPI used when rasterizing regions for OCR. |
| `--ocr-backend` | `auto` | OCR backend: `auto`, `pytesseract`, `tesseract-cli`, or `none`. |
| `--body-top-cutoff` | `65.0` | Top boundary used when deciding which page area belongs to the body for OCR/fallback logic. |
| `--body-bottom-margin` | `35.0` | Bottom margin excluded from body OCR/fallback logic. |
| `--running-header-band` | `110.0` | Top page band used to detect repeated headers. |
| `--running-footer-band` | `70.0` | Bottom page band used to detect repeated footers. |
| `--running-noise-min-ratio` | `0.45` | Minimum fraction of pages where a line must repeat to be considered running noise. |
| `--running-noise-min-pages` | `3` | Minimum number of pages where a line must repeat to be considered running noise. |
| `--running-edge-lines` | `4` | Number of first/last non-empty lines per page used for edge-noise detection. |
| `--debug-extraction` | Disabled | Adds extraction debug comments to the Markdown output. |
| `--keep-empty-pages` | Disabled | Emits a placeholder for pages without extractable text. |

## Troubleshooting

### OCR is needed but no backend is available

Install either `pytesseract` and Pillow:

```bash
pip install pytesseract Pillow
```

or install the system `tesseract` binary and use:

```bash
--ocr-backend tesseract-cli
```

### Accented Spanish OCR is poor

Make sure the Spanish Tesseract language data is installed and keep the default OCR language:

```bash
--ocr-lang spa+eng
```

### Too much header or footer content is removed

Try disabling running-header cleanup:

```bash
--keep-running-headers
```

Or tune the detection thresholds:

```bash
--running-noise-min-ratio 0.6 --running-noise-min-pages 5
```

### Legal/certificate text from the first pages is being removed but should be kept

Use:

```bash
--keep-legal-signature-noise
```

### Normal text is wrapped in code blocks

Use:

```bash
--plain-text
```

This is included in the recommended command.

## Design goals

The script prioritizes:

- fidelity over aggressive reformatting;
- preserving page boundaries;
- conservative OCR usage;
- readable Markdown output;
- safer cleanup of repeated document noise;
- better handling of technical command-line examples;
- repair of common PDF extraction artifacts without damaging tables or indexes.

## Limitations

- Complex tables may still require manual review.
- OCR quality depends on the installed OCR engine, language data, PDF quality, and scan resolution.
- Some page layouts may still produce unusual reading order if the PDF has complex columns or floating elements.
- CLI detection is heuristic and may need adjustment for documents with unusual command syntax.
- Full-page/body OCR is disabled by default to avoid degrading good native text extraction.

## Development notes

The code is organized around these main stages:

1. PDF page parsing with PyMuPDF.
2. Text and OCR item construction per page.
3. Running header/footer detection.
4. Page-level cleanup and artifact normalization.
5. CLI/text segmentation.
6. Markdown rendering.
7. Optional Marker sidecar generation.

The main entry point is:

```python
main()
```

The main Markdown generation function is:

```python
build_markdown(...)
```
