# start-ue.sh snippet (six_slice): replaces the 3 lines
#
#   # Allow time for additional PDU sessions / additional UEs to attach.
#   echo "[start-ue] Waiting 20s for additional sessions/UEs..."
#   sleep 20
#
# Use it by hand only if the UE host's start-ue.sh differs from the repo copy
# (else apply start-ue.sh.diff). It needs $UE_CONF and $UE_PID, which start-ue.sh sets.
# Allow time for additional PDU sessions / additional UEs to attach.
# six_slice: single-UE mode polls for ALL configured PDU sessions instead of a fixed 20 s.
# N = number of pdu_sessions entries in the mounted ue.conf (or N_TUNNELS from the env).
# Waits until N oaitun_ue* interfaces hold an IPv4 address, at most PDU_WAIT_MAX s (90),
# then settles 5 s. On timeout it carries on with what it has and says so: the harness
# gate (exactly N tunnels, each in its own subnet) is what rejects a partial attach.
if [ "${MULTI_UE:-0}" = "1" ]; then
    echo "[start-ue] Waiting 20s for additional sessions/UEs..."
    sleep 20
else
    N_WANT=${N_TUNNELS:-$(awk '/pdu_sessions[[:space:]]*=/{f=1} f{n+=gsub(/[{;[:space:]]id[[:space:]]*=/,"")} f&&/\);/{exit} END{print n+0}' "$UE_CONF" 2>/dev/null)}
    [ "${N_WANT:-0}" -ge 1 ] 2>/dev/null || N_WANT=1
    PDU_WAIT_MAX=${PDU_WAIT_MAX:-90}
    echo "[start-ue] Waiting up to ${PDU_WAIT_MAX}s for ${N_WANT} PDU-session tunnel(s)..."
    W=0
    while true; do
        HAVE=$(ip -o -4 addr show 2>/dev/null | grep -c "oaitun_ue")
        if [ "$HAVE" -ge "$N_WANT" ]; then echo "[start-ue] ${HAVE}/${N_WANT} tunnels up after ${W}s"; break; fi
        if [ "$W" -ge "$PDU_WAIT_MAX" ]; then echo "[start-ue] WARNING: only ${HAVE}/${N_WANT} tunnels after ${W}s; continuing"; break; fi
        if ! kill -0 $UE_PID 2>/dev/null; then echo "[start-ue] ERROR: softmodem exited while waiting"; break; fi
        sleep 1; W=$((W + 1))
    done
    sleep 5
fi
