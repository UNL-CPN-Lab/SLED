#!/bin/bash
# Full image build: compile the OAI source tree (the repository root) into a fresh gNB
# image via misc/dockerfiles/Dockerfile.gnb. Works from any directory — all
# paths are derived from where this script lives. Expect a long build (full OAI compile).
#
# Usage: ./full-build.sh [image_name:tag] [message]
# Example: ./full-build.sh oai-gnb-slicing:v2.2-tdm "widened UL credit window"
#
# For a fast edit-compile loop during scheduler work, use ./quick-build.sh instead and
# only cut a full image when the change is validated.

set -e

MISC="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$MISC/.." && pwd)"          # repository root = OAI source tree
CTX="$REPO"                             # docker build context (misc/ excluded by Dockerfile.gnb.dockerignore)
OAI="$REPO"
DLSCH="$OAI/openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c"

IMAGE="${1:-oai-gnb-slicing:latest}"
MESSAGE="${2:-}"

if [ ! -d "$OAI" ]; then
    echo "ERROR: scheduler source not found at $OAI" >&2
    exit 1
fi

echo "========================================"
echo "Building OAI gNB with Slicing Support"
echo "========================================"
echo ""
echo "Source: $OAI"
echo "Image:  ${IMAGE}"
echo "Cores:  $(nproc) (ninja will use all)"
if [ -n "$MESSAGE" ]; then
    echo "Message: ${MESSAGE}"
fi
echo ""

VERSION=$(grep 'SLICING_VERSION' "$DLSCH" | head -1 | sed 's/.*"\(.*\)".*/\1/')
BUILD_DATE=$(date -u +"%Y-%m-%dT%H:%M:%SZ")
# Stamp the commit of this repository.
GIT_COMMIT=$(git -C "$REPO" rev-parse --short HEAD 2>/dev/null || echo "unknown")

cat > "$CTX/BUILD_INFO" << BUILDEOF
Version: ${VERSION}
Date: ${BUILD_DATE}
Git: oai-sl-src@${GIT_COMMIT}
Message: ${MESSAGE}
BUILDEOF

echo "--- BUILD_INFO ---"
cat "$CTX/BUILD_INFO"
echo "------------------"

docker build \
    -f "$MISC/dockerfiles/Dockerfile.gnb" \
    --build-arg UHD_IMAGE=uhd:4.8 \
    -t "${IMAGE}" \
    "$CTX"

rm -f "$CTX/BUILD_INFO"

echo ""
echo "========================================"
echo "Build complete: ${IMAGE}"
echo "Version: ${VERSION}"
if [ -n "$MESSAGE" ]; then
    echo "Message: ${MESSAGE}"
fi
echo "========================================"
