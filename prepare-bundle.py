"""Prepare a local QEMU distribution for embedding; never download at runtime."""

import argparse
import hashlib
import importlib.metadata
import json
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path


def prepare_notices(output: Path):
    notices = output / "licenses"
    notices.mkdir(exist_ok=True)
    versions = {}
    for package in ("PySide6_Essentials", "shiboken6", "pycdlib", "pyfatfs", "fs", "appdirs",
                    "six", "setuptools", "PyInstaller"):
        dist = importlib.metadata.distribution(package)
        versions[package] = dist.version
        for file in dist.files or []:
            name = str(file).lower()
            if ("license" in name or "copying" in name) and dist.locate_file(file).is_file():
                destination = notices / package / str(file)
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(dist.locate_file(file), destination)
    python_license = Path(sys.base_prefix) / "LICENSE.txt"
    if python_license.is_file():
        shutil.copy2(python_license, notices / "Python-LICENSE.txt")
    if sys.platform.startswith("linux") and shutil.which("dpkg-query"):
        distribution = notices / "distribution"
        distribution.mkdir(exist_ok=True)
        for copyright_file in Path("/usr/share/doc").glob("*/copyright"):
            if copyright_file.is_file():
                shutil.copy2(copyright_file, distribution / f"{copyright_file.parent.name}-copyright")
        packages = subprocess.check_output([
            "dpkg-query", "-W",
            "-f=${binary:Package}\\t${Version}\\t${source:Package}\\t${source:Version}\\n",
        ], text=True)
        (distribution / "build-package-versions.tsv").write_text(
            "binary_package\tbinary_version\tsource_package\tsource_version\n" + packages,
            encoding="utf-8",
        )
    (notices / "runtime-versions.json").write_text(
        json.dumps({"python": sys.version, "packages": versions}, indent=2), encoding="utf-8",
    )
    shutil.copy2(Path(__file__).parent / "THIRD-PARTY-NOTICES.txt", notices)


def prepare_linux_wim(output: Path):
    executable = shutil.which("wimlib-imagex")
    if not executable:
        raise RuntimeError("Install wimtools before building a standalone Linux bundle.")
    tools = output / "tools"
    libraries = tools / "lib"
    libraries.mkdir(parents=True, exist_ok=True)
    shutil.copy2(executable, tools / "wimlib-imagex")
    pending = [Path(executable)]
    visited = set()
    while pending:
        binary = pending.pop()
        if binary in visited:
            continue
        visited.add(binary)
        result = subprocess.run(["ldd", str(binary)], capture_output=True, text=True, check=True)
        for line in result.stdout.splitlines():
            if "not found" in line:
                raise RuntimeError(f"Missing wimlib dependency: {line}")
            fields = line.strip().split()
            path = fields[2] if len(fields) > 2 and fields[1] == "=>" else (fields[0] if fields else "")
            if path.startswith("/") and Path(path).is_file():
                dependency = Path(path)
                if dependency.name.startswith(("libc.so", "ld-linux", "libm.so", "libpthread.so", "libdl.so", "librt.so")):
                    continue
                destination = libraries / dependency.name
                if not destination.exists():
                    shutil.copy2(dependency, destination)
                    pending.append(dependency)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--qemu", type=Path, required=True)
    parser.add_argument("--qemu-source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--source-version", help="Required provenance for a distro source tree without .git")
    args = parser.parse_args()
    output = args.output.resolve()
    if output.exists():
        raise RuntimeError("Choose a new output directory; existing bundles are never overwritten.")
    source = args.qemu.resolve(strict=True)
    suffix = ".exe" if sys.platform == "win32" else ""
    required = [source / f"qemu-system-{arch}{suffix}" for arch in ("x86_64", "aarch64")]
    required += [source / "COPYING", source / "COPYING.LIB"]
    for file in required:
        if not file.is_file():
            raise RuntimeError(f"Missing bundle component: {file}")
    output.mkdir(parents=True)
    engine = output / "engine"
    engine.mkdir()
    for file in required:
        shutil.copy2(file, engine / file.name)
    for file in source.glob("*.dll"):
        shutil.copy2(file, engine / file.name)
    for name in ("share", "lib"):
        if (source / name).is_dir():
            shutil.copytree(source / name, engine / name)
    if sys.platform.startswith("linux"):
        library_dir = engine / "lib"
        library_dir.mkdir(exist_ok=True)
        visited = set()
        pending = required[:2] + list((source / "lib").rglob("*.so"))
        while pending:
            binary = pending.pop()
            if binary in visited:
                continue
            visited.add(binary)
            result = subprocess.run(["ldd", str(binary)], capture_output=True, text=True, check=True)
            for line in result.stdout.splitlines():
                if "not found" in line:
                    raise RuntimeError(f"Missing native engine library: {line}")
                fields = line.strip().split()
                path = fields[2] if len(fields) > 2 and fields[1] == "=>" else (fields[0] if fields else "")
                if path.startswith("/") and Path(path).is_file():
                    dependency = Path(path)
                    # libc/loader must remain those of the host OS.
                    if dependency.name.startswith(("libc.so", "ld-linux", "libm.so", "libpthread.so", "libdl.so", "librt.so")):
                        continue
                    dest = library_dir / dependency.name
                    if not dest.exists():
                        shutil.copy2(dependency, dest)
                        pending.append(dependency)
        prepare_linux_wim(output)
    prepare_notices(output)
    sources = output / "sources"
    sources.mkdir()
    repo = args.qemu_source.resolve(strict=True)
    if (repo / ".git").exists():
        revision = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
        subprocess.run([
            "git", "-C", str(repo), "archive", "--format=tar.gz",
            f"--output={sources / 'qemu-source.tar.gz'}", "HEAD",
        ], check=True)
    else:
        if not args.source_version or not (repo / "VERSION").is_file():
            raise RuntimeError("Distro source requires --source-version and a QEMU VERSION file.")
        revision = args.source_version
        with tarfile.open(sources / "qemu-source.tar.gz", "w:gz") as archive:
            archive.add(repo, arcname="qemu-source")
    manifest = {
        "qemu_revision": revision,
        "qemu_source_repository": (
            "https://repo.or.cz/qemu/ar7.git" if (repo / ".git").exists() else "Ubuntu package sources"
        ),
        "guest_architectures": ["x64", "arm64"],
        "host": sys.platform,
        "files": {str(file.relative_to(engine)): hashlib.sha256(file.read_bytes()).hexdigest()
                  for file in engine.rglob("*") if file.is_file()},
    }
    (output / "bundle.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(f"Prepared engine and license/source material at {output}")


if __name__ == "__main__":
    main()
