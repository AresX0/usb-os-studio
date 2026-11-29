import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from usb_os_studio.core import (
    Disk, SafetyError, build_command, parse_linux, parse_windows,
    run_json, validate_iso, validate_target,
    validate_engine,
)


GIB = 1024**3
USB = Disk(r"\\.\PhysicalDrive3", "External SSD", 128 * GIB, "unique-123", True, False, False, True)


class DiskSafetyTests(unittest.TestCase):
    def test_accepts_offline_usb_on_windows(self):
        self.assertEqual(validate_target(USB, [USB], "win32", 64 * GIB), USB)

    def test_accepts_unmounted_linux_usb(self):
        disk = replace(USB, path="/dev/sdb", offline=False)
        self.assertEqual(validate_target(disk, [disk], "linux", 32 * GIB), disk)

    def test_refuses_unsafe_disks(self):
        cases = [
            ([], "win32"),
            ([replace(USB, identity="changed")], "win32"),
            ([replace(USB, size=256 * GIB)], "win32"),
            ([replace(USB, model="Other SSD")], "win32"),
            ([replace(USB, identity="")], "win32"),
            ([replace(USB, usb=False)], "win32"),
            ([replace(USB, system=True)], "win32"),
            ([replace(USB, readonly=True)], "win32"),
            ([replace(USB, offline=False)], "win32"),
            ([replace(USB, mounted=True)], "linux"),
            ([USB, USB], "win32"),
            ([USB, replace(USB, path=r"\\.\PhysicalDrive4")], "win32"),
            ([USB], "darwin"),
        ]
        for fresh, host in cases:
            with self.subTest(fresh=fresh, host=host), self.assertRaises(SafetyError):
                validate_target(USB, fresh, host, 64 * GIB)

    def test_minimum_size_is_enforced(self):
        small = replace(USB, size=16 * GIB)
        with self.assertRaisesRegex(SafetyError, "at least"):
            validate_target(small, [small], "win32", 32 * GIB)

    def test_invalid_physical_path_is_rejected(self):
        for path, host in [("C:\\data.img", "win32"), ("/tmp/disk.img", "linux")]:
            disk = replace(USB, path=path)
            with self.subTest(host=host), self.assertRaisesRegex(SafetyError, "path"):
                validate_target(disk, [disk], host, 32 * GIB)

    def test_windows_parser_does_not_coerce_safety_flags(self):
        row = dict(number=3, model="SSD", size=str(128 * GIB), identity="serial",
                   usb=True, system=False, mounted=False, offline=True, readonly=False)
        self.assertEqual(parse_windows([row])[0].path, r"\\.\PhysicalDrive3")
        for key, value in [("system", "false"), ("offline", None), ("identity", None), ("number", "3")]:
            with self.subTest(key=key), self.assertRaises(SafetyError):
                parse_windows([{**row, key: value}])

    def test_windows_parser_requires_array(self):
        with self.assertRaises(SafetyError):
            parse_windows({})

    def linux_tree(self, mount=None):
        return {"blockdevices": [{
            "path": "/dev/sdb", "type": "disk", "size": 128 * GIB, "model": "SSD",
            "serial": "abc", "wwn": "", "tran": "usb", "ro": False, "mountpoints": [None],
            "children": [{
                "path": "/dev/sdb1", "type": "part", "ro": False, "mountpoints": [None],
                "children": [{"path": "/dev/mapper/root", "type": "crypt",
                              "ro": False, "mountpoints": [mount]}],
            }],
        }]}

    def test_nested_system_mount_and_swap_are_blocked(self):
        for mount in ("/", "/boot/efi", "/home", "[SWAP]"):
            with self.subTest(mount=mount):
                disk = parse_linux(self.linux_tree(mount))[0]
                self.assertTrue(disk.system)
                with self.assertRaises(SafetyError):
                    validate_target(disk, [disk], "linux", 32 * GIB)

    def test_any_nested_mount_is_blocked(self):
        disk = parse_linux(self.linux_tree("/media/usb"))[0]
        self.assertTrue(disk.mounted)
        with self.assertRaises(SafetyError):
            validate_target(disk, [disk], "linux", 32 * GIB)

    def test_linux_missing_safety_metadata_fails_closed(self):
        for key in ("mountpoints", "ro"):
            tree = self.linux_tree()
            del tree["blockdevices"][0]["children"][0][key]
            with self.subTest(key=key), self.assertRaises(SafetyError):
                parse_linux(tree)
        tree = self.linux_tree()
        tree["blockdevices"][0]["children"] = ["not a device node"]
        with self.assertRaisesRegex(SafetyError, "device node"):
            parse_linux(tree)

    def test_linux_invalid_readonly_metadata_fails_closed(self):
        tree = self.linux_tree()
        tree["blockdevices"][0]["ro"] = "false"
        with self.assertRaises(SafetyError):
            parse_linux(tree)

    def test_linux_missing_identity_blocks_launch(self):
        tree = self.linux_tree()
        tree["blockdevices"][0]["serial"] = None
        disk = parse_linux(tree)[0]
        with self.assertRaises(SafetyError):
            validate_target(disk, [disk], "linux", 32 * GIB)

    def test_discovery_errors_are_explicit(self):
        with patch("usb_os_studio.core.subprocess.run", side_effect=OSError("not found")):
            with self.assertRaisesRegex(SafetyError, "not found"):
                run_json(["lsblk"])
        result = type("Result", (), {"returncode": 0, "stdout": "not json"})()
        with patch("usb_os_studio.core.subprocess.run", return_value=result):
            with self.assertRaisesRegex(SafetyError, "invalid JSON"):
                run_json(["lsblk"])


