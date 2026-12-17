# syntax=docker/dockerfile:1
# Accounts-payable email agent. Runs once with no arguments: python -m agent.

# ---- Stage 1: install the pinned Python dependencies into an isolated prefix -------------------
FROM python:3.12-slim AS build
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /build
# requirements.txt lists the direct dependencies; requirements.lock pins every package (transitive
# ones included) with hashes, so the build is reproducible and a tampered wheel fails the build.
COPY requirements.txt requirements.lock ./
RUN pip install --prefix=/install --only-binary=:all: --no-deps --require-hashes -r requirements.lock

# ---- Stage 2: runtime ----------------------------------------------------------------------------
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONHASHSEED=0 \
    OMP_THREAD_LIMIT=1
# OCR only: tesseract with French and English, nothing else.
RUN apt-get update \
 && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-fra tesseract-ocr-eng \
 && rm -rf /var/lib/apt/lists/* /var/cache/apt/archives/* /usr/share/doc/* /usr/share/man/*
COPY --from=build /install /usr/local
RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin agent
WORKDIR /app
COPY --chown=root:root agent/ ./agent/
USER 10001:10001
# No ports, no secrets. All configuration comes from environment variables at run time.
CMD ["python", "-m", "agent"]
