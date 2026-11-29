from __future__ import annotations

import hashlib
import os
import shutil
import struct
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Callable, Iterator

import pycdlib
from fs.errors import FSError
from pyfatfs.PyFat import PyFat
from pyfatfs.PyFatFS import PyFatFS
from pyfatfs._exceptions import PyFATException

from .core import Disk, SafetyError, discover_disks, is_elevated, resource_root, validate_target
from .diagnostics import engine_environment
from .images import BLOCK, copy_physical_image, open_physical_disk, validate_iso_architecture


PARTITION_START = 1024 * 1024
FAT_FILE_LIMIT = 0xFFFFFFFF


class HashingWriter:
    def __init__(self, stream, progress: Callable[[str], None], path: str):
        self.stream = stream
        self.digest = hashlib.sha256()
        self.size = 0
        self.progress = progress
        self.path = path
        self.next_update = 64 * 1024**2

    def write(self, data: bytes) -> int:
        written = self.stream.write(data)
        if written != len(data):
            raise SafetyError("The staged FAT filesystem write was incomplete.")
        self.digest.update(data)
        self.size += written
        if self.size >= self.next_update:
            self.progress(f"Staging {self.path}: {self.size // 1024**2} MiB; USB not opened")
            self.next_update = self.size + 64 * 1024**2
        return written


def verify_staged_file(filesystem: PyFatFS, path: str, expected: HashingWriter,
                       progress: Callable[[str], None]) -> None:
    digest = hashlib.sha256()
    size = 0
    next_update = 64 * 1024**2
    with filesystem.openbin(path, "r") as stream:
        while chunk := stream.read(BLOCK):
            digest.update(chunk)
            size += len(chunk)
            if size >= next_update:
                progress(f"Verifying staged {path}: {size // 1024**2} MiB; USB not opened")
                next_update = size + 64 * 1024**2
    if size != expected.size or digest.digest() != expected.digest.digest():
        raise SafetyError(f"Staged installer file verification failed: {path}")


def split_wim(source: Path, directory: Path) -> list[Path]:
    if sys.platform == "win32":
        system_root = os.environ.get("SystemRoot")
        if not system_root:
            raise SafetyError("Windows SystemRoot is unavailable; cannot locate DISM safely.")
        command = [
            str(Path(system_root) / "System32" / "dism.exe"),
            "/English", "/Split-Image", f"/ImageFile:{source}",
            f"/SWMFile:{directory / 'install.swm'}", "/FileSize:3800",
        ]
    else:
        bundled = resource_root() / "tools" / "wimlib-imagex"
        tool = str(bundled) if bundled.is_file() else (
            None if getattr(sys, "frozen", False) else shutil.which("wimlib-imagex")
        )
        if not tool:
            raise SafetyError(
                "This Windows ISO contains a WIM larger than FAT32 allows. "
                "The Linux wimlib-imagex tool is missing; rebuild the bundle "
                "or create the installer on a Windows host."
            )
        command = [tool, "split", str(source), str(directory / "install.swm"), "3800"]
    try:
        environment = engine_environment(Path(command[0])) if sys.platform.startswith("linux") else None
        result = subprocess.run(command, capture_output=True, text=True, errors="replace",
                                check=False, env=environment)
    except OSError as exc:
        raise SafetyError(f"Could not start the Windows image splitter: {exc}") from exc
    if result.returncode:
        raise SafetyError(f"Windows image splitting failed: {(result.stderr or result.stdout)[-4000:]}")
    parts = sorted(directory.glob("install*.swm"))
    if not parts or not (directory / "install.swm").is_file() or any(
        p.stat().st_size == 0 or p.stat().st_size > FAT_FILE_LIMIT for p in parts
    ):
        raise SafetyError("The image splitter did not produce valid FAT32-sized parts.")
    return parts


