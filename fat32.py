"""FAT32 metadata generation for the explicitly destructive format option."""

from __future__ import annotations

from dataclasses import dataclass
import math
import struct

SECTOR_SIZE = 512
FAT32_MAX_SECTORS = 0xFFFFFFFF


@dataclass(frozen=True)
class Fat32Layout:
    start_lba: int
    total_sectors: int
    sectors_per_cluster: int
    reserved_sectors: int
    fat_count: int
    sectors_per_fat: int
    cluster_count: int
    root_cluster: int = 2
    fsinfo_sector: int = 1
    backup_boot_sector: int = 6

    @property
    def data_start_sector(self) -> int:
        return self.reserved_sectors + self.fat_count * self.sectors_per_fat


def _cluster_size_for_partition(total_sectors: int) -> int:
    size_bytes = total_sectors * SECTOR_SIZE
    size_mib = size_bytes / (1024 * 1024)
    if size_mib < 260:
        return 1
    if size_mib < 8192:
        return 8
    if size_mib < 16384:
        return 16
    if size_mib < 32768:
        return 32
    return 64


def compute_fat32_layout(start_lba: int, sector_count: int) -> Fat32Layout:
    if start_lba < 0 or sector_count <= 0:
        raise ValueError("FAT32 partition boundaries are invalid")
    if sector_count > FAT32_MAX_SECTORS:
        raise ValueError("FAT32 BPB cannot represent this partition")

    sectors_per_cluster = _cluster_size_for_partition(sector_count)
    reserved_sectors = 32
    fat_count = 2
    sectors_per_fat = 1

    for _ in range(32):
        data_sectors = sector_count - reserved_sectors - fat_count * sectors_per_fat
        if data_sectors <= 0:
            raise ValueError("partition is too small for FAT32 metadata")
        cluster_count = data_sectors // sectors_per_cluster
        needed_fat_sectors = math.ceil((cluster_count + 2) * 4 / SECTOR_SIZE)
        if needed_fat_sectors == sectors_per_fat:
            break
        sectors_per_fat = needed_fat_sectors
    else:
        raise ValueError("could not converge on a FAT32 layout")

    data_sectors = sector_count - reserved_sectors - fat_count * sectors_per_fat
    cluster_count = data_sectors // sectors_per_cluster
    if cluster_count < 65525:
        raise ValueError("partition is too small for a valid FAT32 volume")
    if cluster_count > 0x0FFFFFF5:
        raise ValueError("partition has too many FAT32 clusters")

    return Fat32Layout(
        start_lba=start_lba,
        total_sectors=sector_count,
        sectors_per_cluster=sectors_per_cluster,
        reserved_sectors=reserved_sectors,
        fat_count=fat_count,
        sectors_per_fat=sectors_per_fat,
        cluster_count=cluster_count,
    )


def make_boot_sector(layout: Fat32Layout, volume_id: int) -> bytes:
    if not 0 <= volume_id <= 0xFFFFFFFF:
        raise ValueError("volume ID must fit in four bytes")
    sector = bytearray(SECTOR_SIZE)
    sector[0:3] = b"\xEB\x58\x90"
    sector[3:11] = b"MSWIN4.1"
    struct.pack_into("<H", sector, 11, SECTOR_SIZE)
    sector[13] = layout.sectors_per_cluster
    struct.pack_into("<H", sector, 14, layout.reserved_sectors)
    sector[16] = layout.fat_count
    struct.pack_into("<H", sector, 17, 0)
    struct.pack_into("<H", sector, 19, 0)
    sector[21] = 0xF8
    struct.pack_into("<H", sector, 22, 0)
    struct.pack_into("<H", sector, 24, 63)
    struct.pack_into("<H", sector, 26, 255)
    struct.pack_into("<I", sector, 28, layout.start_lba)
    struct.pack_into("<I", sector, 32, layout.total_sectors)
    struct.pack_into("<I", sector, 36, layout.sectors_per_fat)
    struct.pack_into("<H", sector, 40, 0)
    struct.pack_into("<H", sector, 42, 0)
    struct.pack_into("<I", sector, 44, layout.root_cluster)
    struct.pack_into("<H", sector, 48, layout.fsinfo_sector)
    struct.pack_into("<H", sector, 50, layout.backup_boot_sector)
    sector[64] = 0x80
    sector[66] = 0x29
    struct.pack_into("<I", sector, 67, volume_id)
    sector[71:82] = b"NO NAME    "
    sector[82:90] = b"FAT32   "
    sector[510:512] = b"\x55\xAA"
    return bytes(sector)


def make_fsinfo_sector(layout: Fat32Layout) -> bytes:
    sector = bytearray(SECTOR_SIZE)
    struct.pack_into("<I", sector, 0, 0x41615252)
    struct.pack_into("<I", sector, 484, 0x61417272)
    struct.pack_into("<I", sector, 488, max(0, layout.cluster_count - 1))
    struct.pack_into("<I", sector, 492, 3)
    struct.pack_into("<H", sector, 510, 0xAA55)
    return bytes(sector)


def make_initial_fat_sector() -> bytes:
    sector = bytearray(SECTOR_SIZE)
    struct.pack_into("<I", sector, 0, 0x0FFFFFF8)
    struct.pack_into("<I", sector, 4, 0x0FFFFFFF)
    struct.pack_into("<I", sector, 8, 0x0FFFFFFF)
    return bytes(sector)
