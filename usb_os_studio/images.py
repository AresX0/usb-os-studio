from __future__ import annotations

import ctypes
import hashlib
import io
import lzma
import os
import stat
import struct
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO, Callable, Iterator

import pycdlib

from .core import Disk, SafetyError, discover_disks, is_elevated, validate_target


BLOCK = 1024 * 1024


def validate_iso_architecture(path: Path, architecture: str) -> None:
    loader = "BOOTAA64.EFI" if architecture == "arm64" else "BOOTX64.EFI"
    expected = 0xAA64 if architecture == "arm64" else 0x8664
    image = pycdlib.PyCdlib()
    opened = False
    try:
        image.open(str(path))
        opened = True
        candidates = [{"iso_path": f"/EFI/BOOT/{loader};1"}, {"iso_path": f"/EFI/BOOT/{loader}"}]
        if image.has_joliet():
            candidates += [{"joliet_path": f"/efi/boot/{loader.lower()}"},
                           {"joliet_path": f"/EFI/BOOT/{loader}"}]
        if image.has_udf():
            candidates += [{"udf_path": f"/efi/boot/{loader.lower()}"},
                           {"udf_path": f"/EFI/BOOT/{loader}"}]
        for candidate in candidates:
            output = io.BytesIO()
            try:
                image.get_file_from_iso_fp(output, **candidate)
            except pycdlib.pycdlibexception.PyCdlibInvalidInput:
                continue
            data = output.getvalue()
            if len(data) < 64 or data[:2] != b"MZ":
                raise SafetyError(f"{loader} is not a valid EFI executable.")
            offset = struct.unpack_from("<I", data, 0x3C)[0]
            if offset + 6 > len(data) or data[offset:offset + 4] != b"PE\0\0":
                raise SafetyError(f"{loader} has an invalid PE header.")
            if struct.unpack_from("<H", data, offset + 4)[0] != expected:
                raise SafetyError(f"The ISO's EFI loader does not match {architecture}.")
            return
        raise SafetyError(
            f"The ISO has no accessible EFI/BOOT/{loader}. "
            f"Choose a UEFI {architecture} installer ISO, not another architecture or a Pi image."
        )
    except pycdlib.pycdlibexception.PyCdlibException as exc:
        raise SafetyError(f"Cannot inspect the ISO's EFI loader: {exc}") from exc
    finally:
        if opened:
            image.close()


@contextmanager
def prepared_image(source: Path, maximum: int, progress: Callable[[str], None]) -> Iterator[tuple[Path, int, str]]:
    source = source.resolve(strict=True)
    if not source.is_file() or not (source.name.lower().endswith(".img") or source.name.lower().endswith(".img.xz")):
        raise SafetyError("Raspberry Pi requires a board-specific .img or .img.xz disk image.")
    # Stage even uncompressed images: source changes cannot alter the subsequent write.
    with tempfile.TemporaryDirectory(prefix="usb-os-image-") as directory:
        staged = Path(directory) / "disk.img"
        digest = hashlib.sha256()
        size = 0
        progress("Validating and staging disk image on the host; USB has not been opened...")
        with source.open("rb") as raw:
            reader = lzma.LZMAFile(raw) if source.name.lower().endswith(".xz") else raw
            try:
                with staged.open("wb") as output:
                    while chunk := reader.read(BLOCK):
                        size += len(chunk)
                        if size > maximum:
                            raise SafetyError("The expanded image is larger than the selected USB disk.")
                        digest.update(chunk)
                        output.write(chunk)
                if size < 1024 * 1024 or size % 512:
                    raise SafetyError("The disk image must be at least 1 MiB and sector-aligned.")
                with staged.open("rb") as check:
                    header = check.read(512)
                if header[510:512] != b"\x55\xaa":
                    raise SafetyError("No bootable disk partition-table signature found; refusing image write.")
            except lzma.LZMAError as exc:
                raise SafetyError(f"The compressed image is corrupt: {exc}") from exc
            finally:
                if reader is not raw:
                    reader.close()
        yield staged, size, digest.hexdigest()


