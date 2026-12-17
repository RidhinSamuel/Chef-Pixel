# T01 Project skeleton and Docker

Status: todo
Depends on: nothing

## Goal
A repository that builds into a container which runs `python -m agent` with no arguments and writes
`OUTPUT_FILE`.

## Files
`Dockerfile`, `requirements.txt`, `agent/__init__.py`, `agent/__main__.py`, `tests/`, `.dockerignore`.

## Requirements
- Base image `python:3.12-slim`, platform `linux/amd64`, multi-stage (build wheels in one stage,
  copy only the installed packages into the final stage). Keep the image minimal. Build must finish
  in well under 15 minutes.
- Install only `tesseract-ocr`, `tesseract-ocr-fra`, `tesseract-ocr-eng` with
  `--no-install-recommends`, and clean the apt lists.
- Python deps (pin versions): `pdfplumber`, `pypdf`, `pytesseract`, `Pillow`, `httpx`,
  `beautifulsoup4`. No model SDKs (T08 calls the APIs with `httpx`). Dev only: `pytest`,
  `jsonschema`.
- Run as a non-root user. No ports. No secrets in the image.
- `agent/__main__.py` calls `agent.runner.main()`; until T15 exists, it writes nothing and exits 0.
- `.dockerignore` excludes `.git`, `inbox/`, `eval/`, `docs/`, `mock_erp/`.
- Memory: the process must stay well under 2 GB (no large models loaded in-process).

## Acceptance
- `docker build --platform linux/amd64 -t agent .` succeeds.
- `docker run --rm -e INBOX_DIR=/in -e OUTPUT_FILE=/out/r.jsonl ... agent` exits 0.
- `tesseract --list-langs` in the image shows `fra` and `eng`.
