import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication, QMessageBox

from usb_os_studio.core import Disk
from usb_os_studio.gui import MainWindow


USB = Disk(
    r"\\.\PhysicalDrive99" if sys.platform == "win32" else "/dev/sdz",
    "Test SSD", 128 * 1024**3, "test-identity", True, False, False, True,
)


class GuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.refresh_patch = patch.object(MainWindow, "refresh_drives")
        self.refresh_patch.start()
        self.dialog_patch = patch.object(QMessageBox, "critical")
        self.dialog = self.dialog_patch.start()
        self.warning_patch = patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.No)
        self.warning = self.warning_patch.start()
        self.window = MainWindow()
        self.app.processEvents()
        self.window.populate_drives([USB])

    def tearDown(self):
        if self.window.process:
            self.window.process.kill()
            self.window.process.waitForFinished(5000)
        self.window.set_busy(False)
        self.window.close()
        self.window.deleteLater()
        self.app.processEvents()
        self.refresh_patch.stop()
        self.dialog_patch.stop()
        self.warning_patch.stop()

    def configure(self):
        self.window.workflow.setCurrentIndex(self.window.workflow.findData("portable"))
        self.window.qemu.setText("qemu")
        self.window.code.setText("code.fd")
        self.window.variables.setText("vars.fd")
        self.window.iso.setText("installer.iso")
        self.window.os_choice.setCurrentText("Ubuntu LTS")
        self.window.ack.setChecked(True)

    def test_internal_and_system_disks_are_hidden(self):
        self.window.populate_drives([
            USB,
            Disk("internal", "Internal", USB.size, "i", False, False, False),
            Disk("system", "System USB", USB.size, "s", True, True, True),
        ])
        self.assertEqual(self.window.drives.count(), 1)
        self.assertEqual(self.window.drives.currentData(), USB)

    def test_workflow_must_be_chosen_before_starting(self):
        self.assertEqual(self.window.workflow.currentData(), "none")
        self.assertFalse(self.window.install.isEnabled())
        self.window.ack.setChecked(True)
        with patch("usb_os_studio.gui.is_elevated", return_value=True), \
                patch.object(self.window, "run_worker") as run:
            self.window.start_vm(True)
            run.assert_not_called()
        self.assertIn("Choose what you want to create", self.window.log.toPlainText())

    def test_arm_target_updates_architecture_and_resets_consent(self):
        self.configure()
        self.window.target.setCurrentText("Surface Pro 11 (Snapdragon)")
        self.assertEqual(self.window.architecture.currentText(), "arm64")
        self.assertFalse(self.window.ack.isChecked())

    def test_pi_routes_to_image_writer_without_qemu(self):
        self.window.target.setCurrentText("Raspberry Pi 5")
        self.window.os_choice.setCurrentText("Ubuntu LTS")
        self.window.ack.setChecked(True)
        self.window.qemu.clear()
        with patch("usb_os_studio.gui.is_elevated", return_value=True), \
                patch.object(self.window, "start_image") as writer:
            self.window.start_vm(True)
            writer.assert_called_once_with(USB)

    def test_explicit_workflow_selection_and_pi_target(self):
        self.window.workflow.setCurrentIndex(self.window.workflow.findData("pi"))
        self.assertEqual(self.window.target.currentText(), "Raspberry Pi 5")
        self.assertEqual(self.window.install.text(), "Write and verify Pi image to USB")
        self.window.workflow.setCurrentIndex(self.window.workflow.findData("installer"))
        self.assertEqual(self.window.target.currentText(), "Generic ARM64 UEFI device")
        self.assertEqual(self.window.install.text(), "Create installer USB")
        self.assertFalse(self.window.ack.isChecked())

    def test_linux_installer_routes_to_writer_without_qemu(self):
        self.window.workflow.setCurrentIndex(self.window.workflow.findData("installer"))
        self.window.os_choice.setCurrentText("Ubuntu LTS")
        self.window.ack.setChecked(True)
        self.window.qemu.clear()
        with patch("usb_os_studio.gui.is_elevated", return_value=True), \
                patch.object(self.window, "start_installer") as writer:
            self.window.start_vm(True)
            writer.assert_called_once_with(USB)

    def test_windows_installer_routes_to_installer_writer(self):
        self.window.workflow.setCurrentIndex(self.window.workflow.findData("installer"))
        self.window.os_choice.setCurrentText("Windows")
        self.window.ack.setChecked(True)
        with patch("usb_os_studio.gui.is_elevated", return_value=True), \
                patch.object(self.window, "start_installer") as writer:
            self.window.start_vm(True)
            writer.assert_called_once_with(USB)

    def test_disk_confirmation_requires_explicit_yes(self):
        self.configure()
        operations = (
            (lambda: self.window.start_vm(True), "ALL DATA ON THIS DISK MAY BE LOST"),
            (lambda: self.window.start_vm(False), "guest OS can write"),
            (lambda: self.window.start_installer(USB), "ALL DATA ON THIS USB DISK WILL BE ERASED"),
            (lambda: self.window.start_image(USB), "DESTROYS EXISTING DATA"),
        )
        for operation, warning in operations:
            for answer in (QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes):
                with self.subTest(warning=warning, answer=answer), \
                        patch("usb_os_studio.gui.is_elevated", return_value=True), \
                        patch("usb_os_studio.gui.QMessageBox.warning", return_value=answer) as confirm, \
                        patch.object(self.window, "run_worker") as run:
                    operation()
                    args = confirm.call_args.args
                    self.assertIn(USB.label, args[2])
                    self.assertIn(USB.identity, args[2])
                    self.assertIn(warning, args[2])
                    self.assertEqual(args[4], QMessageBox.StandardButton.No)
                    self.assertEqual(run.call_count, int(answer == QMessageBox.StandardButton.Yes))

    def test_unsupported_surface_linux_is_blocked_before_confirmation(self):
        self.window.workflow.setCurrentIndex(self.window.workflow.findData("portable"))
        self.window.target.setCurrentText("Surface Pro 11 (Snapdragon)")
        self.window.os_choice.setCurrentText("Debian")
        self.window.ack.setChecked(True)
        with patch("usb_os_studio.gui.is_elevated", return_value=True), \
                patch.object(self.window, "confirm_disk") as confirmation:
            self.window.start_vm(True)
            confirmation.assert_not_called()
        self.assertIn("Snapdragon-specific", self.window.log.toPlainText())

    def test_launch_requires_elevation(self):
        self.configure()
        with patch("usb_os_studio.gui.is_elevated", return_value=False), patch.object(self.window, "run_worker") as run:
            self.window.start_vm(True)
            run.assert_not_called()
        self.assertIn("Administrator", self.window.log.toPlainText())

    def test_launch_requires_acknowledgment(self):
        with patch("usb_os_studio.gui.is_elevated", return_value=True), patch.object(self.window, "run_worker") as run:
            self.window.start_vm(True)
            run.assert_not_called()
        self.assertIn("acknowledge", self.window.log.toPlainText())

    def test_verification_uses_new_variables_and_no_iso(self):
        self.configure()
        with tempfile.TemporaryDirectory() as directory:
            template = Path(directory) / "template.fd"
            template.write_bytes(b"template-unchanged")
            prepared = []

            def capture(function, callback, with_progress=False):
                prepared.append(function())

            with patch("usb_os_studio.gui.is_elevated", return_value=True), \
                    patch("usb_os_studio.gui.QMessageBox.warning", return_value=QMessageBox.StandardButton.Yes), \
                    patch("usb_os_studio.gui.DiskAccess") as access, \
                    patch("usb_os_studio.gui.validate_engine", return_value=(Path("qemu"), Path("code.fd"), template)), \
                    patch("usb_os_studio.gui.QStandardPaths.writableLocation", return_value=directory), \
                    patch("usb_os_studio.gui.validate_iso") as iso_validator, \
                    patch.object(self.window, "run_worker", side_effect=capture):
                access.return_value.acquire.return_value = USB
                self.window.start_vm(False)
                self.window.start_vm(False)
                iso_validator.assert_not_called()
            self.assertNotEqual(prepared[0][1], prepared[1][1])
            for command, private_vars, install, _ in prepared:
                self.assertFalse(install)
                self.assertFalse(any("installiso" in part for part in command))
                self.assertEqual(private_vars.read_bytes(), b"template-unchanged")
            self.assertEqual(template.read_bytes(), b"template-unchanged")

    def wait_for_process(self):
        if self.window.process is None:
            return
        loop = QEventLoop()
        timer = QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(loop.quit)
        self.window.process.finished.connect(loop.quit)
        self.window.process.errorOccurred.connect(loop.quit)
        timer.start(10000)
        loop.exec()
        self.app.processEvents()

    def test_real_child_process_normal_exit_is_not_installation_success(self):
        self.window.set_busy(True)
        self.window.launch_vm(([sys.executable, "-c", "print('harmless guest process')"], Path("vars.fd"), True, None))
        self.wait_for_process()
        self.assertIsNone(self.window.process)
        self.assertFalse(self.window.busy)
        self.assertIn("NOT verified", self.window.status.text())
        self.assertIn("harmless guest process", self.window.log.toPlainText())

    def test_real_child_process_failure_is_visible(self):
        self.window.set_busy(True)
        self.window.launch_vm(([sys.executable, "-c", "import sys; sys.exit(3)"], Path("vars.fd"), True, None))
        self.wait_for_process()
        self.assertIsNone(self.window.process)
        self.assertIn("incomplete", self.window.status.text())
        self.warning.assert_called()

    def test_failed_child_launch_is_visible_and_unlocks_gui(self):
        self.window.set_busy(True)
        self.window.launch_vm((["nonexistent-usb-os-studio-engine"], Path("vars.fd"), True, None))
        self.wait_for_process()
        self.assertIsNone(self.window.process)
        self.assertFalse(self.window.busy)
        self.dialog.assert_called()

    def test_progress_bar_tracks_write_and_verification(self):
        self.window.set_busy(True)
        self.assertEqual(self.window.progress.maximum(), 0)
        self.window.update_progress("Writing USB: 42% - do not disconnect")
        self.assertEqual(self.window.progress.value(), 42)
        self.window.update_progress("Verifying USB read-back: 80%")
        self.assertEqual(self.window.progress.value(), 80)
        self.window.update_progress("Preparing USB")
        self.assertEqual(self.window.progress.maximum(), 0)
        self.window.set_busy(False)

    def test_windows_confirmation_explains_disk_state_changes(self):
        with patch("usb_os_studio.gui.sys.platform", "win32"), \
                patch("usb_os_studio.gui.QMessageBox.warning", return_value=QMessageBox.StandardButton.No) as confirm:
            self.assertFalse(self.window.confirm_disk(USB, "Confirm", "Disk warning"))
        message = confirm.call_args.args[2]
        self.assertIn("offline", message)
        self.assertIn("back online", message)
        self.assertIn("read-only", message)
        self.assertIn("leave it writable", message)

    def test_vm_disk_is_restored_before_finishing(self):
        access = Mock(restore_needed=True)
        self.window.vm_disk_access = access
        finished = Mock()

        def run(function, callback):
            callback(function())

        with patch.object(self.window, "run_worker", side_effect=run):
            self.window.finish_vm_disk_access(finished)
        access.release.assert_called_once_with()
        finished.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
