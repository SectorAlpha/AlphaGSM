#!/usr/bin/env python3
"""Build a standalone AlphaGSM binary with PyInstaller."""

import argparse
import hashlib
import importlib.metadata
from pathlib import Path
import os
import re
import shutil
import subprocess as sp
import sys
import tempfile

REPO_ROOT = Path(__file__).resolve().parents[1]
DIST_DIR = REPO_ROOT / "dist-binary"
BUILD_DIR = REPO_ROOT / "build" / "pyinstaller"
BUILD_VERSION_FILE = REPO_ROOT / "src" / "core" / "_build_version.py"
PACKAGES = ("agent", "core", "downloader", "downloadermodules", "gamemodules", "screen", "server", "utils")


def collect_runtime_data():
    """Collect package assets, executable module sources, and Docker contexts.

    Package surfaces execute main.py and the module catalog scans source paths,
    so game sources are runtime assets even when compiled modules are bundled.
    """
    source_root = REPO_ROOT / "src"
    resources = []
    for package in PACKAGES:
        for path in sorted((source_root / package).rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            if path.suffix in (".pyc", ".pyo"):
                continue
            if path.suffix == ".py" and package != "gamemodules":
                continue
            resources.append((str(path), path.parent.relative_to(source_root).as_posix()))
    for family in ("java", "quake-linux", "service-console", "simple-tcp",
                   "steamcmd-linux", "wine-proton"):
        for path in sorted((REPO_ROOT / "docker" / family).rglob("*")):
            if path.is_file():
                resources.append((str(path), path.parent.relative_to(REPO_ROOT).as_posix()))
    for relative in ("disabled_servers.conf", "enabled_byo_servers.conf", "enabled_auth_servers.conf",
                     "scripts/install_proton.sh", "scripts/select_proton_asset.py"):
        path = REPO_ROOT / relative
        resources.append((str(path), path.parent.relative_to(REPO_ROOT).as_posix()))
    return resources


def pyinstaller_arguments(*, version_file=None):
    """Return the complete, platform-independent standalone build specification."""
    args = [
        str(REPO_ROOT / "alphagsm"), "--noconfirm", "--clean", "--onefile",
        "--name", "alphagsm", "--distpath", str(DIST_DIR),
        "--workpath", str(BUILD_DIR), "--specpath", str(BUILD_DIR),
        "--paths", str(REPO_ROOT / "src"),
    ]
    if version_file is not None:
        args.extend(["--version-file", str(version_file)])
    for package in (*PACKAGES, "dns"):
        args.extend(["--collect-submodules", package])
    # Collect non-code roots/TUF bootstrap data and every verifier import seam.
    args.extend(['--collect-all', 'sigstore', '--collect-all', 'tuf'])
    try:
        from scripts.release_trust_dependencies import distributions
        dependencies = distributions()
    except importlib.metadata.PackageNotFoundError:
        # Inspection on Python 3.10 source installs remains supported. main()
        # requires the complete release verifier before actually building.
        dependencies = {}
    mapping = importlib.metadata.packages_distributions()
    for name in dependencies:
        args.extend(['--copy-metadata', name])
    for package, owners in mapping.items():
        if any(owner.lower().replace('_', '-') in dependencies for owner in owners):
            args.extend(['--collect-all', package])
    for source, destination in collect_runtime_data():
        args.extend(["--add-data", f"{source}{os.pathsep}{destination}"])
    # Factorio is an unsupported placeholder whose import deliberately raises
    # NotImplementedError; excluding it does not remove a working source module.
    args.extend(["--exclude-module", "gamemodules.factorio"])
    identity = os.environ.get("ALPHAGSM_CODESIGN_IDENTITY", "").strip()
    if identity:
        args.extend(["--codesign-identity", identity])
    return args


def write_windows_version_file(version, destination):
    """Write an injection-safe PyInstaller PE resource for release and CI builds."""
    match = re.fullmatch(r'(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:\.(0|[1-9][0-9]*))?(?:-[A-Za-z0-9][A-Za-z0-9.-]*)?', version)
    if match is None:
        raise ValueError('Windows product version must be a numeric release or CI version.')
    numeric = tuple(int(part or '0') for part in match.groups())
    if any(part > 65535 for part in numeric):
        raise ValueError('Windows file version components must fit unsigned 16-bit fields.')
    strings = {'CompanyName': 'SectorAlpha', 'FileDescription': 'AlphaGSM game server manager',
               'FileVersion': '.'.join(map(str, numeric)), 'InternalName': 'alphagsm',
               'OriginalFilename': 'alphagsm.exe', 'ProductName': 'AlphaGSM', 'ProductVersion': version}
    entries = ',\n'.join('StringStruct(%r, %r)' % item for item in strings.items())
    text = (
        'VSVersionInfo(ffi=FixedFileInfo(filevers=%r, prodvers=%r, mask=0x3f, flags=0, '
        'OS=0x40004, fileType=0x1, subtype=0, date=(0, 0)), '
        'kids=[StringFileInfo([StringTable(\'040904B0\', [%s])]), '
        'VarFileInfo([VarStruct(\'Translation\', [1033, 1200])])])\n'
    ) % (numeric, numeric, entries)
    destination = Path(destination)
    destination.write_text(text, encoding='utf-8')
    return destination


def parse_args():
    """Parse command-line options for the binary builder."""

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--version",
        help="Version string to stamp into the build and release artifacts.",
    )
    parser.add_argument(
        "--release-dir",
        help="Optional directory where renamed release artifacts and checksums are staged.",
    )
    parser.add_argument(
        "--artifact-name",
        help="Optional basename to use when staging the release artifact.",
    )
    return parser.parse_args()


