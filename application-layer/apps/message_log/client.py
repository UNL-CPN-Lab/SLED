# Code written by Anthropic Claude, direction by Avhi Biswas (2026).
"""Message Log (mMTC-MSG) client (UE): sends the message batches in data/ to the server at MESSAGE_RATE_MBPS on the MESSAGE_TUNNEL slice,
and times each echo. The sending, pacing and echo timing are in common/payload_stream.py; this file only picks the
message_log settings from config.py. Writes rm_message_log.json / rm_message_log.csv in OUT_DIR. Takes no arguments.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))   # app_layer/
import config                              # noqa: E402
from common import payload_stream          # noqa: E402

if __name__ == "__main__":
    config.apply_cpu_settings(config.NICE_MESSAGE)          # keep off the radio's cores
    sys.exit(payload_stream.run_client(
        tag="message_log", pool_dir=config.MESSAGE_POOL, host=config.CORE, port=config.MESSAGE_PORT,
        device=config.MESSAGE_TUNNEL, rate_mbps=config.MESSAGE_RATE_MBPS, duration_s=config.DURATION_S,
        echo=config.MESSAGE_ECHO, drain_s=config.PAYLOAD_DRAIN_S))