class ImageAndCommandTests(unittest.TestCase):
    def test_matching_firmware_pair_and_qemu_are_required(self):
        with tempfile.TemporaryDirectory() as directory:
            qemu = Path(directory) / "qemu.exe"
            code = Path(directory) / "code.fd"
            variables = Path(directory) / "vars.fd"
            qemu.write_bytes(b"fake executable; subprocess is mocked")
            code.write_bytes(b"\0" * (1792 * 1024))
            variables.write_bytes(b"\0" * (256 * 1024))
            result = type("Result", (), {"returncode": 0, "stdout": "QEMU emulator version 10"})()
            with patch("usb_os_studio.core.subprocess.run", return_value=result):
                self.assertEqual(validate_engine(qemu, code, variables), (qemu.resolve(), code.resolve(), variables.resolve()))
            variables.write_bytes(b"incorrect generation")
            with self.assertRaisesRegex(SafetyError, "matching"):
                validate_engine(qemu, code, variables)
            with self.assertRaisesRegex(SafetyError, "different"):
                validate_engine(qemu, code, code)

    def test_non_qemu_executable_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            qemu = Path(directory) / "qemu"
            code = Path(directory) / "code"
            variables = Path(directory) / "vars"
            qemu.write_bytes(b"fake")
            code.write_bytes(b"\0" * (1792 * 1024))
            variables.write_bytes(b"\0" * (256 * 1024))
            result = type("Result", (), {"returncode": 0, "stdout": "different program"})()
            with patch("usb_os_studio.core.subprocess.run", return_value=result):
                with self.assertRaisesRegex(SafetyError, "identify"):
                    validate_engine(qemu, code, variables)

    def test_iso9660_and_udf_signatures(self):
        with tempfile.TemporaryDirectory() as directory:
            image = Path(directory) / "installer.iso"
            for signature in (b"CD001", b"BEA01", b"NSR02", b"NSR03"):
                image.write_bytes(b"\0" * 32768 + b"\1" + signature + b"\0" * 2048)
                self.assertEqual(validate_iso(image), image.resolve())

    def test_non_iso_and_truncated_files_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            image = Path(directory) / "installer.iso"
            for data in (b"small", b"\0" * 100000):
                image.write_bytes(data)
                with self.assertRaises(SafetyError):
                    validate_iso(image)

    def command(self, iso=Path("setup.iso"), boot_iso=True):
        return build_command(Path("qemu"), Path("code.fd"), Path("private.fd"),
                             iso, USB, 4096, boot_iso)

    def test_only_confirmed_disk_is_attached(self):
        command = self.command()
        drives = [command[i + 1] for i, part in enumerate(command) if part == "-drive"]
        writable_disks = [d for d in drives if "id=usbtarget" in d]
        self.assertEqual(len(writable_disks), 1)
        self.assertIn("format=raw,cache=none", writable_disks[0])
        self.assertIn(USB.path, writable_disks[0])
        self.assertEqual(sum("PhysicalDrive" in d for d in drives), 1)
        self.assertIn("readonly=on", next(d for d in drives if "id=installiso" in d))
        self.assertIn("ide-hd,drive=usbtarget,bus=ide.0", command)
        self.assertNotIn("-shell", command)

    def test_installer_boots_iso_once_then_disk(self):
        command = self.command()
        self.assertIn("order=c,once=d,menu=on", command)
        self.assertEqual(command[command.index("-cpu") + 1], "max")

    def test_verification_has_no_iso(self):
        command = self.command(iso=None, boot_iso=False)
        self.assertFalse(any("installiso" in value or "cdrom" in value for value in command))
        self.assertIn("order=c,menu=on", command)

    def test_qemu_commas_are_escaped_without_shell_quoting(self):
        command = self.command(Path(r"C:\ISO files\Ubuntu, LTS.iso"))
        self.assertIn(
            r"if=none,id=installiso,format=raw,media=cdrom,readonly=on,file=C:\ISO files\Ubuntu,, LTS.iso",
            command,
        )

    def test_invalid_command_options_are_rejected(self):
        for memory, accel, iso in [(512, "tcg", Path("x.iso")), (4096, "bad", Path("x.iso")),
                                   (4096, "tcg", None)]:
            with self.subTest(memory=memory, accel=accel), self.assertRaises(SafetyError):
                build_command(Path("qemu"), Path("code"), Path("vars"), iso, USB, memory, True, accel)


if __name__ == "__main__":
    unittest.main()
