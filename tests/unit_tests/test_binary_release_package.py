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
