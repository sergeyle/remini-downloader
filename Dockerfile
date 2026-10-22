# One-shot Remini downloader: `docker compose run --rm remini-dl sync`
FROM python:3.12-slim AS build
WORKDIR /src
COPY pyproject.toml ./
COPY src ./src
RUN pip wheel --no-cache-dir --wheel-dir /wheels .

FROM python:3.12-slim
RUN apt-get update \
    && apt-get install -y --no-install-recommends libimage-exiftool-perl tzdata \
    && rm -rf /var/lib/apt/lists/*
COPY --from=build /wheels /wheels
RUN pip install --no-cache-dir /wheels/* && rm -rf /wheels

ENV PYTHONUNBUFFERED=1 \
    REMINI_STATE_DIR=/data/state \
    REMINI_OUT_DIR=/data/out \
    REMINI_CONFIG=/config/config.yaml

# Runs as whatever user compose specifies (PUID:PGID), so files on the NAS get the right owner.
WORKDIR /data
ENTRYPOINT ["remini-dl"]
CMD ["sync"]
