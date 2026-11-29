from __future__ import annotations

import base64
import ctypes
import json
import os
import platform
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path


class SafetyError(RuntimeError):
    pass


DOWNLOADS = {
    "Windows": "https://www.microsoft.com/software-download/windows11",
    "Ubuntu LTS": "https://ubuntu.com/download/desktop",
    "Debian": "https://www.debian.org/distrib/",
    "Kali": "https://www.kali.org/get-kali/#kali-installer-images",
}

QEMU_DOWNLOAD = "https://www.qemu.org/download/"
ARCHITECTURES = ("x64", "arm64")
TARGETS = {
    "Generic x64 UEFI PC": "x64",
    "Generic ARM64 UEFI device": "arm64",
    "Surface Pro 11 (Snapdragon)": "arm64",
    "Raspberry Pi 4": "arm64",
    "Raspberry Pi 5": "arm64",
}


def host_architecture() -> str:
    if sys.platform == "win32":
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.IsWow64Process2.argtypes = [
            wintypes.HANDLE, ctypes.POINTER(wintypes.USHORT), ctypes.POINTER(wintypes.USHORT),
        ]
        kernel.IsWow64Process2.restype = wintypes.BOOL
        process_machine, native_machine = wintypes.USHORT(), wintypes.USHORT()
        if not kernel.IsWow64Process2(ctypes.c_void_p(-1), ctypes.byref(process_machine),
                                     ctypes.byref(native_machine)):
            raise SafetyError(f"Could not determine the native Windows architecture: {ctypes.WinError(ctypes.get_last_error())}")
        if native_machine.value == 0xAA64:
            return "arm64"
        if native_machine.value == 0x8664:
            return "x64"
        raise SafetyError("This app supports x64 and ARM64 hosts only.")
    machine = os.environ.get("PROCESSOR_ARCHITEW6432", platform.machine()).lower()
    if machine in ("arm64", "aarch64"):
        return "arm64"
    if machine in ("amd64", "x86_64"):
        return "x64"
    raise SafetyError("This app supports x64 and ARM64 hosts only.")


def validate_profile(architecture: str, target: str, os_name: str, image_mode: bool) -> None:
    if architecture not in ARCHITECTURES or TARGETS.get(target) != architecture:
        raise SafetyError("The selected target and image architecture do not match.")
    pi = target.startswith("Raspberry Pi ")
    if pi and os_name == "Windows":
        raise SafetyError(
            "Windows on Raspberry Pi 4/5 is not a supported Microsoft deployment. "
            "This app supports Pi-specific Linux disk images, not generic Windows ARM64."
        )
    if image_mode != pi:
        raise SafetyError(
            "Raspberry Pi requires a Pi-specific Linux .img/.img.xz, not a generic ISO. "
            "Use ISO installation for generic UEFI and Surface targets."
        )
    if target.startswith("Surface") and os_name != "Windows":
        raise SafetyError(
            "Generic Linux ARM64 ISOs are not a supported Surface Pro 11 deployment. "
            "Snapdragon-specific kernel, firmware and bootloader integration are required."
        )


def download_url(os_name: str, architecture: str, target: str) -> str:
    validate_profile(architecture, target, os_name, target.startswith("Raspberry Pi "))
    if target.startswith("Raspberry Pi "):
        return {
            "Ubuntu LTS": "https://ubuntu.com/download/raspberry-pi",
            "Debian": "https://www.raspberrypi.com/software/operating-systems/",
            "Kali": "https://www.kali.org/get-kali/#kali-arm",
        }[os_name]
    if os_name == "Windows" and architecture == "arm64":
        return "https://www.microsoft.com/software-download/windows11arm64"
    if os_name == "Ubuntu LTS" and architecture == "arm64":
        return "https://ubuntu.com/download/server/arm"
    return DOWNLOADS[os_name]


@dataclass(frozen=True)
class Disk:
    path: str
    model: str
    size: int
    identity: str
    usb: bool
    system: bool
    mounted: bool
    offline: bool = False
    readonly: bool = False

    @property
    def label(self) -> str:
        return f"{self.path} | {self.model} | {self.size / 1024**3:.1f} GiB"


