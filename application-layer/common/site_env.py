# Code written by Anthropic Claude, direction by Avhi Biswas (2026).
"""site_env.py — read site.env (your accounts, allocations and site paths) the way bash would.

    from common import site_env
    site_env.get("NERSC_ACCOUNT")          # the value, or "<nersc-gpu-account>" while unset
    site_env.need("HCC_USER", "HCC_WORK")  # SystemExit naming the keys still unset

Order: environment variable > app_layer/site.env > app_layer/site.env.example (placeholders). Values in <angle
brackets> count as unset. Bare and "double-quoted" values expand ${KEY} of keys above; 'single-quoted' values are
literal (so '$PSCRATCH/...' reaches the remote machine unexpanded). Standard library only; never raises on import.
"""
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))     # app_layer/
FILES = (os.path.join(ROOT, "site.env.example"), os.path.join(ROOT, "site.env"),
         os.path.join(os.path.dirname(os.path.abspath(__file__)), "site.env"))   # a copy next to this file:
                                                                                  # how remote jobs get their keys
_REF = re.compile(r"\$\{(\w+)\}")


def _parse(path, values):
    try:
        lines = open(path).read().splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, raw = line.split("=", 1)
        key, raw = key.strip(), raw.strip()
        if raw.startswith("'"):
            value = raw[1:raw.index("'", 1)] if "'" in raw[1:] else raw[1:]
        else:
            if raw.startswith('"'):
                value = raw[1:raw.index('"', 1)] if '"' in raw[1:] else raw[1:]
            else:
                value = raw.split("#", 1)[0].strip()
            value = _REF.sub(lambda m: os.environ.get(m.group(1), values.get(m.group(1), "")), value)
        values[key] = value


def load():
    values = {}
    for path in FILES:
        _parse(path, values)
    for key in list(values):
        if key in os.environ:
            values[key] = os.environ[key]
    return values


VALUES = load()


def get(key, default=""):
    return VALUES.get(key, default)


def is_set(key):
    value = VALUES.get(key, "")
    return bool(value) and "<" not in value


def need(*keys):
    missing = [k for k in keys if not is_set(k)]
    if missing:
        raise SystemExit("fill {} in app_layer/site.env (copy it from site.env.example)".format(", ".join(missing)))
    return [VALUES[k] for k in keys]
