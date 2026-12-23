#!/usr/bin/env python3
"""Package an already-tested executable for desktop redistribution."""

import argparse
import hashlib
import importlib.metadata
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import zipfile

REPO = Path(__file__).resolve().parents[1]
TARGETS = {f"{system}-{arch}" for system in ("linux", "macos", "windows") for arch in ("x86_64", "aarch64")}


def digest(path):
    checksum = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(block)
    return checksum.hexdigest()


def package(binary, version, revision, target, output, notices, source=REPO):
    """Carry original executable bytes, configuration template and redistribution notices."""
    if not re.fullmatch(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?", version):
        raise ValueError("Invalid release version")
    if not re.fullmatch(r"[0-9a-f]{40}", revision) or target not in TARGETS:
        raise ValueError("Invalid release source or native target")
    executable = "bin/alphagsm" + (".exe" if target.startswith("windows-") else "")
    record = {"schemaVersion": 1, "version": version, "revision": revision, "target": target,
              "protocolVersion": 1, "repository": "SectorAlpha/AlphaGSM",
              "sourceUrl": f"https://github.com/SectorAlpha/AlphaGSM/tree/{revision}",
              "binary": {"path": executable, "sha256": digest(binary)}}
    files = {executable: binary}
    files.update({name: source / name for name in ("LICENSE", "CREDITS", "alphagsm.conf-template")})
    notice_files = list(notices.rglob("*"))
    if not any(p.is_file() for p in notice_files):
        raise ValueError("Redistribution notices are missing")
    for path in notice_files:
        if path.is_symlink():
            raise ValueError("Release notices must be regular files")
        if path.is_file():
            files["notices/" + path.relative_to(notices).as_posix()] = path
    output.mkdir(parents=True, exist_ok=True)
    artifact = output / f"alphagsm-{version}-{target}.zip"
    with tempfile.TemporaryDirectory(dir=output) as temporary:
        staged = Path(temporary) / artifact.name
        with zipfile.ZipFile(staged, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
            for name, path in files.items():
                info = zipfile.ZipInfo(name)
                info.external_attr = (0o100755 if name == executable else 0o100644) << 16
                info.compress_type = zipfile.ZIP_DEFLATED
                archive.writestr(info, path.read_bytes())
            archive.writestr("release.json", json.dumps(record, indent=2) + "\n")
        staged.replace(artifact)
    artifact.with_name(artifact.name + ".sha256").write_text(
        digest(artifact) + "  " + artifact.name + "\n", encoding="utf-8")
    return artifact


def collect_native_notices(destination, target, embedded_names):
    """Ship upstream notices for embedded shared and statically linked libraries."""
    native = set()
    for member in embedded_names:
        name = member.replace("\\", "/")
        if (re.search(r"(?:\.pyd|\.dll|\.dylib|\.so(?:\.\d+)*)$", name, re.IGNORECASE)
                or name.endswith("/Python") and ".framework/" in name):
            native.add(name)
    if not native:
        raise ValueError("No native runtime libraries found in the tested executable")
    (destination / "native-libraries.txt").write_text("\n".join(sorted(native)) + "\n", encoding="utf-8")

    notices = ["native-sources.txt", "CPython-incorporated-software.txt", "OpenSSL-LICENSE.txt",
               "OpenSSL-AUTHORS.txt", "bzip2-LICENSE.txt", "expat-LICENSE.txt", "libffi-LICENSE.txt",
               "zlib-LICENSE.txt", "xz-COPYING.txt", "xz-current-COPYING.txt", "xz-0BSD.txt"]
    if target.startswith("windows-"):
        notices.append("windows-crt.txt")
    if any(Path(name).name.startswith("libuuid.so") for name in native):
        notices.append("libuuid-LICENSE.txt")
    for name in notices:
        (destination / name).write_bytes((REPO / "docs/licenses/native" / name).read_bytes())


def collect_notices(destination):
    """Retain licenses for the interpreter, bootloader and imported runtime wheels."""
    destination.mkdir()
    (destination / "Python-LICENSE.txt").write_bytes((REPO / "docs/licenses/Python-LICENSE.txt").read_bytes())
    sys.path.insert(0, str(REPO))
    from scripts.release_trust_dependencies import distributions
    names = set(distributions()) | {"python-crontab", "html5lib", "dnspython", "six", "webencodings", "pyinstaller"}
    for name in sorted(names):
        distribution = importlib.metadata.distribution(name)
        found = False
        for path in distribution.files or ():
            if "license" not in path.name.lower() and "copying" not in path.name.lower():
                continue
            source = Path(distribution.locate_file(path))
            if source.is_file():
                (destination / f"{name}-{distribution.version}-{path.name}").write_bytes(source.read_bytes())
                found = True
        if not found:
            fallback = REPO / "docs/licenses" / f"{name}-LICENSE.txt"
            if not fallback.is_file():
                raise ValueError(f"Redistribution license is missing for {name}")
            (destination / fallback.name).write_bytes(fallback.read_bytes())


def main():
    from PyInstaller.archive.readers import CArchiveReader

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--version", required=True)
    parser.add_argument("--target", required=True, choices=sorted(TARGETS))
    parser.add_argument("--output", type=Path, default=Path("release-artifacts"))
    args = parser.parse_args()
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=REPO, text=True).strip()
    with tempfile.TemporaryDirectory() as temporary:
        notices = Path(temporary) / "notices"
        collect_notices(notices)
        collect_native_notices(notices, args.target, CArchiveReader(str(args.binary)).toc)
        windows_license = Path(sys.base_prefix) / "LICENSE.txt"
        if sys.platform == "win32" and windows_license.is_file():
            (notices / "Python-Windows-LICENSE.txt").write_bytes(windows_license.read_bytes())
        print(package(args.binary, args.version, revision, args.target, args.output, notices))


if __name__ == "__main__":
    main()
