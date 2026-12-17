#!/usr/bin/env python3
"""Linux installer for MadlyMoe's Switch 2 Bluetooth mod on the 8BitDo Ultimate 2C Wireless (model 301b, v1.09).

A port of the mod's Windows tools (host-flash/FlashImage.cs, FlashWriter.cs, Program.cs) to hidraw. Python 3
standard library only. Commands:

  build  <backup.bin> <recipe.json> <out.bin>          apply the patch recipe to your own stock backup
  identify                                              normal USB mode: model and firmware version
  recovery-check <backup.bin>                           bootloader mode: compare all flash with the backup
  plan   <backup.bin> <image.bin> <recipe.json>         print what an install would do, write nothing
  install <backup.bin> <image.bin> <recipe.json> --approved-sha256 <hash> [--previous-recipe <old.json>]...
  restore <backup.bin> <recipe.json> --approved-backup-sha256 <hash>
  verify-image <image.bin>                              normal USB mode: compare the running application

Bootloader mode: controller off, hold LB + RB, plug in the cable (2dc8:3208). install and restore
also enter it from normal USB mode with the firmware's update-mode command, as the original tool does.
--previous-recipe accepts a controller running an earlier build of this mod, rebuilt from that
recipe and your backup, as the starting point of an upgrade.
"""
import glob
import hashlib
import json
import os
import select
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

BASE, STOCK_END, LEGACY_END, SIZE = 0x6000, 0x18400, 0x19000, 0x80000
BOND_BASE, BOND_END = 0x3D000, 0x3F000
BOOT_SHA = "d64d7096c29f0f4ee21981df4b3f738c7895f209cdbdeb81f941838820be340d"
STOCK_SHA = "dfd443c77f831008aa453ee2c1c9cb6871c36f8947c548e61d4387fba0a9da70"
CONTROLLER_ID = 0x301B
CHUNK = 46


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


# ---------------------------------------------------------------- image ------------------------------------------

def load_recipe(path):
    r = json.loads(Path(path).read_text())
    end = r["end"]
    if (r.get("format") != "switch22c-full-301b-v1" or r["base"] != BASE or not LEGACY_END < end <= 0x24000
            or end & 0xFFF or r["boot_sha256"].lower() != BOOT_SHA or r["stock_sha256"].lower() != STOCK_SHA):
        raise SystemExit("Invalid recipe")
    return r


def check_backup(b: bytes):
    ok = (len(b) == SIZE and sha(b[:BASE]) == BOOT_SHA and sha(b[BASE:STOCK_END]) == STOCK_SHA
          and b[0x40000:0x40000 + STOCK_END - BASE] == b[BASE:STOCK_END]
          and b[STOCK_END:BOND_END] == b"\xff" * (BOND_END - STOCK_END)
          and not any(b[0x3F018:0x3F01C]) and not any(b[0x3F020:0x3F024]))
    if not ok:
        raise SystemExit("Backup is not a stock 301b v1.09 dump with the reviewed bootloader, banks and erased space.")


def full_image(backup: bytes, recipe) -> bytes:
    check_backup(backup)
    end = recipe["end"]
    target = bytearray(backup[BASE:end])
    touched = bytearray(len(target))
    for e in recipe["edits"]:
        a = int(e["address"], 16)
        before, after = bytes.fromhex(e["before"]), bytes.fromhex(e["after"])
        if a < BASE or a > end or len(after) > end - a or len(before) != len(after) or backup[a:a + len(before)] != before:
            raise SystemExit(f"Patch preimage or bounds mismatch at {e['address']}")
        for i in range(a - BASE, a - BASE + len(after)):
            if touched[i]:
                raise SystemExit("Overlapping patch edits")
            touched[i] = 1
        target[a - BASE:a - BASE + len(after)] = after
    if sha(bytes(target)) != recipe["target_sha256"].lower():
        raise SystemExit("Patched output hash mismatch")
    return bytes(target)


