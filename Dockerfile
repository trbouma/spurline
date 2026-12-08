# syntax=docker/dockerfile:1

FROM python:3.11-slim-bookworm AS builder

ARG POETRY_VERSION=1.8.2

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    POETRY_NO_INTERACTION=1 \
    POETRY_VIRTUALENVS_IN_PROJECT=1

# These packages support coincurve builds on platforms without a prebuilt wheel,
# including Linux ARM64 targets used by Raspberry Pi deployments.
RUN apt-get update \
    && apt-get install --yes --no-install-recommends \
        autoconf \
        automake \
        build-essential \
        libffi-dev \
        libtool \
        pkg-config \
        git \
    && rm -rf /var/lib/apt/lists/*

RUN python -m pip install "poetry==${POETRY_VERSION}"

WORKDIR /app

COPY pyproject.toml poetry.lock README.md ./
COPY src /app/src
RUN poetry install --only main --no-ansi


FROM python:3.11-slim-bookworm AS runtime-base

ENV PATH="/app/.venv/bin:${PATH}" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    SPURLINE_HOST=0.0.0.0 \
    SPURLINE_PORT=8080 \
    SPURLINE_DATABASE=/data/spurline.sqlite3 \
    SPURLINE_VERIFY_SIGNATURES=true

RUN apt-get update \
    && apt-get install --yes --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 spurline \
    && useradd --uid 10001 --gid spurline --create-home --shell /usr/sbin/nologin spurline \
    && install -d -o spurline -g spurline /data

WORKDIR /app

COPY --from=builder --chown=spurline:spurline /app/.venv /app/.venv
COPY --from=builder --chown=spurline:spurline /app/src /app/src

USER spurline

EXPOSE 8080
VOLUME ["/data"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=3).read()"]

# Spurline keeps live subscriptions in process memory and writes one SQLite
# database, so the container intentionally runs exactly one worker.
CMD ["uvicorn", "spurline.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8080", "--workers", "1"]

# Optional native build, matching PQRelay. Classical builds skip this stage.
FROM builder AS pq-builder
RUN apt-get update && apt-get install -y --no-install-recommends cmake ninja-build libssl-dev coreutils \
    && rm -rf /var/lib/apt/lists/*
ARG LIBOQS_REF=5a1a854b0dc9f2141bdc771c555ee60c37950183
RUN git init /tmp/liboqs \
    && git -C /tmp/liboqs remote add origin https://github.com/open-quantum-safe/liboqs.git \
    && GIT_TERMINAL_PROMPT=0 timeout --kill-after=30s 600s \
       git -C /tmp/liboqs -c http.lowSpeedLimit=1024 -c http.lowSpeedTime=60 \
       fetch --depth=1 --no-tags origin "${LIBOQS_REF}" \
    && git -C /tmp/liboqs checkout --detach FETCH_HEAD \
    && test "$(git -C /tmp/liboqs rev-parse HEAD)" = "${LIBOQS_REF}"
RUN cmake -S /tmp/liboqs -B /tmp/liboqs/build -G Ninja \
       -DCMAKE_BUILD_TYPE=Release -DBUILD_SHARED_LIBS=ON -DOQS_BUILD_ONLY_LIB=ON \
       -DOQS_USE_OPENSSL=ON '-DOQS_MINIMAL_BUILD=SIG_ml_dsa_44;SIG_ml_dsa_65;SIG_ml_dsa_87;KEM_ml_kem_768;SIG_slh_dsa_pure_sha2_128s;SIG_slh_dsa_pure_sha2_128f;SIG_slh_dsa_pure_sha2_192s;SIG_slh_dsa_pure_sha2_192f;SIG_slh_dsa_pure_sha2_256s;SIG_slh_dsa_pure_sha2_256f;SIG_slh_dsa_pure_shake_128s;SIG_slh_dsa_pure_shake_128f;SIG_slh_dsa_pure_shake_192s;SIG_slh_dsa_pure_shake_192f;SIG_slh_dsa_pure_shake_256s;SIG_slh_dsa_pure_shake_256f' \
       -DCMAKE_INSTALL_PREFIX=/opt/liboqs \
    && cmake --build /tmp/liboqs/build --parallel 4 \
    && cmake --install /tmp/liboqs/build \
    && poetry install --only main --extras pq --no-ansi

FROM runtime-base AS runtime-pq
USER root
RUN apt-get update && apt-get install -y --no-install-recommends libssl3 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=pq-builder /opt/liboqs /opt/liboqs
COPY --from=pq-builder --chown=spurline:spurline /app/.venv /app/.venv
ENV SPURLINE_PQ_LIBOQS_PATH=/opt/liboqs/lib/liboqs.so
USER spurline
RUN python -c "from stroma.pq import PQBackend; from stroma.event_algorithms import ALGORITHMS; [PQBackend('/opt/liboqs/lib/liboqs.so', algorithm=a) for a in ALGORITHMS if a != 'schnorr']"

# Keep an unqualified docker build classical and lightweight.
FROM runtime-base AS runtime
