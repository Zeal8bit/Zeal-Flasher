"""Run from the project root with: zde exec python3 tests/check_flash.py

ZDE needs zdt, JSONL-capable zeal-headless, a HostFS-enabled latest.img
and /sys/{flasher,zeal8bit.rom,zshell.rom} on tf.img. Run the local build
from H:/flasher.bin. The installed media are read-only inputs.
"""
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import zlib

TF = Path("/mnt/tf.img")
KERNEL = Path("/mnt/roms/latest.img")
ROMS = ("zeal8bit.rom", "zshell.rom")
PAGE = 16384


def zdt(*args):
    result = subprocess.run(["zdt", *args], capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip() or "zdt failed")
    return result.stdout


def preflight(tf):
    required = ("flasher", *ROMS)
    if not tf.is_file():
        raise SystemExit(f"Missing ZDE TF image: {tf}")
    try:
        entries = json.loads(zdt("-i", tf, "--json", "ls", "/sys"))["data"]
    except RuntimeError as error:
        paths = ", ".join(f"t:/sys/{name}" for name in required)
        raise SystemExit(f"Cannot check {tf} for {paths}: {error}") from error
    files = {e["name"] for e in entries if not e["directory"] and e["size"] > 0}
    missing = [f"t:/sys/{name}" for name in required if name not in files]
    if missing:
        raise SystemExit(f"{tf} needs nonempty files: " + ", ".join(missing))


def prepare(work):
    # Use the current source even if the bundled flasher or local build is old.
    build = work / "build"
    subprocess.run(["cmake", "-S", Path(__file__).resolve().parents[1], "-B", build],
                   check=True)
    subprocess.run(["cmake", "--build", build], check=True)
    # The emulator can write back to mounted media. Share one disposable
    # TF snapshot and export reference bytes for independent comparisons.
    shutil.copyfile(TF, work / "tf")
    for name in ROMS:
        zdt("-i", work / "tf", "export", f"/sys/{name}", work)
        data = (work / name).read_bytes()
        print(f"{name}: {len(data)} bytes, CRC32 {zlib.crc32(data):08X}", flush=True)


def exercise(proc, case, command, binary, symbols, success):
    def symbol(name):
        return int(re.search(r"([0-9A-F]{8})\s+_" + name + r"\s", symbols)[1], 16)

    def cmd(line):
        print(line, file=proc.stdin, flush=True)
        reply = json.loads(proc.stdout.readline())
        assert reply["ok"], reply
        return reply["data"]

    def until(pc):
        stop = cmd(f"until {pc} 90000000")
        assert stop["reason"] == "target", stop

    cmd("run 20000000")
    keys = {"/": "SLASH", ".": "PERIOD", " ": "SPACE", ":": "SEMICOLON"}
    for char in command.upper():
        if char == ":":
            cmd("press SHIFT")
            cmd("run 150000")
        cmd(f"tap {keys.get(char, char)}")
        cmd("run 350000")
        if char == ":":
            cmd("release SHIFT")
            cmd("run 150000")
    cmd("tap ENTER")
    # HostFS can load the program in less than one keyboard delay.
    entry = symbol("main")
    until(entry)
    offset = entry - 0x4000
    signature = " ".join(map(str, binary[offset:offset + 8]))
    cmd(f"expect mem {entry} {signature}")

    if case in ("partial", "eof"):
        until(symbol("read"))
        regs = cmd("regs")
        assert regs["de"] == 0x8000
        count = cmd(f"r16 {regs['sp'] + 2}")
        assert cmd(f"r16 {count}") == PAGE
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
            # Flip a bit in staging after programming, whatever the input byte.
            first = cmd("r16 32768") & 0xff
            cmd(f"wb 32768 {first ^ 1}")
        until(0x4000 + binary.index(bytes.fromhex("76 18 fd")))  # halt loop
    elif success:
        until(symbol("nor_flash_verify"))
        until(symbol("sleep_ms"))
        assert cmd("regs")["hl"] == 2000  # success reboot delay
    else:
        cmd("run 25000000")
    cmd("quit")


def check(work, case, address="", name="zshell.rom", data=None, success=False):
    with tempfile.TemporaryDirectory(dir=work) as tmp:
        directory = Path(tmp)
        shutil.copyfile(KERNEL, directory / "rom")
        source = f"t:/sys/{name}"
        if data is not None:
            (work / "build/test.rom").write_bytes(data)
            source = "h:/test.rom"
        command = f"h:/flasher.bin {source} {address}".rstrip()
        binary = (work / "build/flasher.bin").read_bytes()
        symbols = (work / "build/flasher.map").read_text()
        with (directory / "log").open("w") as log, subprocess.Popen(
            ["zeal-headless", "--isolated", "--format=jsonl", "--rom", "rom",
             "--tf", work / "tf", "--hostfs", work / "build"],
            cwd=tmp, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log, text=True
        ) as proc:
            try:
                exercise(proc, case, command, binary, symbols, success)
                assert proc.wait(timeout=10) == 0
            finally:
                if proc.poll() is None:
                    proc.kill()
        rom = (directory / "rom").read_bytes()
        if success:
            expected = data if data is not None else (work / name).read_bytes()
            start = int(address or "0", 0)
            assert rom[:start] == b"\xff" * start
            assert rom[start:start+len(expected)] == expected
            assert rom[start+len(expected):].strip(b"\xff") == b""
        elif case not in ("timeout", "mismatch"):
            assert rom == KERNEL.read_bytes()
            assert "Erasing chip" not in (directory / "log").read_text()
        print("PASS", case, flush=True)


def main():
    if not __debug__:
        raise SystemExit("Run without -O to enable regression assertions")
    preflight(TF)
    if not KERNEL.is_file():
        raise SystemExit(f"Missing ZDE boot ROM: {KERNEL}")
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        prepare(work)
        short = (work / "zshell.rom").read_bytes()[:PAGE]
        for name in ROMS:
            check(work, name, name=name, success=True)
        check(work, "partial", success=True)
        check(work, "declared-short", data=short, success=True)
        check(work, "last-bank", "0x3c000", data=short, success=True)
        check(work, "empty", data=b"")
        check(work, "oversize", data=bytes(262145))
        check(work, "cross-end", "0x3c000")
        check(work, "past-end", "0x40000")
        check(work, "misaligned", "1")
        check(work, "malformed", "0xZZ")
        check(work, "overflow", "4294967296")
        for fault in ("eof", "allocation", "erase", "timeout", "mismatch"):
            check(work, fault)


if __name__ == "__main__":
    main()
