# USB OS Studio

Choose between a Linux installer USB for installing onto another computer, a
fully installed portable OS through an interactive ISO installer, or a Raspberry
Pi Linux board image.

**Current limits:** Linux installer USB creation accepts compatible hybrid ISOs.
Windows installer media uses UEFI/FAT32; oversized `install.wim` files are split,
but other files over FAT32's 4 GiB limit cannot be used. Portable Windows
deployment is experimental, ordinary Windows 11 Setup is unsupported in the VM,
and physical USB installation and hardware boot have not been verified.

**Downloads:** [latest release](https://github.com/AresX0/usb-os-studio/releases/latest).
Choose `USBOSStudio.exe` for Windows, `USBOSStudio-Linux-x64` for x64 Linux,
or `USBOSStudio-Linux-ARM64` for 64-bit ARM Linux. On Linux, mark the downloaded
file executable with `chmod +x USBOSStudio-Linux-ARM64` (or the x64 filename).
The architecture in the download name is the **host** architecture; either host
build offers both x64 and ARM64 guest/image choices.

Application code is [MIT licensed](./LICENSE). Bundled components retain their
own licenses; review [third-party notices](./THIRD-PARTY-NOTICES.txt).

![USB OS Studio showing the installer USB workflow](./docs/gui.png)

## Standalone delivery

The Windows executable embeds Python, Qt, QEMU's **x64 and ARM64 guest engines**,
their DLLs, x64/ARM UEFI firmware, notices and the matching QEMU source tree.
No separate Python/QEMU install, WSL, runtime download or sidecar folder is
required. The single EXE automatically extracts its components into a temporary
directory during execution. Allow several GB of free temporary space and a
slower first launch. ISO/board images are supplied by you, not embedded.

The Windows executable is x64. Windows 11 ARM64 can run it through Windows'
built-in x64 app emulation; it is not a native ARM64 Windows build and has not
been tested on a physical ARM Windows host. Use TCG for cross-architecture guests.
A Windows EXE does not run on Linux. Native Linux x64 and ARM64 executables must
be built with their own native engine bundles. Linux still needs a compatible
kernel/glibc and display stack; no universal distribution compatibility is claimed.
The Linux release build baseline is Ubuntu 22.04 / glibc 2.35. ARM means a
64-bit Linux installation, not Raspberry Pi OS 32-bit. Use the Linux ARM64
executable on 64-bit Pi OS, and the Linux x64 executable on x64 Linux.

**DESTRUCTIVE:** use an expendable external USB SSD. The selected drive's data
may be lost. This is not an unattended installer or a guarantee of bootability.

## Choose what to create

1. **Installer USB:** boots another computer into the Windows or Linux installer; the OS
   is then installed to a drive you choose on that computer. Choose a Linux
   distribution and matching x64 or ARM64 installer ISO. Linux ISOs must be
   hybrid disk images. Windows ISOs are copied into a UEFI FAT32 partition;
   an oversized `install.wim` is split using Windows DISM or bundled Linux
   wimlib. The app stages the result, checks architecture, writes it and
   verifies all written bytes. Some valid ISOs cannot be inspected or used this
   way and are refused. Windows media requires a USB with 512-byte logical
   sectors and supports UEFI boot, not legacy BIOS. Keep enough free temporary
   storage for the ISO, split files and complete staged image. Use at least a
   16 GB USB for recent Windows media; exact requirements vary by ISO. A successful
   read-back does not prove that the target hardware will boot it. Surface
   ARM64 media may require manufacturer drivers.
2. **Portable OS:** installs the OS onto the USB itself using a virtual machine.
   Boot the completed drive on a compatible computer. Linux requires suitable
   drivers and bootloader setup. Portable Windows is experimental; see
   [Advanced Windows offline deployment](#advanced-windows-offline-deployment).
3. **Raspberry Pi:** writes a Pi 4 or Pi 5 compatible 64-bit Linux `.img` or
   `.img.xz` to the USB. It is not a generic ISO installer.

Every choice erases or can erase the selected USB. A USB installer may also
erase a disk later, when you run its installer on the target computer.

## Architecture and target support

| Target | Workflow | Limits |
| --- | --- | --- |
| Generic x64 UEFI PC | x64 Windows/Linux ISO, QEMU q35/SATA | Drivers, signed bootloader and real hardware testing required |
| Generic ARM64 UEFI device | ARM64 Windows/Linux ISO, QEMU virt/USB | Generic UEFI support is not board-specific support |
| Surface Pro 11 Snapdragon | Windows ARM64 ISO workflow | Fully installed USB Windows is not certified Windows To Go |
| Raspberry Pi 4 | Board-specific 64-bit Linux .img/.img.xz | Requires image supporting Pi 4 and EEPROM USB boot |
| Raspberry Pi 5 | Board-specific 64-bit Linux .img/.img.xz | Requires image supporting Pi 5 and EEPROM USB boot |

ARM is not one universal platform. ARM64 images need ARM64 firmware, kernel and
drivers for the actual device. The app checks an ISO's accessible removable EFI
loader PE machine type, not just its filename:
`EFI/BOOT/BOOTX64.EFI` for x64, `EFI/BOOT/BOOTAA64.EFI` for ARM64.
This is not cryptographic authenticity or hardware compatibility validation.

### Surface Pro 11 Snapdragon

Select Windows, ARM64 and the Surface profile. Microsoft provides an
[ARM64 ISO](https://www.microsoft.com/software-download/windows11arm64) and
[Snapdragon X installation guidance](https://learn.microsoft.com/windows/arm/iso).
Microsoft supports installation media; that is not certification of a fully
installed Windows USB OS. Model-specific drivers and actual Surface boot tests
are required. Download the device's drivers through official Microsoft channels.

The Windows ARM64 ISO's display/storage compatibility with QEMU virt must also
be established; Surface compatibility does not prove QEMU compatibility.
The ARM VM uses USB storage, ramfb and QEMU's `max` CPU under TCG to expose
modern emulated ARM instruction features. Native KVM uses the host CPU.
Its installer CD uses virtio-SCSI; Windows may need matching ARM64 virtio-SCSI
drivers to access the CD after WinPE starts. Those drivers are not embedded.
Windows ARM64 WinPE may need additional platform support; do not assume it boots.
Ordinary Windows 11 Setup is unsupported by this configuration because the app
does not provision a TPM or enrolled Secure Boot keys.

Generic Linux ARM64 ISOs are **blocked for the Surface profile**: Snapdragon
requires a device-specific kernel, firmware and boot integration. This release
does not supply that integration. Windows-on-Pi is also blocked because it is
not a supported Microsoft deployment. No claim is made that every requested
OS/device combination works.

### Raspberry Pi 4 and 5

Select the exact model and Linux distribution. Browse to a board-specific
**64-bit .img or .img.xz**, not a generic ARM64 ISO. The app:

1. Stages the entire expanded image in the host's temporary directory.
2. Checks basic disk-image signature, alignment and capacity before any USB write.
3. Rechecks disk identity and usage, and opens the physical target exclusively.
4. Writes the image and synchronizes it.
5. Reads every written byte back and compares its SHA256 with the staged image.

Remaining space on a larger drive is not overwritten; the image's OS may expand
its filesystem at first boot. Staging needs enough free host space for the
uncompressed image. No force-stop button is enabled during image writing.

The Debian button for Pi opens **Raspberry Pi OS (Debian-based)**, not a claim
that a generic Debian installer supports Pi. Ubuntu/Kali buttons open their
Pi/ARM offerings; verify that the selected version supports the exact board.
The app does not automatically install a board bootloader or verify model-specific
kernel/firmware contents. Enable/update EEPROM USB boot and test on the real Pi.
QEMU virt is not a Pi 4/5 emulator; its boot test is intentionally unavailable
for board images.

## Using the Windows EXE

1. Run the standalone EXE and approve the Windows administrator prompt. The
   app will not start if elevation is declined. The embedded engine/firmware
   is selected automatically. Source launches without elevation still allow
   discovery, but physical writes are blocked.
2. Connect an expendable USB SSD and identify it by model and capacity. After
   confirmation, the app attempts to clear its Windows read-only flag and take it
   offline. It leaves the disk writable and brings it online afterward if the app
   took it offline. Some disks cannot be changed because of hardware, policy or
   device limitations; the app refuses to write to them.
3. Select the desired creation workflow, OS, image architecture, target hardware
   and ISO or Pi disk image.
4. Read the guide, acknowledge the exact model/architecture and confirm the
   selected disk in the warning.
5. For portable OS mode, complete installation in the QEMU window. Only the confirmed
   USB is exposed as writable OS storage; no host internal disks are attached.
   Use GPT and an EFI System Partition. Install the bootloader to this disk.
6. Shut down the guest normally. For portable generic UEFI installations use **Test
   installed USB**: no ISO is attached and NVRAM is fresh. This ensures the test
   cannot rely on an installation VM's stored boot entry.
   For installer or Pi image writing, wait for the full read-back verification.
7. Safely eject and boot on the actual device. Bring a Windows disk online only
   after QEMU/writing has finished if needed for removal.

The VM requests QEMU's `max` CPU with TCG, including x64 POPCNT/SSE4.2 needed by
current Windows media. Native KVM uses the host CPU. Hardware acceleration still
depends on the host's actual CPU features.

TCG works across host/guest architectures but can be slow. x64 WHPX needs Windows
Hypervisor Platform and firmware virtualization enabled. ARM WHPX is not enabled
by this app. Native Linux KVM needs matching host/guest architectures and
`/dev/kvm` access. Leave enough memory for the host.

ARM installation boots the ISO first while it remains attached; shut down and
use the no-ISO test after installation. x64 installation boots the ISO once.
Normal QEMU exit means only that the process closed, never installation success.

## Making an ISO installation portable

A firmware entry inside the VM does not transfer to another PC. The USB ESP
needs the removable fallback loader at `EFI/BOOT/BOOTX64.EFI` (x64) or
`EFI/BOOT/BOOTAA64.EFI` (ARM64).

For Linux with **Secure Boot disabled**, a GRUB-based installation may use:

```sh
# Inside the installed guest; first verify the ESP mount point.
sudo grub-install --target=x86_64-efi --efi-directory=/boot/efi --removable --recheck
sudo update-grub
```

For ARM64, use `--target=arm64-efi` with the distro's appropriate GRUB packages.
These are **not Secure Boot recipes**. With Secure Boot enabled, follow the
distro's signed shim/GRUB removable-media instructions, preserving the signed
chain and adjacent files. Ubuntu/Debian offer signed components in supported
configurations. Kali configurations may need Secure Boot disabled.
The app does not sign or automatically copy EFI loaders.

Use a sufficiently generic initramfs and suitable target drivers. TPM-bound
encryption can prevent portability between devices.

## Advanced Windows offline deployment

Windows To Go is discontinued; Microsoft does not guarantee a universal portable
Windows installation. Windows 10 is outside ordinary support. Supply licensed
media and use a target meeting Microsoft's requirements. This app does not patch
TPM/Secure Boot checks or bypass licensing/activation.

If the matching-architecture WinPE ISO boots in the VM, advanced users can apply
a Windows image offline instead of ordinary Setup:

1. At Windows Setup press **Shift+F10**. In `diskpart`, use `list disk`,
   `select disk 0`, `detail disk` and confirm its size matches the USB. These
   following commands destroy that disk:

```text
clean
convert gpt
create partition efi size=260
format quick fs=fat32 label=SYSTEM
assign letter=S
create partition msr size=16
create partition primary
format quick fs=ntfs label=Windows
assign letter=W
exit
```

2. Run `diskpart` again, use `list volume` to find the ISO drive letter, then
   `exit` to return to the command prompt; do not assume `D:`. Inspect
   the WIM and apply the edition your license covers:

```text
dism /Get-WimInfo /WimFile:D:\sources\install.wim
dism /Apply-Image /ImageFile:D:\sources\install.wim /Index:1 /ApplyDir:W:\
bcdboot W:\Windows /s S: /f UEFI
```

Use `install.esd` if that is the ISO's image. Split WIMs need `/SWMFile` and
are outside this example. Verify `S:\EFI\Boot\bootx64.efi` for x64, or
`S:\EFI\Boot\bootaa64.efi` for ARM64. Stop and resolve any command failure.
Shut down WinPE with `wpeutil shutdown`, then test and finish setup on the actual
supported target. This procedure does not configure WinRE, certified Windows
To Go policies, BitLocker or the target's drivers. Some builds, USB bridges and
storage drivers will not support portable boot.

## Safety model

- Windows Storage cmdlets / Linux `lsblk` discover physical USB disks.
- Internal and known system disks are hidden. Empty/ambiguous identities fail.
- Administrator/root, acknowledgment and confirmation of the selected disk are required.
- Identity, path, model, capacity, read-only status and usage are rechecked.
- After confirmation, the app clears the selected Windows disk's read-only flag
  if necessary, takes it offline and restores it online if the app took it
  offline. It leaves the disk writable. A failure or abrupt termination may
  require checking its state in Disk Management.
- Linux descendants must all be unmounted, including encrypted/LVM devices and
  swap; the app does not unmount them. Guest installers can erase the target;
  Pi image writing is explicitly destructive.
- Physical image-write handles are opened exclusively and capacity is checked
  on the opened handle. A stale backup partition table at the end of the disk
  is cleared and checked. Partial-write or verification failures are visible.
- QEMU is invoked without a shell; ISO/CODE are read-only. VARS is copied.
- Closing during an active operation is blocked. Force stop applies only to
  this app's QEMU child and requires a filesystem-corruption warning.

These safeguards cannot prevent dishonest USB identifiers, hotplug replacement
after validation, other programs remounting a device or a malicious ISO/tool.
Never disconnect during operation. Disable automount and close other disk
utilities. Check downloaded images' hashes/signatures against official vendors.
Read-back verification proves the written image bytes, not hardware bootability.

## Linux and source builds

Python 3.11+ is recommended. For development on Ubuntu/Debian:

```sh
sudo apt install qemu-system-x86 qemu-system-arm qemu-system-gui ovmf qemu-efi-aarch64 python3-venv python3-dev \
    wimtools libgl1 libegl1 libxcb-cursor0 libxcb-icccm4 libxkbcommon-x11-0 \
    libxcb-keysyms1 libxcb-xkb1 libxcb-shape0 libice6 libsm6
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m usb_os_studio
```

Actual disk access requires root. Use your desktop's supported privilege launch
mechanism. Wayland may refuse root GUI clients; do not disable display-server
access controls to work around this. A separate privileged helper is not included.

Prepare a native engine directory containing `qemu-system-x86_64` and
`qemu-system-aarch64`, `COPYING`, `COPYING.LIB`, firmware under `share`, and
needed data/libraries. On Windows use the extracted vendor distribution.
Obtain its matching vendor source tree and preserve upstream licenses.

```powershell
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
python prepare-bundle.py --qemu C:\path\to\qemu --qemu-source C:\path\to\matching-source --output C:\path\to\new-bundle
.\build.ps1 -BundlePath C:\path\to\new-bundle
```

On Linux use `python3 prepare-bundle.py ...`, then
`sh build-linux.sh /path/to/native-bundle`. Build products appear under `dist`.
The build refuses to silently produce an EXE without its engine bundle.
PyInstaller is not a cross-compiler: build Linux ARM64 in an ARM64 environment
and Linux x64 in x64. The Windows executable is unsigned.
Linux packaging excludes the unused optional Qt WebP decoder, whose ARM wheel
can link an obsolete system-library ABI. PNG documentation assets remain supported.
See [third-party notices](./THIRD-PARTY-NOTICES.txt) before redistribution.

## Validation and built-in diagnostics

Backend/GUI tests cover architecture routing, native Windows ARM
host detection even under x64 emulation, real synthetic ISO
EFI machine checks, raw/XZ staging, full read-back mismatch handling, disk
replacement refusal, confirmation and harmless child-process tests.
No automated test opens a physical USB disk. The vendor QEMU download was checked
against its published SHA512 and the matching source revision was retrieved.
Physical USB installation, Windows deployment, physical ARM host execution and actual
Surface/Pi boot remain unverified.
An official Debian ARM64 netinst ISO was downloaded, SHA256 checked against
Debian's published checksum, written to a temporary regular-file disk and booted
through GRUB to the installer's language selection screen without an ISO CD.

`USBOSStudio.exe --self-test-report C:\path\to\report.json` exercises both
embedded engines/firmware with temporary regular-file disks and a temporary
CD-ROM. It never discovers or opens physical disks. Exit zero means both engines
started, not that an OS was installed or hardware boot proved.

Bundled notices and sources are available in the extracted `licenses`, `sources`
and `engine` directories while the app runs; the guide button opens this document.
Treat the first real installation as an acceptance test on expendable media.

References:
[Surface USB boot](https://support.microsoft.com/en-us/surface/drivers-firmware/boot-surface-from-a-usb-device),
[Windows requirements](https://www.microsoft.com/windows/windows-11-specifications),
[BCDBoot](https://learn.microsoft.com/windows-hardware/manufacture/desktop/bcdboot-command-line-options-techref-di),
[Windows To Go](https://learn.microsoft.com/windows/deployment/planning/windows-to-go-overview),
[QEMU](https://www.qemu.org/docs/master/system/index.html),
[Raspberry Pi documentation](https://www.raspberrypi.com/documentation/computers/raspberry-pi.html).
