# T01 Project skeleton and Docker

Status: todo
Depends on: nothing

## Goal
A repository that builds into a container which runs `python -m agent` with no arguments and writes
`OUTPUT_FILE`.

## Files
`Dockerfile`, `requirements.txt`, `agent/__init__.py`, `agent/__main__.py`, `tests/`, `.dockerignore`.

## Requirements
- Base image `python:3.12-slim`, platform `linux/amd64`. Build must finish in well under 15 minutes.
- Install `tesseract-ocr`, `tesseract-ocr-fra`, `tesseract-ocr-eng`, `poppler-utils`.
- Python deps (pin versions): `pdfplumber`, `pypdf`, `pytesseract`, `Pillow`, `httpx`, `anthropic`,
  `openai`, `beautifulsoup4`, `pytest` (dev only).
- Run as a non-root user. No ports. No secrets in the image.
- `agent/__main__.py` calls `agent.runner.main()`; until T15 exists, it writes nothing and exits 0.
- `.dockerignore` excludes `.git`, `inbox/`, `eval/`, `docs/`, `mock_erp/`.
- Memory: the process must stay well under 2 GB (no large models loaded in-process).

## Acceptance
- `docker build --platform linux/amd64 -t agent .` succeeds.
- `docker run --rm -e INBOX_DIR=/in -e OUTPUT_FILE=/out/r.jsonl ... agent` exits 0.
- `tesseract --list-langs` in the image shows `fra` and `eng`.
