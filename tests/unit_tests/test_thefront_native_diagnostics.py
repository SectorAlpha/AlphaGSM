"""Exercise the bounded native The Front evidence reader on owned fixtures."""

import hashlib

from tests.integration_tests.thefront_diagnostics import install_facts, crash_facts


def test_reads_build_and_executable_identity(tmp_path):
    binary = tmp_path / "ProjectWar/Binaries/Linux/TheFrontServer"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"fixture executable")
    manifest = tmp_path / "steamapps/appmanifest_2334200.acf"
    manifest.parent.mkdir()
    manifest.write_text('"AppState" { "appid" "2334200" "buildid" "123456" }')
    facts = install_facts(tmp_path)
    assert facts["steamBuildId"] == "123456"
    assert facts["executableSha256"] == hashlib.sha256(binary.read_bytes()).hexdigest()


def test_reports_only_crash_symbols_from_owned_files(tmp_path):
    crash = tmp_path / "ProjectWar/Saved/Crashes/UE4CC-Linux-fixture"
    crash.mkdir(parents=True)
    (crash / "CrashContext.runtime-xml").write_text(
        "<CallStack>0x00007f123 TheFrontServer!FEngineLoop::Init() [secret-path]\n"
        "token=private-value</CallStack>"
    )
    facts = crash_facts(tmp_path)
    assert facts["stackSymbols"] == ["TheFrontServer!FEngineLoop::Init"]
    assert "secret" not in str(facts) and "private-value" not in str(facts)
    (crash / "CrashContext.runtime-xml").unlink()
    external = tmp_path.parent / (tmp_path.name + "-external")
    external.write_text("0x00007f123 TheFrontServer!Outside()")
    (crash / "CrashContext.runtime-xml").symlink_to(external)
    assert not crash_facts(tmp_path)["stackSymbols"]
