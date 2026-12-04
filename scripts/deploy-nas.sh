#!/bin/sh
# Copy the build files and your private settings to the NAS's docker folder (mounted over SMB).
#
#   scripts/deploy-nas.sh [DEST] [--image]
#
# DEST: the mounted folder, e.g. /Volumes/docker/remini-dl. Defaults to REMINI_NAS_DIR, which can
#       be set in private/deploy.env.
# --image: also build the image here (for the NAS's x86 CPU) and save it to DEST, so the NAS can
#       `docker load` it instead of building. Needs Docker Desktop running.
#
# Private files (git-ignored, see private/README.md), copied when present:
#   private/config.docker.yaml → DEST/config.docker.yaml
#   private/nas.env            → DEST/.env
# Never deletes anything on the NAS: files removed from the repo stay there until you remove them.
set -eu
cd "$(dirname "$0")/.."

[ -f private/deploy.env ] && . ./private/deploy.env
DEST=${REMINI_NAS_DIR:-}
IMAGE=0
for arg in "$@"; do
    case $arg in
        --image) IMAGE=1 ;;
        -h | --help) sed -n '2,15p' "$0"; exit 0 ;;
        *) DEST=$arg ;;
    esac
done
[ -n "$DEST" ] || { echo "usage: $0 DEST [--image]  (or set REMINI_NAS_DIR)" >&2; exit 2; }
[ -d "$DEST" ] || { echo "$DEST isn't there: is the share mounted?" >&2; exit 1; }

# macOS would otherwise add ._ metadata files next to everything on the SMB share.
export COPYFILE_DISABLE=1

rsync -rt --checksum --exclude=__pycache__ --exclude='*.egg-info' --exclude=.DS_Store \
    src scripts pyproject.toml Dockerfile docker-compose.yml .dockerignore README.md \
    config.docker.example.yaml .env.example "$DEST/"
echo "code → $DEST"

# cat rather than cp: SMB refuses some macOS extended attributes, and these files don't need them.
if [ -f private/config.docker.yaml ]; then
    cat private/config.docker.yaml > "$DEST/config.docker.yaml"
    echo "private/config.docker.yaml → $DEST/config.docker.yaml"
fi
if [ -f private/nas.env ]; then
    cat private/nas.env > "$DEST/.env"
    echo "private/nas.env → $DEST/.env"
fi

if [ "$IMAGE" = 1 ]; then
    target=$(sed -n 's/^REMINI_TARGET=//p' private/nas.env 2>/dev/null || true)
    docker buildx build --platform linux/amd64 --target "${target:-faces}" -t remini-dl:latest --load .
    docker save remini-dl:latest | gzip -1 > "$DEST/remini-dl-image.tar.gz"
    echo "image → $DEST/remini-dl-image.tar.gz"
    echo "On the NAS: sudo docker load -i remini-dl-image.tar.gz && rm remini-dl-image.tar.gz"
else
    echo "On the NAS: sudo docker compose build"
fi
