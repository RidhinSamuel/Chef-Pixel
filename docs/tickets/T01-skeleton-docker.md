# T01 Project skeleton and Docker

Status: done (pending review)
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

## Notes
- Verified with a local variant of the Dockerfile (same file with two lines changed, kept outside the
  repo): this sandbox blocks `deb.debian.org` and intercepts TLS inside `docker build`, so the real
  file's `apt-get` and `pip` steps could not run here. The variant installs the same pinned wheels from
  a local folder and skips the apt step. `tesseract --list-langs` in the image is NOT verified yet;
  run the real build once on a machine with normal network access.
- `Pillow` pinned to 13.0.0 (the 13.0.0.post1 found locally is not on PyPI).
- Added `requirements-dev.txt` (pytest, jsonschema, and fastapi/uvicorn for the mock ERP).
- `FROM` lines carry no constant `--platform` (BuildKit warns); the build command passes it.
- `.dockerignore` also excludes `tests/`, `schema/`, `*.pdf`, logs and `.env*`.
- `agent/runner.py` is a stub marked TODO(T15).