def run_json(args: list[str]) -> object:
    options = {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}
    try:
        result = subprocess.run(
            args, capture_output=True, text=True, encoding="utf-8",
            timeout=90 if sys.platform == "win32" else 30, check=False, **options
        )
    except subprocess.TimeoutExpired as exc:
        raise SafetyError("Disk discovery timed out. Close other disk utilities and refresh; no disk access allowed.") from exc
    except (OSError, UnicodeError) as exc:
        raise SafetyError(f"Disk discovery failed: {exc}") from exc
    if result.returncode:
        raise SafetyError(f"Disk discovery failed: {result.stderr.strip() or result.stdout.strip()}")
    try:
        return json.loads(result.stdout.lstrip("\ufeff"))
    except (ValueError, TypeError) as exc:
        raise SafetyError("Disk discovery returned invalid JSON; refusing disk access.") from exc


WINDOWS_DISKS = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new()
$disks = @(Get-Disk | Where-Object { [string]$_.BusType -eq 'USB' } | ForEach-Object {
    $d = $_
    $p = @(Get-Partition -DiskNumber $d.Number -ErrorAction Stop)
    [PSCustomObject]@{
        number = $d.Number
        model = $d.FriendlyName
        size = [string]$d.Size
        identity = [string]$d.UniqueId
        usb = ([string]$d.BusType -eq 'USB')
        system = [bool]($d.IsBoot -or $d.IsSystem -or
            @($p | Where-Object { $_.IsBoot -or $_.IsSystem }).Count -gt 0)
        mounted = [bool](@($p | Where-Object { @($_.AccessPaths).Count -gt 0 }).Count -gt 0)
        offline = [bool]$d.IsOffline
        readonly = [bool]$d.IsReadOnly
    }
})
ConvertTo-Json -InputObject $disks -Depth 5 -Compress
"""


def parse_windows(data: object) -> list[Disk]:
    if not isinstance(data, list):
        raise SafetyError("Expected a Windows disk array; refusing disk access.")
    disks = []
    try:
        for row in data:
            number = row["number"]
            if type(number) is not int or number < 0:
                raise ValueError("Invalid disk number")
            for key in ("usb", "system", "mounted", "offline", "readonly"):
                if type(row[key]) is not bool:
                    raise ValueError(f"Missing or invalid {key}")
            if not isinstance(row["identity"], str):
                raise ValueError("Missing disk identity")
            disks.append(Disk(
                rf"\\.\PhysicalDrive{number}", str(row["model"]), int(row["size"]),
                str(row["identity"]).strip(), row["usb"], row["system"], row["mounted"],
                row["offline"], row["readonly"],
            ))
    except (KeyError, TypeError, ValueError) as exc:
        raise SafetyError(f"Invalid Windows disk metadata: {exc}") from exc
    return disks


def parse_linux(data: object) -> list[Disk]:
    if not isinstance(data, dict) or not isinstance(data.get("blockdevices"), list):
        raise SafetyError("Expected an lsblk device tree; refusing disk access.")
    disks = []

    def descendants(node: dict) -> list[dict]:
        if not isinstance(node, dict):
            raise SafetyError("Invalid lsblk device node.")
        children = node.get("children", [])
        if not isinstance(children, list):
            raise SafetyError("Invalid lsblk child devices.")
        return [node] + [entry for child in children for entry in descendants(child)]

    try:
        for row in data["blockdevices"]:
            if row["type"] != "disk":
                continue
            nodes = descendants(row)
            mounts = []
            for node in nodes:
                if "mountpoints" not in node or "ro" not in node:
                    raise ValueError("Missing mount or read-only metadata")
                if type(node["ro"]) not in (bool, int) or node["ro"] not in (0, 1):
                    raise ValueError("Invalid read-only metadata")
                points = node["mountpoints"]
                if not isinstance(points, list):
                    raise ValueError("Invalid mountpoints")
                mounts.extend(p for p in points if p)
            path = row["path"]
            if not isinstance(path, str) or not re.fullmatch(r"/dev/[a-zA-Z0-9_-]+", path):
                raise ValueError("Invalid device path")
            serial = str(row.get("serial") or "").strip()
            wwn = str(row.get("wwn") or "").strip()
            identity = f"{wwn}|{serial}" if wwn or serial else ""
            disks.append(Disk(
                path, str(row.get("model") or "USB disk").strip(), int(row["size"]),
                identity, row.get("tran") == "usb",
                any(p in ("/", "/boot", "/boot/efi", "/usr", "/var", "/home", "[SWAP]") for p in mounts),
                bool(mounts), readonly=any(bool(n["ro"]) for n in nodes),
            ))
    except (KeyError, TypeError, ValueError) as exc:
        raise SafetyError(f"Invalid Linux disk metadata: {exc}") from exc
    return disks


def discover_disks() -> list[Disk]:
    if sys.platform == "win32":
        return parse_windows(run_json([
            "powershell.exe", "-NoProfile", "-NonInteractive", "-Command", WINDOWS_DISKS,
        ]))
    if sys.platform.startswith("linux"):
        return parse_linux(run_json([
            "lsblk", "--json", "--bytes", "--paths", "--output",
            "PATH,TYPE,SIZE,MODEL,SERIAL,WWN,TRAN,RO,MOUNTPOINTS",
        ]))
    raise SafetyError("This release supports Windows and Linux hosts, not macOS.")


def is_elevated() -> bool:
    if sys.platform == "win32":
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    return hasattr(os, "geteuid") and os.geteuid() == 0


def validate_target(
    selected: Disk, fresh: list[Disk], host: str, minimum: int, *,
    require_offline: bool = True, require_writable: bool = True,
) -> Disk:
    matches = [d for d in fresh if d.path == selected.path]
    if len(matches) != 1:
        raise SafetyError("Selected disk disappeared or became ambiguous. Refresh the drive list.")
    disk = matches[0]
    if not disk.identity or (
        disk.identity, disk.size, disk.model
    ) != (selected.identity, selected.size, selected.model):
        raise SafetyError("Disk identity changed or is unavailable. Refusing disk access.")
    if sum(d.identity == disk.identity for d in fresh) != 1:
        raise SafetyError("Multiple disks report this identity. Refusing ambiguous disk access.")
    if not disk.usb or disk.system:
        raise SafetyError("Only non-system USB disks are allowed. Internal/system disks are blocked.")
    if require_writable and disk.readonly:
        raise SafetyError("The selected disk is read-only.")
    if host == "win32":
        if not re.fullmatch(r"\\\\\.\\PhysicalDrive\d+", disk.path):
            raise SafetyError("Invalid Windows physical-disk path.")
        if require_offline and not disk.offline:
            raise SafetyError("Take this USB disk OFFLINE in Windows Disk Management first.")
    elif host.startswith("linux"):
        if not re.fullmatch(r"/dev/[a-zA-Z0-9_-]+", disk.path):
            raise SafetyError("Invalid Linux physical-disk path.")
        if disk.mounted:
            raise SafetyError("Unmount ALL partitions and disable swap on this USB disk first.")
    else:
        raise SafetyError("Unsupported host; refusing disk access.")
    if disk.size < minimum:
        raise SafetyError(f"This OS needs a USB disk of at least {minimum / 1024**3:.0f} GiB.")
    return disk


WINDOWS_SET_DISK_STATE = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new()
$request = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{request}')) | ConvertFrom-Json
$all = @(Get-Disk)
$matching = @($all | Where-Object { ([string]$_.UniqueId).Trim() -ceq $request.identity })
if ($matching.Count -ne 1) { throw 'Disk identity is missing or ambiguous; disk state was not changed.' }
$disk = $matching[0]
if ($disk.Number -ne $request.number -or [string]$disk.FriendlyName -cne $request.model -or
    [string]$disk.Size -cne $request.size -or [string]$disk.BusType -ne 'USB' -or
    $disk.IsBoot -or $disk.IsSystem) {
    throw 'Disk identity or safety properties changed; disk state was not changed.'
}
$partitions = @(Get-Partition -DiskNumber $disk.Number -ErrorAction Stop)
if (@($partitions | Where-Object { $_.IsBoot -or $_.IsSystem }).Count -gt 0) {
    throw 'System or boot partitions detected; disk state was not changed.'
}
if ($request.property -eq 'offline') {
    if ($request.value -and $disk.IsReadOnly) { throw 'The selected disk is read-only.' }
    $changed = [bool]$disk.IsOffline -ne [bool]$request.value
    if ($changed) { Set-Disk -InputObject $disk -IsOffline ([bool]$request.value) -ErrorAction Stop }
} elseif ($request.property -eq 'readonly') {
    if ($request.value) { throw 'Only clearing read-only is supported.' }
    $changed = [bool]$disk.IsReadOnly
    if ($changed) { Set-Disk -InputObject $disk -IsReadOnly $false -ErrorAction Stop }
} else {
    throw 'Invalid disk operation.'
}
$after = Get-Disk -Number $request.number -ErrorAction Stop
if (([string]$after.UniqueId).Trim() -cne $request.identity -or
    ($request.property -eq 'offline' -and [bool]$after.IsOffline -ne [bool]$request.value) -or
    ($request.property -eq 'readonly' -and [bool]$after.IsReadOnly -ne [bool]$request.value)) {
    throw 'Disk state could not be verified.'
}
@{ changed = [bool]$changed; value = [bool]$request.value } | ConvertTo-Json -Compress
"""