def same_protected(a: bytes, b: bytes, end: int) -> bool:
    return len(a) == SIZE and len(b) == SIZE and a[:BASE] == b[:BASE] and a[end:BOND_BASE] == b[end:BOND_BASE] \
        and a[BOND_END:] == b[BOND_END:]


def pending_update(flash: bytes) -> bool:
    for a in (0x3F018, 0x3F020):
        f = flash[a:a + 4]
        if any(x != 0 for x in f) and any(x != 0xFF for x in f):
            return True
    return False


# ---------------------------------------------------------------- hidraw -----------------------------------------

def find_hidraw(vid, pid, usage_page_interface=None):
    out = []
    for node in sorted(glob.glob("/sys/class/hidraw/hidraw*")):
        try:
            ue = Path(node, "device/uevent").read_text()
        except OSError:
            continue
        fields = dict(l.split("=", 1) for l in ue.splitlines() if "=" in l)
        bus, v, p = (int(x, 16) for x in fields.get("HID_ID", "0:0:0").split(":"))
        if (v, p) != (vid, pid):
            continue
        if usage_page_interface is not None and not fields.get("HID_PHYS", "").endswith(usage_page_interface):
            continue
        out.append("/dev/" + os.path.basename(node))
    return out


class Channel:
    def __init__(self, path):
        self.path = path
        self.fd = os.open(path, os.O_RDWR | os.O_NONBLOCK | os.O_CLOEXEC)

    def _drain(self):
        for _ in range(32):
            if not select.select([self.fd], [], [], 0)[0]:
                return
            try:
                os.read(self.fd, 4096)
            except OSError:
                return

    def xfer(self, report: bytes, timeout=0.5, accept=None):
        assert len(report) == 64
        self._drain()
        try:
            if os.write(self.fd, report) != 64:
                return None
        except OSError:
            return None
        deadline = time.monotonic() + timeout
        while (left := deadline - time.monotonic()) > 0:
            if not select.select([self.fd], [], [], left)[0]:
                return None
            try:
                r = os.read(self.fd, 4096)
            except BlockingIOError:
                continue
            except OSError:
                return None
            if r and (accept is None or accept(r)):
                return r
        return None

    def close(self):
        os.close(self.fd)


# ------------------------------------------------------------ app protocol ---------------------------------------

def open_app():
    devs = find_hidraw(0x2DC8, 0x310A, "/input2")
    if len(devs) != 1:
        raise SystemExit(f"Expected one normal-mode controller interface (2dc8:310a input2), found {len(devs)}")
    return Channel(devs[0])


def app_identify(ch):
    r = ch.xfer(bytes([0x81, 0x05, 0x00, 0x21, 0x01]).ljust(64, b"\0"), 2,
                lambda r: len(r) >= 8 and r[0] == 2 and r[1] == 0x22)
    if r is None:
        raise SystemExit("The controller did not answer identify")
    return int.from_bytes(r[6:8], "little"), r[2]


def app_read(ch, addr, n):
    out = bytearray()
    while len(out) < n:
        k, a = min(CHUNK, n - len(out)), addr + len(out)
        req = bytearray(64)
        req[0:3] = b"\x81\x05\x05"
        req[6:8] = k.to_bytes(2, "little")
        req[14:18] = a.to_bytes(4, "little")
        ok = lambda r: (len(r) >= 18 + k and r[0:3] == b"\x02\x05\x00" and r[4] == 5
                        and int.from_bytes(r[6:8], "little") == k and int.from_bytes(r[14:18], "little") == a)
        for _ in range(5):
            r = ch.xfer(bytes(req), 0.5, ok)
            if r:
                out += r[18:18 + k]
                break
        else:
            raise SystemExit(f"Normal-mode read failed at 0x{a:x}")
    return bytes(out)


# ------------------------------------------------------------ boot protocol --------------------------------------

def crc16(data: bytes) -> int:
    c = 0xFFFF
    for x in data:
        c ^= x
        for _ in range(8):
            c = (c >> 1) ^ 0xA001 if c & 1 else c >> 1
    return c


