"""FAT12 metadata generation for the fixed 10 MB first partition."""

from __future__ import annotations

from dataclasses import dataclass
import math
import struct

SECTOR_SIZE = 512


@dataclass(frozen=True)
class Fat12Layout:
    start_lba: int
    total_sectors: int
    bytes_per_sector: int
    sectors_per_cluster: int
    reserved_sectors: int
    fat_count: int
    root_entries: int
    sectors_per_fat: int
    media: int = 0xF8

    @property
    def root_dir_sectors(self) -> int:
        return math.ceil(self.root_entries * 32 / self.bytes_per_sector)

    @property
    def root_dir_start_sector(self) -> int:
        """First sector of the fixed FAT12 root directory.

        The root directory sits between the FATs and the data area, so its
        start is reserved + fat_count * sectors_per_fat -- NOT
        data_start_sector, which already includes the root directory itself.
        Using data_start_sector here zeroes the first data clusters instead
        and leaves the real root directory full of old entries.
        """
        return self.reserved_sectors + self.fat_count * self.sectors_per_fat

    @property
    def data_start_sector(self) -> int:
        return self.root_dir_start_sector + self.root_dir_sectors

    @property
    def cluster_count(self) -> int:
        data_sectors = self.total_sectors - self.data_start_sector
        return data_sectors // self.sectors_per_cluster

    @property
    def hidden_sectors(self) -> int:
        return self.start_lba


def compute_fat12_layout(start_lba: int, sector_count: int) -> Fat12Layout:
    """Return the FAT12 layout used by the supplied 10 MB DiskGenius backup."""
    layout = Fat12Layout(
        start_lba=start_lba,
        total_sectors=sector_count,
        bytes_per_sector=SECTOR_SIZE,
        sectors_per_cluster=8,
        reserved_sectors=8,
        fat_count=2,
        root_entries=512,
        sectors_per_fat=8,
    )
    if start_lba < 0 or sector_count <= 0:
        raise ValueError("FAT12 partition boundaries are invalid")
    if sector_count > 0xFFFF:
        raise ValueError("this FAT12 layout uses the 16-bit total-sector field")
    if layout.cluster_count < 1 or layout.cluster_count >= 4085:
        raise ValueError("partition does not fit the intended FAT12 layout")
    return layout


def make_boot_sector(layout: Fat12Layout, volume_id: int) -> bytes:
    if not 0 <= volume_id <= 0xFFFFFFFF:
        raise ValueError("volume ID must fit in four bytes")
    sector = bytearray(SECTOR_SIZE)
    sector[0:3] = b"\xEB\x3C\x90"
    sector[3:11] = b"MSDOS5.0"
    struct.pack_into("<H", sector, 11, layout.bytes_per_sector)
    sector[13] = layout.sectors_per_cluster
    struct.pack_into("<H", sector, 14, layout.reserved_sectors)
    sector[16] = layout.fat_count
    struct.pack_into("<H", sector, 17, layout.root_entries)
    struct.pack_into("<H", sector, 19, layout.total_sectors)
    sector[21] = layout.media
    struct.pack_into("<H", sector, 22, layout.sectors_per_fat)
    struct.pack_into("<H", sector, 24, 63)
    struct.pack_into("<H", sector, 26, 255)
    struct.pack_into("<I", sector, 28, layout.hidden_sectors)
    struct.pack_into("<I", sector, 32, 0)
    sector[36] = 0x80
    sector[38] = 0x29
    struct.pack_into("<I", sector, 39, volume_id)
    sector[43:54] = b"NO NAME    "
    sector[54:62] = b"FAT12   "
    sector[510:512] = b"\x55\xAA"
    return bytes(sector)


def make_initial_fat_sector(layout: Fat12Layout | None = None) -> bytes:
    sector = bytearray(SECTOR_SIZE)
    # FAT12 entries 0 and 1 are packed into the first three bytes.
    media = layout.media if layout is not None else 0xF8
    sector[0:3] = bytes((media, 0xFF, 0xFF))
    return bytes(sector)
