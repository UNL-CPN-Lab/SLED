# UE Setup — srsRAN 5G Testbed

This machine (Lenovo ThinkPad T14 Gen 5, `cse-ThinkPad-T14-Gen-5`) acts as a **UE** for the UNL/CPN srsRAN 5G testbed. It hosts a Quectel RM530N-GL 5G modem and attaches to a private 5GC (Open5GS) over a gNB running on a separate "Gaming PC" with a USRP B210 SDR.

The companion gNB/5GC repo is at `git@git.unl.edu:cpn/doe-xgfabric-repos/srsran-5g.git` (cloned to `~/srsran-5g`).

---

## 1. Hardware

| Component | Detail |
|---|---|
| Host | ThinkPad T14 Gen 5, Ubuntu 24.04.2 LTS (kernel 6.17) |
| Modem | Quectel RM530N-GL (USB ID `2c7c:0801`) |
| SIM | Test SIM, IMSI `001020000000001` |
| Antenna | (physical — verify connected) |

The modem appears on USB bus 4 device 2. Kernel exposes:

- `/dev/cdc-wdm1` — QMI control port (managed by `qmi_wwan`)
- `/dev/ttyUSB0` — ignored
- `/dev/ttyUSB1` — GPS
- `/dev/ttyUSB2` — AT command port
- `/dev/ttyUSB3` — secondary AT port
- `wwan0` — raw-IP data interface (POINTOPOINT, NOARP)

---

## 2. Network identity

| Field | Value | Source |
|---|---|---|
| PLMN | `00102` (MCC=001, MNC=02), operator name `Magic` | Test PLMN |
| IMSI | `001020000000001` | mmcli, `subscriber_db.csv` |
| Assigned IP (on attach) | `<UE1_IP>/30` (expected) | `subscriber_db.csv` row 1 |
| APN/DNN | `srsapn` | `~/srsran-5g/configs/open5gs-5gc.yml.in.slicing` |
| 5GC AMF (ping target) | `10.53.1.3` | README |
| gNB radio | Band n78, DL ARFCN 632628 (~3.5 GHz), 40 MHz, SCS 30 kHz, SA | `~/srsran-5g/configs/gnb_works.yml` |

The second test SIM (`001020000000002` → `<UE2_IP>`) belongs to UE2 on a separate host.

---

## 3. Software state

### Installed and working

- `ModemManager` (active) + `mmcli`
- `NetworkManager` (active) + `nmcli`
- `qmicli` (from `libqmi-utils`)
- `python3`, `ifconfig` (net-tools)
- `docker` (active, audrey is in `docker` group)
- Docker registry login to `its-registry.unl.edu` (cached in `~/.docker/config.json`)
- SSH key `~/.ssh/id_ed25519` (uploaded to git.unl.edu as user `apramanik2`)

### Not installed (would be useful)

```bash
sudo apt install -y picocom isc-dhcp-client    # serial terminal + dhcp client
```

### Group membership

`audrey` is in: `audrey adm cdrom sudo dip plugdev users lpadmin docker`.

Not in `dialout` — so `/dev/ttyUSB*` access requires `sudo`. To remove that need:

```bash
sudo usermod -aG dialout audrey   # log out + back in for it to take effect
```

### Helper scripts referenced by README — not present

The upstream README references `~/5g-modem/at_helper.py` and `~/5g-dhcp.sh`. Those live on the testbed's dedicated UE boxes (path on those: `/home/vuranlab/5g-modem/`) and are **not** on this machine. The mmcli + manual wwan0 flow below replaces them.

---

## 4. Bring-up procedure

Assumes the gNB is already running on the other machine and broadcasting a healthy cell on PLMN `00102`.

### Step 1 — sanity check

```bash
lsusb | grep Quectel                   # confirm modem present
mmcli -L                               # confirm ModemManager sees it
sudo mmcli -m any --sim=any | grep -iE 'imsi'   # IMSI must be 001020000000001
```

### Step 2 — enable + register + connect via mmcli

```bash
sudo mmcli -m any -e
sudo mmcli -m any --3gpp-register-in-operator=00102 --timeout=90
sudo mmcli -m any --simple-connect="apn=srsapn,ip-type=ipv4"
```

Successful path returns `successfully registered the modem` then `successfully connected the modem`.

### Step 3 — read the bearer's assigned IPv4 config

```bash
sudo mmcli -m any | grep -i bearer            # note bearer path/index, usually 0
sudo mmcli -m any --bearer=0                  # show address, prefix, gateway, mtu
```

Look for:
```
IPv4 configuration |   method: static
                   |  address: <UE1_IP>
                   |   prefix: 30
                   |  gateway: 129.93.240.x
                   |      mtu: 1500
```

### Step 4 — plumb wwan0 manually

NM's `gsm` connection profile is unreliable on this host (binds to the wrong device — `lxcbr0` — see Known Issues). Skip it. Configure wwan0 directly:

```bash
sudo ip link set wwan0 down
echo Y | sudo tee /sys/class/net/wwan0/qmi/raw_ip
sudo ip link set wwan0 up
sudo ip addr add <ADDRESS>/<PREFIX> dev wwan0
sudo ip route add default dev wwan0
ip -br addr show wwan0
```

### Step 5 — verify

```bash
ip -br addr show wwan0                              # should show inet <UE1_IP>/30
ping -I wwan0 -c 3 10.53.1.3                        # reach 5GC AMF
```

Expect ~20–40 ms RTT, 0% loss.

---

## 5. Known issues encountered

### NetworkManager gsm profile binds to `lxcbr0`

```text
Error: Connection activation failed: No suitable device found for this connection
(device lxcbr0 not available because profile is not compatible with device).
```

Cause: NM iterates devices and tries to bind the gsm profile to `lxcbr0` instead of `wwan0`. Workaround: don't use `nmcli c add type gsm`; use mmcli for the bearer + manual `ip` commands as in Step 4.

If you ever want to clean up the bad profile:
```bash
sudo nmcli c delete srs5g
```

### QMI endpoint hangup after `AT+CFUN=1,1`

```text
error: couldn't connect the modem: 'QMI core error: endpoint hangup'
```

Sending `AT+CFUN=1,1` to power-cycle the radio sometimes kills the QMI channel to ModemManager and crashes the service. Recovery:

```bash
sudo systemctl restart ModemManager
sleep 5
mmcli -L                                # confirm modem reappears
# then redo Step 2
```

### Modem index shifts (`/Modem/0` → `/Modem/1`)

ModemManager re-enumerates after a USB reset; the modem path changes. Always use `-m any` instead of `-m 0` to avoid hardcoding the index.

### `--3gpp-scan` only shows LTE

`mmcli -m any --3gpp-scan` on this firmware enumerates LTE networks only; NR cells (including PLMN `00102`) won't appear in the scan list. Don't use scan output as evidence the gNB is unreachable — register-in-operator directly is the real test.

### Modem disabled after AT reset

If `mmcli -m any` shows `state: disabled` after `AT+CFUN=1,1`, just re-enable with `sudo mmcli -m any -e` before retrying.

---

## 6. Troubleshooting checklist

If `--3gpp-register-in-operator=00102` times out:

1. **Confirm the gNB is broadcasting** on the other box:
   ```bash
   docker compose logs --tail=100 gnb | grep -iE 'cell|started|fail|uhd'
   ```
   Need to see `Cell PCI=… started`. No UHD errors.
2. **Modem in 5G-capable mode** — `mmcli -m any | grep -i current.*allowed` should include `5g`. If LTE-only:
   ```bash
   sudo mmcli -m any --set-current-modes='5gnr|4g'
   ```
3. **n78 in current band list** — `mmcli -m any | grep -i ngran-78`.
4. **RF reach** — antennas attached on both ends, line of sight, modem within a few meters of the USRP for bench tests. Bump `tx_gain` in `gnb_works.yml` if signal is too weak.
5. **Radio reset to force re-scan**:
   ```bash
   sudo bash -c 'printf "AT+CFUN=1,1\r" > /dev/ttyUSB2'
   sleep 25
   sudo systemctl restart ModemManager   # in case QMI dies
   ```

If wwan0 has an IP but ping fails:

1. **Route check** — `ip route show dev wwan0` should have a default route.
2. **MTU** — raw_ip + Open5GS often wants MTU 1400. If pings time out:
   ```bash
   sudo ip link set dev wwan0 mtu 1400
   ```
3. **Firewall** — `sudo ufw status` should be inactive, or have rules allowing `wwan0`.

---

## 7. Docker stack (not used on this host)

This machine pulled the gNB/5GC compose images during early setup but is **not** intended to run the stack. Containers are stopped. Cached locally:

```text
its-registry.unl.edu/cpn/doe-xgfabric-repos/srsran-5g/open5gs-core:v2.7.5
its-registry.unl.edu/cpn/doe-xgfabric-repos/srsran-5g/gnb:latest
```

To prune later if you want the disk back:
```bash
cd ~/srsran-5g && docker compose down
docker image rm \
  its-registry.unl.edu/cpn/doe-xgfabric-repos/srsran-5g/open5gs-core:v2.7.5 \
  its-registry.unl.edu/cpn/doe-xgfabric-repos/srsran-5g/gnb:latest
docker network rm metrics srsran-5g_core_network 2>/dev/null
```

---

## 8. References

- Upstream README: `~/srsran-5g/README.md`
- Subscriber DB: `~/srsran-5g/configs/subscriber_db.csv`
- gNB radio config: `~/srsran-5g/configs/gnb_works.yml`
- 5GC config: `~/srsran-5g/configs/open5gs-5gc.yml.in.slicing`
- GitLab project: https://git.unl.edu/cpn/doe-xgfabric-repos/srsran-5g