def boot_request(cmd, addr=0, param=0, data=b"", datalen=None) -> bytes:
    r = bytearray(64)
    r[0] = 0x05
    r[1:3] = cmd.to_bytes(2, "little")
    r[5:7] = (len(data) if datalen is None else datalen).to_bytes(2, "little")
    if data:
        r[7:9] = crc16(data).to_bytes(2, "little")
    r[9:13] = param.to_bytes(4, "little")
    r[13:17] = addr.to_bytes(4, "little")
    r[17:17 + len(data)] = data
    return bytes(r)


def boot_call(ch, req, timeout=1.0, tries=3, min_len=18):
    ok = lambda a: (len(a) >= min_len and a[0] == 0 and a[1] == 5 and a[2] == 0 and a[4] == req[1]
                    and a[14:18] == req[13:17])
    for _ in range(tries):
        a = ch.xfer(req, timeout, ok)
        if a:
            return a
    return None


def boot_identify(ch):
    a = boot_call(ch, boot_request(8, param=4, datalen=4), tries=1)
    if a is None or len(a) < 20 or a[6:8] != b"\x02\x00":
        return None
    return int.from_bytes(a[18:20], "little")


def boot_read(ch, addr, n, progress=None):
    out = bytearray()
    while len(out) < n:
        k = min(CHUNK, n - len(out))
        a = boot_call(ch, boot_request(5, addr + len(out), k, datalen=k), min_len=18 + k)
        if a is None:
            raise IOError(f"No valid reply while reading 0x{addr + len(out):x}")
        out += a[18:18 + k]
        if progress and len(out) % (CHUNK * 2048) < CHUNK:
            progress(len(out), n)
    return bytes(out)


def boot_send(ch, req, timeout, tries):
    if boot_call(ch, req, timeout, tries) is None:
        raise IOError(f"Bootloader command {req[1]} at 0x{int.from_bytes(req[13:17], 'little'):x} was not acknowledged. "
                      "Keep the controller connected in recovery mode; use restore.")


def enter_boot_from_app(original, log):
    """Like the original installer: check model, version and an application signature, then send the
    firmware's update-mode command (81 05 00 51 00) and wait for the bootloader to enumerate."""
    if find_hidraw(0x2DC8, 0x3208):
        return
    ch = open_app()
    model, ver = app_identify(ch)
    if (model, ver) != (CONTROLLER_ID, 109):
        ch.close()
        raise SystemExit("Normal-mode model/version mismatch. Nothing changed.")
    if app_read(ch, 0x10000, 16) != original[0x10000:0x10010]:
        ch.close()
        raise SystemExit("Application signature mismatch; refusing an ambiguous target.")
    log("Entering the bootloader with the firmware's update-mode command.")
    try:
        os.write(ch.fd, bytes([0x81, 0x05, 0x00, 0x51, 0x00]).ljust(64, b"\0"))
    except OSError:
        pass
    ch.close()
    for _ in range(40):
        time.sleep(0.25)
        if find_hidraw(0x2DC8, 0x3208):
            time.sleep(0.5)
            return
    raise SystemExit("The bootloader did not appear. Nothing erased.")


def open_boot():
    devs = find_hidraw(0x2DC8, 0x3208)
    if len(devs) != 1:
        raise SystemExit(f"Expected one bootloader interface (2dc8:3208), found {len(devs)}. "
                         "Turn the controller off, hold LB + RB and plug in the cable.")
    ch = Channel(devs[0])
    who = boot_identify(ch)
    if who != CONTROLLER_ID:
        ch.close()
        raise SystemExit(f"Bootloader identified as {who!r}, not the 301b controller. Nothing done.")
    return ch


def read_all(ch, log):
    return boot_read(ch, 0, SIZE, lambda d, t: log(f"Reading {d * 100 // t}%"))


# ------------------------------------------------------------ writer ---------------------------------------------