def set_windows_disk_state(disk: Disk, property_name: str, value: bool) -> bool:
    if property_name not in ("offline", "readonly") or (property_name == "readonly" and value):
        raise SafetyError("Invalid Windows disk state operation.")
    match = re.fullmatch(r"\\\\\.\\PhysicalDrive(\d+)", disk.path)
    if not match or not disk.identity:
        raise SafetyError("Invalid disk path or missing identity; disk state was not changed.")
    request = base64.b64encode(json.dumps({
        "number": int(match.group(1)), "identity": disk.identity, "model": disk.model,
        "size": str(disk.size), "property": property_name, "value": value,
    }).encode("utf-8")).decode("ascii")
    result = run_json([
        "powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
        WINDOWS_SET_DISK_STATE.replace("{request}", request),
    ])
    if (not isinstance(result, dict) or result.get("value") is not value or
            type(result.get("changed")) is not bool):
        raise SafetyError("Windows did not confirm the requested disk state. Check Disk Management.")
    return result["changed"]


class DiskAccess:
    def __init__(self, selected: Disk, host: str, minimum: int):
        self.selected = selected
        self.host = host
        self.minimum = minimum
        self.restore_needed = False

    def acquire(self) -> Disk:
        if not is_elevated():
            raise SafetyError("Administrator/root access is required.")
        fresh = validate_target(
            self.selected, discover_disks(), self.host, self.minimum,
            require_offline=False, require_writable=self.host != "win32",
        )
        if self.host == "win32" and fresh.readonly:
            try:
                set_windows_disk_state(fresh, "readonly", False)
            except SafetyError as exc:
                raise SafetyError(
                    f"Could not clear the USB disk's read-only flag: {exc} "
                    "Hardware or policy protection may prevent writing. Check Disk Management."
                ) from exc
        if self.host == "win32" and not fresh.offline:
            try:
                self.restore_needed = set_windows_disk_state(fresh, "offline", True)
            except SafetyError as exc:
                raise SafetyError(
                    f"Could not take the USB disk offline: {exc} "
                    "Its state may have changed; check Disk Management."
                ) from exc
        try:
            return validate_target(self.selected, discover_disks(), self.host, self.minimum)
        except (SafetyError, OSError, ValueError, TypeError) as exc:
            self.release_after_error(exc)
            raise

    def release(self) -> None:
        if self.restore_needed:
            set_windows_disk_state(self.selected, "offline", False)
            self.restore_needed = False

    def release_after_error(self, original: Exception) -> None:
        try:
            self.release()
        except (SafetyError, OSError, ValueError, TypeError) as exc:
            raise SafetyError(
                f"{original}\nCould not bring the USB disk back online: {exc}. Check Disk Management."
            ) from exc

    def __enter__(self) -> Disk:
        return self.acquire()

    def __exit__(self, exc_type, exc, traceback) -> bool:
        if exc is not None:
            self.release_after_error(exc)
        else:
            try:
                self.release()
            except (SafetyError, OSError, ValueError, TypeError) as error:
                raise SafetyError(f"Could not bring the USB disk back online: {error}. Check Disk Management.") from error
        return False


