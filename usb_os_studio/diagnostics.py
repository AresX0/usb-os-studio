import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .core import (
    ARCHITECTURES, Disk, SafetyError, build_command, default_qemu,
    firmware_candidates, resource_root, validate_engine,
)


def engine_environment(engine: Path) -> dict[str, str]:
    environment = dict(os.environ)
    if sys.platform.startswith("linux"):
        original = environment.get("LD_LIBRARY_PATH_ORIG", "")
        local = engine.parent / "lib"
        environment["LD_LIBRARY_PATH"] = os.pathsep.join(
            p for p in (str(local) if local.is_dir() else "", original) if p
        )
        modules = local / "qemu"
        if modules.is_dir():
            environment["QEMU_MODULE_DIR"] = str(modules)
    return environment


def self_test() -> dict:
    """Probe both virtual machines using only temporary regular files."""
    report = {"physical_disk_access": False, "host": sys.platform, "engines": {}}
    with tempfile.TemporaryDirectory(prefix="usb-os-self-test-") as directory:
        root = Path(directory)
        disk_file = root / "test-disk.img"
        with disk_file.open("wb") as stream:
            stream.truncate(64 * 1024 * 1024)
        iso = root / "test.iso"
        iso.write_bytes(b"\0" * 65536)
        disk = Disk(str(disk_file), "temporary regular file", disk_file.stat().st_size,
                    "self-test", False, False, False)
        for architecture in ARCHITECTURES:
            executable = default_qemu(architecture)
            if not executable:
                raise SafetyError(f"The bundled {architecture} QEMU executable is missing.")
            code, variables = firmware_candidates(executable, architecture)
            engine, firmware, template = validate_engine(
                Path(executable), Path(code), Path(variables), architecture,
            )
            private = root / f"{architecture}-vars.fd"
            shutil.copyfile(template, private)
            command = build_command(engine, firmware, private, iso, disk, 2048, True,
                                    architecture=architecture)
            with socket.socket() as reservation:
                reservation.bind(("127.0.0.1", 0))
                port = reservation.getsockname()[1]
            command += ["-display", "none", "-S", "-qmp", f"tcp:127.0.0.1:{port},server=on,wait=off"]
            process = subprocess.Popen(
                command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env=engine_environment(engine),
                creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            )
            try:
                connection = None
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    if process.poll() is not None:
                        _, stderr = process.communicate()
                        raise SafetyError(f"{architecture} engine exited: {stderr.decode(errors='replace')}")
                    try:
                        connection = socket.create_connection(("127.0.0.1", port), timeout=1)
                        break
                    except (ConnectionRefusedError, socket.timeout):
                        time.sleep(0.1)
                if connection is None:
                    raise SafetyError(f"{architecture} QMP did not become responsive.")
                with connection, connection.makefile("rwb") as channel:
                    connection.settimeout(15)
                    if "QMP" not in json.loads(channel.readline()):
                        raise SafetyError("Invalid QMP greeting.")

                    def request(name):
                        channel.write((json.dumps({"execute": name}) + "\n").encode())
                        channel.flush()
                        while True:
                            line = channel.readline()
                            if not line:
                                raise SafetyError("QMP disconnected unexpectedly.")
                            message = json.loads(line)
                            if "error" in message:
                                raise SafetyError(f"{architecture} QMP error: {message['error']}")
                            if "return" in message:
                                return message["return"]

                    request("qmp_capabilities")
                    request("cont")
                    if request("query-status").get("running") is not True:
                        raise SafetyError(f"{architecture} guest did not enter the running state.")
                    blocks = request("query-block")
                    if not any(block.get("device") == "usbtarget" for block in blocks):
                        raise SafetyError(f"{architecture} guest did not attach its temporary test disk.")
                    # Older QEMU can close QMP before replying to quit; verify the process exit instead.
                    channel.write(b'{"execute":"quit"}\n')
                    channel.flush()
                _, stderr = process.communicate(timeout=15)
                if process.returncode:
                    raise SafetyError(f"{architecture} engine failed: {stderr.decode(errors='replace')}")
            except (OSError, ValueError, SafetyError, subprocess.TimeoutExpired) as exc:
                if process.poll() is None:
                    process.kill()
                _, stderr = process.communicate(timeout=15)
                raise SafetyError(
                    f"{architecture} probe failed: {exc}; QEMU exit {process.returncode}; "
                    f"stderr: {stderr.decode(errors='replace')}"
                ) from exc
            finally:
                if process.poll() is None:
                    process.kill()
                    process.communicate(timeout=15)
            report["engines"][architecture] = {
                "running": True, "iso_attached": True, "temporary_disk_attached": True,
                "bundled": Path(executable).is_relative_to(resource_root()),
                "hardware_boot_verified": False,
            }
    return report