@contextmanager
def prepared_windows_installer(
    source: Path, maximum: int, architecture: str, progress: Callable[[str], None],
) -> Iterator[tuple[Path, int, str]]:
    if architecture not in ("x64", "arm64"):
        raise SafetyError("Choose x64 or ARM64 for the Windows installer.")
    source = source.resolve(strict=True)
    if not source.is_file() or source.suffix.lower() != ".iso":
        raise SafetyError("Choose a Windows installation ISO.")
    with tempfile.TemporaryDirectory(prefix="usb-os-windows-") as directory:
        root = Path(directory)
        staged_iso = root / "source.iso"
        progress("Staging the Windows ISO; USB has not been opened...")
        shutil.copyfile(source, staged_iso)
        validate_iso_architecture(staged_iso, architecture)
        image = pycdlib.PyCdlib()
        opened = False
        try:
            image.open(str(staged_iso))
            opened = True
            kind = "udf_path" if image.has_udf() else "joliet_path" if image.has_joliet() else None
            if not kind:
                raise SafetyError("Windows ISO must have an accessible UDF or Joliet filesystem.")
            files = []
            seen = set()
            for base, directories, names in image.walk(**{kind: "/"}):
                for name in directories + names:
                    if name in (".", "..") or any(c in name for c in ('/', '\\', ':', '\0')):
                        raise SafetyError("The ISO contains an unsafe filename.")
                    key = str(PurePosixPath(base) / name).casefold()
                    if key in seen:
                        raise SafetyError("The ISO contains case-conflicting filenames.")
                    seen.add(key)
                for name in names:
                    path = str(PurePosixPath(base) / name)
                    record = image.get_record(**{kind: path})
                    size = record.get_data_length() if kind == "udf_path" else record.data_length
                    files.append((path, size))
            paths = {path.casefold() for path, _ in files}
            if "/setup.exe" not in paths or "/sources/boot.wim" not in paths or not paths.intersection(
                {"/sources/install.wim", "/sources/install.esd", "/sources/install.swm"}
            ):
                raise SafetyError("The ISO does not contain recognizable Windows Setup image files.")
            oversized = [(path, size) for path, size in files if size > FAT_FILE_LIMIT]
            if any(path.casefold() != "/sources/install.wim" for path, _ in oversized):
                raise SafetyError("The ISO contains an oversized file other than install.wim; FAT32 cannot hold it.")
            split_parts = []
            if oversized:
                if any(path.startswith("/sources/install") and path.endswith(".swm") for path in paths):
                    raise SafetyError("The ISO contains both an oversized install.wim and split install images.")
                progress("Splitting install.wim for FAT32; USB has not been opened...")
                wim = root / "install.wim"
                with wim.open("wb") as output:
                    image.get_file_from_iso_fp(output, blocksize=BLOCK, **{kind: oversized[0][0]})
                if wim.stat().st_size != oversized[0][1]:
                    raise SafetyError("The install.wim extracted from the ISO is incomplete.")
                split_parts = split_wim(wim, root)
                files = [(path, size) for path, size in files if path != oversized[0][0]]
            total = sum(size for _, size in files) + sum(p.stat().st_size for p in split_parts)
            # Leave space for FAT metadata, directories and cluster rounding.
            estimated = total * 103 // 100 + len(files) * 32768 + 64 * 1024**2
            volume_size = max(256 * 1024**2, ((estimated + 1048575) // 1048576) * 1048576)
            image_size = PARTITION_START + volume_size
            if image_size > maximum or volume_size // 512 > 0xFFFFFFFF:
                raise SafetyError("The selected USB is too small for the staged Windows installer.")
            disk_image = root / "windows-installer.img"
            disk_image.touch()
            progress("Building a FAT32 UEFI installer image; USB has not been opened...")
            formatter = PyFat(offset=PARTITION_START)
            formatter.mkfs(str(disk_image), PyFat.FAT_TYPE_FAT32, size=volume_size, label="WININSTALL")
            formatter.close()
            filesystem = PyFatFS(str(disk_image), offset=PARTITION_START)
            try:
                for index, (path, expected_size) in enumerate(files, 1):
                    if index == 1 or index % 100 == 0:
                        progress(f"Building and verifying Windows installer files: {index}/{len(files)}")
                    filesystem.makedirs(str(PurePosixPath(path).parent), recreate=True)
                    with filesystem.openbin(path, "w") as output:
                        writer = HashingWriter(output, progress, path)
                        image.get_file_from_iso_fp(writer, blocksize=BLOCK, **{kind: path})
                    if writer.size != expected_size:
                        raise SafetyError(f"ISO file length changed while copying: {path}")
                    verify_staged_file(filesystem, path, writer, progress)
                for part in split_parts:
                    part_path = f"/sources/{part.name}"
                    with part.open("rb") as src, filesystem.openbin(part_path, "w") as dst:
                        writer = HashingWriter(dst, progress, part_path)
                        shutil.copyfileobj(src, writer, BLOCK)
                    verify_staged_file(filesystem, part_path, writer, progress)
            finally:
                filesystem.close()
        except (pycdlib.pycdlibexception.PyCdlibException, PyFATException, FSError) as exc:
            raise SafetyError(f"Could not build Windows installer media: {exc}") from exc
        finally:
            if opened:
                image.close()
        with disk_image.open("r+b") as output:
            # MBR FAT32 partition, with a matching hidden-sector count in both boot sectors.
            mbr = bytearray(512)
            mbr[446:462] = struct.pack("<B3sB3sII", 0x80, b"\xfe\xff\xff", 0x0C,
                                       b"\xfe\xff\xff", PARTITION_START // 512, volume_size // 512)
            mbr[510:512] = b"\x55\xaa"
            output.write(mbr)
            for offset in (PARTITION_START + 28, PARTITION_START + 6 * 512 + 28):
                output.seek(offset)
                output.write(struct.pack("<I", PARTITION_START // 512))
            output.flush()
            os.fsync(output.fileno())
        progress("Hashing staged installer image; USB has not been opened...")
        digest = hashlib.sha256()
        with disk_image.open("rb") as stream:
            while chunk := stream.read(BLOCK):
                digest.update(chunk)
        yield disk_image, image_size, digest.hexdigest()


def write_windows_installer(
    source: Path, selected: Disk, architecture: str, progress: Callable[[str], None],
) -> str:
    if not is_elevated():
        raise SafetyError("Administrator/root access is required.")
    validate_target(selected, discover_disks(), sys.platform, 1024 * 1024)
    with prepared_windows_installer(source, selected.size, architecture, progress) as (staged, size, digest):
        fresh = validate_target(selected, discover_disks(), sys.platform, size)
        with staged.open("rb") as image, open_physical_disk(fresh, size, required_sector=512) as target:
            try:
                copy_physical_image(image, target, size, fresh.size, digest, progress)
            except (OSError, SafetyError) as exc:
                raise SafetyError(f"USB write/verification failed; the disk may be partially overwritten: {exc}") from exc
    return digest