def write_range(ch, before, after, lo, hi, parameter, end, log):
    application = (lo, hi) == (BASE, LEGACY_END)
    extension = (lo, hi) == (LEGACY_END, end)
    bonds = (lo, hi) == (BOND_BASE, BOND_END)
    if not (application or extension or bonds) or lo & 0xFFF or hi & 0xFFF:
        raise IOError("Internal write range is outside reviewed application/bond sectors.")
    if before[lo:hi] == after[lo:hi]:
        return
    log(f"Erasing 0x{lo:05x}..0x{hi - 1:05x}")
    boot_send(ch, boot_request(4, lo, hi - lo), 15, 1)

    def program(start, stop):
        for a in range(start, stop, CHUNK):
            data = after[a:min(a + CHUNK, stop)]
            if any(x != 0xFF for x in data):
                boot_send(ch, boot_request(3, a, parameter, data), 1, 3)
            if (a - start) % (CHUNK * 512) == 0:
                log(f"Programming 0x{a:05x}")

    first_end = STOCK_END if application else hi   # keep stock's chunk boundaries, including its short last chunk
    program(lo, first_end)
    if first_end < hi:
        program(first_end, hi)
    if boot_read(ch, lo, hi - lo) != after[lo:hi]:
        raise IOError(f"Range readback mismatch at 0x{lo:05x}. No restart sent.")


def write(ch, original, target, restoring, recipe, log, save_preflash, previous=()):
    end = recipe["end"]
    check_backup(original)
    expected_target = original[BASE:end] if restoring else full_image(original, recipe)
    if len(target) != end - BASE or target != expected_target:
        raise SystemExit("Image is neither the patched recipe output nor an exact stock restore.")
    log("Reading all flash before any erase.")
    live = read_all(ch, log)
    if not same_protected(live, original, end):
        raise SystemExit("Bootloader, second bank, update records or factory bytes differ from the backup. Nothing erased.")
    if pending_update(live):
        raise SystemExit("Pending vendor update. Nothing erased.")
    full = full_image(original, recipe)
    stock = live[BASE:end] == original[BASE:end]
    installed = live[BASE:end] == full
    known = any(live[BASE:BASE + len(img)] == img and live[BASE + len(img):end] == original[BASE + len(img):end]
                for img in previous)
    if not restoring and not stock and not installed and not known:
        raise SystemExit("Unknown current application. Restore the verified original first.")
    if known and not stock and not installed:
        log("Current application is a known earlier build of this mod; upgrading and keeping its pairing journal.")
    if not restoring and stock and live[BOND_BASE:BOND_END] != original[BOND_BASE:BOND_END]:
        raise SystemExit("Reserved bond sectors are not erased. Nothing changed.")
    save_preflash(live)
    expected = bytearray(live)
    expected[BASE:end] = target
    if restoring:
        expected[BOND_BASE:BOND_END] = original[BOND_BASE:BOND_END]
    expected = bytes(expected)
    if live == expected:
        log("Target already present; no writes needed.")
        return
    write_range(ch, live, expected, LEGACY_END, end, end - LEGACY_END, end, log)
    write_range(ch, live, expected, BASE, LEGACY_END, STOCK_END - BASE, end, log)
    if restoring:
        write_range(ch, live, expected, BOND_BASE, BOND_END, BOND_END - BOND_BASE, end, log)
    log("Reading back the full device, including every protected byte.")
    if read_all(ch, log) != expected:
        raise IOError("Full readback mismatch. No restart sent; keep recovery connected for stock restoration.")
    log(f"VERIFIED application SHA256 {sha(target)}; bootloader, bank B and factory data unchanged.")


# ------------------------------------------------------------ commands -------------------------------------------

