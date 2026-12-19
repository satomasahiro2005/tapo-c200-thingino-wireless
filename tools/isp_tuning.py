#!/usr/bin/env python3
"""Take the stock ISP tuning for this camera's lens out of a stock flash dump.

thingino ships one generic SC2336P tuning. Stock ships several — one per lens
module — and picks by the module name recorded in the camera's own
factory_info. They are the same format and the same length, so a stock one is a
drop-in replacement for /etc/sensor/<sensor>-<soc>.bin.

**This is not the fix for magenta colours.** That is the IR-cut filter sitting
out of the optical path; see the README. Swapping tunings was measured against
it and moved the white balance by about one percent. This tool is here for
anyone who wants the stock rendering, or a reference to compare against.

    python3 isp_tuning.py lens stock_dump.bin          # which lens is in this unit
    python3 isp_tuning.py pick  ~/stock_rootfs -l CY6003 -o tuning.bin

Then, on the camera:

    cp /etc/sensor/sc2336p-t23.bin /etc/sensor/sc2336p-t23.bin.thingino
    cp tuning.bin /etc/sensor/sc2336p-t23.bin && sync && reboot

Nothing proprietary ships here: the tuning comes out of the dump you took from
your own camera in step 4 of the README.
"""
import argparse
import json
import pathlib
import re
import shutil
import sys

# "2.20\0\0\0\0header0\0" then a little-endian length; every stock and thingino
# tuning seen so far is one of these, 176288 bytes long.
MAGIC = re.compile(rb"2\.\d\d\x00{4}header0\x00", re.S)


def factory_info(blob):
    """The JSON blob the factory wrote, which names this unit's lens module.

    Brace-counted rather than regex-matched: testInfo's value contains its own
    braces, so a lazy .*?} stops in the middle of the record.
    """
    for m in re.finditer(rb'\{"pin":', blob):
        depth, end = 0, None
        for i in range(m.start(), min(len(blob), m.start() + 4096)):
            if blob[i] == 0x7B:  # {
                depth += 1
            elif blob[i] == 0x7D:  # }
                depth -= 1
                if depth == 0:
                    end = i + 1
                    break
        if end is None:
            continue
        try:
            return json.loads(blob[m.start():end].decode("utf-8", "strict"))
        except Exception:  # noqa: BLE001
            continue
    raise SystemExit("no factory_info found; is this a full 8 MB stock dump?")


def tunings(blob):
    """Every ISP tuning blob in the dump, as (offset, bytes)."""
    out = []
    for m in MAGIC.finditer(blob):
        start = m.start()
        size = int.from_bytes(blob[start + 0x10:start + 0x14], "little")
        # The header's length field counts the body; the file is a little longer.
        for total in (size + 24, size):
            if 0x10000 < total < 0x80000 and start + total <= len(blob):
                out.append((start, blob[start:start + total]))
                break
    return out


def pick(root, lens, out):
    """Copy the tuning matching this lens out of an unpacked stock rootfs.

    Stock keeps per-lens tunings in etc/config/isp_extra and a generic one in
    etc/default_isp. Some of the per-lens names are symlinks to a shared file,
    so the copy follows them.
    """
    if not root.is_dir():
        raise SystemExit("%s is not a directory" % root)
    extra = sorted(p for p in root.glob("**/etc/config/isp_extra/*.bin")
                   if "factorymode" not in p.name)
    default = sorted(root.glob("**/etc/default_isp/*.bin"))
    print("per-lens tunings: %s" % ", ".join(p.name for p in extra) or "(none)")
    print("generic tunings : %s" % ", ".join(p.name for p in default) or "(none)")

    chosen = None
    if lens:
        for p in extra:
            if lens.lower() in p.name.lower():
                chosen = p
                break
        if chosen is None:
            print("\nno per-lens file for %r; falling back to the generic one" % lens)
    if chosen is None:
        chosen = default[0] if default else (extra[0] if extra else None)
    if chosen is None:
        raise SystemExit("no tuning found under %s" % root)

    real = chosen.resolve()
    shutil.copyfile(real, out)
    size = out.stat().st_size
    print("\nchose %s" % chosen.name
          + (" -> %s" % real.name if real.name != chosen.name else ""))
    print("wrote %s (%d bytes)" % (out, size))
    print("\nOn the camera:")
    print("  cp /etc/sensor/<name>.bin /etc/sensor/<name>.bin.thingino")
    print("  cp %s /etc/sensor/<name>.bin && sync && reboot" % out.name)
    print("Sizes must match; if the camera comes back with no video, copy the")
    print(".thingino backup over it and reboot again.")
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", choices=("lens", "pick"))
    ap.add_argument("target", help="lens: the 8 MB stock dump. pick: an unpacked stock rootfs")
    ap.add_argument("-l", "--lens", default="", help="lens module, from the lens action")
    ap.add_argument("-o", "--out", default="tuning.bin")
    args = ap.parse_args()

    if args.action == "pick":
        return pick(pathlib.Path(args.target), args.lens, pathlib.Path(args.out))

    blob = open(args.target, "rb").read()
    info = factory_info(blob)
    lens = info.get("lensName", "")
    print("lens module : %s" % (lens or "(not recorded)"))
    print("sensor hint : %s" % info.get("testInfo", "")[:16])
    print("mac         : %s" % info.get("mac", ""))

    found = tunings(blob)
    print("tunings loose in flash: %d" % len(found))
    for i, (off, data) in enumerate(found):
        print("  [%d] at 0x%06x, %d bytes, version %s"
              % (i, off, len(data), data[:4].decode("ascii", "replace")))
    print("\nThe per-lens tunings live inside the stock rootfs, not loose in flash.")
    print("Unpack it (unsquashfs the rootfs_data partition), then:")
    print("  python3 isp_tuning.py pick <unpacked-rootfs> -l %s -o tuning.bin"
          % (lens or "<lens>"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
