"""Populate the UV-5RM custom firmware's FRS and GMRS channel menus."""
from __future__ import annotations

import argparse
from hashlib import sha256
from pathlib import Path
import sys

TOOLS = Path(__file__).resolve().parents[1] / "firmware-source" / "tools"
sys.path.insert(0, str(TOOLS))
from cps_proto import CMD_READ, CMD_READ_FLASH_RAW, CMD_WRITE, CpsError, CpsSession


CHANNEL_BYTES = 32
CHANNEL_COUNT = 1000
TABLE_BYTES = CHANNEL_COUNT * CHANNEL_BYTES
SECTOR_BYTES = 4096
RAW_CHUNK = 64
VFO_ADDR = 0x8000
SETTINGS_ADDR = 0x9000
CAL_ADDR, CAL_BYTES = 0xF000, 768
SETTINGS_BYTES = 168
EMPTY = b"\xff" * CHANNEL_BYTES
NO_TX = b"\xff" * 4
POWER_LOW, POWER_MID = 1, 2


def frequencies():
    """Yield the printed slot, label, RX Hz, bench TX Hz, and narrow FM flag."""
    for channel in range(1, 23):
        if channel <= 7:
            hz = 462_562_500 + (channel - 1) * 25_000
        elif channel <= 14:
            hz = 467_562_500 + (channel - 8) * 25_000
        else:
            hz = 462_550_000 + (channel - 15) * 25_000
        yield 304 + channel, f"FRS {channel:02}", hz, hz, channel <= 14

    for index in range(8):
        output = 462_550_000 + index * 25_000
        yield 327 + index, f"GMRS RPT {15 + index}", output, output + 5_000_000, False
        input_hz = output + 5_000_000
        yield 335 + index, f"GMRS IN {15 + index}", input_hz, input_hz, False


def bcd(hz):
    digits = f"{hz // 10:08d}"
    return bytes(int(digits[i:i + 2], 16) for i in (6, 4, 2, 0))


def preset_record(name, rx, narrow):
    record = bytearray(EMPTY)
    record[:4] = bcd(rx)
    record[8:12] = bytes(4)  # No tone required to receive.
    record[12:16] = bytes((0x1F, 0, POWER_LOW, 0x04 | (0x40 if narrow else 0)))
    record[20:] = name.encode("ascii").ljust(12, b"\xff")
    return record


def plan_channels(current, bench):
    if len(current) != VFO_ADDR:
        raise ValueError("Unexpected flash channel-table length")
    target = bytearray(current)
    for slot, name, rx, tx, narrow in frequencies():
        start = (slot - 1) * CHANNEL_BYTES
        stop = start + CHANNEL_BYTES
        existing = current[start:stop]
        preset = preset_record(name, rx, narrow)
        if existing == EMPTY:
            record = preset
        elif existing[:4] == preset[:4] and existing[20:] == preset[20:]:
            record = bytearray(existing)
        else:
            raise ValueError(f"Memory {slot} is occupied by another channel. No writes attempted.")
        if bench and record[4:8] == NO_TX:
            record[4:8] = bcd(tx)
        target[start:stop] = record

    if bench:
        for start in range(0, TABLE_BYTES, CHANNEL_BYTES):
            tx = target[start + 4:start + 8]
            if tx != NO_TX and any(tx) and all(b >> 4 <= 9 and (b & 15) <= 9 for b in tx):
                target[start + 14] = POWER_MID
    return bytes(target)


def request(session, cmd, address, response_length, payload=b""):
    got_cmd, got_address, data = session.send(cmd, address, payload)
    if (got_cmd, got_address, len(data)) != (cmd, address, response_length):
        raise CpsError(f"Unexpected reply to command {cmd:#x} at {address:#x}")
    return data


