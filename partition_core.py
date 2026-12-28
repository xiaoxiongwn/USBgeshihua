"""Pure partition-table logic used by the Windows application.

This module deliberately has no device I/O. Keeping the arithmetic and MBR
serialization here makes the destructive boundary small and testable.
"""

from __future__ import annotations

from dataclasses import dataclass
import struct
from typing import Optional, Tuple

SECTOR_SIZE = 512
MBR_SIGNATURE = b"\x55\xAA"
PARTITION_TABLE_OFFSET = 446
PARTITION_ENTRY_SIZE = 16
MAX_MBR_LBA = 0xFFFFFFFF


@dataclass(frozen=True)
class PartitionEntry:
    boot_flag: int
    start_chs: bytes
    partition_type: int
    end_chs: bytes
    start_lba: int
    sector_count: int

    @property
    def end_lba(self) -> int:
        if self.sector_count <= 0:
            return self.start_lba - 1
        return self.start_lba + self.sector_count - 1

    @property
    def is_empty(self) -> bool:
        return self.partition_type == 0 or self.sector_count == 0


@dataclass(frozen=True)
class MBRInfo:
    sector: bytes
    valid_signature: bool
    entries: Tuple[Optional[PartitionEntry], ...]


def align_up(value: int, alignment: int) -> int:
    if value < 0 or alignment <= 0:
        raise ValueError("value must be non-negative and alignment must be positive")
    return ((value + alignment - 1) // alignment) * alignment


def _parse_partition_entry(raw: bytes) -> Optional[PartitionEntry]:
    if len(raw) != PARTITION_ENTRY_SIZE:
        raise ValueError("partition entry must be 16 bytes")
    if raw == b"\x00" * PARTITION_ENTRY_SIZE:
        return None
    boot_flag = raw[0]
    start_chs = raw[1:4]
    partition_type = raw[4]
    end_chs = raw[5:8]
    start_lba, sector_count = struct.unpack_from("<II", raw, 8)
    return PartitionEntry(
        boot_flag=boot_flag,
        start_chs=start_chs,
        partition_type=partition_type,
        end_chs=end_chs,
        start_lba=start_lba,
        sector_count=sector_count,
    )


def parse_mbr(sector: bytes) -> MBRInfo:
    if len(sector) < SECTOR_SIZE:
        raise ValueError("MBR sector must be at least 512 bytes")
    raw = bytes(sector[:SECTOR_SIZE])
    entries = tuple(
        _parse_partition_entry(
            raw[PARTITION_TABLE_OFFSET + slot * PARTITION_ENTRY_SIZE :
                PARTITION_TABLE_OFFSET + (slot + 1) * PARTITION_ENTRY_SIZE]
        )
        for slot in range(4)
    )
    return MBRInfo(
        sector=raw,
        valid_signature=raw[510:512] == MBR_SIGNATURE,
        entries=entries,
    )


def serialize_partition_entry(entry: PartitionEntry) -> bytes:
    if entry.boot_flag not in (0x00, 0x80):
        raise ValueError("MBR boot flag must be 0x00 or 0x80")
    if not 0 <= entry.partition_type <= 0xFF:
        raise ValueError("partition type must fit in one byte")
    if len(entry.start_chs) != 3 or len(entry.end_chs) != 3:
        raise ValueError("CHS values must be three bytes")
    if not 0 <= entry.start_lba <= MAX_MBR_LBA:
        raise ValueError("start LBA does not fit in MBR")
    if not 0 < entry.sector_count <= MAX_MBR_LBA:
        raise ValueError("sector count does not fit in MBR")
    if entry.end_lba > MAX_MBR_LBA:
        raise ValueError("end LBA does not fit in MBR")
    return (
        bytes((entry.boot_flag,))
        + entry.start_chs
        + bytes((entry.partition_type,))
        + entry.end_chs
        + struct.pack("<II", entry.start_lba, entry.sector_count)
    )


def build_partition_entry(
    start_lba: int, end_lba: int, partition_type: int = 0x0C
) -> PartitionEntry:
    if start_lba < 0 or end_lba < start_lba:
        raise ValueError("partition boundaries are invalid")
    if end_lba > MAX_MBR_LBA:
        raise ValueError("disk is too large for an MBR partition entry")
    # 0xFE/0xFF/0xFF is the conventional LBA-only CHS sentinel for large
    # partitions. The real LBA values remain authoritative in the entry.
    return PartitionEntry(
        boot_flag=0x00,
        start_chs=b"\xFE\xFF\xFF",
        partition_type=partition_type,
        end_chs=b"\xFE\xFF\xFF",
        start_lba=start_lba,
        sector_count=end_lba - start_lba + 1,
    )


def plan_second_partition(first: PartitionEntry, disk_sector_count: int) -> PartitionEntry:
    if first.is_empty:
        raise ValueError("the first partition is empty")
    if disk_sector_count <= 0 or disk_sector_count > MAX_MBR_LBA + 1:
        raise ValueError("disk sector count is outside the MBR range")
    start_lba = first.end_lba + 1
    end_lba = disk_sector_count - 1
    if start_lba > end_lba:
        raise ValueError("disk ends before the second partition can start")
    return build_partition_entry(start_lba, end_lba)


def plan_clean_layout(disk_sector_count: int) -> tuple[PartitionEntry, PartitionEntry]:
    """Plan the requested 10 MB FAT12 + remaining FAT32 layout.

    This is intentionally separate from ``plan_second_partition``. The latter
    preserves an already-existing first partition; this function is for the
    explicit destructive rebuild mode and therefore creates both entries from
    fixed requirements and the detected device size.
    """
    first = build_partition_entry(63, 20479, partition_type=0x0E)
    if disk_sector_count <= first.end_lba + 1:
        raise ValueError("磁盘容量不足以放置 10MB 第一分区和 FAT32 第二分区")
    second = build_partition_entry(20480, disk_sector_count - 1, partition_type=0x0C)
    # Validate the tail against the FAT32 metadata constraints before a write
    # path can be enabled.
    from fat32 import compute_fat32_layout

    compute_fat32_layout(second.start_lba, second.sector_count)
    return first, second


# Start of a restored single partition: 2048 sectors = 1 MiB, the modern
# Windows alignment for a first partition (the rebuild layout instead uses
# the legacy LBA 63 start to match the original DiskGenius backup).
SINGLE_PARTITION_START_LBA = 2048


def plan_single_partition(
    disk_sector_count: int, start_lba: int = SINGLE_PARTITION_START_LBA
) -> PartitionEntry:
    """Plan one FAT32 partition covering the rest of the disk.

    This is the "restore to a normal USB stick" layout: a single partition
    from ``start_lba`` to the end of the disk, type 0x0C, not bootable.
    It does not restore the original files or the original partition table
    -- the tool never backed those up in full -- it only makes the disk one
    empty, ordinary FAT32 volume again.
    """
    if disk_sector_count <= 0 or disk_sector_count > MAX_MBR_LBA + 1:
        raise ValueError("disk sector count is outside the MBR range")
    if start_lba < 1 or start_lba >= disk_sector_count:
        raise ValueError("single-partition start is outside the disk")
    entry = build_partition_entry(
        start_lba, disk_sector_count - 1, partition_type=0x0C
    )
    # Validate against the FAT32 metadata constraints before a write path
    # can be enabled, mirroring plan_clean_layout.
    from fat32 import compute_fat32_layout

    compute_fat32_layout(entry.start_lba, entry.sector_count)
    return entry


def write_entry_to_mbr(mbr_sector: bytes, slot: int, entry: PartitionEntry) -> bytes:
    if not 0 <= slot <= 3:
        raise ValueError("MBR slot must be between 0 and 3")
    if len(mbr_sector) < SECTOR_SIZE:
        raise ValueError("MBR sector must be at least 512 bytes")
    output = bytearray(mbr_sector[:SECTOR_SIZE])
    offset = PARTITION_TABLE_OFFSET + slot * PARTITION_ENTRY_SIZE
    output[offset : offset + PARTITION_ENTRY_SIZE] = serialize_partition_entry(entry)
    return bytes(output)


def build_clean_mbr(
    existing_mbr: bytes, first: PartitionEntry, second: PartitionEntry
) -> bytes:
    """Build a two-entry MBR while preserving bootstrap code and disk ID."""
    if len(existing_mbr) < SECTOR_SIZE:
        raise ValueError("MBR sector must be at least 512 bytes")
    output = bytearray(existing_mbr[:SECTOR_SIZE])
    output[PARTITION_TABLE_OFFSET:510] = b"\0" * 64
    output[510:512] = MBR_SIGNATURE
    output = bytearray(write_entry_to_mbr(bytes(output), 0, first))
    output = bytearray(write_entry_to_mbr(bytes(output), 1, second))
    return bytes(output)


def build_single_mbr(existing_mbr: bytes, entry: PartitionEntry) -> bytes:
    """Build a one-entry MBR while preserving bootstrap code and disk ID."""
    if len(existing_mbr) < SECTOR_SIZE:
        raise ValueError("MBR sector must be at least 512 bytes")
    output = bytearray(existing_mbr[:SECTOR_SIZE])
    output[PARTITION_TABLE_OFFSET:510] = b"\0" * 64
    output[510:512] = MBR_SIGNATURE
    output = bytearray(write_entry_to_mbr(bytes(output), 0, entry))
    return bytes(output)


def detect_filesystem(boot_sector: bytes) -> Optional[str]:
    if len(boot_sector) < SECTOR_SIZE:
        raise ValueError("boot sector must be at least 512 bytes")
    if boot_sector[3:11] == b"NTFS    ":
        return "NTFS"
    if boot_sector[3:11] == b"EXFAT   ":
        return "exFAT"
    filesystem = boot_sector[54:62].rstrip(b" \x00")
    if filesystem in (b"FAT12", b"FAT16"):
        return filesystem.decode("ascii")
    filesystem32 = boot_sector[82:90].rstrip(b" \x00")
    if filesystem32 == b"FAT32":
        return "FAT32"
    return None


def is_probably_mbr(sector: bytes) -> bool:
    return len(sector) >= SECTOR_SIZE and sector[510:512] == MBR_SIGNATURE
