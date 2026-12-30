"""Release packages preserve the tested executable and declare its exact identity."""
import hashlib
import json
from pathlib import Path
import zipfile

import pytest
import yaml

from scripts import package_binary_release as package


@pytest.mark.parametrize("version_source", ["release", "pull-request"])
def test_archive_preserves_tested_binary_and_contains_no_checkout_files(tmp_path, version_source):
    binary = tmp_path / "alphagsm.exe"
    binary.write_bytes(b"tested signed executable")
    notices = tmp_path / "notices"
    notices.mkdir()
    (notices / "LICENSE.txt").write_text("third party notice")
    source = tmp_path / "source"
    source.mkdir()
    for name in ("LICENSE", "CREDITS", "alphagsm.conf-template"):
        (source / name).write_text(name)
    (source / "private-profile.json").write_text("private")
    revision = "a" * 40
    version = "0.1.0"
    if version_source == "pull-request":
        workflow = yaml.safe_load((package.REPO / ".github/workflows/unittest.yaml").read_text())
        template = workflow["jobs"]["binary-build-smoke"]["with"]["version"]
        assert "${{ github.sha }}" in template
        version = template.replace("${{ github.sha }}", revision)
    output = package.package(binary, version, revision, "windows-x86_64", tmp_path / "out", notices, source)
    with zipfile.ZipFile(output) as archive:
        assert archive.read("bin/alphagsm.exe") == binary.read_bytes()
        record = json.loads(archive.read("release.json"))
        assert record["binary"]["sha256"] == hashlib.sha256(binary.read_bytes()).hexdigest()
        assert record["revision"] == "a" * 40
        assert record["version"] == version
        assert record["protocolVersion"] == 1
        assert set(archive.namelist()) == {"bin/alphagsm.exe", "release.json", "LICENSE", "CREDITS",
                                             "alphagsm.conf-template", "notices/LICENSE.txt"}
    assert output.with_name(output.name + ".sha256").read_text().split()[0] == hashlib.sha256(output.read_bytes()).hexdigest()


def test_invalid_identity_and_external_notice_fail_before_publication(tmp_path):
    binary = tmp_path / "alphagsm"
    binary.write_bytes(b"binary")
    notices = tmp_path / "notices"
    notices.mkdir()
    for version, revision, target in (("../bad", "a"*40, "linux-x86_64"), ("0.1.0", "main", "linux-x86_64"),
                                      ("0.1.0", "a"*40, "linux-x86")):
        with pytest.raises(ValueError):
            package.package(binary, version, revision, target, tmp_path / "out", notices, tmp_path)


@pytest.mark.parametrize("target,entries,platform_notice", [
    ("linux-x86_64", ["libcrypto.so.3", "python3.12/lib-dynload/pyexpat.cpython-312-x86_64-linux-gnu.so",
                      "libuuid.so.1"], "libuuid-LICENSE.txt"),
    ("windows-aarch64", ["VCRUNTIME140.dll", "libcrypto-3-arm64.dll", "_bz2.pyd"], "windows-crt.txt"),
    ("macos-x86_64", ["Python.framework/Versions/3.12/Python", "libcrypto.3.dylib"], None),
])
def test_native_runtime_notices_and_inventory_travel_with_the_executable(tmp_path, target, entries, platform_notice):
    destination = tmp_path / "notices"
    destination.mkdir()
    package.collect_native_notices(destination, target, [*entries, "gamemodules/example/main.py"])
    binary = tmp_path / "binary"
    binary.write_bytes(b"tested")
    output = package.package(binary, "0.1.0", "a" * 40, target, tmp_path, destination)
    with zipfile.ZipFile(output) as archive:
        names = {p.removeprefix("notices/") for p in archive.namelist() if p.startswith("notices/")}
        assert {"native-sources.txt", "CPython-incorporated-software.txt", "OpenSSL-LICENSE.txt",
                "bzip2-LICENSE.txt", "expat-LICENSE.txt", "libffi-LICENSE.txt", "zlib-LICENSE.txt",
                "xz-0BSD.txt", "native-libraries.txt"} <= names
        assert {"libuuid-LICENSE.txt", "windows-crt.txt"} & names == ({platform_notice} if platform_notice else set())
        assert set(archive.read("notices/native-libraries.txt").decode().splitlines()) == set(entries)
        assert b"Apache License" in archive.read("notices/OpenSSL-LICENSE.txt")


def test_release_dependency_notices_include_complete_sigstore_closure(monkeypatch, tmp_path):
    import pytest
    pytest.importorskip("sigstore")
    names = []
    original = package.importlib.metadata.distribution
    def recorded(name):
        names.append(name)
        return original(name)
    monkeypatch.setattr(package.importlib.metadata, 'distribution', recorded)
    package.collect_notices(tmp_path/'notices')
    assert {'sigstore','cryptography','tuf','securesystemslib','pydantic','urllib3'} <= set(names)
    assert any('sigstore-' in file.name for file in (tmp_path/'notices').iterdir())
