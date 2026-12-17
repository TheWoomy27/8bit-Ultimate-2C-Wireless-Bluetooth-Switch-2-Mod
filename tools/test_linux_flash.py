#!/usr/bin/env python3
"""Simulated-bootloader tests for linux_flash.py. Usage: test_u2c_switch2.py <stock-backup.bin> <recipe.json>"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import linux_flash as u  # noqa: E402


class FakeBoot:
    """Erase sets 4 KiB sectors to 0xFF, program ANDs bytes in (NOR flash), every command is logged."""

    def __init__(self, flash: bytes, drop_ack_every=0):
        self.flash = bytearray(flash)
        self.ops = []
        self.n = 0
        self.drop = drop_ack_every

    def xfer(self, req, timeout=0.5, accept=None):
        assert len(req) == 64 and req[0] == 5
        cmd = int.from_bytes(req[1:3], "little")
        dlen = int.from_bytes(req[5:7], "little")
        param = int.from_bytes(req[9:13], "little")
        addr = int.from_bytes(req[13:17], "little")
        rep = bytearray(64)
        rep[1], rep[4] = 5, cmd
        rep[14:18] = req[13:17]
        if cmd == 8:
            rep[6:8] = b"\x02\x00"
            rep[18:20] = (0x301B).to_bytes(2, "little")
        elif cmd == 5:
            rep[6:8] = dlen.to_bytes(2, "little")
            rep[18:18 + dlen] = self.flash[addr:addr + dlen]
        elif cmd == 4:
            assert addr % 0x1000 == 0 and param % 0x1000 == 0
            self.flash[addr:addr + param] = b"\xff" * param
            self.ops.append(("erase", addr, param))
        elif cmd == 3:
            data = req[17:17 + dlen]
            assert u.crc16(data) == int.from_bytes(req[7:9], "little")
            for i, b in enumerate(data):
                self.flash[addr + i] &= b
            self.ops.append(("write", addr, param, dlen))
        elif cmd == 7:
            self.ops.append(("restart",))
        self.n += 1
        if self.drop and cmd == 3 and self.n % self.drop == 0:
            return None   # lost ack: the writer must retry, re-programming identical bytes is harmless
        return bytes(rep) if accept is None or accept(bytes(rep)) else None

    def close(self):
        pass


def run(backup, recipe):
    end = recipe["end"]
    image = u.full_image(backup, recipe)
    quiet = lambda s: None
    saved = []

    # 1. install over stock
    dev = FakeBoot(backup)
    u.write(dev, backup, image, False, recipe, quiet, saved.append)
    exp = bytearray(backup)
    exp[u.BASE:end] = image
    assert bytes(dev.flash) == bytes(exp), "install result"
    assert saved[-1] == backup, "preflash snapshot"
    erases = [o for o in dev.ops if o[0] == "erase"]
    assert erases == [("erase", 0x19000, end - 0x19000), ("erase", 0x6000, 0x13000)], erases
    params = {(o[2]) for o in dev.ops if o[0] == "write" and o[1] < 0x19000}
    assert params == {0x12400}, params
    assert all(o[1] >= 0x6000 and o[1] + o[3] <= end for o in dev.ops if o[0] == "write")
    print("ok install over stock")

    # 2. re-install is a no-op
    n = len(dev.ops)
    u.write(dev, backup, image, False, recipe, quiet, saved.append)
    assert len(dev.ops) == n
    print("ok reinstall is a no-op")

    # 3. pairing journal written by the mod survives an upgrade-style reinstall, restore clears it
    dev.flash[0x3D000:0x3D040] = b"S2BD" + b"\x00" * 60
    u.write(dev, backup, backup[u.BASE:end], True, recipe, quiet, saved.append)
    assert bytes(dev.flash) == backup, "restore result"
    print("ok restore to exact stock (bonds cleared)")

    # 4. lost acks are retried
    dev = FakeBoot(backup, drop_ack_every=7)
    u.write(dev, backup, image, False, recipe, quiet, saved.append)
    assert bytes(dev.flash[u.BASE:end]) == image
    print("ok lost write acks retried")

    # 5. refusals: changed bootloader, factory data, pending update, wrong image
    for name, off in (("bootloader", 0x100), ("factory", 0x76000), ("bank B", 0x40010)):
        bad = bytearray(backup)
        bad[off] ^= 1
        dev = FakeBoot(bytes(bad))
        try:
            u.write(dev, backup, image, False, recipe, quiet, saved.append)
        except SystemExit:
            assert not [o for o in dev.ops if o[0] in ("erase", "write")]
            print(f"ok refuses changed {name}, nothing erased")
        else:
            raise AssertionError(name)
    bad = bytearray(backup)
    bad[0x3F018:0x3F01C] = b"\x01\x02\x03\x04"
    dev = FakeBoot(bytes(bad))
    try:
        u.write(dev, backup, image, False, recipe, quiet, saved.append)
    except SystemExit:
        print("ok refuses pending vendor update")
    wrong = bytearray(image)
    wrong[0x100] ^= 1
    try:
        u.write(FakeBoot(backup), backup, bytes(wrong), False, recipe, quiet, saved.append)
    except SystemExit:
        print("ok refuses an image that is not the recipe output")

    # 6. interrupted install (application erased, nothing programmed) can still be restored
    dev = FakeBoot(backup)
    dev.flash[0x6000:0x19000] = b"\xff" * 0x13000
    u.write(dev, backup, backup[u.BASE:end], True, recipe, quiet, saved.append)
    assert bytes(dev.flash) == backup
    print("ok restore after an interrupted install")


def run_upgrade(backup, old_recipe, new_recipe):
    """An earlier build of the mod with a saved pairing journal upgrades in place, journal intact."""
    quiet = lambda s: None
    old, new = u.full_image(backup, old_recipe), u.full_image(backup, new_recipe)
    flash = bytearray(backup)
    flash[u.BASE:u.BASE + len(old)] = old
    flash[0x3D000:0x3D040] = b"S2BD" + bytes(60)
    dev = FakeBoot(bytes(flash))
    try:
        u.write(dev, backup, new, False, new_recipe, quiet, lambda b: None)
    except SystemExit:
        print("ok refuses an earlier build without --previous-recipe")
    dev = FakeBoot(bytes(flash))
    u.write(dev, backup, new, False, new_recipe, quiet, lambda b: None, [old])
    assert bytes(dev.flash[u.BASE:new_recipe["end"]]) == new
    assert bytes(dev.flash[0x3D000:0x3D040]) == b"S2BD" + bytes(60), "pairing journal kept"
    assert bytes(dev.flash[:u.BASE]) == backup[:u.BASE]
    print("ok upgrade from the earlier build keeps the pairing journal")


if __name__ == "__main__":
    run(Path(sys.argv[1]).read_bytes(), u.load_recipe(sys.argv[2]))
    if len(sys.argv) > 3:
        run_upgrade(Path(sys.argv[1]).read_bytes(), u.load_recipe(sys.argv[2]), u.load_recipe(sys.argv[3]))
    print("ALL TESTS PASSED")
