#!/usr/bin/env python3
"""
Idempotent Open5GS subscriber provisioning from a VERSIONED JSON seed.

Runs INSIDE the open5gs-cp container (that is where mongo and pymongo live):

    docker exec <core> python3 /open5gs/core-config/seed-subscribers.py

scripts/up.sh calls this on every bring-up. Re-running it is always safe: each
subscriber is upserted by IMSI, so the DB converges to exactly what
core/subscribers.json says.

WHY THIS EXISTS
---------------
These records used to be inserted by hand at runtime and were silently LOST
whenever the open5gs-cp container was recreated -- an attach would then fail at
NAS with no obvious cause. Provisioning is now code, in git, applied every time.
"""

import json
import os
import sys

import pymongo

SEED = os.environ.get("SEED_FILE", "/open5gs/core-config/subscribers.json")
MONGO_HOST = os.environ.get("MONGO_HOST", "127.0.0.1")
MONGO_PORT = int(os.environ.get("MONGO_PORT", "27017"))


def make_session(dnn, defaults):
    bps = defaults["ambr_bps"]
    return {
        "name": dnn,
        "type": 3,
        "qos": {
            "index": defaults["qos_index"],
            "arp": {
                "priority_level": 8,
                "pre_emption_capability": 1,
                "pre_emption_vulnerability": 2,
            },
        },
        "ambr": {
            "downlink": {"value": bps, "unit": 0},
            "uplink": {"value": bps, "unit": 0},
        },
        "pcc_rule": [],
    }


def make_subscriber(imsi, defaults, slices):
    doc_slices = []
    for sl in slices:
        entry = {
            "sst": sl["sst"],
            "default_indicator": True,
            "session": [make_session(d, defaults) for d in sl["dnns"]],
        }
        if sl.get("sd"):
            entry["sd"] = sl["sd"]
        doc_slices.append(entry)

    bps = defaults["ambr_bps"]
    return {
        "schema_version": 1,
        "imsi": imsi,
        "msisdn": [],
        "imeisv": [],
        "mme_host": [],
        "mm_realm": [],
        "purge_flag": [],
        "slice": doc_slices,
        "security": {
            "k": defaults["key"],
            "op": None,
            "opc": defaults["opc"],
            "amf": defaults["amf"],
        },
        "ambr": {
            "downlink": {"value": bps, "unit": 0},
            "uplink": {"value": bps, "unit": 0},
        },
        "access_restriction_data": 32,
        "network_access_mode": 0,
        "subscriber_status": 0,
        "operator_determined_barring": 0,
        "subscribed_rau_tau_timer": 12,
        "__v": 0,
    }


def main():
    with open(SEED) as fh:
        seed = json.load(fh)

    defaults = seed["defaults"]
    slices = seed["slices"]
    wanted = [s["imsi"] for s in seed["subscribers"]]

    client = pymongo.MongoClient(MONGO_HOST, MONGO_PORT, serverSelectionTimeoutMS=30000)
    coll = client["open5gs"]["subscribers"]
    coll.database.client.admin.command("ping")   # fail fast if mongo isn't up

    for imsi in wanted:
        doc = make_subscriber(imsi, defaults, slices)
        # Upsert by IMSI: converges, never duplicates, safe to re-run.
        coll.replace_one({"imsi": imsi}, doc, upsert=True)

    have = sorted(d["imsi"] for d in coll.find({}, {"imsi": 1, "_id": 0}))
    missing = [i for i in wanted if i not in have]
    print(f"[seed] provisioned {len(wanted)} subscriber(s); DB now holds {len(have)}")
    print(f"[seed] first: {wanted[0]}  (the real UE)")
    if missing:
        print(f"[seed] ERROR: still missing after upsert: {missing}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
