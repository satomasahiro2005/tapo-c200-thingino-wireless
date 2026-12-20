# Tapo C200 V5 — installing thingino over the air

Flashing [thingino](https://thingino.com/) onto a TP-Link Tapo C200 V5 without
opening the case, without an SD card, and without a UART adapter. The camera
stays sealed and powered the whole time; everything goes over its own Wi-Fi AP.

This repository documents the route and ships the tools it needs.

```
Verified on: hw 5.0 / sw 1.2.1 Build 250324 Rel.66013n / region JP, EU
             Ingenic T23N · SC2336P · RTL8188FU · 8 MB SPI NOR · Linux 3.10.14
thingino:    thingino-tplink_tapo_c200_t23n_sc2336p_rtl8188ftv (master)
```

1.2.1 is the firmware fresh C200 V5 units have shipped with, both JP retail
and an English-boxed EU 2-pack (December 2026). The EU units are the same
hardware and firmware build as the JP ones, down to the lens module recorded
in factory_info (`CY6003`); only the region code differs (`EU` vs `JP`).

## Scope

Use this on a camera you own. The entry point is a command injection that
TP-Link fixed in firmware 1.4.6 (CVE-2026-102369), and it is reachable only
after you enable factory mode through the camera's local API — which takes the
camera's own admin credentials. Setting a camera up in the Tapo app may replace
the factory password, in which case this route does not get past it — but that
was not tested, and the only units tried here were unconfigured.

**Keep the camera off the internet until thingino is on it.** Stock firmware
ships with auto-update on at 03:00, and 1.4.6 or later should close the TMPD
route. Don't count on downgrading back: the 1.2.x updater has no version check
of its own, but whether later builds added one was not tested, and no older
image is published to feed it anyway.

## What is actually hard about this

The write itself is easy. The trap is the read-back.

Stock firmware keeps the first 512 bytes of the rootfs partition
(flash `0x1b0000`) encrypted with AES-128-CFB1. The kernel decrypts that header
once at boot into a RAM buffer and then **substitutes it into every read that
overlaps `[rootfs_start, rootfs_start+512)`** — through any MTD partition,
including the whole-chip node. The code is in the GPL drop,
`drivers/mtd/mtdpart.c`:

```c
res = part->master->_read(part->master, from + part->offset, len, retlen, buf);
#ifdef ENCRYPT_ROOTFS_HEADER
	if (decrypt_rootfs_header_flg) {
		...
		memcpy(buf + ..., decrypt_rootfs_header_buffer + ..., common_end - common_start);
	}
#endif
```

There is no matching hook on the write path. So a writer that erases, writes and
verifies each block — the correct thing to do — gets a mismatch at `0x1b0000`
every single time, on data that went in fine. Stop there and you are left with a
part-written flash behind a stock bootloader with no way back in short of a SPI
clip. That is the failure mode this repo exists to avoid.

`mtdwrite` takes `--noverify=OFF:LEN` to exclude exactly that window from the
comparison. Everything else is still verified, twice. Full write-up, including
what this means for restoring a dump:
[docs/rootfs-header-substitution.md](docs/rootfs-header-substitution.md).

## Order of operations

**Write the boot sector first.** Stock U-Boot has no network stack, no
`fatload`, `bootdelay=0`, and no button handling — if the kernel stops booting,
nothing short of a SPI clip gets in. thingino's U-Boot has `autoupdate`, which
reads `autoupdate-full.bin` from a FAT microSD and reflashes the whole chip. Put
that in place first and every later step has a way back.

```
0x000000  boot          320k   ← write this first
0x050000  env            64k
0x060000  backup         64k
0x070000  kernel       1600k
0x200000  rootfs       5376k
0x740000  data          768k   ← thingino rebuilds this on first boot
```

## Requirements

A Linux machine with a Wi-Fi interface that can join the camera's AP — a
Raspberry Pi with a USB adapter is fine. It needs root (the tools listen on TFTP
port 69), `python3`, and `pytapo` for the one API call in step 1.

To build the two binaries: `mipsel-linux-gnu-gcc`. The camera runs uClibc
0.9.33.2 and your toolchain almost certainly targets glibc, so **link statically**:

```sh
mipsel-linux-gnu-gcc -static -Os -s -o tools/src/cfwsh    tools/src/cfwsh.c
mipsel-linux-gnu-gcc -static -Os -s -o tools/src/mtdwrite tools/src/mtdwrite.c
```

Get the thingino image from the project's own build service or build it
yourself; it is not redistributed here. Drop it next to the tools as
`thingino_master_full.bin` (8 MB).

## Procedure

### 1. Join the camera's AP

A factory-reset camera broadcasts `Tapo_Cam_XXXX`, open, gateway
`192.168.191.1`.

```sh
nmcli con add type wifi ifname wlan1 con-name tapocam ssid Tapo_Cam_XXXX \
      ipv4.method auto ipv4.never-default yes ipv6.method disabled \
      connection.autoconnect no
nmcli con up tapocam
```

**Use DHCP.** With a static address TMPD accepts the TCP connection and then
closes it without a ServerHello — it only talks to clients holding one of its
own leases. `ipv4.never-default yes` keeps the camera from stealing your default
route.

### 2. Enable factory mode

```python
from pytapo import Tapo
t = Tapo("192.168.191.1", "admin", "<camera password>")
t.performRequest({"method": "set", "tp_manage": {"factory_mode": {"enabled": "1"}}})
t.reboot()
```

On an unconfigured unit the password is the factory default `TPL075526460603`
(the same on every JP and EU unit tried).
You can check a guess offline without spending a login attempt: the login
handshake's `device_confirm` is `SHA256(cnonce + SHA256(pass) + nonce)`.

This setting lives in the `config` partition and survives reboots. TMPD (TCP
20002) opens on the next boot; `"enabled": "0"` plus a reboot closes it again.

### 3. Get a root shell

```sh
CON=tapocam IFACE=wlan1 sudo -E ./tools/bringup.sh
python3 tools/rsh.py "id; uname -a"
```

`bringup.sh` speaks TMPD, injects a command through the MacTool TFTP handler,
and uses it to drop `cfwsh` into `/tmp` listening on 2323. `/tmp` is tmpfs, so
this does not survive a reboot — rerun it if you need the shell back. It can
be run right after the camera reboots: it retries the Wi-Fi connection on
each pass while the camera's AP comes back, not just once up front.

### 4. Back up the stock flash

Twice, and compare. The dump contains per-unit calibration and secrets; keep it
private.

```sh
sudo python3 tools/camtool.py dump stock1.bin
sudo python3 tools/camtool.py dump stock2.bin
cmp stock1.bin stock2.bin && sha256sum stock1.bin
```

Note that `0x1b0000`–`0x1b01ff` in this dump is the *decrypted* header, for the
reason above — it is not what is physically on the chip.

### 5. Flash

```sh
sudo python3 tools/install_thingino.py          # dry run: checks, prints the command
sudo python3 tools/install_thingino.py --go
```

It pushes the image to `/tmp` in 512 KB pieces, checks CRC32 against your copy,
finds the watchdog's owner, and then hands off to `mtdwrite`:

```
mtdwrite --detach --watchdog --kill=<monitor> --kill=<main> --retries=4 \
         --noverify=0x1b0000:0x200 \
         --range=0x0:0x50000 --range=0x50000:0x7b0000 \
         --reset-by-watchdog /tmp/img.bin /dev/mtd13
```

About four minutes later the camera reboots itself and
`THINGINO-xxxx` appears. 32 KB per block, roughly two seconds each.

Expect to lose the shell partway through: once the write passes `0x1b0000` the
stock rootfs is gone and busybox can no longer be paged in, and `/bin/main` was
killed, so the camera's AP drops too. That is normal. Wait for the new AP.

Then, from thingino, verify against your copy of the image:

```sh
dd if=/dev/mtd6 bs=32768 skip=0  count=10  | sha256sum   # boot
dd if=/dev/mtd6 bs=32768 skip=14 count=50  | sha256sum   # kernel
dd if=/dev/mtd6 bs=32768 skip=64 count=168 | sha256sum   # rootfs
```

`data` will differ — thingino initialises it on first boot.

## Why mtdwrite looks the way it does

It writes to a live system whose rootfs it is deleting underneath itself, so:

- `mlockall(MCL_CURRENT|MCL_FUTURE)` — a page fault after the rootfs is erased
  is unrecoverable.
- The image is read from tmpfs one erase block at a time. No large allocation,
  and nothing is read back from flash. 1.3 MB free is enough.
- No `fork`/`exec` after the first write.
- `/bin/monitor` must be killed or it reboots the box when `main` dies — but it
  is also the process feeding `/dev/watchdog`, so the watchdog has to be taken
  over in the same breath. Kill it without taking the watchdog and you get a
  hard reset mid-write.
- Exit is `reboot(2)` or a 1-second watchdog timeout, never `sync`.
- Failed blocks are retried from the erase. After the pass, the whole range is
  re-verified and rewritten where needed.
- **If blocks still mismatch it does not reboot.** It keeps feeding the watchdog
  so you have time to fix it by hand.

## Once thingino is on it

Two things on this board are not where thingino's generic drivers look for them.

### Colours go magenta in daylight — the IR-cut filter

`ric` reports `gpio_ircut=-1` and never moves the filter, so infrared reaches
the sensor all day: black reads as purple, wood as red, a white wall as pink.
It is not a white-balance problem, and replacing the ISP tuning does not touch
it.

The filter is not on a GPIO. It hangs off the TMI8152 SPI bus, the same chip as
the pan/tilt motors — stock firmware drives it with a separate
`spi_tmi8150b_ir_cut` module. thingino's driver is already loaded and exposes a
write-only character device that takes one ASCII digit:

```sh
printf 1 > /dev/tmi8152_ir_cut   # filter in  — correct whenever there is light
printf 0 > /dev/tmi8152_ir_cut   # filter out — night, with the IR LEDs on
```

The filter comes up out after every boot, so it has to be put in again each
time. Do not write it from an init script in the foreground: writing to the
SPI bus while the motor driver is doing its boot-time homing on the same bus
wedged a camera hard enough to need the plug pulled. Waiting in the background
until homing has finished works:

```sh
#!/bin/sh
# /etc/init.d/S99ircut-day
case "$1" in
start)
	(
		sleep 60
		i=0
		while [ "$(motors -b 2>/dev/null)" = 1 ] && [ $i -lt 120 ]; do sleep 2; i=$((i+1)); done
		sleep 3
		[ -c /dev/tmi8152_ir_cut ] && printf 1 > /dev/tmi8152_ir_cut && logger -t ircut "day (filter in)"
	) </dev/null >/dev/null 2>&1 &
	;;
esac
exit 0
```

This always puts the filter in, which suits a lit room. Switching to night
mode in the dark is still up to you.

### The sensor runs at 15 fps

The SC2336P comes up at 15 fps (`raptorctl rvd get-sensor-fps` shows
`base_fps_num: 15`), and both streams follow it. It runs 1080p at 30 fps
without complaint; in `/etc/raptor.conf`:

```ini
[sensor]
fps = 30

[stream0]
fps = 30
gop = 30
```

The main stream defaults to 3 Mbps CBR. 5 Mbps ran fine here over the
RTL8188FU on 2.4 GHz.

### Pan and tilt coordinates drift

The motors are open-loop steppers and the position is just a counter. It is
re-referenced against the physical stops at boot — the log shows it driving to
`x=7850, y=2730`, then `x=0, y=0`, then centre — but a session of heavy panning
walks it off by a long way (about 1800 steps in one afternoon here, roughly 80°).
`motors -d b` does not help: it drives to the counter's centre, not to a stop.

So absolute coordinates and saved presets hold from a fresh boot and go stale
with use. Reboot to re-reference.

## Other things worth knowing

- TMPD takes one connection at a time. A probe you abandon (an `openssl
  s_client`, say) blocks it for a minute or more.
- The camera's `tftp` runs synchronously; transfers must be detached with `&` or
  the TMPD reply never comes and the transfer is lost with it.
- Its busybox has no `nc`, `wget`, `nohup`, `setsid`, `md5sum`, `telnetd`, no
  `grep -E` and no `timeout`. You get `tftp`, `dd`, `tar`, `gzip`, `hexdump`.
- Don't push 8 MB in one go — one dropped block costs the whole transfer.
- On thingino, never `umount /overlay`: `/` is an overlayfs mounted on top of it
  and no new process can start afterwards. A reboot recovers.
- Stock firmware's own updater is a dead end for this. Self-signed images pass
  validation (`{"error_code":0,"wait_time":60}`) but `main` dies about two
  seconds into the upload, before the write job is queued — a corrupt image does
  the same, so it is the 7 MB transfer itself, not the contents.

## Layout

```
tools/
  tmpd.py              TMPD client: framing, MacTool auth, TLV injection
  camtool.py           shell / pull / push / dump over TFTP
  rsh.py               send a command to cfwsh, read the output
  push_big.py          chunked upload with CRC32 check
  bringup.sh           camera boot -> root shell, one shot
  install_thingino.py  the flash procedure
  src/cfwsh.c          static MIPS shell server
  src/mtdwrite.c       the writer
  isp_tuning.py        pull the stock per-lens ISP tuning out of a dump
docs/
  rootfs-header-substitution.md   why 0x1b0000 never verifies on stock
```

## Credits

[thingino](https://github.com/themactep/thingino-firmware) and its contributors
do the hard part — this is only the way in on one model. Prior work on the Tapo
update format by qkaiser and evilsocket.

## License

MIT, see [LICENSE](LICENSE).
