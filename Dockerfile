# One-shot Remini downloader. Two targets:
#   base  — downloader only (sync / download / export of Remini-tagged media)
#   faces — adds InsightFace for face matching (default; `remini-dl run` uses it if present)
#
# Layered so a code change rebuilds only the last, tiny layer: dependency wheels are built from
# pyproject.toml alone (InsightFace compiles C++, which takes ages on a NAS CPU), and the app
# itself is installed last with --no-deps. Uses only classic-builder features (no heredocs or
# RUN --mount), so it builds with whatever Docker the NAS ships.

FROM python:3.12-slim AS build
RUN apt-get update && apt-get install -y --no-install-recommends g++ \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /src
COPY pyproject.toml ./
COPY scripts/requirements.py ./
RUN python requirements.py
RUN pip wheel --no-cache-dir --wheel-dir /wheels -r req.txt
RUN pip wheel --no-cache-dir --wheel-dir /wheels-faces -r req.txt -r req-faces.txt
COPY src ./src
RUN pip wheel --no-cache-dir --no-deps --wheel-dir /app .

FROM python:3.12-slim AS runtime
RUN apt-get update \
    && apt-get install -y --no-install-recommends libimage-exiftool-perl tzdata \
    && rm -rf /var/lib/apt/lists/*
ENV PYTHONUNBUFFERED=1 \
    REMINI_STATE_DIR=/data/state \
    REMINI_OUT_DIR=/data/out \
    REMINI_CONFIG=/config/config.yaml \
    MPLCONFIGDIR=/tmp
# Runs as whatever user compose specifies (PUID:PGID), so files on the NAS get the right owner.
WORKDIR /data
ENTRYPOINT ["remini-dl"]
CMD ["run"]

FROM runtime AS base-deps
COPY --from=build /wheels /wheels
RUN pip install --no-cache-dir /wheels/* && rm -rf /wheels

FROM runtime AS faces-deps
# The buffalo_l model (~280 MB) is downloaded into /data/state/models on first use.
COPY --from=build /wheels-faces /wheels
RUN pip install --no-cache-dir /wheels/* && rm -rf /wheels

FROM base-deps AS base
COPY --from=build /app /app
RUN pip install --no-cache-dir --no-deps /app/* && rm -rf /app

FROM faces-deps AS faces
COPY --from=build /app /app
RUN pip install --no-cache-dir --no-deps /app/* && rm -rf /app
