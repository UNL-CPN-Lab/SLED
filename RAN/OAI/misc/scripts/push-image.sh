#!/bin/bash
# Tag a locally-built OAI slicing image and push it to the UNL registry.
#
# Usage:
#   ./scripts/push-image.sh gnb  [tag]   # oai-gnb-slicing:<tag>
#   ./scripts/push-image.sh nrue [tag]   # oai-nr-ue-slicing:<tag>

set -euo pipefail

WHICH="${1:-}"
TAG="${2:-v2.0-tdm}"

case "$WHICH" in
    gnb)  NAME="oai-gnb-slicing" ;;
    nrue) NAME="oai-nr-ue-slicing" ;;
    *) echo "usage: $0 {gnb|nrue} [tag]" >&2; exit 1 ;;
esac

LOCAL="$NAME:$TAG"
REMOTE="its-registry.unl.edu/cpn/doe-xgfabric-repos/oai-5g/$NAME:$TAG"

if ! docker image inspect "$LOCAL" >/dev/null 2>&1; then
    echo "[push-image] local image $LOCAL not found; build it first" >&2
    exit 1
fi

echo "[push-image] tagging $LOCAL -> $REMOTE"
docker tag "$LOCAL" "$REMOTE"

echo "[push-image] pushing $REMOTE"
docker push "$REMOTE"

echo "[push-image] done: $REMOTE"