def read_raw(session, start, length):
    return b"".join(
        request(session, CMD_READ_FLASH_RAW, offset // RAW_CHUNK, RAW_CHUNK)
        for offset in range(start, start + length, RAW_CHUNK)
    )


def install(session, backup, bench=False, expected_calibration=None):
    settings = request(session, CMD_READ, SETTINGS_ADDR, SETTINGS_BYTES)
    current = read_raw(session, 0, VFO_ADDR)
    target = plan_channels(current, bench)
    sectors = [
        start for start in range(0, VFO_ADDR, SECTOR_BYTES)
        if current[start:start + SECTOR_BYTES] != target[start:start + SECTOR_BYTES]
    ]
    if sectors and sectors[-1] + SECTOR_BYTES > TABLE_BYTES:
        if any(b != 0xFF for b in current[TABLE_BYTES:]):
            raise ValueError("Data beyond the last writable channel would be erased")

    if bench:
        calibration = read_raw(session, CAL_ADDR, CAL_BYTES)
        if expected_calibration and sha256(calibration).hexdigest() != expected_calibration:
            raise ValueError("Connected radio does not match the expected calibration")
        vfo = request(session, CMD_READ, VFO_ADDR, 64)
        for start in (0, CHANNEL_BYTES):
            freq_digits = vfo[start:start + 8]
            if not any(freq_digits) or any(b > 9 for b in freq_digits):
                raise ValueError("Both VFOs must have saved frequencies before applying bench power")
        bench_vfo = bytearray(vfo)
        bench_vfo[16] = bench_vfo[48] = POWER_MID
        bench_settings = bytearray(settings)
        bench_settings[3] = 0  # TXINH

    backup.mkdir(parents=True, exist_ok=False)
    (backup / "channels.bin").write_bytes(current[:TABLE_BYTES])
    if bench:
        (backup / "vfo.bin").write_bytes(vfo)
        (backup / "settings.bin").write_bytes(settings)
    print(f"Backed up current data to {backup}. Rewriting {len(sectors)} channel sector(s).", flush=True)

    for start in sectors:
        stop = min(start + SECTOR_BYTES, TABLE_BYTES)
        # First write erases the sector, so replay all its occupied records.
        populated = [
            offset for offset in range(start, stop, CHANNEL_BYTES)
            if target[offset:offset + CHANNEL_BYTES] != EMPTY
        ]
        for offset in populated or [start]:
            request(session, CMD_WRITE, offset, 0, target[offset:offset + CHANNEL_BYTES])

    if read_raw(session, 0, VFO_ADDR) != target:
        raise CpsError(f"Channel readback differs from the plan. Backup: {backup}")

    if bench:
        if vfo != bench_vfo:
            request(session, CMD_WRITE, VFO_ADDR, 0, bench_vfo)
        if request(session, CMD_READ, VFO_ADDR, 64) != bench_vfo:
            raise CpsError(f"VFO readback differs from the plan. Backup: {backup}")
        # Enable TX last, after verifying all changed power settings.
        if settings != bench_settings:
            request(session, CMD_WRITE, SETTINGS_ADDR, 0, bench_settings)
        if request(session, CMD_READ, SETTINGS_ADDR, SETTINGS_BYTES) != bench_settings:
            raise CpsError(f"Settings readback differs from the plan. Backup: {backup}")
        if read_raw(session, CAL_ADDR, CAL_BYTES) != calibration:
            raise CpsError("Calibration readback differs from the original")
        print("Verified Mid on transmit-capable memories and both VFOs, and TXINH off.")

    print("Verified FRS/GMRS presets and the full channel table.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("port")
    parser.add_argument("--backup", required=True, type=Path, help="New backup directory")
    parser.add_argument("--shielded-bench-mid", action="store_true",
                        help="Enable bench TX on the presets and choose Mid on both VFOs and TX-capable memories")
    parser.add_argument("--expect-calibration", help="Optional SHA-256 of the connected radio's calibration")
    args = parser.parse_args()
    if args.backup.exists():
        parser.error("Backup directory already exists")
    if args.expect_calibration and not args.shielded_bench_mid:
        parser.error("--expect-calibration requires --shielded-bench-mid")
    try:
        with CpsSession(args.port) as session:
            install(session, args.backup, args.shielded_bench_mid, args.expect_calibration)
    except (ValueError, CpsError, OSError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
