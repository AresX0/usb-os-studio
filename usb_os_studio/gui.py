from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

from PySide6.QtCore import (
    QObject, QProcess, QProcessEnvironment, QRunnable, QStandardPaths, QThreadPool, QTimer, QUrl, Signal,
)
from PySide6.QtGui import QCloseEvent, QDesktopServices
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QFileDialog, QFormLayout, QGroupBox,
    QHBoxLayout, QLabel, QLineEdit, QMainWindow, QMessageBox, QProgressBar,
    QPushButton, QScrollArea, QSpinBox, QTextBrowser, QTextEdit, QVBoxLayout, QWidget,
)

from .core import (
    ARCHITECTURES, DOWNLOADS, TARGETS, Disk, DiskAccess, SafetyError, build_command, default_qemu,
    discover_disks, firmware_candidates, is_elevated, validate_engine, validate_iso,
    download_url, host_architecture, resource_root, validate_profile,
)
from .images import validate_iso_architecture, write_board_image, write_installer_iso
from .diagnostics import engine_environment
from .windows_media import write_windows_installer


GUIDE = """
<h3>Read before installing</h3>
<p>First choose what you want to make:
<b>Installer USB</b> boots another computer into an installer;
<b>Portable OS</b> installs the operating system onto the USB itself;
<b>Raspberry Pi image</b> writes a board-specific operating system image.</p>
<p>Installer USB supports compatible hybrid Linux ISOs and Windows UEFI installation
ISOs. Portable Windows deployment is experimental and
ordinary Windows 11 Setup is unsupported in the VM.</p>
<p>Portable OS mode installs through an interactive installer in a VM. The VM exposes
ONE physical USB disk. Every workflow can erase the selected disk, including all
partitions on an external hard drive.</p>
<p>Select <b>x64/amd64</b> or <b>ARM64/aarch64</b> and the exact target.
The ISO's removable EFI loader is checked against the selected architecture.
An external USB SSD is strongly recommended; ordinary flash drives are slow and
may wear out. For a portable installed OS, prefer 128 GB or larger for Windows
and 32 GB or larger for Linux. For Windows installer media, use at least 16 GB;
the exact size depends on the ISO.</p>
<p><b>Raspberry Pi 4/5:</b> select the Pi model and use its board-specific Linux
<b>.img or .img.xz</b>, not an ISO. The app stages the expanded image on the host,
checks disk safety, writes it and verifies every written byte with SHA256.
The Pi's EEPROM must permit USB boot. Select a 64-bit image supporting your
exact model. Windows on Pi is not supported.</p>
<h3>1. Prepare</h3>
<p>The standalone Windows EXE bundles QEMU, its DLLs and x64/ARM64 UEFI firmware.
It extracts these into a temporary directory automatically; no separate install
or runtime download is required. Source builds need a prepared native engine bundle.
The Windows EXE requests Administrator access at startup. Run source builds as
Administrator on Windows, or as root on Linux using your desktop's supported
privilege-launch method. After confirmation, Windows attempts to clear the selected
USB disk's read-only flag and take it offline. The disk is left writable and is
brought back online if the app took it offline. On Linux, unmount all its
partitions and disable any swap on it. Do not unplug or reconnect it during the operation.
Disable desktop automount for the duration.</p>
<h3>2. Install</h3>
<p>Choose the ISO and USB disk. Check the disk details and confirm the warning.
Complete the installer in the QEMU window. Select the single writable
target disk (SATA on x64, USB on ARM64), GPT partitioning and an EFI System Partition (ESP). Install the
bootloader on that USB disk, never on a host disk. No host disks are exposed.</p>
<p><b>Ubuntu:</b> use its installer ISO. <b>Debian/Kali:</b> choose a matching-architecture
installer ISO, not a live-only image. Install the desktop you want. Guest network
uses NAT; some installers may require drivers or offline packages.</p>
<p><b>Windows:</b> standard Windows 11 Setup is NOT supported by this VM
configuration: it does not supply TPM or enrolled Secure Boot keys.
This app does not bypass those checks. An advanced offline Windows deployment
workflow is documented in the README. Windows To Go is discontinued; Microsoft
does not guarantee this portable deployment. Windows 10 is out of ordinary
support. Use a valid license and a supported target.</p>
<h3>3. Make boot portable</h3>
<p>A firmware entry stored inside the VM will NOT transfer to another PC.
The USB needs the removable-media fallback path <b>EFI/BOOT/BOOTX64.EFI</b>
for x64 or <b>EFI/BOOT/BOOTAA64.EFI</b> for ARM64.
For Windows, use <b>bcdboot C:\\Windows /s S: /f UEFI</b> inside the installation
environment, where C: is the installed Windows partition and S: the USB ESP;
verify drive letters first. For Linux, configure the distro's removable-media
bootloader. Secure Boot requires the distro's signed shim/bootloader, not an
arbitrary unsigned GRUB. See the README.</p>
<h3>4. Verify</h3>
<p>Shut down the guest normally. Exit code zero means only that QEMU closed,
not that installation succeeded. Use <b>Test installed USB</b> to boot without
the ISO attached and with fresh firmware variables (no VM-specific boot entry).
Then shut down, safely eject and test on the actual PC.
An in-VM boot is not proof of Surface or Secure Boot compatibility.</p>
<p><b>Surface x64:</b> use UEFI and a compatible signed boot chain.
USB boot must be enabled in Surface UEFI; holding Volume Down while pressing
Power normally selects USB boot.
<b>Surface Pro 11 Snapdragon:</b> choose Windows ARM64. Microsoft supports
ARM64 installation media on Snapdragon X, but a fully installed USB Windows
OS is not a certified Windows To Go product. Model-specific drivers and actual
hardware testing are required. Generic Linux ARM64 ISOs are blocked for Surface
because Qualcomm platform support is not the same as a QEMU ARM virtual machine.
ARM QEMU uses USB storage and ramfb; Windows WinPE display/storage support can
vary. The ARM installer CD uses virtio-SCSI; Windows may need ARM64 virtio-SCSI
drivers to access it after WinPE starts. Do not assume a Windows ARM64 ISO boots
in QEMU just because it boots on Surface.</p>
<p>Dell, HP, Lenovo, ASUS and Acer also require appropriate firmware settings,
supported hardware drivers and the correct USB boot selection.</p>
"""


