# UE image source — the ONE file that differs from the repository root

The repository root (the OAI source tree) was extracted from the **gNB** image
(`oai-gnb-slicing:v2.1-tdm`). The UE runs a **different** image
(`oai-nr-ue-slicing:v2.1-tdm-gpio`), so its source is not automatically the same.

Verified 2026-07-29 by extracting both trees and diffing all 3990 files:
**exactly one file differs** — `executables/nr-ue-ru.c`.

## Why it matters

Stock OAI has **no config path for the UE to drive a T/R switch** — only the gNB RU
does (`gpio_controller = "generic"` in `gnb.conf`). Without this patch the UE cannot
key an external SPDT switch, so on the band-n46 5.5 GHz chain it can receive but its
uplink never reaches the antenna.

The patch, at `nr-ue-ru.c:356` in `nrue_ru_start()`:

```c
if (getenv("OAI_TRSW_GPIO")) cfg0->gpio_controller = RU_GPIO_CONTROL_GENERIC;
```

Env-gated, so the same binary works with or without an external switch. It is enabled
via `OAI_TRSW_GPIO=1` in `configs/config4-n46-5500/compose-ue.yaml`, which also
bind-mounts the prebuilt binary `configs/config4-n46-5500/nr-uesoftmodem-gpio` over the
stock one (that binary is not included in this repository; rebuild it as below).

## Files here

| File | What |
|---|---|
| `nr-ue-ru.c` | the patched file, as it exists in the running UE image |
| `ue-gpio.patch` | unified diff vs the repository-root tree (apply to reproduce) |

## To rebuild the patched UE binary

```bash
# run from the repository root
cp misc/ran/as-built-ue/nr-ue-ru.c executables/nr-ue-ru.c
# or: patch -p3 < misc/ran/as-built-ue/ue-gpio.patch
# then build nr-uesoftmodem and replace /opt/oai-nr-ue/bin/nr-uesoftmodem
```

Related: other UE image variants exist (`v2.1-tdm`, `-nasfix`, `-cap8`) whose sources
were **not** captured here; only the `-gpio` variant is in use on the testbed.
