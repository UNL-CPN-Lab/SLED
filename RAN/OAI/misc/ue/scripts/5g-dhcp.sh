#!/bin/bash

# Settings
PING_TARGET="8.8.8.8"
CDC_DEV="/dev/cdc-wdm0"
WWAN_IF="wwan0"
APN="srsapn"

touch test.txt

# Check connectivity
if ! ping -I $WWAN_IF -c 3 -W 2 $PING_TARGET > /dev/null 2>&1; then
    # Ping failed, run modem reconnect sequence
    sudo qmicli -d $CDC_DEV --dms-get-operating-mode
    sudo ip link set $WWAN_IF down
    echo 'Y' | sudo tee /sys/class/net/$WWAN_IF/qmi/raw_ip > /dev/null
    sudo ip link set $WWAN_IF up
    sudo qmicli -d $CDC_DEV --wda-get-data-format
    sudo qmicli -p -d $CDC_DEV --device-open-net='net-raw-ip|net-no-qos-header' \
        --wds-start-network="apn='$APN'" --client-no-release-cid
    sudo timeout 5 busybox udhcpc -q -i $WWAN_IF
fi
