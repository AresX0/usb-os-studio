import hashlib
import io
import lzma
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import pycdlib

from usb_os_studio.core import (
    Disk, SafetyError, build_command, default_qemu, download_url,
    firmware_candidates, host_architecture, validate_profile,
)
from usb_os_studio.images import (
    copy_and_verify, copy_physical_image, prepared_image, prepared_installer_iso, validate_iso_architecture,
    write_board_image, write_installer_iso,
)


class ArchitectureTests(unittest.TestCase):
    def test_windows_arm_host_is_detected_even_under_x64_emulation(self):
        kernel = MagicMock()

        def wow64(handle, process, native):
            process._obj.value = 0x8664
            native._obj.value = 0xAA64
            return True

        kernel.IsWow64Process2.side_effect = wow64
        with patch("usb_os_studio.core.sys.platform", "win32"), \
                patch("usb_os_studio.core.ctypes.WinDLL", return_value=kernel, create=True):
            self.assertEqual(host_architecture(), "arm64")

    def test_linux_arm_host_and_unknown_architecture(self):
        with patch("usb_os_studio.core.sys.platform", "linux"), \
                patch("usb_os_studio.core.os.environ", {}), \
                patch("usb_os_studio.core.platform.machine", return_value="aarch64"):
            self.assertEqual(host_architecture(), "arm64")
        with patch("usb_os_studio.core.sys.platform", "linux"), \
                patch("usb_os_studio.core.os.environ", {}), \
                patch("usb_os_studio.core.platform.machine", return_value="mips"):
            with self.assertRaises(SafetyError):
                host_architecture()

    def test_arm_uses_virt_usb_and_arm_cpu(self):
        disk = Disk("disk.img", "fixture", 128 * 1024**3, "fixture", True, False, False)
        command = build_command(Path("qemu"), Path("code"), Path("vars"), Path("arm.iso"),
                                disk, 4096, True, architecture="arm64")
        for option in ("virt", "max", "qemu-xhci,id=usb", "ramfb",
                       "scsi-cd,drive=installiso,bus=installscsi.0,bootindex=1"):
            self.assertIn(option, command)
        self.assertNotIn("q35", command)
        self.assertFalse(any("order=" in p or "once=" in p for p in command))
        self.assertFalse(any("ide-hd" in p for p in command))

    def test_cross_architecture_acceleration_is_blocked(self):
        disk = Disk("disk", "fixture", 128 * 1024**3, "fixture", True, False, False)
        with patch("usb_os_studio.core.host_architecture", return_value="x64"):
            with self.assertRaisesRegex(SafetyError, "Cross-architecture"):
                build_command(Path("qemu"), Path("code"), Path("vars"), None, disk,
                              4096, False, "kvm", "arm64")

    def test_profiles_refuse_unsupported_device_os_and_image_types(self):
        for architecture, target, os_name, raw in [
            ("x64", "Surface Pro 11 (Snapdragon)", "Windows", False),
            ("arm64", "Raspberry Pi 4", "Windows", True),
            ("arm64", "Raspberry Pi 5", "Ubuntu LTS", False),
            ("arm64", "Surface Pro 11 (Snapdragon)", "Kali", False),
            ("arm64", "Generic ARM64 UEFI device", "Debian", True),
        ]:
            with self.subTest(target=target, os=os_name), self.assertRaises(SafetyError):
                validate_profile(architecture, target, os_name, raw)
        validate_profile("arm64", "Raspberry Pi 5", "Ubuntu LTS", True)
        validate_profile("arm64", "Surface Pro 11 (Snapdragon)", "Windows", False)
        validate_profile("arm64", "Generic ARM64 UEFI device", "Debian", False)

    def test_arm_and_pi_download_links(self):
        self.assertIn("windows11arm64", download_url("Windows", "arm64", "Surface Pro 11 (Snapdragon)"))
        self.assertIn("raspberry-pi", download_url("Ubuntu LTS", "arm64", "Raspberry Pi 5"))
        self.assertIn("kali-arm", download_url("Kali", "arm64", "Raspberry Pi 4"))

    def test_embedded_engine_is_preferred_over_path(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            engine = root / "engine"
            engine.mkdir()
            import sys
            exe = engine / ("qemu-system-aarch64.exe" if sys.platform == "win32" else "qemu-system-aarch64")
            exe.write_bytes(b"fixture")
            with patch("usb_os_studio.core.resource_root", return_value=root), \
                    patch("usb_os_studio.core.shutil.which", return_value="wrong-system-qemu"):
                self.assertEqual(default_qemu("arm64"), str(exe))

    def test_arm_firmware_pair_is_auto_detected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "share").mkdir()
            for file in ("edk2-aarch64-code.fd", "edk2-arm-vars.fd"):
                (root / "share" / file).touch()
            code, variables = firmware_candidates(str(root / "qemu-system-aarch64.exe"), "arm64")
            self.assertTrue(code.endswith("edk2-aarch64-code.fd"))
            self.assertTrue(variables.endswith("edk2-arm-vars.fd"))

    def make_iso(self, path, loader, machine):
        data = bytearray(128)
        data[:2] = b"MZ"
        struct.pack_into("<I", data, 0x3C, 64)
        data[64:68] = b"PE\0\0"
        struct.pack_into("<H", data, 68, machine)
        iso = pycdlib.PyCdlib()
        iso.new(interchange_level=3)
        iso.add_directory("/EFI")
        iso.add_directory("/EFI/BOOT")
        iso.add_fp(io.BytesIO(data), len(data), f"/EFI/BOOT/{loader};1")
        iso.write(str(path))
        iso.close()

    def test_real_iso_loader_architecture_is_checked(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "arm.iso"
            self.make_iso(path, "BOOTAA64.EFI", 0xAA64)
            validate_iso_architecture(path, "arm64")
            with self.assertRaisesRegex(SafetyError, "BOOTX64"):
                validate_iso_architecture(path, "x64")
            self.make_iso(path, "BOOTAA64.EFI", 0x8664)
            with self.assertRaisesRegex(SafetyError, "does not match"):
                validate_iso_architecture(path, "arm64")

    def test_corrupt_iso_is_an_explicit_error(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bad.iso"
            path.write_bytes(b"corrupt")
            with self.assertRaises(SafetyError):
                validate_iso_architecture(path, "arm64")


class ImageWriterTests(unittest.TestCase):
    def image(self):
        data = bytearray(1024 * 1024)
        data[510:512] = b"\x55\xaa"
        data[1024:1032] = b"fixture!"
        return bytes(data)

    def hybrid_iso(self, path, loader="BOOTAA64.EFI", machine=0xAA64):
        ArchitectureTests().make_iso(path, loader, machine)
        data = bytearray(path.read_bytes())
        data.extend(b"\0" * (1024 * 1024 - len(data)))
        data[510:512] = b"\x55\xaa"
        data[450] = 0xEF
        struct.pack_into("<I", data, 454, 1)
        struct.pack_into("<I", data, 458, 100)
        path.write_bytes(data)
        return data

    def test_raw_and_xz_images_are_staged_and_hash_checked(self):
        with tempfile.TemporaryDirectory() as directory:
            data = self.image()
            for name in ("pi.img", "pi.img.xz"):
                path = Path(directory) / name
                path.write_bytes(lzma.compress(data) if name.endswith(".xz") else data)
                with prepared_image(path, len(data), lambda message: None) as (staged, size, digest):
                    self.assertEqual(staged.read_bytes(), data)
                    self.assertEqual(size, len(data))
                    self.assertEqual(digest, hashlib.sha256(data).hexdigest())
                    self.assertNotEqual(staged, path)
                self.assertFalse(staged.exists())

    def test_invalid_or_oversized_images_are_rejected_before_writes(self):
        with tempfile.TemporaryDirectory() as directory:
            cases = [
                ("bad.img", b"bad", 1024 * 1024),
                ("bad.img", b"\0" * 1024 * 1024, 1024 * 1024),
                ("large.img.xz", lzma.compress(self.image()), 512),
                ("corrupt.img.xz", b"corrupt", 1024 * 1024),
                ("not.iso", self.image(), 1024 * 1024),
            ]
            for name, data, maximum in cases:
                path = Path(directory) / name
                path.write_bytes(data)
                with self.subTest(name=name), self.assertRaises(SafetyError):
                    with prepared_image(path, maximum, lambda message: None):
                        self.fail("Invalid image was accepted")

    def test_regular_file_write_and_full_readback(self):
        data = self.image()
        with tempfile.TemporaryFile("w+b") as disk:
            disk.write(b"\xff" * (len(data) + 512))
            disk.seek(0)
            copy_and_verify(io.BytesIO(data), disk, len(data), hashlib.sha256(data).hexdigest(), lambda message: None)
            disk.seek(0)
            self.assertEqual(disk.read(len(data)), data)
            self.assertEqual(disk.read(), b"\xff" * 512)

    def test_readback_mismatch_is_not_success(self):
        data = self.image()
        with tempfile.TemporaryFile("w+b") as disk:
            with self.assertRaisesRegex(SafetyError, "mismatch"):
                copy_and_verify(io.BytesIO(data), disk, len(data), "wrong-hash", lambda message: None)

    def test_capacity_mismatch_does_not_write(self):
        target = io.BytesIO(b"untouched")
        with self.assertRaisesRegex(SafetyError, "does not fit"):
            copy_physical_image(io.BytesIO(b"data"), target, 4, 3, "hash", lambda message: None)
        self.assertEqual(target.getvalue(), b"untouched")

    def test_no_physical_open_when_privilege_is_missing(self):
        with patch("usb_os_studio.images.is_elevated", return_value=False), \
                patch("usb_os_studio.images.open_physical_disk") as opener:
            with self.assertRaises(SafetyError):
                write_board_image(Path("pi.img"), None, lambda message: None)
            opener.assert_not_called()

    def test_disk_identity_is_revalidated_after_staging(self):
        from dataclasses import replace
        import sys
        disk = Disk(r"\\.\PhysicalDrive99" if sys.platform == "win32" else "/dev/sdz",
                    "fixture", 1024 * 1024, "original", True, False, False, True)
        with tempfile.TemporaryDirectory() as directory:
            image = Path(directory) / "pi.img"
            image.write_bytes(self.image())
            with patch("usb_os_studio.images.is_elevated", return_value=True), \
                    patch("usb_os_studio.images.discover_disks", side_effect=[[disk], [replace(disk, identity="replacement")]]), \
                    patch("usb_os_studio.images.open_physical_disk") as opener:
                with self.assertRaisesRegex(SafetyError, "identity changed"):
                    write_board_image(image, disk, lambda message: None)
                opener.assert_not_called()

    def test_installer_iso_stages_and_checks_architecture_and_hybrid_partition(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "installer.iso"
            data = self.hybrid_iso(path)
            with prepared_installer_iso(path, len(data), "arm64", lambda message: None) as (staged, size, digest):
                self.assertEqual(staged.read_bytes(), data)
                self.assertEqual(size, len(data))
                self.assertEqual(digest, hashlib.sha256(data).hexdigest())
            self.assertFalse(staged.exists())
            with self.assertRaisesRegex(SafetyError, "BOOTX64"):
                with prepared_installer_iso(path, len(data), "x64", lambda message: None):
                    self.fail("Wrong architecture accepted")
            with self.assertRaisesRegex(SafetyError, "larger"):
                with prepared_installer_iso(path, len(data) - 1, "arm64", lambda message: None):
                    self.fail("Oversized image accepted")
            data[450] = 0
            path.write_bytes(data)
            with self.assertRaisesRegex(SafetyError, "hybrid"):
                with prepared_installer_iso(path, len(data), "arm64", lambda message: None):
                    self.fail("Non-hybrid image accepted")

    def test_installer_rechecks_identity_before_opening_disk(self):
        from dataclasses import replace
        disk = Disk(r"\\.\PhysicalDrive99" if sys.platform == "win32" else "/dev/sdz",
                    "fixture", 1024 * 1024, "original", True, False, False, True)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "installer.iso"
            self.hybrid_iso(path, "BOOTX64.EFI", 0x8664)
            with patch("usb_os_studio.images.is_elevated", return_value=True), \
                    patch("usb_os_studio.images.discover_disks", side_effect=[[disk], [replace(disk, identity="replacement")]]), \
                    patch("usb_os_studio.images.open_physical_disk") as opener:
                with self.assertRaisesRegex(SafetyError, "identity changed"):
                    write_installer_iso(path, disk, "x64", lambda message: None)
                opener.assert_not_called()

    def test_non_hybrid_installer_never_opens_disk(self):
        disk = Disk(r"\\.\PhysicalDrive99" if sys.platform == "win32" else "/dev/sdz",
                    "fixture", 1024 * 1024, "original", True, False, False, True)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "installer.iso"
            path.write_bytes(b"\0" * (1024 * 1024))
            with patch("usb_os_studio.images.is_elevated", return_value=True), \
                    patch("usb_os_studio.images.discover_disks", return_value=[disk]), \
                    patch("usb_os_studio.images.open_physical_disk") as opener:
                with self.assertRaisesRegex(SafetyError, "hybrid"):
                    write_installer_iso(path, disk, "x64", lambda message: None)
                opener.assert_not_called()

    def test_installer_writer_uses_verified_regular_file_target(self):
        from contextlib import contextmanager
        disk = Disk(r"\\.\PhysicalDrive99" if sys.platform == "win32" else "/dev/sdz",
                    "fixture", 1024 * 1024 + 128 * 1024, "original", True, False, False, True)
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryFile("w+b") as output:
            path = Path(directory) / "installer.iso"
            data = self.hybrid_iso(path, "BOOTX64.EFI", 0x8664)
            output.write(b"\xff" * disk.size)

            @contextmanager
            def open_fixture(selected, size):
                self.assertEqual(selected, disk)
                self.assertEqual(size, len(data))
                yield output

            with patch("usb_os_studio.images.is_elevated", return_value=True), \
                    patch("usb_os_studio.images.discover_disks", return_value=[disk]), \
                    patch("usb_os_studio.images.open_physical_disk", side_effect=open_fixture):
                digest = write_installer_iso(path, disk, "x64", lambda message: None)
            output.seek(0)
            self.assertEqual(output.read(len(data)), data)
            self.assertEqual(output.read(), b"\0" * (128 * 1024))
            self.assertEqual(digest, hashlib.sha256(data).hexdigest())


if __name__ == "__main__":
    unittest.main()
