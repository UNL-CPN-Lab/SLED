#!/bin/bash
# Incremental scheduler build: mounts the OAI source tree (the repository root)
# into a build container and lets ninja recompile only what changed. This is the edit-compile
# loop for scheduler work; cut a real image with ./full-build.sh once the change is validated.
# Works from any directory — all paths are derived from where this script lives.
#
# Usage: ./quick-build.sh           # incremental build (nr-softmodem)
#        ./quick-build.sh init      # first-time setup: extract the ninja build cache from the image
#        ./quick-build.sh all       # force-recompile all NR_MAC_gNB files + link
#
# Override the build image with QB_IMAGE=<image:tag>. The first build after `init` recompiles
# broadly because ninja re-stats the mounted tree; after that only edited files rebuild.

set -e

REPO="$(cd "$(dirname "$0")/.." && pwd)"   # repository root (this script lives in misc/)
IMAGE="${QB_IMAGE:-its-registry.unl.edu/cpn/doe-xgfabric-repos/oai-5g/oai-gnb-slicing:v2.1-tdm}"
CONTAINER="${QB_CONTAINER:-oai-sl-src-build}"
OAI_SRC="$REPO"
BUILD_DIR="/root/openairinterface5g/cmake_targets/ran_build/build"
MAC_DIR="/root/openairinterface5g/openair2/LAYER2/NR_MAC_gNB"

if [ ! -d "$OAI_SRC" ]; then
    echo "ERROR: scheduler source not found at $OAI_SRC" >&2
    exit 1
fi

# Ensure build container is running
ensure_container() {
    if ! docker ps --format '{{.Names}}' | grep -q "^${CONTAINER}$"; then
        echo "Starting build container..."
        # Remove stopped container if exists
        docker rm -f $CONTAINER 2>/dev/null || true
        docker run -d --name $CONTAINER \
            -v "${OAI_SRC}":/root/openairinterface5g \
            $IMAGE \
            sleep infinity
        echo "Build container started."
    fi
}

# First-time setup: extract build cache from image into host source tree
cmd_init() {
    echo "======================================"
    echo "Extracting build cache from image..."
    echo "======================================"

    mkdir -p "${OAI_SRC}/cmake_targets/ran_build"
    docker run --rm \
        -v "${OAI_SRC}/cmake_targets/ran_build":/host \
        $IMAGE \
        bash -c 'cp -a /root/openairinterface5g/cmake_targets/ran_build/. /host/'

    echo "Build cache extracted to ${OAI_SRC}/cmake_targets/ran_build/"
    echo "(git-ignored; it never enters the repo or the full-build docker context)"
    echo "You can now run: ./quick-build.sh"
}

# Incremental build: only recompiles changed files
cmd_build() {
    ensure_container

    echo "======================================"
    echo "Incremental build (ninja)"
    echo "======================================"

    START=$(date +%s)

    docker exec $CONTAINER bash -c "cd $BUILD_DIR && ninja nr-softmodem"

    END=$(date +%s)
    echo ""
    echo "Done in $((END - START))s"
    echo "Binary: ${OAI_SRC}/cmake_targets/ran_build/build/nr-softmodem"
}

# Recompile all NR_MAC_gNB files then link
cmd_all() {
    ensure_container

    echo "======================================"
    echo "Recompiling all NR_MAC_gNB files"
    echo "======================================"

    # Touch all .c files to force recompile
    docker exec $CONTAINER bash -c "find $MAC_DIR -maxdepth 1 -name '*.c' -exec touch {} +"

    START=$(date +%s)

    docker exec $CONTAINER bash -c "cd $BUILD_DIR && ninja nr-softmodem"

    END=$(date +%s)
    echo ""
    echo "Done in $((END - START))s"
}

case "${1:-build}" in
    init) cmd_init ;;
    all)  cmd_all ;;
    *)    cmd_build ;;
esac