def validate_iso(path: Path) -> Path:
    path = path.resolve(strict=True)
    if not path.is_file() or path.suffix.lower() != ".iso":
        raise SafetyError("Select an existing .iso file.")
    if path.stat().st_size < 32768 + 2048:
        raise SafetyError("The ISO is too small to contain an installation image.")
    with path.open("rb") as stream:
        stream.seek(16 * 2048)
        descriptors = stream.read(48 * 2048)
    signatures = (b"CD001", b"BEA01", b"NSR02", b"NSR03")
    if not any(descriptors[i + 1:i + 6] in signatures for i in range(0, len(descriptors), 2048)):
        raise SafetyError("No ISO9660/UDF signature found. The file may be corrupt or not an ISO.")
    return path


def resource_root() -> Path:
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))


def default_qemu(architecture: str = "x64") -> str:
    if architecture not in ARCHITECTURES:
        raise SafetyError("Unsupported guest architecture.")
    name = "qemu-system-aarch64" if architecture == "arm64" else "qemu-system-x86_64"
    if sys.platform == "win32":
        name += ".exe"
    candidates = [resource_root() / "engine" / name, resource_root() / "qemu" / name]
    if sys.platform == "win32":
        candidates.append(Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "qemu" / name)
    return next((str(p) for p in candidates if p.is_file()), shutil.which(name) or "")