@contextmanager
def prepared_installer_iso(
    source: Path, maximum: int, architecture: str, progress: Callable[[str], None],
) -> Iterator[tuple[Path, int, str]]:
    if architecture not in ("x64", "arm64"):
        raise SafetyError("Choose x64 or ARM64 for the installer ISO.")
    source = source.resolve(strict=True)
    if not source.is_file() or source.suffix.lower() != ".iso":
        raise SafetyError("Choose a Linux installer ISO.")
    with tempfile.TemporaryDirectory(prefix="usb-os-installer-") as directory:
        staged = Path(directory) / "installer.iso"
        digest = hashlib.sha256()
        size = 0
        progress("Staging the ISO on the host; USB has not been opened...")
        with source.open("rb") as image, staged.open("wb") as output:
            while chunk := image.read(BLOCK):
                size += len(chunk)
                if size > maximum:
                    raise SafetyError("The ISO is larger than the selected USB disk.")
                digest.update(chunk)
                output.write(chunk)
        if size < 1024 * 1024 or size % 512:
            raise SafetyError("The ISO must be at least 1 MiB and sector-aligned.")
        with staged.open("rb") as image:
            mbr = image.read(512)
        if mbr[510:512] != b"\x55\xaa" or not any(
            mbr[offset + 4] and struct.unpack_from("<I", mbr, offset + 12)[0]
            for offset in range(446, 510, 16)
        ):
            raise SafetyError(
                "This ISO has no recognizable hybrid USB partition table. "
                "It cannot be written directly as a USB installer."
            )
        validate_iso_architecture(staged, architecture)
        yield staged, size, digest.hexdigest()


@contextmanager
def open_physical_disk(disk: Disk, image_size: int, required_sector: int | None = None) -> Iterator[BinaryIO]:
    if sys.platform == "win32":
        import msvcrt
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateFileW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        ]
        kernel.CreateFileW.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.DeviceIoControl.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
            ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
        ]
        kernel.DeviceIoControl.restype = wintypes.BOOL
        handle = kernel.CreateFileW(disk.path, 0xC0000000, 0, None, 3, 0, None)
        if handle == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            length = ctypes.c_longlong()
            returned = wintypes.DWORD()
            if not kernel.DeviceIoControl(handle, 0x7405C, None, 0, ctypes.byref(length), 8,
                                          ctypes.byref(returned), None):
                raise ctypes.WinError(ctypes.get_last_error())
            if length.value != disk.size:
                raise SafetyError("Opened disk capacity changed. Refusing writes.")
            geometry = ctypes.create_string_buffer(256)
            if not kernel.DeviceIoControl(handle, 0x700A0, None, 0, geometry, len(geometry),
                                          ctypes.byref(returned), None):
                raise ctypes.WinError(ctypes.get_last_error())
            sector = struct.unpack_from("<I", geometry.raw, 20)[0]
            if not sector or image_size % sector:
                raise SafetyError("The image size does not align to this disk's logical sector size.")
            if required_sector is not None and sector != required_sector:
                raise SafetyError(f"This image requires a {required_sector}-byte logical-sector USB disk.")
            fd = msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY)
        except (OSError, SafetyError):
            kernel.CloseHandle(handle)
            raise
    else:
        import fcntl

        fd = os.open(disk.path, os.O_RDWR | os.O_EXCL)
        try:
            if not stat.S_ISBLK(os.fstat(fd).st_mode):
                raise SafetyError("The selected device is not a physical block device.")
            capacity = struct.unpack("Q", fcntl.ioctl(fd, 0x80081272, b"\0" * 8))[0]
            if capacity != disk.size:
                raise SafetyError("Opened disk capacity changed. Refusing writes.")
            sector = struct.unpack("I", fcntl.ioctl(fd, 0x1268, b"\0" * 4))[0]
            if not sector or image_size % sector:
                raise SafetyError("The image size does not align to this disk's logical sector size.")
            if required_sector is not None and sector != required_sector:
                raise SafetyError(f"This image requires a {required_sector}-byte logical-sector USB disk.")
        except (OSError, SafetyError):
            os.close(fd)
            raise
    with os.fdopen(fd, "r+b", buffering=0) as stream:
        yield stream


