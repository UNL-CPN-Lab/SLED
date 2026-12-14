#!/usr/bin/env python3
"""
Add UE with MULTIPLE network slices to Open5GS MongoDB.
Each slice uses a DIFFERENT DNN for separate GTP tunnels.
"""

import pymongo

def main():
    client = pymongo.MongoClient("127.0.0.1", 27017)
    db = client["open5gs"]
    subscribers = db["subscribers"]

    imsi = "001010000000001"
    key = "fec86ba6eb707ed08905757b1bb44b8f"
    opc = "C42449363BBAD02B66D16BC975D77CC1"
    amf = "8000"

    print(f"Adding subscriber {imsi} with 3 slices (each with separate DNN)")

    result = subscribers.delete_one({"imsi": imsi})
    if result.deleted_count > 0:
        print("Deleted existing subscriber.")

    def make_session(dnn):
        return {
            "name": dnn,
            "type": 3,
            "qos": {
                "index": 9,
                "arp": {
                    "priority_level": 8,
                    "pre_emption_capability": 1,
                    "pre_emption_vulnerability": 2
                }
            },
            "ambr": {
                "downlink": {"value": 1000000000, "unit": 0},
                "uplink": {"value": 1000000000, "unit": 0}
            },
            "pcc_rule": []
        }

    # 3 slices: default + 2 specific, each with different DNN
    sub_data = {
        "schema_version": 1,
        "imsi": imsi,
        "msisdn": [],
        "imeisv": [],
        "mme_host": [],
        "mm_realm": [],
        "purge_flag": [],
        "slice": [
            {
                "sst": 1,
                # No SD = default slice
                "default_indicator": True,
                "session": [make_session("srsapn")]
            },
            {
                "sst": 1,
                "sd": "000001",
                "default_indicator": True,
                "session": [make_session("slice1")]
            },
            {
                "sst": 1,
                "sd": "000003",
                "default_indicator": True,
                "session": [make_session("slice3")]
            },
            {
                "sst": 1,
                "sd": "000004",
                "default_indicator": True,
                "session": [make_session("slice4")]
            },
            {
                "sst": 1,
                "sd": "000005",
                "default_indicator": True,
                "session": [make_session("slice5")]
            },
            {
                "sst": 1,
                "sd": "000006",
                "default_indicator": True,
                "session": [make_session("slice6")]
            },
            {
                "sst": 1,
                "sd": "000007",
                "default_indicator": True,
                "session": [make_session("slice7")]
            }
        ],
        "security": {
            "k": key,
            "op": None,
            "opc": opc,
            "amf": amf
        },
        "ambr": {
            "downlink": {"value": 1000000000, "unit": 0},
            "uplink": {"value": 1000000000, "unit": 0}
        },
        "access_restriction_data": 32,
        "network_access_mode": 0,
        "subscriber_status": 0,
        "operator_determined_barring": 0,
        "subscribed_rau_tau_timer": 12,
        "__v": 0
    }

    subscribers.insert_one(sub_data)
    print("Inserted subscriber with 3 slices:")
    print("  Slice 1: SST=1, SD=none, DNN=srsapn (default)")
    print("  Slice 2: SST=1, SD=000001, DNN=slice1")
    print("  Slice 3: SST=1, SD=000002, DNN=slice2")

    print("\nDone!")

if __name__ == "__main__":
    main()
