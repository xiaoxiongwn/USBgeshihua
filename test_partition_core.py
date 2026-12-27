import unittest
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from partition_core import (
    PartitionEntry,
    align_up,
    build_partition_entry,
    build_clean_mbr,
    detect_filesystem,
    parse_mbr,
    plan_second_partition,
    serialize_partition_entry,
    write_entry_to_mbr,
)


class PartitionCoreTests(unittest.TestCase):
    def test_parse_mbr_preserves_first_entry_and_empty_slots(self):
        mbr = bytearray(512)
        mbr[510:512] = b"\x55\xaa"
        first = PartitionEntry(
            boot_flag=0x00,
            start_chs=b"\x00\x01\x01",
            partition_type=0x0E,
            end_chs=b"\x01\x46\x05",
            start_lba=63,
            sector_count=20417,
        )
        mbr[446:462] = serialize_partition_entry(first)

        parsed = parse_mbr(bytes(mbr))

        self.assertTrue(parsed.valid_signature)
        self.assertEqual(parsed.entries[0], first)
        self.assertEqual(parsed.entries[1:], (None, None, None))

    def test_plan_uses_all_sectors_after_first_partition(self):
        first = PartitionEntry(0, b"\0\1\1", 0x0E, b"\1F\5", 63, 20417)

        second = plan_second_partition(first, disk_sector_count=121077761)

        self.assertEqual(second.start_lba, 20480)
        self.assertEqual(second.sector_count, 121077761 - 20480)
        self.assertEqual(second.partition_type, 0x0C)
        self.assertEqual(second.boot_flag, 0x00)

    def test_plan_rejects_disk_that_ends_inside_first_partition(self):
        first = PartitionEntry(0, b"\0\1\1", 0x0E, b"\1F\5", 63, 20417)

        with self.assertRaises(ValueError):
            plan_second_partition(first, disk_sector_count=20480)

    def test_alignment_is_upward_and_idempotent(self):
        self.assertEqual(align_up(20480, 2048), 20480)
        self.assertEqual(align_up(20481, 2048), 22528)

    def test_detect_filesystem_from_boot_sector(self):
        fat32 = bytearray(512)
        fat32[82:90] = b"FAT32   "
        ntfs = bytearray(512)
        ntfs[3:11] = b"NTFS    "
        exfat = bytearray(512)
        exfat[3:11] = b"EXFAT   "

        self.assertEqual(detect_filesystem(bytes(fat32)), "FAT32")
        self.assertEqual(detect_filesystem(bytes(ntfs)), "NTFS")
        self.assertEqual(detect_filesystem(bytes(exfat)), "exFAT")
        self.assertIsNone(detect_filesystem(bytes(512)))

    def test_build_entry_uses_lba_fat32_type_and_does_not_mark_active(self):
        entry = build_partition_entry(start_lba=20480, end_lba=121077760)

        self.assertEqual(entry.boot_flag, 0x00)
        self.assertEqual(entry.partition_type, 0x0C)
        self.assertEqual(entry.start_lba, 20480)
        self.assertEqual(entry.sector_count, 121077761 - 20480)

    def test_build_entry_can_use_a_detected_existing_filesystem_type(self):
        entry = build_partition_entry(
            start_lba=20480, end_lba=121077760, partition_type=0x07
        )

        self.assertEqual(entry.partition_type, 0x07)

    def test_write_entry_changes_only_the_requested_mbr_slot(self):
        original = bytearray((index % 256 for index in range(512)))
        original[510:512] = b"\x55\xaa"
        entry = build_partition_entry(start_lba=20480, end_lba=30000)

        updated = write_entry_to_mbr(bytes(original), slot=1, entry=entry)

        self.assertEqual(updated[:446], bytes(original[:446]))
        self.assertEqual(updated[446:462], bytes(original[446:462]))
        self.assertEqual(updated[478:510], bytes(original[478:510]))
        self.assertEqual(updated[510:512], b"\x55\xaa")

    def test_build_clean_mbr_replaces_all_four_entries_but_preserves_boot_code(self):
        original = bytearray((index % 256 for index in range(512)))
        first = build_partition_entry(63, 20479, partition_type=0x0E)
        second = build_partition_entry(20480, 500000, partition_type=0x0C)

        updated = build_clean_mbr(bytes(original), first, second)

        self.assertEqual(updated[:440], bytes(original[:440]))
        self.assertEqual(updated[440:446], bytes(original[440:446]))
        self.assertEqual(updated[446 + 32:510], b"\0" * 32)
        self.assertEqual(updated[510:512], b"\x55\xaa")
        self.assertEqual(parse_mbr(updated).entries[0], first)
        self.assertEqual(parse_mbr(updated).entries[1], second)


if __name__ == "__main__":
    unittest.main()