def firmware_candidates(qemu: str, architecture: str = "x64") -> tuple[str, str]:
    roots = [Path(qemu).parent / "share", Path(qemu).parent / "share" / "qemu"]
    if sys.platform.startswith("linux"):
        roots += [Path("/usr/share/OVMF"), Path("/usr/share/edk2/ovmf")]
    pairs = [
            ("OVMF_CODE_4M.fd", "OVMF_VARS_4M.fd"),
            ("OVMF_CODE.fd", "OVMF_VARS.fd"),
            ("OVMF_CODE_4M.fd", "OVMF_VARS_4M.ms.fd"),
            ("edk2-x86_64-code.fd", "edk2-i386-vars.fd"),
    ] if architecture == "x64" else [
        ("edk2-aarch64-code.fd", "edk2-arm-vars.fd"),
        ("AAVMF_CODE.fd", "AAVMF_VARS.fd"),
    ]
    if architecture == "arm64" and sys.platform.startswith("linux"):
        roots += [Path("/usr/share/AAVMF"), Path("/usr/share/edk2/aarch64")]
    for root in roots:
        for code, variables in pairs:
            if (root / code).is_file() and (root / variables).is_file():
                return str(root / code), str(root / variables)
    return "", ""


def validate_engine(
    qemu: Path, code: Path, variables: Path, architecture: str = "x64",
) -> tuple[Path, Path, Path]:
    paths = (
        qemu.resolve(strict=True), code.resolve(strict=True), variables.resolve(strict=True),
    )
    if not all(p.is_file() for p in paths):
        raise SafetyError("QEMU and both UEFI firmware files must be regular files.")
    if paths[1] == paths[2]:
        raise SafetyError("UEFI CODE and VARS must be different files.")
    if architecture not in ARCHITECTURES:
        raise SafetyError("Unsupported guest architecture.")
    if architecture == "arm64" and (
        paths[1].stat().st_size != 64 * 1024**2 or paths[2].stat().st_size != 64 * 1024**2
    ):
        raise SafetyError("ARM virt requires a matching 64 MiB AAVMF/EDK2 CODE and VARS pair.")
    if architecture == "x64" and paths[1].stat().st_size + paths[2].stat().st_size not in (2 * 1024**2, 4 * 1024**2):
        raise SafetyError("Select a matching 2 MiB or 4 MiB OVMF CODE/VARS pair.")
    try:
        result = subprocess.run(
            [str(paths[0]), "--version"], capture_output=True, text=True, timeout=10,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SafetyError(f"Unable to run QEMU: {exc}") from exc
    if result.returncode or "QEMU emulator version" not in result.stdout:
        raise SafetyError("The selected executable did not identify itself as QEMU.")
    return paths


def qemu_quote(value: str) -> str:
    # QEMU's key/value option parser uses doubled commas for literal commas.
    return value.replace(",", ",,")


def build_command(
    qemu: Path, code: Path, private_vars: Path, iso: Path | None, disk: Disk,
    memory_mib: int, boot_iso: bool, acceleration: str = "tcg",
    architecture: str = "x64",
) -> list[str]:
    if architecture not in ARCHITECTURES:
        raise SafetyError("Unsupported guest architecture.")
    if acceleration not in ("tcg", "kvm", "whpx"):
        raise SafetyError("Unsupported accelerator.")
    if acceleration != "tcg" and architecture != host_architecture():
        raise SafetyError("Cross-architecture guests require software emulation (TCG).")
    if architecture == "arm64" and acceleration == "whpx":
        raise SafetyError("This ARM64 guest configuration uses TCG or native Linux KVM, not WHPX.")
    if memory_mib < 2048 or memory_mib > 32768:
        raise SafetyError("VM memory must be between 2048 and 32768 MiB.")
    if boot_iso and iso is None:
        raise SafetyError("An installation ISO is required.")
    command = [
        str(qemu), "-name", "USB OS Studio - physical USB installation",
        "-machine", "virt" if architecture == "arm64" else "q35", "-accel", acceleration,
        "-cpu", "host" if acceleration == "kvm" else "max",
        "-m", str(memory_mib), "-smp", "2",
        "-drive", f"if=pflash,format=raw,readonly=on,file={qemu_quote(str(code))}",
        "-drive", f"if=pflash,format=raw,file={qemu_quote(str(private_vars))}",
        "-drive", f"if=none,id=usbtarget,format=raw,cache=none,file={qemu_quote(disk.path)}",
    ]
    data = qemu.parent / "share"
    if data.is_dir():
        command += ["-L", str(data)]
    if architecture == "arm64":
        command += [
            "-device", "qemu-xhci,id=usb",
            "-device", "usb-storage,drive=usbtarget,bus=usb.0,bootindex=2",
            "-device", "ramfb", "-device", "usb-kbd,bus=usb.0",
            "-device", "usb-tablet,bus=usb.0",
        ]
    else:
        command += ["-device", "ide-hd,drive=usbtarget,bus=ide.0"]
    if iso is not None:
        if architecture == "arm64":
            command += ["-device", "virtio-scsi-pci,id=installscsi"]
        command += [
            "-drive", f"if=none,id=installiso,format=raw,media=cdrom,readonly=on,file={qemu_quote(str(iso))}",
            "-device", (
                "scsi-cd,drive=installiso,bus=installscsi.0,bootindex=1"
                if architecture == "arm64" else "ide-cd,drive=installiso,bus=ide.1"
            ),
        ]
    command += [
        "-boot", (
            "menu=on" if architecture == "arm64"
            else ("order=c,once=d,menu=on" if boot_iso else "order=c,menu=on")
        ),
        "-nic", "user,model=virtio-net-pci" if architecture == "arm64" else "user,model=e1000",
    ]
    if architecture == "x64":
        command += ["-vga", "std"]
    return command
