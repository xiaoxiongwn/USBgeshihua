"""Windows GUI for safely exposing the tail of a removable MBR disk.

Default behavior is preserve mode: it only adds MBR slot 2 and never formats.
Formatting is a separate, opt-in operation for an unrecognized tail only.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import struct
import sys
import time
import tkinter as tk
import traceback
from tkinter import messagebox, ttk
from typing import Callable, Optional

from fat32 import (
    Fat32Layout,
    compute_fat32_layout,
    make_boot_sector,
    make_fsinfo_sector,
    make_initial_fat_sector,
)
from fat12 import (
    compute_fat12_layout,
    make_boot_sector as make_fat12_boot_sector,
    make_initial_fat_sector as make_fat12_initial_fat_sector,
)
from partition_core import (
    MBRInfo,
    PartitionEntry,
    SECTOR_SIZE,
    build_clean_mbr,
    build_partition_entry,
    build_single_mbr,
    detect_filesystem,
    parse_mbr,
    plan_second_partition,
    plan_clean_layout,
    plan_single_partition,
    write_entry_to_mbr,
)

APP_NAME = "U盘自适应分区工具"
MB = 1024 * 1024

# WinError 5（拒绝访问）修复所需的控制码。写物理盘之前必须先锁卷/卸载，
# 写完分区表后必须通知系统重新读取分区表，否则后续写 FAT 区域仍会被
# 已挂载的旧卷挡住，同样报 WinError 5。
IOCTL_DISK_UPDATE_PROPERTIES = 0x00070140
IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS = 0x00560000
FSCTL_LOCK_VOLUME = 0x00090018
FSCTL_DISMOUNT_VOLUME = 0x00090020


def format_bytes(value: int) -> str:
    if value >= 1024**3:
        return f"{value / 1024**3:.2f} GiB"
    if value >= MB:
        return f"{value / MB:.2f} MiB"
    return f"{value} bytes"


def format_lba(entry: Optional[PartitionEntry]) -> str:
    if entry is None:
        return "空"
    return (
        f"类型 0x{entry.partition_type:02X}，起始 LBA {entry.start_lba:,}，"
        f"结束 LBA {entry.end_lba:,}，扇区 {entry.sector_count:,}"
    )


def partition_type_for_filesystem(filesystem: Optional[str]) -> int:
    return {
        "FAT32": 0x0C,
        "NTFS": 0x07,
        "exFAT": 0x07,
        "FAT16": 0x0E,
        "FAT12": 0x01,
    }.get(filesystem or "", 0x0C)


@dataclass(frozen=True)
class PhysicalDisk:
    number: int
    size_bytes: int
    sector_size: int

    @property
    def path(self) -> str:
        return rf"\\.\PhysicalDrive{self.number}"

    @property
    def sector_count(self) -> int:
        if self.sector_size <= 0 or self.size_bytes % self.sector_size:
            raise ValueError("disk size is not an exact number of sectors")
        return self.size_bytes // self.sector_size

    @property
    def display(self) -> str:
        return f"磁盘 {self.number} — {format_bytes(self.size_bytes)} — {self.path}"


@dataclass(frozen=True)
class Inspection:
    disk: PhysicalDisk
    mbr: MBRInfo
    first: PartitionEntry
    second: PartitionEntry
    second_filesystem: Optional[str]
    second_type: int


class Win32DiskHandle:
    """Small, synchronous wrapper around a physical-disk Win32 handle."""

    GENERIC_READ = 0x80000000
    GENERIC_WRITE = 0x40000000
    FILE_SHARE_READ = 0x00000001
    FILE_SHARE_WRITE = 0x00000002
    OPEN_EXISTING = 3
    FILE_BEGIN = 0
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    IOCTL_DISK_GET_DRIVE_GEOMETRY = 0x00070000
    IOCTL_DISK_GET_LENGTH_INFO = 0x0007405C

    def __init__(self, path: str, write: bool = False):
        self.path = path
        self.write = write
        self.handle = None
        self.kernel32 = None

    def __enter__(self) -> "Win32DiskHandle":
        if os.name != "nt":
            raise OSError("本工具只能在 Windows 上访问 PhysicalDrive")
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel32.CreateFileW.restype = wintypes.HANDLE
        access = self.GENERIC_READ | (self.GENERIC_WRITE if self.write else 0)
        handle = self.kernel32.CreateFileW(
            self.path,
            access,
            self.FILE_SHARE_READ | self.FILE_SHARE_WRITE,
            None,
            self.OPEN_EXISTING,
            0,
            None,
        )
        if handle == self.INVALID_HANDLE_VALUE:
            raise ctypes.WinError(ctypes.get_last_error())
        self.handle = handle
        return self

    def __exit__(self, exc_type, exc, tb):
        if self.handle is not None:
            self.kernel32.CloseHandle(self.handle)
            self.handle = None

    def _seek(self, offset: int) -> None:
        result = ctypes.c_longlong()
        ok = self.kernel32.SetFilePointerEx(
            self.handle, ctypes.c_longlong(offset), ctypes.byref(result), self.FILE_BEGIN
        )
        if not ok:
            raise ctypes.WinError(ctypes.get_last_error())

    def read_at(self, offset: int, count: int) -> bytes:
        if count < 0 or offset < 0:
            raise ValueError("invalid raw-disk read range")
        self._seek(offset)
        buffer = ctypes.create_string_buffer(count)
        received = wintypes.DWORD()
        ok = self.kernel32.ReadFile(
            self.handle, buffer, count, ctypes.byref(received), None
        )
        if not ok:
            raise ctypes.WinError(ctypes.get_last_error())
        if received.value != count:
            raise OSError(f"short raw-disk read: {received.value}/{count} bytes")
        return buffer.raw

    def write_at(self, offset: int, data: bytes) -> None:
        if not self.write or offset < 0:
            raise PermissionError("disk handle is not writable")
        self._seek(offset)
        buffer = ctypes.create_string_buffer(data)
        written = wintypes.DWORD()
        ok = self.kernel32.WriteFile(
            self.handle, buffer, len(data), ctypes.byref(written), None
        )
        if not ok:
            raise ctypes.WinError(ctypes.get_last_error())
        if written.value != len(data):
            raise OSError(f"short raw-disk write: {written.value}/{len(data)} bytes")

    def flush(self) -> None:
        if not self.kernel32.FlushFileBuffers(self.handle):
            raise ctypes.WinError(ctypes.get_last_error())

    def ioctl(self, code: int, output_size: int) -> bytes:
        output = ctypes.create_string_buffer(output_size)
        returned = wintypes.DWORD()
        ok = self.kernel32.DeviceIoControl(
            self.handle,
            code,
            None,
            0,
            output,
            output_size,
            ctypes.byref(returned),
            None,
        )
        if not ok:
            raise ctypes.WinError(ctypes.get_last_error())
        return output.raw[: returned.value]

    def ioctl_no_output(self, code: int) -> None:
        """DeviceIoControl with no input and no output (lock/dismount/...)."""
        returned = wintypes.DWORD()
        ok = self.kernel32.DeviceIoControl(
            self.handle,
            code,
            None,
            0,
            None,
            0,
            ctypes.byref(returned),
            None,
        )
        if not ok:
            raise ctypes.WinError(ctypes.get_last_error())

    def update_properties(self) -> None:
        """Tell Windows to re-read the partition table (IOCTL_DISK_UPDATE_PROPERTIES)."""
        self.ioctl_no_output(IOCTL_DISK_UPDATE_PROPERTIES)

    def geometry(self) -> tuple[int, int, int]:
        raw = self.ioctl(self.IOCTL_DISK_GET_DRIVE_GEOMETRY, 32)
        if len(raw) < 24:
            raise OSError("Windows returned an incomplete disk geometry")
        _, _, tracks, sectors, bytes_per_sector = struct.unpack_from("<qiiii", raw)
        return tracks, sectors, bytes_per_sector

    def length(self) -> int:
        raw = self.ioctl(self.IOCTL_DISK_GET_LENGTH_INFO, 8)
        if len(raw) != 8:
            raise OSError("Windows returned an incomplete disk length")
        return struct.unpack("<q", raw)[0]


def _parse_volume_disk_extents(raw: bytes) -> list[tuple[int, int]]:
    """Parse an IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS output buffer.

    Return [(disk_number, starting_offset), ...].

    NOTE on alignment: VOLUME_DISK_EXTENTS is
    ``DWORD NumberOfDiskExtents; DISK_EXTENT Extents[]`` and DISK_EXTENT
    contains 8-byte LARGE_INTEGERs, so the first extent starts at offset 8,
    NOT offset 4 -- bytes 4..7 are padding. Reading DiskNumber at offset 4
    always yields 0, which made LockedVolumes lock nothing on any disk
    numbered >= 1 (and would have matched everything on disk 0).
    """
    if len(raw) < 4:
        return []
    count = struct.unpack_from("<I", raw, 0)[0]
    extents = []
    for i in range(count):
        base = 8 + i * 24
        if base + 24 > len(raw):
            break
        disk_number = struct.unpack_from("<I", raw, base)[0]
        starting_offset = struct.unpack_from("<q", raw, base + 8)[0]
        extents.append((disk_number, starting_offset))
    return extents


def _volume_disk_extents(kernel32, handle) -> list[tuple[int, int]]:
    """Return [(disk_number, starting_offset), ...] for an open volume."""
    output = ctypes.create_string_buffer(4096)
    returned = wintypes.DWORD()
    ok = kernel32.DeviceIoControl(
        handle,
        IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS,
        None,
        0,
        output,
        4096,
        ctypes.byref(returned),
        None,
    )
    if not ok or returned.value < 4:
        return []
    return _parse_volume_disk_extents(output.raw[: returned.value])


def _enumerate_volume_candidates(kernel32) -> list[tuple[str, str]]:
    """[(display_name, device_path), ...] for letters and GUID volumes."""
    candidates: list[tuple[str, str]] = []
    try:
        drives = kernel32.GetLogicalDrives()
    except Exception:
        drives = 0
    for bit in range(26):
        if drives & (1 << bit):
            letter = chr(ord("A") + bit)
            candidates.append((f"{letter}:", rf"\\.\{letter}:"))
    try:
        kernel32.FindFirstVolumeW.restype = wintypes.HANDLE
        kernel32.FindNextVolumeW.restype = wintypes.BOOL
        kernel32.FindVolumeClose.restype = wintypes.BOOL
        name = ctypes.create_unicode_buffer(512)
        find = kernel32.FindFirstVolumeW(name, 512)
        if find == Win32DiskHandle.INVALID_HANDLE_VALUE or not find:
            return candidates
        try:
            while True:
                volume_name = name.value
                if volume_name.startswith("\\\\?\\"):
                    device = "\\\\.\\" + volume_name[4:].rstrip("\\")
                    candidates.append((volume_name.rstrip("\\"), device))
                if not kernel32.FindNextVolumeW(find, name, 512):
                    break
        finally:
            kernel32.FindVolumeClose(find)
    except Exception:
        pass
    return candidates


class LockedVolumes:
    """Lock + dismount every mounted volume on one physical disk.

    The volume handles must stay open until all raw writes finish: closing
    a handle releases its lock, so the handles outlive the physical-disk
    writes. Use as the outer context, with Win32DiskHandle inside it.
    """

    def __init__(self, disk_number: int):
        self.disk_number = disk_number
        self.locked: list[tuple[str, object]] = []
        self.kernel32 = None
        self._locked_signatures: set = set()

    def __enter__(self) -> "LockedVolumes":
        if os.name != "nt":
            raise OSError("本工具只能在 Windows 上访问 PhysicalDrive")
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateFileW.restype = wintypes.HANDLE
        kernel32.GetLogicalDrives.restype = wintypes.DWORD
        self.kernel32 = kernel32
        try:
            for display, device_path in _enumerate_volume_candidates(kernel32):
                self._try_lock_one(kernel32, display, device_path)
        except Exception:
            self._close_all()
            raise
        return self

    def _try_lock_one(self, kernel32, display: str, device_path: str) -> None:
        handle = kernel32.CreateFileW(
            device_path,
            Win32DiskHandle.GENERIC_READ | Win32DiskHandle.GENERIC_WRITE,
            Win32DiskHandle.FILE_SHARE_READ | Win32DiskHandle.FILE_SHARE_WRITE,
            None,
            Win32DiskHandle.OPEN_EXISTING,
            0,
            None,
        )
        if handle == Win32DiskHandle.INVALID_HANDLE_VALUE or not handle:
            return  # No media / not a volume we can open; nothing to lock.
        try:
            extents = _volume_disk_extents(kernel32, handle)
            if not extents:
                return
            if not any(disk == self.disk_number for disk, _ in extents):
                return
            signature = tuple(sorted(extents))
            if signature in self._locked_signatures:
                return  # Same volume seen again via letter + GUID path.
            for code, verb in (
                (FSCTL_LOCK_VOLUME, "锁定"),
                (FSCTL_DISMOUNT_VOLUME, "卸载"),
            ):
                returned = wintypes.DWORD()
                ok = kernel32.DeviceIoControl(
                    handle, code, None, 0, None, 0,
                    ctypes.byref(returned), None,
                )
                if not ok:
                    err = ctypes.WinError(ctypes.get_last_error())
                    raise RuntimeError(
                        f"无法{verb}卷 {display}（磁盘 {self.disk_number}）：{err} "
                        "请关闭打开该盘的资源管理器窗口、文件和杀毒软件扫描后重试。"
                    )
            self.locked.append((display, handle))
            self._locked_signatures.add(signature)
            handle = None  # Now owned by self.locked.
        finally:
            if handle is not None:
                kernel32.CloseHandle(handle)

    def _close_all(self) -> None:
        if self.kernel32 is None:
            return
        for _display, handle in reversed(self.locked):
            try:
                self.kernel32.CloseHandle(handle)
            except Exception:
                pass
        self.locked = []

    @property
    def locked_names(self) -> str:
        if not self.locked:
            return "无"
        return ", ".join(display for display, _ in self.locked)

    def __exit__(self, exc_type, exc, tb):
        self._close_all()
        return False


def _log_error(exc: BaseException) -> Optional[Path]:
    """Append the full traceback to error.log; return its path (best effort)."""
    try:
        log_path = backup_directory() / "error.log"
        with log_path.open("a", encoding="utf-8") as f:
            f.write(f"\n[{datetime.now().isoformat()}] {type(exc).__name__}: {exc}\n")
            f.write(traceback.format_exc())
        return log_path
    except Exception:
        return None


def _is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def ensure_admin() -> bool:
    """Ensure the process runs elevated.

    Returns True when already admin. Otherwise tries to relaunch itself
    with runas (UAC prompt) and returns False so the current process exits.
    If the user declines UAC or relaunch fails, shows why and returns False.
    """
    if os.name != "nt" or _is_admin():
        return True
    try:
        if getattr(sys, "frozen", False):
            executable, params = sys.executable, None
        else:
            executable = sys.executable
            params = f'"{os.path.abspath(__file__)}"'
            if len(sys.argv) > 1:
                params += " " + " ".join(f'"{arg}"' for arg in sys.argv[1:])
        ret = ctypes.windll.shell32.ShellExecuteW(
            None, "runas", executable, params, None, 1
        )
        if ret is None or int(ret) <= 32:
            raise OSError(f"ShellExecuteW runas 返回 {ret}")
        return False  # Elevated copy started; this one should exit.
    except Exception as exc:
        try:
            ctypes.windll.user32.MessageBoxW(
                None,
                "本工具需要管理员权限才能读写物理磁盘。\n"
                "请右键选择“以管理员身份运行”，或在弹出的 UAC 对话框中点“是”。\n\n"
                f"{exc}",
                APP_NAME,
                0x10,
            )
        except Exception:
            pass
        return False


def enumerate_physical_disks(max_disks: int = 32) -> list[PhysicalDisk]:
    disks: list[PhysicalDisk] = []
    for number in range(max_disks):
        try:
            with Win32DiskHandle(rf"\\.\PhysicalDrive{number}") as handle:
                _, _, sector_size = handle.geometry()
                size_bytes = handle.length()
            if sector_size > 0 and size_bytes > 0:
                disks.append(PhysicalDisk(number, size_bytes, sector_size))
        except (OSError, ValueError):
            continue
    return disks


def inspect_disk(disk: PhysicalDisk) -> Inspection:
    if disk.sector_size != SECTOR_SIZE:
        raise ValueError(
            f"磁盘使用 {disk.sector_size} 字节扇区；此版本只支持 512 字节扇区"
        )
    with Win32DiskHandle(disk.path) as handle:
        mbr_sector = handle.read_at(0, SECTOR_SIZE)
        mbr = parse_mbr(mbr_sector)
        if not mbr.valid_signature:
            raise ValueError("LBA 0 没有有效的 MBR 55 AA 签名")
        first = mbr.entries[0]
        if first is None:
            raise ValueError("没有找到第一个分区，工具不会猜测分区边界")
        if any(entry is not None for entry in mbr.entries[1:]):
            raise ValueError("分区表已有第二至第四项；为避免覆盖，工具拒绝自动修改")
        if first.start_lba < 1 or first.end_lba >= disk.sector_count:
            raise ValueError("第一个分区超出磁盘实际容量")
        second = plan_second_partition(first, disk.sector_count)
        boot_sector = handle.read_at(second.start_lba * SECTOR_SIZE, SECTOR_SIZE)
    filesystem = detect_filesystem(boot_sector)
    second_type = partition_type_for_filesystem(filesystem)
    second = build_partition_entry(second.start_lba, second.end_lba, second_type)
    return Inspection(disk, mbr, first, second, filesystem, second_type)


def inspect_rebuild_disk(disk: PhysicalDisk) -> Inspection:
    """Inspect a disk for the explicit destructive two-partition rebuild."""
    if disk.sector_size != SECTOR_SIZE:
        raise ValueError(
            f"磁盘使用 {disk.sector_size} 字节扇区；此版本只支持 512 字节扇区"
        )
    with Win32DiskHandle(disk.path) as handle:
        mbr_sector = handle.read_at(0, SECTOR_SIZE)
    mbr = parse_mbr(mbr_sector)
    if not mbr.valid_signature:
        raise ValueError("LBA 0 没有有效的 MBR 55 AA 签名；为避免选错磁盘，停止重建")
    first, second = plan_clean_layout(disk.sector_count)
    return Inspection(disk, mbr, first, second, None, second.partition_type)


def inspect_restore_disk(disk: PhysicalDisk) -> Inspection:
    """Inspect a disk for the explicit destructive single-partition restore.

    The returned Inspection reuses ``first`` for the single planned
    partition; ``second`` is the same entry and is never written as a
    second partition. This restores the disk to one ordinary empty FAT32
    volume, not to the original files or the original partition table.
    """
    if disk.sector_size != SECTOR_SIZE:
        raise ValueError(
            f"磁盘使用 {disk.sector_size} 字节扇区；此版本只支持 512 字节扇区"
        )
    with Win32DiskHandle(disk.path) as handle:
        mbr_sector = handle.read_at(0, SECTOR_SIZE)
    mbr = parse_mbr(mbr_sector)
    if not mbr.valid_signature:
        raise ValueError("LBA 0 没有有效的 MBR 55 AA 签名；为避免选错磁盘，停止恢复")
    single = plan_single_partition(disk.sector_count)
    return Inspection(disk, mbr, single, single, None, single.partition_type)


def backup_directory() -> Path:
    root = os.environ.get("LOCALAPPDATA") or str(Path.home())
    directory = Path(root) / "UsbAdaptivePartitioner" / "backups"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def save_mbr_backup(inspection: Inspection, original_mbr: bytes) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    prefix = backup_directory() / f"PhysicalDrive{inspection.disk.number}-{stamp}"
    bin_path = prefix.with_suffix(".mbr.bin")
    json_path = prefix.with_suffix(".json")
    bin_path.write_bytes(original_mbr)
    metadata = {
        "device": inspection.disk.path,
        "disk_number": inspection.disk.number,
        "size_bytes": inspection.disk.size_bytes,
        "sector_size": inspection.disk.sector_size,
        "first_partition": format_lba(inspection.first),
        "planned_second_partition": format_lba(inspection.second),
        "filesystem_seen_at_second_start": inspection.second_filesystem,
    }
    json_path.write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
    return bin_path


def save_rebuild_backup(
    inspection: Inspection, original_mbr: bytes, original_first_region: bytes
) -> tuple[Path, Path]:
    """Save the exact MBR and the original first-10-MB region before rebuild."""
    mbr_path = save_mbr_backup(inspection, original_mbr)
    first_path = mbr_path.with_name(
        mbr_path.name.replace(".mbr.bin", ".first10mb.bin")
    )
    first_path.write_bytes(original_first_region)
    return mbr_path, first_path


def _read_current_mbr(handle: Win32DiskHandle, inspection: Inspection) -> bytes:
    current = handle.read_at(0, SECTOR_SIZE)
    if current != inspection.mbr.sector:
        raise RuntimeError("磁盘的 MBR 在检查后发生变化，已停止写入")
    return current


def apply_partition_table(inspection: Inspection) -> Path:
    """Add only MBR slot 2 and verify the exact sector after writing."""
    with LockedVolumes(inspection.disk.number):
        with Win32DiskHandle(inspection.disk.path, write=True) as handle:
            current = _read_current_mbr(handle, inspection)
            backup = save_mbr_backup(inspection, current)
            updated = write_entry_to_mbr(current, 1, inspection.second)
            handle.write_at(0, updated)
            handle.flush()
            handle.update_properties()
            verified = handle.read_at(0, SECTOR_SIZE)
            if verified != updated:
                raise RuntimeError("写入后回读 MBR 不一致")
    return backup


def _write_zeroes(handle: Win32DiskHandle, offset: int, count: int, chunk_size: int = 1024 * 1024, progress: Optional[Callable[[int], None]] = None) -> None:
    zero_chunk = b"\0" * chunk_size
    remaining = count
    current = offset
    done = 0
    while remaining:
        size = min(remaining, chunk_size)
        handle.write_at(current, zero_chunk[:size])
        current += size
        remaining -= size
        done += size
        if progress:
            progress(done)


def _write_fat(handle: Win32DiskHandle, offset: int, layout: Fat32Layout, progress: Optional[Callable[[int], None]] = None) -> None:
    fat_bytes = layout.sectors_per_fat * SECTOR_SIZE
    initial = make_initial_fat_sector()
    handle.write_at(offset, initial)
    remaining = fat_bytes - SECTOR_SIZE
    if remaining > 0:
        _write_zeroes(handle, offset + SECTOR_SIZE, remaining, progress=progress)
    # FAT[1] and FAT[2] are in the first sector; replace the zeroed sector with
    # the initialized one in both copies.
    handle.write_at(offset, initial)


def _write_fat32_metadata(handle: Win32DiskHandle, entry: PartitionEntry) -> None:
    layout = compute_fat32_layout(entry.start_lba, entry.sector_count)
    volume_id = int(time.time()) & 0xFFFFFFFF
    boot = make_boot_sector(layout, volume_id)
    fsinfo = make_fsinfo_sector(layout)
    partition_base = entry.start_lba * SECTOR_SIZE
    _write_zeroes(handle, partition_base, layout.reserved_sectors * SECTOR_SIZE)
    handle.write_at(partition_base, boot)
    handle.write_at(partition_base + layout.fsinfo_sector * SECTOR_SIZE, fsinfo)
    handle.write_at(partition_base + layout.backup_boot_sector * SECTOR_SIZE, boot)
    handle.write_at(
        partition_base + (layout.backup_boot_sector + 1) * SECTOR_SIZE, fsinfo
    )
    fat_base = partition_base + layout.reserved_sectors * SECTOR_SIZE
    fat_bytes = layout.sectors_per_fat * SECTOR_SIZE
    _write_fat(handle, fat_base, layout)
    _write_fat(handle, fat_base + fat_bytes, layout)
    root_offset = partition_base + layout.data_start_sector * SECTOR_SIZE
    handle.write_at(root_offset, b"\0" * (layout.sectors_per_cluster * SECTOR_SIZE))


def _write_fat12_partition(handle: Win32DiskHandle, entry: PartitionEntry) -> None:
    layout = compute_fat12_layout(entry.start_lba, entry.sector_count)
    boot = make_fat12_boot_sector(layout, volume_id=0x0C33707F)
    partition_base = entry.start_lba * SECTOR_SIZE
    _write_zeroes(handle, partition_base, layout.reserved_sectors * SECTOR_SIZE)
    handle.write_at(partition_base, boot)
    fat_base = partition_base + layout.reserved_sectors * SECTOR_SIZE
    fat_bytes = layout.sectors_per_fat * SECTOR_SIZE
    initial = make_fat12_initial_fat_sector(layout)
    for offset in (fat_base, fat_base + fat_bytes):
        handle.write_at(offset, initial)
        if fat_bytes > SECTOR_SIZE:
            _write_zeroes(handle, offset + SECTOR_SIZE, fat_bytes - SECTOR_SIZE)
    root_offset = partition_base + layout.root_dir_start_sector * SECTOR_SIZE
    _write_zeroes(handle, root_offset, layout.root_dir_sectors * SECTOR_SIZE)


def format_fat32_partition(inspection: Inspection) -> Path:
    """Create FAT32 metadata after an explicit user confirmation.

    This intentionally does not overwrite every data sector. It replaces the
    partition's filesystem metadata and FATs, which is enough to create a new
    empty filesystem but does not constitute secure erasure.
    """
    if inspection.second_filesystem is not None:
        raise ValueError("检测到已有文件系统，格式化被禁止以保护原有数据")
    with LockedVolumes(inspection.disk.number):
        with Win32DiskHandle(inspection.disk.path, write=True) as handle:
            current = _read_current_mbr(handle, inspection)
            backup = save_mbr_backup(inspection, current)
            mbr_with_partition = write_entry_to_mbr(current, 1, inspection.second)
            handle.write_at(0, mbr_with_partition)
            _write_fat32_metadata(handle, inspection.second)
            handle.flush()
            handle.update_properties()
            if detect_filesystem(
                handle.read_at(inspection.second.start_lba * SECTOR_SIZE, SECTOR_SIZE)
            ) != "FAT32":
                raise RuntimeError("格式化后回读不到 FAT32 引导扇区")
    return backup


def rebuild_disk(inspection: Inspection) -> tuple[Path, Path]:
    """Destructively create the requested FAT12 + FAT32 two-partition layout."""
    try:
        with LockedVolumes(inspection.disk.number) as locked:
            with Win32DiskHandle(inspection.disk.path, write=True) as handle:
                current = _read_current_mbr(handle, inspection)
                first_region = handle.read_at(
                    inspection.first.start_lba * SECTOR_SIZE,
                    inspection.first.sector_count * SECTOR_SIZE,
                )
                mbr_path, first_path = save_rebuild_backup(
                    inspection, current, first_region
                )
                new_mbr = build_clean_mbr(current, inspection.first, inspection.second)
                try:
                    handle.write_at(0, new_mbr)
                except Exception as exc:
                    raise RuntimeError(f"重建步骤【写 MBR】失败：{exc}") from exc
                try:
                    _write_fat12_partition(handle, inspection.first)
                except Exception as exc:
                    raise RuntimeError(
                        f"重建步骤【写 FAT12 第一分区】失败（已锁定卷：{locked.locked_names}）：{exc}"
                    ) from exc
                try:
                    _write_fat32_metadata(handle, inspection.second)
                except Exception as exc:
                    raise RuntimeError(
                        f"重建步骤【写 FAT32 第二分区】失败（已锁定卷：{locked.locked_names}）：{exc}"
                    ) from exc
                handle.flush()
                handle.update_properties()
                if handle.read_at(0, SECTOR_SIZE) != new_mbr:
                    raise RuntimeError("重建后回读 MBR 不一致")
                if detect_filesystem(
                    handle.read_at(inspection.first.start_lba * SECTOR_SIZE, SECTOR_SIZE)
                ) != "FAT12":
                    raise RuntimeError("重建后回读不到 FAT12 第一分区")
                if detect_filesystem(
                    handle.read_at(inspection.second.start_lba * SECTOR_SIZE, SECTOR_SIZE)
                ) != "FAT32":
                    raise RuntimeError("重建后回读不到 FAT32 第二分区")
        return mbr_path, first_path
    except RuntimeError:
        raise
    except Exception as exc:
        # CreateFile 失败等发生在任何命名步骤之前的错误，在这里补一个步骤名，
        # 否则界面上又只剩一个光秃秃的 WinError 5。
        raise RuntimeError(f"重建步骤【打开物理磁盘/锁定卷】失败：{exc}") from exc


def restore_disk(inspection: Inspection) -> Path:
    """Destructively restore the disk to one empty FAT32 partition.

    Deletes every partition record and creates a single FAT32 partition
    from LBA 2048 to the end of the disk. This makes the stick an ordinary
    single-volume USB drive again; it does not bring back the original
    files or the original partition table, which the tool never backed up
    in full.
    """
    try:
        with LockedVolumes(inspection.disk.number) as locked:
            with Win32DiskHandle(inspection.disk.path, write=True) as handle:
                current = _read_current_mbr(handle, inspection)
                backup = save_mbr_backup(inspection, current)
                new_mbr = build_single_mbr(current, inspection.first)
                try:
                    handle.write_at(0, new_mbr)
                except Exception as exc:
                    raise RuntimeError(f"恢复步骤【写 MBR】失败：{exc}") from exc
                try:
                    _write_fat32_metadata(handle, inspection.first)
                except Exception as exc:
                    raise RuntimeError(
                        f"恢复步骤【写 FAT32 单分区】失败（已锁定卷：{locked.locked_names}）：{exc}"
                    ) from exc
                handle.flush()
                handle.update_properties()
                if handle.read_at(0, SECTOR_SIZE) != new_mbr:
                    raise RuntimeError("恢复后回读 MBR 不一致")
                if detect_filesystem(
                    handle.read_at(inspection.first.start_lba * SECTOR_SIZE, SECTOR_SIZE)
                ) != "FAT32":
                    raise RuntimeError("恢复后回读不到 FAT32 单分区")
        return backup
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError(f"恢复步骤【打开物理磁盘/锁定卷】失败：{exc}") from exc


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(APP_NAME)
        self.geometry("850x620")
        self.minsize(760, 520)
        self.disks: list[PhysicalDisk] = []
        self.inspection: Optional[Inspection] = None
        self.disk_var = tk.StringVar()
        self.mode_var = tk.StringVar(value="preserve")
        self.confirm_var = tk.BooleanVar(value=False)
        self.status_var = tk.StringVar(value="请选择目标物理磁盘，然后点击“检查”")
        self._build_ui()
        self.refresh_disks()

    def _build_ui(self):
        frame = ttk.Frame(self, padding=12)
        frame.pack(fill=tk.BOTH, expand=True)
        ttk.Label(frame, text=APP_NAME, font=("Segoe UI", 16, "bold")).pack(anchor=tk.W)
        ttk.Label(
            frame,
            text="保留模式不改数据；清空重建模式会删除 U 盘原有分区并建立 10MB FAT12 + 剩余空间 FAT32；恢复单分区模式会删除全部分区并建立一个占满全盘的 FAT32 分区。",
        ).pack(anchor=tk.W, pady=(2, 12))

        select = ttk.LabelFrame(frame, text="1. 选择物理磁盘", padding=8)
        select.pack(fill=tk.X)
        self.disk_combo = ttk.Combobox(select, textvariable=self.disk_var, state="readonly")
        self.disk_combo.pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Button(select, text="刷新", command=self.refresh_disks).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(select, text="检查", command=self.inspect_selected).pack(side=tk.LEFT, padx=(8, 0))

        mode = ttk.LabelFrame(frame, text="2. 数据处理方式", padding=8)
        mode.pack(fill=tk.X, pady=(10, 0))
        ttk.Radiobutton(
            mode, text="保留（默认）：只补分区表，不格式化", value="preserve", variable=self.mode_var,
            command=self._mode_changed,
        ).pack(anchor=tk.W)
        ttk.Radiobutton(
            mode, text="格式化为 FAT32：仅允许对未识别文件系统的后半段执行", value="format", variable=self.mode_var,
            command=self._mode_changed,
        ).pack(anchor=tk.W)
        ttk.Radiobutton(
            mode,
            text="清空并重建：删除全部数据，创建 10MB FAT12 + 剩余空间 FAT32",
            value="rebuild",
            variable=self.mode_var,
            command=self._mode_changed,
        ).pack(anchor=tk.W)
        ttk.Radiobutton(
            mode,
            text="恢复单分区：删除全部分区，建立一个占满全盘的 FAT32 分区",
            value="restore",
            variable=self.mode_var,
            command=self._mode_changed,
        ).pack(anchor=tk.W)
        ttk.Checkbutton(
            mode, text="我已确认选择的是目标 U 盘，并接受可能的写入风险", variable=self.confirm_var,
            command=self._update_buttons,
        ).pack(anchor=tk.W, pady=(5, 0))

        report = ttk.LabelFrame(frame, text="3. 检查结果", padding=8)
        report.pack(fill=tk.BOTH, expand=True, pady=(10, 0))
        self.report = tk.Text(report, height=18, wrap=tk.WORD, state=tk.DISABLED)
        self.report.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scroll = ttk.Scrollbar(report, orient=tk.VERTICAL, command=self.report.yview)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.report.configure(yscrollcommand=scroll.set)

        bottom = ttk.Frame(frame)
        bottom.pack(fill=tk.X, pady=(10, 0))
        ttk.Label(bottom, textvariable=self.status_var).pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.apply_button = ttk.Button(bottom, text="写入分区表（保留）", command=self.apply_preserve, state=tk.DISABLED)
        self.apply_button.pack(side=tk.RIGHT)
        self.format_button = ttk.Button(bottom, text="格式化后半段为 FAT32", command=self.apply_format, state=tk.DISABLED)
        self.format_button.pack(side=tk.RIGHT, padx=(0, 8))
        self.rebuild_button = ttk.Button(
            bottom,
            text="清空并重建整个 U 盘",
            command=self.apply_rebuild,
            state=tk.DISABLED,
        )
        self.rebuild_button.pack(side=tk.RIGHT, padx=(0, 8))
        self.restore_button = ttk.Button(
            bottom,
            text="恢复为单个分区",
            command=self.apply_restore,
            state=tk.DISABLED,
        )
        self.restore_button.pack(side=tk.RIGHT, padx=(0, 8))

    def refresh_disks(self):
        self.inspection = None
        self._set_report("")
        self.status_var.set("正在枚举物理磁盘…")
        self.update_idletasks()
        try:
            self.disks = enumerate_physical_disks()
        except Exception as exc:
            self.disks = []
            self.status_var.set(f"枚举失败：{exc}")
            return
        values = [disk.display for disk in self.disks]
        self.disk_combo["values"] = values
        if values:
            self.disk_combo.current(0)
            self.status_var.set(f"发现 {len(values)} 个物理磁盘；请确认磁盘编号和容量")
        else:
            self.status_var.set("没有发现可读取的物理磁盘，请以管理员身份运行")
        self._update_buttons()

    def selected_disk(self) -> Optional[PhysicalDisk]:
        index = self.disk_combo.current()
        if index < 0 or index >= len(self.disks):
            return None
        return self.disks[index]

    def inspect_selected(self):
        disk = self.selected_disk()
        if disk is None:
            messagebox.showwarning(APP_NAME, "请先选择一个物理磁盘")
            return
        try:
            if self.mode_var.get() == "rebuild":
                self.inspection = inspect_rebuild_disk(disk)
            elif self.mode_var.get() == "restore":
                self.inspection = inspect_restore_disk(disk)
            else:
                self.inspection = inspect_disk(disk)
        except Exception as exc:
            self.inspection = None
            self._set_report(f"检查失败：{exc}\n\n工具没有写入任何数据。")
            self.status_var.set("检查失败，未执行写入")
            self._update_buttons()
            return
        i = self.inspection
        if self.mode_var.get() == "restore":
            existing = []
            for slot, entry in enumerate(i.mbr.entries, start=1):
                if entry is not None:
                    existing.append(f"  第 {slot} 项：{format_lba(entry)}")
            existing_text = "\n".join(existing) if existing else "  未发现已有分区记录"
            report = (
                f"目标：{i.disk.path}\n"
                f"容量：{format_bytes(i.disk.size_bytes)}，扇区大小：{i.disk.sector_size}\n"
                f"MBR 签名：有效\n\n"
                f"将删除当前所有分区记录：\n{existing_text}\n\n"
                f"拟创建单个分区（FAT32，空白，从 LBA 2048 开始）：\n  {format_lba(i.first)}\n\n"
                "这是恢复单分区模式：U 盘会变回一个占满全盘的普通 FAT32 分区。\n"
                "它恢复不了原来的文件和原来的分区表，工具从没有完整备份过它们；\n"
                "写入前只会备份当前 MBR，原 MBR 备份保存在备份目录里。\n"
            )
            self._set_report(report)
            self.status_var.set("恢复方案检查完成；确认磁盘后才能清空写入")
            self._update_buttons()
            return
        if self.mode_var.get() == "rebuild":
            existing = []
            for slot, entry in enumerate(i.mbr.entries, start=1):
                if entry is not None:
                    existing.append(f"  第 {slot} 项：{format_lba(entry)}")
            existing_text = "\n".join(existing) if existing else "  未发现已有分区记录"
            report = (
                f"目标：{i.disk.path}\n"
                f"容量：{format_bytes(i.disk.size_bytes)}，扇区大小：{i.disk.sector_size}\n"
                f"MBR 签名：有效\n\n"
                f"将删除当前所有分区记录：\n{existing_text}\n\n"
                f"拟创建第一分区（FAT12，空白）：\n  {format_lba(i.first)}\n"
                f"拟创建第二分区（FAT32，空白）：\n  {format_lba(i.second)}\n\n"
                "这是清空重建模式：原有文件、分区和文件系统都会失去正常访问。\n"
                "软件不会恢复上传的 PMF 文件内容，只创建符合要求的空白分区结构。\n"
            )
            self._set_report(report)
            self.status_var.set("重建方案检查完成；确认磁盘后才能清空写入")
            self._update_buttons()
            return
        fs = i.second_filesystem or "未识别（可能未格式化或是特殊文件系统）"
        report = (
            f"目标：{i.disk.path}\n"
            f"容量：{format_bytes(i.disk.size_bytes)}，扇区大小：{i.disk.sector_size}\n"
            f"MBR 签名：有效\n\n"
            f"第一分区（保持不变）：\n  {format_lba(i.first)}\n"
            f"第二至第四分区：空\n\n"
            f"拟新增第二分区：\n  {format_lba(i.second)}\n"
            f"第二分区起始扇区检测到：{fs}\n\n"
            f"保留模式：只写入 MBR 第二项，第一项和 MBR 其它字节保持不变。\n"
        )
        if i.second_filesystem is None:
            report += "注意：未识别到后半段文件系统；保留模式只会让它显示为 RAW/未格式化，不会自动格式化。\n"
        elif i.second_filesystem != "FAT32":
            report += f"注意：检测到 {i.second_filesystem}，保留模式不会把它转换成 FAT32。\n"
        self._set_report(report)
        self.status_var.set("检查完成；再次确认目标磁盘后再执行写入")
        self._update_buttons()

    def _set_report(self, text: str):
        self.report.configure(state=tk.NORMAL)
        self.report.delete("1.0", tk.END)
        self.report.insert("1.0", text)
        self.report.configure(state=tk.DISABLED)

    def _update_buttons(self):
        confirmed = self.confirm_var.get()
        ready = self.inspection is not None and confirmed
        preserve_ready = ready and self.mode_var.get() == "preserve"
        self.apply_button.configure(state=tk.NORMAL if preserve_ready else tk.DISABLED)
        format_ready = (
            ready
            and self.mode_var.get() == "format"
            and self.inspection is not None
            and self.inspection.second_filesystem is None
        )
        self.format_button.configure(state=tk.NORMAL if format_ready else tk.DISABLED)
        rebuild_ready = ready and self.mode_var.get() == "rebuild"
        self.rebuild_button.configure(state=tk.NORMAL if rebuild_ready else tk.DISABLED)
        restore_ready = ready and self.mode_var.get() == "restore"
        self.restore_button.configure(state=tk.NORMAL if restore_ready else tk.DISABLED)

    def _mode_changed(self):
        self.inspection = None
        self._set_report("")
        self.status_var.set("模式已改变，请重新点击“检查”")
        self._update_buttons()

    def apply_preserve(self):
        if self.inspection is None:
            return
        i = self.inspection
        if not messagebox.askyesno(
            APP_NAME,
            f"将只修改 {i.disk.path} 的 MBR 第二分区项。\n"
            "第一个分区、引导代码和其它 MBR 字节将保持不变。\n\n确认继续？",
        ):
            return
        try:
            backup = apply_partition_table(i)
        except Exception as exc:
            log_path = _log_error(exc)
            detail = f"\n\n详细堆栈已写入：\n{log_path}" if log_path else ""
            messagebox.showerror(APP_NAME, f"写入失败：{exc}{detail}")
            self.status_var.set("写入失败或已停止")
            return
        messagebox.showinfo(APP_NAME, f"完成。MBR 备份已保存到：\n{backup}")
        self.status_var.set("已写入并回读验证 MBR；请重新插拔 U 盘后检查 Windows 磁盘管理")
        self._update_buttons()

    def apply_format(self):
        if self.inspection is None:
            return
        i = self.inspection
        if i.second_filesystem is not None:
            messagebox.showwarning(APP_NAME, "检测到已有文件系统，格式化按钮已被禁用以保护数据")
            return
        if not messagebox.askyesno(
            APP_NAME,
            f"危险操作：将把 {i.disk.path} 后半段建立为新的 FAT32 文件系统。\n"
            "后半段原有数据将不可按原文件系统使用。\n"
            "第一个分区不会被写入。\n\n确认格式化？",
        ):
            return
        try:
            backup = format_fat32_partition(i)
        except Exception as exc:
            log_path = _log_error(exc)
            detail = f"\n\n详细堆栈已写入：\n{log_path}" if log_path else ""
            messagebox.showerror(APP_NAME, f"格式化失败：{exc}{detail}")
            self.status_var.set("格式化失败或已停止")
            return
        messagebox.showinfo(APP_NAME, f"FAT32 已建立。MBR 备份已保存到：\n{backup}")
        self.status_var.set("已完成 FAT32 元数据写入；请重新插拔 U 盘并检查")
        self._update_buttons()

    def apply_rebuild(self):
        if self.inspection is None:
            return
        i = self.inspection
        if not messagebox.askyesno(
            APP_NAME,
            f"危险操作：将清空并重建 {i.disk.path}。\n"
            f"容量：{format_bytes(i.disk.size_bytes)}\n\n"
            "U 盘中所有原有文件、分区和文件系统都会失去正常访问。\n"
            "将创建：前面 10MB FAT12 + 后面全部空间 FAT32。\n\n"
            "请确认选择的确实是目标 U 盘，继续吗？",
        ):
            return
        try:
            mbr_backup, first_backup = rebuild_disk(i)
        except Exception as exc:
            log_path = _log_error(exc)
            detail = f"\n\n详细堆栈已写入：\n{log_path}" if log_path else ""
            messagebox.showerror(APP_NAME, f"重建失败：{exc}{detail}")
            self.status_var.set("重建失败或已停止")
            return
        messagebox.showinfo(
            APP_NAME,
            "重建完成，且已回读验证。\n\n"
            f"MBR 备份：\n{mbr_backup}\n\n"
            f"原第一分区区域备份：\n{first_backup}",
        )
        self.status_var.set("已完成 10MB FAT12 + 剩余空间 FAT32 重建；请重新插拔 U 盘")
        self._update_buttons()

    def apply_restore(self):
        if self.inspection is None:
            return
        i = self.inspection
        if not messagebox.askyesno(
            APP_NAME,
            f"危险操作：将恢复 {i.disk.path} 为单个分区。\n"
            f"容量：{format_bytes(i.disk.size_bytes)}\n\n"
            "U 盘中所有原有分区、文件系统和文件都会失去正常访问。\n"
            "将创建：一个从 LBA 2048 开始、占满全盘的 FAT32 空分区。\n"
            "这恢复不了原来的文件和原来的分区表。\n\n"
            "请确认选择的确实是目标 U 盘，继续吗？",
        ):
            return
        try:
            backup = restore_disk(i)
        except Exception as exc:
            log_path = _log_error(exc)
            detail = f"\n\n详细堆栈已写入：\n{log_path}" if log_path else ""
            messagebox.showerror(APP_NAME, f"恢复失败：{exc}{detail}")
            self.status_var.set("恢复失败或已停止")
            return
        messagebox.showinfo(
            APP_NAME,
            "恢复完成，且已回读验证。\n\n"
            f"MBR 备份：\n{backup}",
        )
        self.status_var.set("已恢复为单个 FAT32 分区；请重新插拔 U 盘")
        self._update_buttons()


def main() -> int:
    if os.name != "nt":
        print("U盘自适应分区工具只能在 Windows 上运行。")
        return 2
    if not ensure_admin():
        # Already relaunched elevated, or the user declined UAC / relaunch
        # failed (a message was shown). Either way this copy must exit.
        return 0
    app = App()
    app.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