class WorkerSignals(QObject):
    result = Signal(object)
    error = Signal(str)
    progress = Signal(str)


class Worker(QRunnable):
    def __init__(self, function):
        super().__init__()
        self.function = function
        self.signals = WorkerSignals()

    def run(self):
        try:
            result = self.function()
        except (SafetyError, OSError, ValueError, TypeError) as exc:
            self.signals.error.emit(f"{type(exc).__name__}: {exc}")
        else:
            self.signals.result.emit(result)


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("USB OS Studio")
        self.resize(1000, 880)
        self.process: QProcess | None = None
        self.busy = False
        self.pool = QThreadPool(self)
        self.worker: Worker | None = None
        self.vm_failed = False
        self.stopping = False
        self.vm_disk_access: DiskAccess | None = None

        root = QWidget()
        layout = QVBoxLayout(root)
        title = QLabel("USB OS Studio - create bootable USB drives")
        title.setStyleSheet("font-size: 20px; font-weight: bold;")
        layout.addWidget(title)
        warning = QLabel(
            "DESTRUCTIVE: the installer can erase the entire USB disk. "
            "x64 / ARM64 UEFI installation or Pi board-image writing. No universal hardware guarantee."
        )
        warning.setWordWrap(True)
        warning.setStyleSheet("color: #b42318; font-weight: bold;")
        layout.addWidget(warning)
        self.privilege = QLabel(
            "Administrator/root access active." if is_elevated()
            else "Read-only discovery mode: restart as Administrator/root to install."
        )
        layout.addWidget(self.privilege)

        self.settings = QGroupBox("Choose a workflow, image and USB drive")
        form = QFormLayout(self.settings)
        self.form = form
        self.workflow = QComboBox()
        self.workflow.addItem("Select what you want to create...", "none")
        self.workflow.addItem("Portable OS: run the installed OS from this USB", "portable")
        self.workflow.addItem("Installer USB: install an OS on another computer", "installer")
        self.workflow.addItem("Raspberry Pi: write a Pi operating system image", "pi")
        form.addRow("What do you want to create?", self.workflow)
        self.os_choice = QComboBox()
        self.os_choice.addItems(DOWNLOADS)
        download = QPushButton("Official image download page")
        download.clicked.connect(self.open_download)
        os_row = QHBoxLayout()
        os_row.addWidget(self.os_choice)
        os_row.addWidget(download)
        form.addRow("Operating system", os_row)
        self.architecture = QComboBox()
        self.architecture.addItems(ARCHITECTURES)
        form.addRow("Image / guest architecture", self.architecture)
        self.target = QComboBox()
        self.target.addItems(TARGETS)
        form.addRow("Target hardware", self.target)
        self.compatibility = QLabel()
        self.compatibility.setWordWrap(True)
        form.addRow("Compatibility", self.compatibility)
        self.iso = self.file_row(
            form, "Installation ISO / Pi disk image",
            "OS images (*.iso *.img *.img.xz);;All files (*)",
        )
        self.drives = QComboBox()
        self.drives.setMinimumContentsLength(35)
        self.refresh = QPushButton("Refresh USB disks")
        self.refresh.clicked.connect(self.refresh_drives)
        disk_row = QHBoxLayout()
        disk_row.addWidget(self.drives, 1)
        disk_row.addWidget(self.refresh)
        form.addRow("USB target", disk_row)
        self.disk_detail = QLabel("No disk selected.")
        self.disk_detail.setWordWrap(True)
        form.addRow("Disk status", self.disk_detail)
        self.drives.currentIndexChanged.connect(self.show_disk)
        first_engine_row = form.rowCount()
        self.qemu = self.file_row(form, "QEMU executable (bundled)", "All files (*)")
        self.code = self.file_row(form, "UEFI CODE (read-only)", "Firmware (*.fd *.bin);;All files (*)")
        self.variables = self.file_row(form, "UEFI VARS template", "Firmware (*.fd *.bin);;All files (*)")
        self.engine_rows = list(range(first_engine_row, form.rowCount()))
        self.qemu.setText(default_qemu())
        code, variables = firmware_candidates(self.qemu.text())
        self.code.setText(code)
        self.variables.setText(variables)
        self.qemu.editingFinished.connect(self.detect_firmware)
        engine_help = QPushButton("Bundled licenses, sources and setup guide")
        engine_help.clicked.connect(self.open_bundle_info)
        form.addRow("", engine_help)
        self.memory = QSpinBox()
        self.memory.setRange(2048, 32768)
        self.memory.setSingleStep(1024)
        self.memory.setValue(4096)
        self.memory.setSuffix(" MiB")
        self.engine_rows.append(form.rowCount())
        form.addRow("Guest memory (leave RAM for host)", self.memory)
        self.accel = QComboBox()
        self.accel.addItem("Software emulation (slow; no hypervisor required)", "tcg")
        if sys.platform == "win32":
            self.accel.addItem("Windows Hypervisor Platform (must be enabled)", "whpx")
        else:
            self.accel.addItem("Linux KVM (matching host/guest architecture and /dev/kvm required)", "kvm")
        self.engine_rows.append(form.rowCount())
        form.addRow("Acceleration", self.accel)
        layout.addWidget(self.settings)

        self.ack = QCheckBox(
            "I have read the guide. This image matches the architecture AND exact target model. "
            "The USB may be erased."
        )
        self.ack.setToolTip("Board-specific compatibility and Secure Boot signatures are not inferred from the filename.")
        layout.addWidget(self.ack)
        actions = QHBoxLayout()
        self.install = QPushButton("Launch ISO installer on USB")
        self.install.clicked.connect(lambda: self.start_vm(True))
        self.test = QPushButton("Test installed USB (no ISO)")
        self.test.clicked.connect(lambda: self.start_vm(False))
        self.stop = QPushButton("Force stop VM...")
        self.stop.setEnabled(False)
        self.stop.clicked.connect(self.stop_vm)
        actions.addWidget(self.install)
        actions.addWidget(self.test)
        actions.addWidget(self.stop)
        layout.addLayout(actions)
        self.status = QLabel("Ready. No disk writes occur before explicit physical USB confirmation.")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        layout.addWidget(self.progress)
        self.guide = QTextBrowser()
        self.guide.setHtml(GUIDE)
        self.guide.setMinimumHeight(210)
        layout.addWidget(self.guide)
        self.log = QTextEdit()
        self.log.setReadOnly(True)
        self.log.document().setMaximumBlockCount(500)
        self.log.setMaximumHeight(120)
        self.log.setPlaceholderText("Operation errors and QEMU output appear here.")
        layout.addWidget(self.log)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(root)
        self.setCentralWidget(scroll)
        self.target.currentTextChanged.connect(self.target_changed)
        self.architecture.currentTextChanged.connect(self.architecture_changed)
        self.os_choice.currentTextChanged.connect(self.update_compatibility)
        self.workflow.currentIndexChanged.connect(self.workflow_changed)
        self.update_compatibility()
        QTimer.singleShot(0, self.refresh_drives)

    def file_row(self, form: QFormLayout, title: str, file_filter: str) -> QLineEdit:
        field = QLineEdit()
        button = QPushButton("Browse...")

        def choose():
            filename, _ = QFileDialog.getOpenFileName(self, title, field.text(), file_filter)
            if filename:
                field.setText(filename)
                if title == "QEMU executable (bundled)":
                    self.detect_firmware()

        button.clicked.connect(choose)
        row = QHBoxLayout()
        row.addWidget(field, 1)
        row.addWidget(button)
        form.addRow(title, row)
        return field

    def detect_firmware(self):
        code, variables = firmware_candidates(self.qemu.text(), self.architecture.currentText())
        if code and not self.code.text():
            self.code.setText(code)
        if variables and not self.variables.text():
            self.variables.setText(variables)

    def target_changed(self):
        pi = self.target.currentText().startswith("Raspberry Pi ")
        if pi and self.workflow.currentData() != "pi":
            self.workflow.setCurrentIndex(self.workflow.findData("pi"))
        elif not pi and self.workflow.currentData() == "pi":
            self.workflow.setCurrentIndex(self.workflow.findData("portable"))
        self.architecture.setCurrentText(TARGETS[self.target.currentText()])
        self.update_compatibility()

    def workflow_changed(self):
        pi = self.target.currentText().startswith("Raspberry Pi ")
        if self.workflow.currentData() == "pi" and not pi:
            self.target.setCurrentText("Raspberry Pi 5")
        elif self.workflow.currentData() != "pi" and pi:
            self.target.setCurrentText("Generic ARM64 UEFI device")
        self.update_compatibility()

    def architecture_changed(self):
        architecture = self.architecture.currentText()
        if TARGETS[self.target.currentText()] != architecture:
            self.target.setCurrentText(
                "Generic ARM64 UEFI device" if architecture == "arm64" else "Generic x64 UEFI PC"
            )
        qemu = default_qemu(architecture)
        self.qemu.setText(qemu)
        code, variables = firmware_candidates(qemu, architecture)
        self.code.setText(code)
        self.variables.setText(variables)
        self.accel.setCurrentIndex(0)
        self.ack.setChecked(False)
        self.update_compatibility()

    def update_compatibility(self):
        target = self.target.currentText()
        pi = target.startswith("Raspberry Pi ")
        workflow = self.workflow.currentData()
        self.install.setText({
            "none": "Choose a workflow first",
            "pi": "Write and verify Pi image to USB",
            "installer": "Create installer USB",
            "portable": "Install portable OS onto USB",
        }[workflow])
        self.install.setEnabled(workflow != "none" and not self.busy)
        self.test.setVisible(workflow == "portable")
        self.stop.setVisible(workflow == "portable")
        for row in self.engine_rows:
            self.form.setRowVisible(row, workflow == "portable")
        self.ack.setChecked(False)
        if workflow == "none":
            text = "Choose whether to create installer media, a portable OS, or a Raspberry Pi image."
        elif pi:
            text = (
                f"{target}: use a 64-bit Linux .img/.img.xz specifically supporting this model. "
                "Pi EEPROM USB boot must be enabled. Generic ISO and Windows-on-Pi are unsupported."
            )
        elif workflow == "installer":
            text = (
                "Installer USB boots another computer's installer; it is not an installed portable OS. "
                "Choose the ISO matching the target architecture. "
                "Linux requires a hybrid ISO; Windows uses UEFI/FAT32."
            )
        elif target.startswith("Surface"):
            text = (
                "Surface Pro 11 Snapdragon: Windows ARM64 only in this workflow. "
                "Use model-specific drivers. Portable USB Windows is not certified; "
                "generic Linux ARM64 Surface installation is blocked."
            )
        elif self.os_choice.currentText() == "Windows":
            text = (
                "Portable Windows is experimental. Ordinary Windows 11 Setup is unsupported "
                "in the VM; advanced manual deployment and real hardware testing are required."
            )
        else:
            text = "Generic UEFI target: firmware, kernel, drivers and signed boot chain must match the actual device."
        self.compatibility.setText(
            f"Host: {host_architecture()}; image: {self.architecture.currentText()}. {text}"
        )

    def open_download(self):
        try:
            url = download_url(
                self.os_choice.currentText(), self.architecture.currentText(), self.target.currentText(),
            )
        except (SafetyError, KeyError) as exc:
            self.fail(str(exc))
            return
        self.open_url(url)

    def open_bundle_info(self):
        info = resource_root() / "README.md"
        if not info.is_file() or not QDesktopServices.openUrl(QUrl.fromLocalFile(str(info))):
            self.fail("The bundled setup guide could not be opened.")

    def open_url(self, url: str):
        if not QDesktopServices.openUrl(QUrl(url)):
            self.fail(f"Could not open your browser. Open this official URL manually:\n{url}")

    def set_busy(self, busy: bool):
        self.busy = busy
        if busy:
            self.progress.setRange(0, 0)
        else:
            self.progress.setRange(0, 100)
            self.progress.setValue(0)
        self.settings.setEnabled(not busy)
        self.ack.setEnabled(not busy)
        self.install.setEnabled(not busy and self.workflow.currentData() != "none")
        self.test.setEnabled(not busy)

    def fail(self, message: str):
        self.status.setText("Operation blocked or failed. See the error below.")
        self.log.append(message)
        QMessageBox.critical(self, "USB OS Studio - operation failed", message)
        self.set_busy(False)

    def run_worker(self, function, callback, with_progress=False):
        self.set_busy(True)
        worker = Worker(function)
        worker.signals.result.connect(callback)
        worker.signals.error.connect(self.fail)
        self.worker = worker
        if with_progress:
            worker.signals.progress.connect(self.update_progress)
        self.pool.start(worker)

    def update_progress(self, message: str):
        self.status.setText(message)
        match = re.match(r"(?:Writing USB|Verifying USB read-back): (\d{1,3})%", message)
        if match and int(match.group(1)) <= 100:
            self.progress.setRange(0, 100)
            self.progress.setValue(int(match.group(1)))
        else:
            self.progress.setRange(0, 0)

    def refresh_drives(self):
        if self.busy:
            return
        self.status.setText("Discovering USB disks; no writes...")
        self.run_worker(discover_disks, self.populate_drives)

    def populate_drives(self, disks: list[Disk]):
        previous = self.drives.currentData()
        self.drives.clear()
        for disk in disks:
            if disk.usb and not disk.system:
                self.drives.addItem(disk.label, disk)
        if previous:
            for i in range(self.drives.count()):
                if self.drives.itemData(i).identity == previous.identity:
                    self.drives.setCurrentIndex(i)
                    break
        self.show_disk()
        self.status.setText(
            "Select a USB disk. Internal and known system disks are hidden."
            if self.drives.count() else "No eligible non-system USB disks found."
        )
        self.set_busy(False)

    def show_disk(self):
        disk = self.drives.currentData()
        if not disk:
            self.disk_detail.setText("No disk selected.")
            return
        state = "offline" if disk.offline else ("mounted/in use" if disk.mounted else "online/unmounted")
        self.disk_detail.setText(
            f"Identity: {disk.identity or 'MISSING - installation blocked'}; "
            f"{state}; {'read-only' if disk.readonly else 'writable'}. "
            "Refresh to update; the app rechecks disk state before launch."
        )

    def confirm_disk(self, disk: Disk, title: str, warning: str) -> bool:
        if sys.platform == "win32":
            warning += (
                "\n\nWindows will take this disk offline, interrupting access from other programs, "
                "and bring it back online when finished "
                "if it was online before. If it is read-only, Windows will try to remove "
                "that protection and leave it writable.\n\nApprove these changes?"
            )
        return QMessageBox.warning(
            self, title, f"{disk.label}\nIdentity: {disk.identity}\n\n{warning}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) == QMessageBox.StandardButton.Yes

    def start_vm(self, install: bool):
        if self.busy or self.process:
            return
        if not is_elevated():
            self.fail("Restart this app as Administrator (Windows) or root (Linux).")
            return
        disk = self.drives.currentData()
        if not disk or not self.ack.isChecked():
            self.fail("Select a USB disk and acknowledge the installation guide first.")
            return
        if self.workflow.currentData() == "none":
            self.fail("Choose what you want to create first.")
            return
        architecture = self.architecture.currentText()
        target = self.target.currentText()
        image_mode = target.startswith("Raspberry Pi ")
        try:
            validate_profile(architecture, target, self.os_choice.currentText(), image_mode)
        except SafetyError as exc:
            self.fail(str(exc))
            return
        if image_mode:
            if not install:
                self.fail("Pi images must be tested on the actual Pi; QEMU virt is not a Pi 4/5 emulator.")
                return
            self.start_image(disk)
            return
        if self.workflow.currentData() == "installer":
            if not install:
                self.fail("Installer media must be tested on the intended physical computer.")
            else:
                self.start_installer(disk)
            return
        if not all(f.text().strip() for f in (self.qemu, self.code, self.variables)):
            self.fail("Select QEMU and both UEFI firmware files first.")
            return
        if install and not self.iso.text().strip():
            self.fail("Select the installation ISO first.")
            return
        if install and self.os_choice.currentText() == "Windows":
            if QMessageBox.warning(
                self, "Windows deployment limitations",
                "This VM does not provide TPM or enrolled Secure Boot keys. "
                "Ordinary Windows 11 Setup is not supported here.\n\n"
                "For advanced offline deployment, follow the README's WinPE/DISM steps. "
                "The actual PC must meet Windows requirements; portable Windows is not universally supported.\n\n"
                "Continue to the destructive disk confirmation?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            ) != QMessageBox.StandardButton.Yes:
                return
        if not self.confirm_disk(
            disk, "Confirm physical USB access",
            ("ALL DATA ON THIS DISK MAY BE LOST.\n" if install else "The guest OS can write to this disk.\n")
            + "Never disconnect the disk during use.\n\n"
            + "Is this the correct USB disk?",
        ):
            return
        self.vm_failed = False
        self.stopping = False
        self.status.setText("Validating files and preparing the confirmed USB disk...")
        qemu, code, variables = (Path(f.text()) for f in (self.qemu, self.code, self.variables))
        iso_text = self.iso.text()
        minimum = 64 * 1024**3 if self.os_choice.currentText() == "Windows" else 32 * 1024**3
        memory = self.memory.value()
        acceleration = self.accel.currentData()
        state_dir = Path(QStandardPaths.writableLocation(QStandardPaths.AppLocalDataLocation)) / "firmware"

        def prepare():
            engine, firmware, template = validate_engine(qemu, code, variables, architecture)
            iso = validate_iso(Path(iso_text)) if install else None
            if iso:
                validate_iso_architecture(iso, architecture)
            state_dir.mkdir(parents=True, exist_ok=True)
            key = hashlib.sha256(f"{disk.identity}|{disk.size}".encode()).hexdigest()
            private_vars = state_dir / f"{key}-{uuid.uuid4().hex}.fd"
            shutil.copyfile(template, private_vars)
            access = DiskAccess(disk, sys.platform, minimum)
            fresh = access.acquire()
            try:
                command = build_command(
                    engine, firmware, private_vars, iso, fresh,
                    memory, install, acceleration,
                    architecture,
                )
            except (SafetyError, OSError, ValueError, TypeError) as exc:
                access.release_after_error(exc)
                raise
            return command, private_vars, install, access

        self.run_worker(prepare, self.launch_vm, with_progress=True)

    def start_image(self, disk: Disk):
        if not self.iso.text().strip():
            self.fail("Select a Pi-specific Linux .img or .img.xz first.")
            return
        if not self.confirm_disk(
            disk, "Erase entire USB disk",
            f"Target: {self.target.currentText()}\n\n"
            "THIS WRITES A DISK IMAGE AND DESTROYS EXISTING DATA.\n"
            "The image must support your exact Pi model. Do not disconnect during writing or verification.\n\n"
            "Erase this USB disk?",
        ):
            return
        source = Path(self.iso.text())
        self.status.setText("Preparing the confirmed USB disk...")

        def write():
            if self.worker is None:
                raise SafetyError("Image worker is unavailable; no USB write allowed.")
            with DiskAccess(disk, sys.platform, 1024 * 1024):
                return write_board_image(source, disk, self.worker.signals.progress.emit)

        self.run_worker(write, self.image_finished, with_progress=True)

    def start_installer(self, disk: Disk):
        source = Path(self.iso.text().strip())
        if not self.iso.text().strip():
            self.fail("Select an installer ISO first.")
            return
        if not self.confirm_disk(
            disk, "Confirm installer USB creation",
            "ALL DATA ON THIS USB DISK WILL BE ERASED. This creates installer media, "
            "not a portable installed operating system.\n\n"
            "Erase this USB disk?",
        ):
            return
        architecture = self.architecture.currentText()
        windows = self.os_choice.currentText() == "Windows"
        self.status.setText("Preparing the confirmed USB disk...")

        def write():
            writer = write_windows_installer if windows else write_installer_iso
            with DiskAccess(disk, sys.platform, 1024 * 1024):
                return writer(source, disk, architecture, self.worker.signals.progress.emit)

        self.run_worker(write, self.installer_finished, with_progress=True)

    def installer_finished(self, digest: str):
        self.set_busy(False)
        self.status.setText(
            "Installer image written and SHA256 read-back verified. "
            "Safely eject and boot-test it on the target computer."
        )
        self.log.append(f"Written installer SHA256: {digest}. Hardware boot has not been verified.")

    def image_finished(self, digest: str):
        self.set_busy(False)
        self.status.setText(
            "Disk image written and SHA256 read-back verified. Safely eject and boot-test on the actual Pi."
        )
        self.log.append(f"Written-image SHA256: {digest}. Hardware boot has not been verified.")

    def launch_vm(self, prepared):
        command, private_vars, install, self.vm_disk_access = prepared
        self.log.append(f"Guest NVRAM: {private_vars}")
        self.log.append("Starting QEMU. Only the confirmed USB disk is attached as writable OS storage.")
        try:
            self.process = QProcess(self)
            environment = QProcessEnvironment()
            for key, value in engine_environment(Path(command[0])).items():
                environment.insert(key, value)
            self.process.setProcessEnvironment(environment)
            self.process.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
            self.process.readyReadStandardOutput.connect(self.read_output)
            self.process.errorOccurred.connect(self.process_error)
            self.process.finished.connect(self.vm_finished)
            self.process.started.connect(self.vm_started)
            self.process.start(command[0], command[1:])
        except (OSError, ValueError, TypeError, RuntimeError) as exc:
            if self.process:
                self.process.deleteLater()
            self.process = None
            message = f"QEMU could not start: {exc}"
            self.finish_vm_disk_access(lambda: self.fail(message))

    def vm_started(self):
        self.status.setText("VM running. Use the QEMU window; shut down the guest normally when finished.")
        self.stop.setEnabled(True)

    def read_output(self):
        if self.process:
            text = bytes(self.process.readAllStandardOutput()).decode("utf-8", errors="replace")
            if text.strip():
                self.log.append(text[-16000:])

    def process_error(self, error):
        self.vm_failed = True
        message = self.process.errorString() if self.process else str(error)
        self.log.append(f"QEMU error: {message}")
        if error == QProcess.ProcessError.FailedToStart:
            if self.process:
                self.process.deleteLater()
            self.process = None
            self.stop.setEnabled(False)
            self.finish_vm_disk_access(lambda: self.fail(f"QEMU could not start: {message}"))

    def finish_vm_disk_access(self, callback):
        access, self.vm_disk_access = self.vm_disk_access, None
        if access is None or not access.restore_needed:
            callback()
            return
        self.status.setText("Bringing the USB disk back online...")

        def restore():
            try:
                access.release()
            except (SafetyError, OSError, ValueError, TypeError) as exc:
                raise SafetyError(f"Could not bring the USB disk back online: {exc}. Check Disk Management.") from exc

        self.run_worker(restore, lambda _: callback())

    def vm_finished(self, code: int, exit_status):
        self.read_output()
        failed = self.vm_failed or code != 0 or exit_status == QProcess.ExitStatus.CrashExit
        if self.process:
            self.process.deleteLater()
        self.process = None
        self.stop.setEnabled(False)
        self.log.append(f"QEMU exited with code {code}.")

        def finished():
            self.set_busy(False)
            if failed or self.stopping:
                self.status.setText("VM failed or was force-stopped. The USB may contain an incomplete installation.")
                QMessageBox.warning(
                    self, "VM did not finish normally",
                    f"QEMU exit code: {code}. Review its output. Do not assume this USB is bootable.",
                )
            else:
                self.status.setText(
                    "QEMU closed normally; installation success is NOT verified. "
                    "Check the portable EFI bootloader, test without the ISO, and test on the real device."
                )

        self.finish_vm_disk_access(finished)

    def stop_vm(self):
        if not self.process:
            return
        if QMessageBox.warning(
            self, "Force stop?",
            "Prefer shutting down inside the guest. Force stopping can corrupt the USB filesystem. Continue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) == QMessageBox.StandardButton.Yes:
            self.stopping = True
            self.process.kill()

    def closeEvent(self, event: QCloseEvent):
        if self.busy or self.process:
            QMessageBox.warning(
                self, "Operation active", "Wait for preparation to finish or shut down the guest before closing."
            )
            event.ignore()
        else:
            event.accept()


def main():
    if "--self-test-report" in sys.argv:
        import json
        from .diagnostics import self_test

        index = sys.argv.index("--self-test-report")
        if index + 1 >= len(sys.argv):
            raise SafetyError("--self-test-report requires an output path.")
        output = Path(sys.argv[index + 1])
        try:
            report = self_test()
        except (SafetyError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
            output.write_text(json.dumps({"passed": False, "error": str(exc)}, indent=2), encoding="utf-8")
            return 1
        output.write_text(json.dumps({"passed": True, **report}, indent=2), encoding="utf-8")
        return 0
    app = QApplication(sys.argv)
    app.setOrganizationName("USBOSStudio")
    app.setApplicationName("USB OS Studio")
    if sys.platform != "win32" and not sys.platform.startswith("linux"):
        QMessageBox.critical(None, "Unsupported host", "This release supports Windows and Linux hosts only.")
        return 1
    window = MainWindow()
    window.show()
    return app.exec()
