# ran/ — the production scheduler source and its diff against vanilla OAI

This directory answers the question every future reader of the results will eventually ask: *what code actually produced these numbers?* The production images (`oai-gnb-slicing:v2.1-tdm`, `oai-nr-ue-slicing:v2.1-tdm`) were built from a working tree at commit `cfd374b` that was never pushed to any repository — so the tree preserved as this repository's root is the only readable, diffable, rebuildable copy of the scheduler that ran every experiment. Treat it accordingly: scheduler changes start there, and this is the reference the paper's implementation section describes.

## What's in each subdirectory

The full OAI source tree exactly as built into the gNB image (scheduler **v8.5.0**, credit-TDM) is the repository root itself; `as-built/` now holds only its `.dockerignore`.

| subdirectory | contents |
|---|---|
| `as-built-ue/` | the UE side needs only one file beyond the repository-root tree: `nr-ue-ru.c` (plus `ue-gpio.patch` for the GPIO/actuation variant). Its README explains — UE MAC **v2.0.0** |
| `vs-vanilla/` | the diff against upstream OAI, both as one patch (`ALL-slicing-core.patch`, 2,525 lines across 38 files) and as per-file patches with an `annotated/` set. Its README maps the six files that carry ~71% of the change and what each does — effectively the implementation chapter's source material |
| `as-tracked/` | one bookkeeping patch: the delta between the as-built tree and what the repo's git history tracked at capture time, proving how faithful the preservation is |

## The version identities, in one place

Image tag `v2.1-tdm` = gNB scheduler `v8.5.0` + UE MAC `v2.0.0`. The two version schemes exist because images version the whole container while the scheduler and UE MAC evolved separately; `vs-vanilla/README.md` carries the mapping and the per-version change story.

## How to change the scheduler

Edit in the repository root (the OAI source tree), then compile with `misc/quick-build.sh` (incremental ninja build in the `oai-sl-src-build` container with the repository root mounted; run `misc/quick-build.sh init` once to pull the build cache out of the image). When the change is validated, cut a real image with `misc/full-build.sh <image:tag>` — it builds the repository root via `misc/dockerfiles/Dockerfile.gnb`. Never edit source inside a running container without mirroring the change in the tree: this tree being complete and honest is the property everything else depends on. After a change, regenerate the relevant patch in `vs-vanilla/` so the diff documentation stays true.
