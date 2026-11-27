from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import install_frs_gmrs as installer


class Radio:
    def __init__(self):
        self.table = bytearray(b"\xff" * installer.VFO_ADDR)
        self.vfo = bytes([1]) * 64
        self.settings = bytes([1]) * installer.SETTINGS_BYTES
        self.erased = set()

    def send(self, cmd, address, payload):
        if cmd == installer.CMD_READ_FLASH_RAW:
            start = address * installer.RAW_CHUNK
            data = self.table[start:start + installer.RAW_CHUNK]
            if start >= installer.CAL_ADDR:
                data = bytes(installer.RAW_CHUNK)
        elif cmd == installer.CMD_READ:
            data = self.vfo if address == installer.VFO_ADDR else self.settings
        else:
            data = b""
            if address == installer.VFO_ADDR:
                self.vfo = bytes(payload)
            elif address == installer.SETTINGS_ADDR:
                self.settings = bytes(payload)
            else:
                sector = address // installer.SECTOR_BYTES
                if sector not in self.erased:
                    start = sector * installer.SECTOR_BYTES
                    self.table[start:start + installer.SECTOR_BYTES] = b"\xff" * installer.SECTOR_BYTES
                    self.erased.add(sector)
                self.table[address:address + len(payload)] = payload
        return cmd, address, bytes(data)

    def record(self, slot):
        offset = (slot - 1) * installer.CHANNEL_BYTES
        return self.table[offset:offset + installer.CHANNEL_BYTES]


class InstallerTests(unittest.TestCase):
    def test_receive_presets_cover_the_firmware_menu_slots(self):
        radio = Radio()
        neighbor = installer.preset_record("PERSONAL", 446_000_000, True)
        radio.table[300 * 32:301 * 32] = neighbor
        with TemporaryDirectory() as path:
            backup = Path(path) / "backup"
            installer.install(radio, backup)
            self.assertEqual((backup / "channels.bin").read_bytes()[300 * 32:301 * 32], neighbor)
            self.assertEqual(radio.record(301), neighbor)
            self.assertEqual(radio.erased, {2})
            for number in range(305, 343):
                self.assertNotEqual(radio.record(number), installer.EMPTY)
                self.assertEqual(radio.record(number)[4:8], installer.NO_TX)
            self.assertEqual(radio.record(305)[:4], bytes.fromhex("50 62 25 46"))
            self.assertEqual(radio.record(312)[:4], bytes.fromhex("50 62 75 46"))
            self.assertEqual(radio.record(342)[:4], bytes.fromhex("00 25 77 46"))
            self.assertEqual(radio.settings[3], 1)
            self.assertEqual(installer.plan_channels(radio.table, False), radio.table)

    def test_conflict_is_refused_before_erase(self):
        radio = Radio()
        radio.table[304 * 32] = 0x12
        with TemporaryDirectory() as path:
            backup = Path(path) / "backup"
            with self.assertRaisesRegex(ValueError, "Memory 305"):
                installer.install(radio, backup)
            self.assertFalse(backup.exists())
            self.assertFalse(radio.erased)

    def test_bench_changes_power_and_preserves_other_memories(self):
        radio = Radio()
        rx_only = installer.preset_record("WEATHER", 162_550_000, True)
        tx = installer.preset_record("EXISTING", 446_000_000, False)
        tx[4:8] = installer.bcd(446_000_000)
        radio.table[:64] = rx_only + tx
        with TemporaryDirectory() as path:
            installer.install(radio, Path(path) / "backup", bench=True)
        self.assertEqual(radio.record(1), rx_only)
        tx[14] = installer.POWER_MID
        self.assertEqual(radio.record(2), tx)
        self.assertEqual(radio.record(327)[4:8], installer.bcd(467_550_000))
        self.assertEqual(radio.record(342)[4:8], installer.bcd(467_725_000))
        self.assertEqual(radio.record(342)[14], installer.POWER_MID)
        self.assertEqual((radio.vfo[16], radio.vfo[48]), (installer.POWER_MID,) * 2)
        self.assertEqual((radio.settings[3], radio.settings[29]), (0, 1))


if __name__ == "__main__":
    unittest.main()