def copy_and_verify(
    source: BinaryIO, target: BinaryIO, size: int, expected_hash: str,
    progress: Callable[[str], None],
) -> None:
    remaining = size
    while remaining:
        chunk = source.read(min(BLOCK, remaining))
        if not chunk:
            raise SafetyError("Staged image ended early. USB is incomplete.")
        view = memoryview(chunk)
        while view:
            written = target.write(view)
            if not written:
                raise SafetyError("USB write made no progress. USB is incomplete.")
            view = view[written:]
        remaining -= len(chunk)
        progress(f"Writing USB: {(size - remaining) * 100 // size}% - do not disconnect")
    target.flush()
    os.fsync(target.fileno())
    target.seek(0)
    digest = hashlib.sha256()
    remaining = size
    while remaining:
        chunk = target.read(min(BLOCK, remaining))
        if not chunk:
            raise SafetyError("USB read-back ended early. Verification failed.")
        digest.update(chunk)
        remaining -= len(chunk)
        progress(f"Verifying USB read-back: {(size - remaining) * 100 // size}%")
    if digest.hexdigest() != expected_hash:
        raise SafetyError("USB SHA256 read-back mismatch. Do not use this drive.")


def copy_physical_image(
    source: BinaryIO, target: BinaryIO, size: int, capacity: int, expected_hash: str,
    progress: Callable[[str], None],
) -> None:
    if size <= 0 or capacity < size:
        raise SafetyError("The image does not fit the selected disk.")
    # An old backup GPT at the physical end can conflict with the new image.
    tail_size = min(128 * 1024, capacity - size)
    if tail_size:
        target.seek(capacity - tail_size)
        if target.write(b"\0" * tail_size) != tail_size:
            raise SafetyError("Could not clear the old partition-table backup.")
    target.seek(0)
    copy_and_verify(source, target, size, expected_hash, progress)
    if tail_size:
        target.seek(capacity - tail_size)
        if target.read(tail_size) != b"\0" * tail_size:
            raise SafetyError("Could not verify removal of the old partition-table backup.")


def write_board_image(source: Path, selected: Disk, progress: Callable[[str], None]) -> str:
    if not is_elevated():
        raise SafetyError("Administrator/root access is required.")
    validate_target(selected, discover_disks(), sys.platform, 1024 * 1024)
    with prepared_image(source, selected.size, progress) as (staged, size, digest):
        fresh = validate_target(selected, discover_disks(), sys.platform, size)
        with staged.open("rb") as image, open_physical_disk(fresh, size) as target:
            try:
                copy_physical_image(image, target, size, fresh.size, digest, progress)
            except (OSError, SafetyError) as exc:
                raise SafetyError(f"USB write/verification failed; the disk may be partially overwritten: {exc}") from exc
    return digest


def write_installer_iso(
    source: Path, selected: Disk, architecture: str, progress: Callable[[str], None],
) -> str:
    if not is_elevated():
        raise SafetyError("Administrator/root access is required.")
    validate_target(selected, discover_disks(), sys.platform, 1024 * 1024)
    with prepared_installer_iso(source, selected.size, architecture, progress) as (staged, size, digest):
        fresh = validate_target(selected, discover_disks(), sys.platform, size)
        with staged.open("rb") as image, open_physical_disk(fresh, size) as target:
            try:
                copy_physical_image(image, target, size, fresh.size, digest, progress)
            except (OSError, SafetyError) as exc:
                raise SafetyError(f"USB write/verification failed; the disk may be partially overwritten: {exc}") from exc
    return digest
