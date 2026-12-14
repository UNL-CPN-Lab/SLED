#!/usr/bin/env python3
"""
Register multi-slice subscribers in Open5GS MongoDB for config2 multi-UPF.

Each subscriber has three slice entries, one per (SST, SD, DNN):
  SST=1, SD=0x000001 -> DNN srsapn1  -> UPF at 10.55.0.11 -> subnet 10.45.0.0/16
  SST=1, SD=0x000008 -> DNN srsapn8  -> UPF at 10.55.0.12 -> subnet 10.46.0.0/16
  SST=1, SD=0x000003 -> DNN srsapn3  -> UPF at 10.55.0.13 -> subnet 10.47.0.0/16
"""

import pymongo


def make_session(dnn):
    return {
        "name": dnn,
        "type": 3,
        "qos": {
            "index": 9,
            "arp": {
                "priority_level": 8,
                "pre_emption_capability": 1,
                "pre_emption_vulnerability": 2,
            },
        },
        "ambr": {
            "downlink": {"value": 1000000000, "unit": 0},
            "uplink": {"value": 1000000000, "unit": 0},
        },
        "pcc_rule": [],
    }


def make_subscriber(imsi, key, opc, amf):
    return {
        "schema_version": 1,
        "imsi": imsi,
        "msisdn": [],
        "imeisv": [],
        "mme_host": [],
        "mm_realm": [],
        "purge_flag": [],
        # Each slice is subscribed to all four DNNs (srsapn + srsapn1/8/3).
        # This mirrors the config1 subscription shape that makes the AMF
        # return the full Allowed NSSAI set, while still exposing the
        # per-slice DNNs the SMF needs to route to the right UPF.
        "slice": [
            {
                "sst": 1,
                "default_indicator": True,
                "session": [
                    make_session("srsapn"),
                    make_session("srsapn1"),
                    make_session("srsapn8"),
                    make_session("srsapn3"),
                ],
            },
            {
                "sst": 1,
                "sd": "000001",
                "default_indicator": True,
                "session": [
                    make_session("srsapn"),
                    make_session("srsapn1"),
                ],
            },
            {
                "sst": 1,
                "sd": "000008",
                "default_indicator": True,
                "session": [
                    make_session("srsapn"),
                    make_session("srsapn8"),
                ],
            },
            {
                "sst": 1,
                "sd": "000003",
                "default_indicator": True,
                "session": [
                    make_session("srsapn"),
                    make_session("srsapn3"),
                ],
            },
        ],
        "security": {"k": key, "op": None, "opc": opc, "amf": amf},
        "ambr": {
            "downlink": {"value": 1000000000, "unit": 0},
            "uplink": {"value": 1000000000, "unit": 0},
        },
        "access_restriction_data": 32,
        "network_access_mode": 0,
        "subscriber_status": 0,
        "operator_determined_barring": 0,
        "subscribed_rau_tau_timer": 12,
        "__v": 0,
    }


def main():
    client = pymongo.MongoClient("127.0.0.1", 27017)
    db = client["open5gs"]
    subscribers = db["subscribers"]

    key = "fec86ba6eb707ed08905757b1bb44b8f"
    opc = "C42449363BBAD02B66D16BC975D77CC1"
    amf = "8000"

    imsis = [
        "001010000000001",
        "001010000000002",
        "001010000000003",
    ]

    for imsi in imsis:
        result = subscribers.delete_one({"imsi": imsi})
        if result.deleted_count > 0:
            print(f"Deleted existing subscriber {imsi}.")
        subscribers.insert_one(make_subscriber(imsi, key, opc, amf))
        print(f"Inserted subscriber {imsi} with per-DNN slice map (srsapn1/8/3).")

    print("\nDone!")


if __name__ == "__main__":
    main()
