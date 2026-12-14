# Code written by Anthropic Claude, direction by Avhi Biswas (2026).
"""Message Log (mMTC-MSG) server (core): rebuilds each payload from its chunks, logs it, and echoes it back down the same
slice when MESSAGE_ECHO is on. The receiving and echo are in common/payload_stream.py; this file only picks the
message_log settings from config.py. Runs in the core container (server.sh). Takes no arguments.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))   # app_layer/
import config                              # noqa: E402
from common import payload_stream          # noqa: E402

if __name__ == "__main__":
    sys.exit(payload_stream.run_server(
        tag="message_log", port=config.MESSAGE_PORT, log_path=config.MESSAGE_SERVER_LOG, echo=config.MESSAGE_ECHO,
        reply_pace_us=config.PAYLOAD_REPLY_PACE_US, payload_timeout_s=config.PAYLOAD_TIMEOUT_S,
        summary_idle_s=config.PAYLOAD_SUMMARY_IDLE_S))
