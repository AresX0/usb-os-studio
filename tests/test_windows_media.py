import hashlib
import io
import struct
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pycdlib
from pyfatfs.PyFatFS import PyFatFS

from usb_os_studio.core import Disk, SafetyError
from usb_os_studio.windows_media import (
    PARTITION_START, prepared_windows_installer, split_wim, write_windows_installer,
)


class WindowsMediaTests(unittest.TestCase):
    def make_iso(self, path, include_install=True, install_data=b"fixture windows image"):
        image = pycdlib.PyCdlib()
        image.new(interchange_level=3, joliet=3)
        for iso, joliet in (("/EFI", "/efi"), ("/EFI/BOOT", "/efi/boot"), ("/SOURCES", "/sources")):
            image.add_directory(iso, joliet_path=joliet)
        loader = bytearray(128)
        loader[:2] = b"MZ"
        struct.pack_into("<I", loader, 0x3C, 64)
        loader[64:68] = b"PE\0\0"
        struct.pack_into("<H", loader, 68, 0x8664)
        files = [
            ("/EFI/BOOT/BOOTX64.EFI;1", "/efi/boot/bootx64.efi", bytes(loader)),
            ("/SOURCES/BOOT.WIM;1", "/sources/boot.wim", b"fixture boot image"),
            ("/SETUP.EXE;1", "/setup.exe", b"fixture setup"),
        ]
        if include_install:
            files.append(("/SOURCES/INSTALL.WIM;1", "/sources/install.wim", install_data))
        for iso, joliet, data in files:
            image.add_fp(io.BytesIO(data), len(data), iso, joliet_path=joliet)
        image.write(str(path))
        image.close()

    def test_builds_mbr_fat32_installer_with_expected_files(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "windows.iso"
            self.make_iso(source)
            with prepared_windows_installer(source, 512 * 1024**2, "x64", lambda _: None) as (image, size, digest):
                self.assertEqual(image.stat().st_size, size)
                with image.open("rb") as stream:
                    mbr = stream.read(512)
                    self.assertEqual(mbr[510:512], b"\x55\xaa")
                    self.assertEqual(mbr[450], 0x0C)
                    self.assertEqual(struct.unpack_from("<I", mbr, 454)[0], PARTITION_START // 512)
                    stream.seek(PARTITION_START + 28)
                    self.assertEqual(struct.unpack("<I", stream.read(4))[0], PARTITION_START // 512)
                    stream.seek(0)
                    actual = hashlib.sha256()
                    while chunk := stream.read(1024 * 1024):
                        actual.update(chunk)
                    self.assertEqual(digest, actual.hexdigest())
                fat = PyFatFS(str(image), offset=PARTITION_START, read_only=True)
                try:
                    with fat.openbin("/sources/install.wim") as stream:
                        self.assertEqual(stream.read(), b"fixture windows image")
                    with fat.openbin("/efi/boot/bootx64.efi") as stream:
                        self.assertEqual(stream.read(2), b"MZ")
                finally:
                    fat.close()
            self.assertFalse(image.exists())

    def test_missing_install_image_and_wrong_architecture_are_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "windows.iso"
            self.make_iso(source, include_install=False)
            with self.assertRaisesRegex(SafetyError, "recognizable Windows"):
                with prepared_windows_installer(source, 512 * 1024**2, "x64", lambda _: None):
                    self.fail("Incomplete ISO accepted")
            with self.assertRaisesRegex(SafetyError, "BOOTAA64"):
                with prepared_windows_installer(source, 512 * 1024**2, "arm64", lambda _: None):
                    self.fail("Wrong architecture accepted")

    def test_oversized_non_wim_file_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "windows.iso"
            self.make_iso(source)
            with patch("usb_os_studio.windows_media.FAT_FILE_LIMIT", 100), \
                    self.assertRaisesRegex(SafetyError, "oversized file other"):
                with prepared_windows_installer(source, 512 * 1024**2, "x64", lambda _: None):
                    self.fail("Oversized non-WIM accepted")

    def test_splitter_failures_are_reported(self):
        result = type("Result", (), {"returncode": 1, "stdout": "", "stderr": "split failed"})()
        with tempfile.TemporaryDirectory() as directory, \
                patch("usb_os_studio.windows_media.sys.platform", "win32"), \
                patch.dict("usb_os_studio.windows_media.os.environ", {"SystemRoot": r"C:\Windows"}), \
                patch("usb_os_studio.windows_media.subprocess.run", return_value=result):
            with self.assertRaisesRegex(SafetyError, "split failed"):
                split_wim(Path("install.wim"), Path(directory))

    def test_split_install_wim_replaces_original_in_fat_image(self):
        def fake_split(source, directory):
            self.assertEqual(source.read_bytes(), b"x" * 300)
            part = directory / "install.swm"
            part.write_bytes(b"split image")
            return [part]

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "windows.iso"
            self.make_iso(source, install_data=b"x" * 300)
            with patch("usb_os_studio.windows_media.FAT_FILE_LIMIT", 256), \
                    patch("usb_os_studio.windows_media.split_wim", side_effect=fake_split):
                with prepared_windows_installer(source, 512 * 1024**2, "x64", lambda _: None) as (image, _, _):
                    fat = PyFatFS(str(image), offset=PARTITION_START, read_only=True)
                    try:
                        self.assertFalse(fat.exists("/sources/install.wim"))
                        with fat.openbin("/sources/install.swm") as stream:
                            self.assertEqual(stream.read(), b"split image")
                    finally:
                        fat.close()

    def test_disk_writer_clears_and_verifies_old_gpt_backup(self):
        import sys
        disk = Disk(r"\\.\PhysicalDrive99" if sys.platform == "win32" else "/dev/sdz",
                    "fixture", 2 * 1024 * 1024, "test", True, False, False, True)
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryFile("w+b") as output:
            image = Path(directory) / "image"
            data = b"x" * (1024 * 1024)
            image.write_bytes(data)
            output.write(b"\xff" * disk.size)
            digest = hashlib.sha256(data).hexdigest()

            @contextmanager
            def prepared(*args):
                yield image, len(data), digest

            @contextmanager
            def opened(selected, size, required_sector):
                self.assertEqual(selected, disk)
                self.assertEqual(required_sector, 512)
                yield output

            with patch("usb_os_studio.windows_media.is_elevated", return_value=True), \
                    patch("usb_os_studio.windows_media.discover_disks", return_value=[disk]), \
                    patch("usb_os_studio.windows_media.prepared_windows_installer", side_effect=prepared), \
                    patch("usb_os_studio.windows_media.open_physical_disk", side_effect=opened):
                self.assertEqual(write_windows_installer(Path("windows.iso"), disk, "x64", lambda _: None), digest)
            output.seek(0)
            self.assertEqual(output.read(len(data)), data)
            output.seek(disk.size - 33 * 512)
            self.assertEqual(output.read(), b"\0" * (33 * 512))

    def test_windows_writer_never_opens_replaced_disk(self):
        import sys
        from dataclasses import replace
        disk = Disk(r"\\.\PhysicalDrive99" if sys.platform == "win32" else "/dev/sdz",
                    "fixture", 1024 * 1024, "test", True, False, False, True)

        @contextmanager
        def staged(*args):
            yield Path("unused"), disk.size, "hash"

        with patch("usb_os_studio.windows_media.is_elevated", return_value=True), \
                patch("usb_os_studio.windows_media.discover_disks",
                      side_effect=[[disk], [replace(disk, identity="replacement")]]), \
                patch("usb_os_studio.windows_media.prepared_windows_installer", side_effect=staged), \
                patch("usb_os_studio.windows_media.open_physical_disk") as opener:
            with self.assertRaisesRegex(SafetyError, "identity changed"):
                write_windows_installer(Path("windows.iso"), disk, "x64", lambda _: None)
            opener.assert_not_called()


if __name__ == "__main__":
    unittest.main()
