import unittest
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fat32 import compute_fat32_layout, make_boot_sector, make_fsinfo_sector


class Fat32LayoutTests(unittest.TestCase):
    def test_layout_has_valid_fat32_cluster_count_and_backup_metadata(self):
        layout = compute_fat32_layout(start_lba=20480, sector_count=121077761 - 20480)

        self.assertGreaterEqual(layout.cluster_count, 65525)
        self.assertEqual(layout.reserved_sectors, 32)
        self.assertEqual(layout.fat_count, 2)
        self.assertEqual(layout.fsinfo_sector, 1)
        self.assertEqual(layout.backup_boot_sector, 6)
        self.assertEqual(layout.root_cluster, 2)

    def test_boot_sector_contains_fat32_bpb_and_signature(self):
        layout = compute_fat32_layout(start_lba=20480, sector_count=121077761 - 20480)
        boot = make_boot_sector(layout, volume_id=0x12345678)

        self.assertEqual(len(boot), 512)
        self.assertEqual(boot[3:11], b"MSWIN4.1")
        self.assertEqual(boot[82:90], b"FAT32   ")
        self.assertEqual(boot[67:71], b"xV4\x12")
        self.assertEqual(boot[510:512], b"\x55\xaa")

    def test_fsinfo_has_signatures(self):
        layout = compute_fat32_layout(start_lba=20480, sector_count=121077761 - 20480)
        fsinfo = make_fsinfo_sector(layout)

        self.assertEqual(fsinfo[0:4], b"RRaA")
        self.assertEqual(fsinfo[484:488], b"rrAa")
        self.assertEqual(fsinfo[510:512], b"\x55\xaa")

    def test_layout_rejects_too_small_partition(self):
        with self.assertRaises(ValueError):
            compute_fat32_layout(start_lba=20480, sector_count=60000)


if __name__ == "__main__":
    unittest.main()