def main(argv):
    if not argv:
        print(__doc__)
        return 2
    cmd = argv[0]
    if cmd == "build" and len(argv) == 4:
        img = full_image(Path(argv[1]).read_bytes(), load_recipe(argv[2]))
        fd = os.open(argv[3], os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.write(fd, img)
        os.close(fd)
        print(f"Built {len(img)} bytes. SHA256 {sha(img)}")
        return 0
    if cmd == "identify" and len(argv) == 1:
        ch = open_app()
        model, ver = app_identify(ch)
        ch.close()
        print(f"vendor model 0x{model:04x}, firmware {ver // 100}.{ver % 100:02d}")
        return 0 if (model, ver) == (CONTROLLER_ID, 109) else 1
    if cmd == "recovery-check" and len(argv) == 2:
        original = Path(argv[1]).read_bytes()
        ch = open_boot()
        live = read_all(ch, lambda s: print("\r" + s, end="", flush=True))
        print()
        ch.close()
        diff = [i for i in range(SIZE) if live[i] != original[i]]
        if not diff:
            print("MATCH: all 524288 bytes in recovery mode equal the backup.")
            return 0
        print(f"MISMATCH: {len(diff)} bytes differ, first at 0x{diff[0]:x}, last at 0x{diff[-1]:x}")
        return 1
    if cmd == "verify-image" and len(argv) == 2:
        image = Path(argv[1]).read_bytes()
        ch = open_app()
        model, ver = app_identify(ch)
        live = app_read(ch, BASE, len(image))
        ch.close()
        ok = live == image
        print(f"model 0x{model:04x} fw {ver // 100}.{ver % 100:02d}; running application "
              f"{'MATCHES' if ok else 'DIFFERS FROM'} {len(image)}-byte image, SHA256 {sha(live)}")
        return 0 if ok else 1
    if cmd in ("plan", "install", "restore"):
        restoring = cmd == "restore"
        if cmd == "plan" and len(argv) == 4:
            backup_p, image_p, recipe_p, approved = argv[1], argv[2], argv[3], None
        elif cmd == "install" and len(argv) >= 6 and argv[4] == "--approved-sha256" and len(argv) % 2 == 0 \
                and all(a == "--previous-recipe" for a in argv[6::2]):
            backup_p, image_p, recipe_p, approved = argv[1], argv[2], argv[3], argv[5]
            previous_recipes = argv[7::2]
        elif restoring and len(argv) == 5 and argv[3] == "--approved-backup-sha256":
            backup_p, image_p, recipe_p, approved = argv[1], None, argv[2], argv[4]
        else:
            print(__doc__)
            return 2
        recipe = load_recipe(recipe_p)
        original = Path(backup_p).read_bytes()
        check_backup(original)
        previous = [full_image(original, load_recipe(r)) for r in
                    (previous_recipes if cmd == "install" else ())]
        end = recipe["end"]
        target = original[BASE:end] if restoring else Path(image_p).read_bytes()
        if not restoring and target != full_image(original, recipe):
            raise SystemExit("Candidate differs from the patch recipe output.")
        print(f"Operation: {'exact stock restore' if restoring else 'Wireless 301B v1.09 Switch 2 firmware'}")
        print(f"Application SHA256: {sha(target)}")
        print(f"Writes 0x{BASE:05x}..0x{end - 1:05x}" + (" and clears bonds 0x3d000..0x3efff" if restoring else "")
              + ". No bootloader, bank B or factory writes.")
        if cmd == "plan":
            return 0
        if approved.lower() != (sha(original) if restoring else sha(target)):
            raise SystemExit("The approval hash does not match this operation.")
        records = Path(backup_p).resolve().parent / "flash-records"
        records.mkdir(mode=0o700, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        journal = open(records / f"{stamp}.log", "x")

        def log(line):
            print(line, flush=True)
            journal.write(f"{datetime.now(timezone.utc).isoformat()} {line}\n")
            journal.flush()

        def save_preflash(b):
            p = records / f"{stamp}-preflash.bin"
            fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.write(fd, b)
            os.fsync(fd)
            os.close(fd)
            log(f"Saved pre-flash snapshot {p} SHA256 {sha(b)}")

        log(f"BEGIN {cmd} authorized hash {approved}")
        enter_boot_from_app(original, log)
        ch = open_boot()
        write(ch, original, target, restoring, recipe, log, save_preflash, previous)
        log("Verified operation complete; requesting normal restart.")
        ch.xfer(boot_request(7), 0.5)
        ch.close()
        log("DONE.")
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