def _git_describe_version():
    """Return a best-effort git-derived version string."""

    try:
        version = sp.check_output(
            ["git", "describe", "--tags", "--dirty", "--always"],
            cwd=str(REPO_ROOT),
            stderr=sp.DEVNULL,
            text=True,
        ).strip()
    except (OSError, sp.SubprocessError):
        return ""
    if version.startswith("v"):
        version = version[1:]
    return version


def resolve_version(requested_version=None):
    """Resolve the build version from args, env, git, or the development fallback."""

    for candidate in (
        requested_version,
        os.environ.get("ALPHAGSM_VERSION"),
        _git_describe_version(),
        "0.0.0-dev",
    ):
        value = str(candidate or "").strip()
        if value:
            return value
    return "0.0.0-dev"


def write_build_version(version):
    """Write the generated build-version module used by the CLI."""

    BUILD_VERSION_FILE.write_text(
        '"""Generated build version for AlphaGSM."""\n\nVERSION = %r\n' % (version,),
        encoding="utf-8",
    )


def write_sha256(path):
    """Write a standard sha256 sidecar file for *path*."""

    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    checksum_path = path.with_name(path.name + ".sha256")
    checksum_path.write_text("%s  %s\n" % (digest, path.name), encoding="utf-8")
    return checksum_path


def stage_release_artifact(binary_path, release_dir, artifact_name=None):
    """Copy *binary_path* into *release_dir* and emit a checksum sidecar."""

    release_dir = Path(release_dir)
    release_dir.mkdir(parents=True, exist_ok=True)
    suffix = binary_path.suffix
    target_name = artifact_name or binary_path.stem
    staged_binary = release_dir / (target_name + suffix)
    shutil.copy2(binary_path, staged_binary)
    checksum_path = write_sha256(staged_binary)
    return staged_binary, checksum_path


def main():
    from PyInstaller.__main__ import run as pyinstaller_run

    # Running the script directly does not put the repository root on sys.path.
    sys.path.insert(0, str(REPO_ROOT))
    from scripts.release_trust_dependencies import distributions
    distributions()  # Missing verification dependencies must fail the build.
    args = parse_args()
    version = resolve_version(args.version)
    previous_build_version = BUILD_VERSION_FILE.read_text(encoding="utf-8")

    shutil.rmtree(DIST_DIR, ignore_errors=True)
    shutil.rmtree(BUILD_DIR, ignore_errors=True)
    os.environ.setdefault(
        "ALPHAGSM_CONFIG_LOCATION",
        str(REPO_ROOT / "tests" / "alphagsm-test.conf"),
    )

    try:
        write_build_version(version)
        # collect_submodules runs while the spec is evaluated, before Analysis
        # applies --paths. Make our packages visible during that discovery too.
        sys.path.insert(0, str(REPO_ROOT / "src"))
        # Keep the resource outside --clean's work directory until the build ends.
        with tempfile.TemporaryDirectory(prefix='alphagsm-version-resource-') as temporary:
            version_file = None
            if sys.platform.startswith('win'):
                version_file = write_windows_version_file(version, Path(temporary)/'version-info.txt')
            pyinstaller_run(pyinstaller_arguments(version_file=version_file))
        binary_name = "alphagsm.exe" if sys.platform.startswith("win") else "alphagsm"
        binary_path = DIST_DIR / binary_name
        if not binary_path.exists():
            raise SystemExit(f"Expected binary was not produced: {binary_path}")
        checksum_path = write_sha256(binary_path)
        if args.release_dir:
            binary_path, checksum_path = stage_release_artifact(
                binary_path,
                args.release_dir,
                artifact_name=args.artifact_name,
            )
        print(binary_path)
        print(checksum_path)
    finally:
        BUILD_VERSION_FILE.write_text(previous_build_version, encoding="utf-8")


if __name__ == "__main__":
    main()
