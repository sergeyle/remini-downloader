# One-shot Remini downloader. Two targets:
#   base  — downloader only (sync / download / export of Remini-tagged media)
#   faces — adds InsightFace for face matching (default; `remini-dl run` uses it if present)
FROM python:3.12-slim AS build
RUN apt-get update && apt-get install -y --no-install-recommends g++ \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /src
COPY pyproject.toml ./
COPY src ./src
RUN pip wheel --no-cache-dir --wheel-dir /wheels . \
    && pip wheel --no-cache-dir --wheel-dir /wheels-faces ".[faces]"

FROM python:3.12-slim AS base
RUN apt-get update \
    && apt-get install -y --no-install-recommends libimage-exiftool-perl tzdata \
    && rm -rf /var/lib/apt/lists/*
COPY --from=build /wheels /wheels
RUN pip install --no-cache-dir /wheels/* && rm -rf /wheels
ENV PYTHONUNBUFFERED=1 \
    REMINI_STATE_DIR=/data/state \
    REMINI_OUT_DIR=/data/out \
    REMINI_CONFIG=/config/config.yaml \
    MPLCONFIGDIR=/tmp
# Runs as whatever user compose specifies (PUID:PGID), so files on the NAS get the right owner.
WORKDIR /data
ENTRYPOINT ["remini-dl"]
CMD ["run"]

FROM base AS faces
COPY --from=build /wheels-faces /wheels
RUN pip install --no-cache-dir /wheels/* && rm -rf /wheels
# The buffalo_l model (~280 MB) is downloaded into /data/state/models on first use.
