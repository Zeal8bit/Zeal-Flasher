"""Run with python3 tests/check_flash.py FIXTURES [BUILD_DIR].

FIXTURES contains v0.8.0 os_with_romdisk.img, the Dec 28 tf-16mib.img,
shorttf.img (declared 16 KiB), zshell.rom and the zeal-headless input
script typing t:/sys/flasher t:/sys/zshell.rom. Only copies are mounted.
Requires zeal-headless with JSONL and matching SDCC flasher.bin/.map.
"""
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import zlib

fixtures = Path(sys.argv[1])
build = Path(sys.argv[2] if len(sys.argv) > 2 else "build")
binary = (build / "flasher.bin").read_bytes()
symbols = (build / "flasher.map").read_text()
stock = (fixtures / "os_with_romdisk.img").read_bytes()
image = (fixtures / "zshell.rom").read_bytes()
keys = (fixtures / "input").read_text().split("tap ENTER")[0]
assert len(image) == 50381 and zlib.crc32(image) == 0x2C289A68
assert zlib.crc32(image[:16384]) == 0x246A9987


def symbol(name):
    return int(re.search(r"([0-9A-F]{8})\s+_" + name + r"\s", symbols)[1], 16)


def prepare(directory, short, size):
    tf = bytearray((fixtures / ("shorttf.img" if short else "tf-16mib.img")).read_bytes())
    # This ZealFS v2 fixture reserves two contiguous 4 KiB blocks for flasher.
    entry = tf.index(b"\x80flasher\0")
    start = 512 + 4096 * int.from_bytes(tf[entry+17:entry+19], "little")
    assert start == 0x22F200 and len(binary) <= 8192
    tf[entry+19:entry+23] = len(binary).to_bytes(4, "little")
    tf[start:start+len(binary)] = binary
    if size is not None:
        offset = tf.index(b"\x80zshell.rom\0") + 19
        tf[offset:offset+4] = size.to_bytes(4, "little")
    (directory / "tf").write_bytes(tf)
    (directory / "rom").write_bytes(stock)


def exercise(proc, case, address, success):
    def cmd(line):
        print(line, file=proc.stdin, flush=True)
        reply = json.loads(proc.stdout.readline())
        assert reply["ok"], reply
        return reply["data"]

    def until(pc):
        stop = cmd(f"until {pc} 90000000")
        assert stop["reason"] == "target", stop

    for line in keys.splitlines():
        cmd(line)
    if address:
        for key in ["SPACE", *address.upper()]:
            cmd(f"tap {key}")
            cmd("run 350000")
    cmd("tap ENTER")
    cmd("run 350000")

    if case in ("partial", "eof"):
        until(symbol("read"))
        regs = cmd("regs")
        assert regs["de"] == 0x8000
        count = cmd(f"r16 {regs['sp'] + 2}")
        assert cmd(f"r16 {count}") == 16384
        if case == "partial":
            # Limit the OS request without changing the flasher's expected size.
            cmd(f"wb {count} 17 0")
            cmd("s")
            until(symbol("read"))
            assert cmd("regs")["de"] == 0x8011
        else:
            until(cmd(f"r16 {regs['sp']}"))
            cmd(f"wb {count} 0 0")
            until(symbol("pfree"))
    if case == "allocation":
        until(symbol("palloc"))
        cmd("s")
        until(symbol("palloc"))
        # Make the second allocator call return an error (ld a,1 / ret).
        cmd(f"wb {symbol('palloc')} 62 1 201")
        until(symbol("pfree"))
    if case in ("erase", "timeout", "mismatch"):
        if case == "erase":
            until(symbol("nor_flash_erase_chip"))
            cmd(f"wb {symbol('nor_flash_erase_chip')} 201")  # ret
        elif case == "timeout":
            until(symbol("nor_flash_write_byte"))
            # Drop the actual store (ld (de),a) in the RAM-resident flasher.
            store = binary.index(bytes.fromhex("12 eb 06 00 be"),
                                 symbol("nor_flash_write_byte") - 0x4000)
            cmd(f"wb {0x4000 + store} 0")
        else:
            until(symbol("nor_flash_verify"))
            cmd("wb 32768 0")  # corrupt staging after all programming
        until(0x4000 + binary.index(bytes.fromhex("76 18 fd")))  # halt loop
    elif success:
        until(symbol("nor_flash_verify"))
        until(symbol("sleep_ms"))
        assert cmd("regs")["hl"] == 2000  # success reboot delay
    else:
        cmd("run 25000000")
    cmd("quit")


def check(case, address="", size=None, success=False, short=False):
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        prepare(directory, short, size)
        with (directory / "log").open("w") as log, subprocess.Popen(
            ["zeal-headless", "--isolated", "--format=jsonl", "--rom", "rom", "--tf", "tf"],
            cwd=tmp, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log, text=True
        ) as proc:
            try:
                exercise(proc, case, address, success)
                assert proc.wait(timeout=10) == 0
            finally:
                if proc.poll() is None:
                    proc.kill()
        rom = (directory / "rom").read_bytes()
        if success:
            expected = image[:16384] if short else image
            start = int(address or "0", 0)
            assert rom[:start] == b"\xff" * start
            assert rom[start:start+len(expected)] == expected
            assert rom[start+len(expected):].strip(b"\xff") == b""
        elif case not in ("timeout", "mismatch"):
            assert rom == stock
            assert "Erasing chip" not in (directory / "log").read_text()
        print("PASS", case, flush=True)


check("full", success=True)
check("partial", success=True)
check("declared-short", short=True, success=True)
check("last-bank", "0x3c000", short=True, success=True)
check("empty", size=0)
check("oversize", size=262145)
check("cross-end", "0x3c000")
check("past-end", "0x40000")
check("misaligned", "1")
check("malformed", "0xZZ")
check("overflow", "4294967296")
for fault in ("eof", "allocation", "erase", "timeout", "mismatch"):
    check(fault)
