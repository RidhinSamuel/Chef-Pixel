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

### Rework after the phase 1 review (findings 18)
- Transitive dependencies are now pinned: `requirements.lock` (all 20 packages, with hashes) is
  generated from `requirements.txt` with pip-compile in a clean `python:3.12-slim` container (the
  command is in its header). The Dockerfile installs only the lock: `--require-hashes --no-deps
  --only-binary=:all:`. `requirements.txt` stays the list of direct dependencies (the review test
  checks exactly those six names), so it is copied next to the lock.
- `.claude/` added to `.dockerignore`.
- Real Dockerfile verified: in this sandbox `docker build` has no DNS or direct egress, only an HTTPS
  proxy that re-signs TLS. The build was run from a generated local copy (kept out of the repo)
  that changes only the network plumbing: apt sources switched to https with the proxy and the
  sandbox CA given through a BuildKit secret (mode 0444, never in a layer), and `PIP_CERT` from the
  same secret. Every other line is the repository's. Result: build OK in about 16 s,
  `tesseract --list-langs` shows `eng`, `fra` (and `osd`), the container exits 0 under
  `--network none --cpus 2 --memory 2g --pids-limit 512 --cap-drop ALL --read-only --tmpfs /tmp`
  as uid 10001, OCR works there, and the image is 114 MB compressed (426 MB unpacked).
