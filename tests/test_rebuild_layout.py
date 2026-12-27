import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fat12 import compute_fat12_layout, make_boot_sector, make_initial_fat_sector
from partition_core import plan_clean_layout


class Fat12LayoutTests(unittest.TestCase):
    def test_clean_layout_matches_the_uploaded_10mb_partition_geometry(self):
        layout = compute_fat12_layout(start_lba=63, sector_count=20417)

        self.assertEqual(layout.bytes_per_sector, 512)
        self.assertEqual(layout.sectors_per_cluster, 8)
        self.assertEqual(layout.reserved_sectors, 8)
        self.assertEqual(layout.fat_count, 2)
        self.assertEqual(layout.root_entries, 512)
        self.assertEqual(layout.sectors_per_fat, 8)
        self.assertEqual(layout.hidden_sectors, 63)
        self.assertEqual(layout.data_start_sector, 56)
        self.assertEqual(layout.cluster_count, 2545)

    def test_boot_sector_contains_fat12_bpb_and_signature(self):
        layout = compute_fat12_layout(start_lba=63, sector_count=20417)
        boot = make_boot_sector(layout, volume_id=0x0C33707F)

        self.assertEqual(len(boot), 512)
        self.assertEqual(boot[3:11], b"MSDOS5.0")
        self.assertEqual(boot[54:62], b"FAT12   ")
        self.assertEqual(boot[510:512], b"\x55\xaa")

    def test_initial_fat_marks_media_and_reserved_clusters(self):
        fat = make_initial_fat_sector()

        self.assertEqual(fat[:3], b"\xf8\xff\xff")
        self.assertEqual(fat[3:], b"\0" * (512 - 3))

    def test_clean_layout_has_a_20480_lba_boundary(self):
        first, second = plan_clean_layout(disk_sector_count=121077761)

        self.assertEqual(first.start_lba, 63)
        self.assertEqual(first.sector_count, 20417)
        self.assertEqual(second.start_lba, 20480)
        self.assertEqual(second.end_lba, 121077760)
        self.assertEqual(first.partition_type, 0x0E)
        self.assertEqual(second.partition_type, 0x0C)

    def test_clean_layout_rejects_a_disk_without_enough_fat32_space(self):
        with self.assertRaises(ValueError):
            plan_clean_layout(disk_sector_count=60000)


if __name__ == "__main__":
    unittest.main()
