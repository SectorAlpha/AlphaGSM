"""Unit tests for the top-level self-update command."""

from __future__ import annotations

import importlib
import urllib.error

import pytest


self_update = importlib.import_module("core.self_update")


def test_run_self_update_dispatches_auto_git(monkeypatch):
    calls = []
    monkeypatch.setattr(self_update, "_detect_install_source", lambda: "git")
    monkeypatch.setattr(self_update, "_run_git_self_update", lambda *, check=False: calls.append(check) or 0)

    result = self_update.run_self_update("alphagsm", ["--check"])

    assert result == 0
    assert calls == [True]


def test_run_self_update_rejects_invalid_options(capsys):
    result = self_update.run_self_update("alphagsm", ["--unknown"])

    assert result == 2
    assert "Error parsing arguments and options" in capsys.readouterr().err


def test_git_self_update_refuses_apply_on_developer_branch(monkeypatch):
    monkeypatch.setattr(self_update, "get_version", lambda: "1.2.3")
    outputs = {
        ("rev-parse", "--abbrev-ref", "HEAD"): "feature/test",
        ("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"): "origin/feature/test",
        ("rev-parse", "HEAD"): "1111",
        ("rev-parse", "origin/feature/test"): "2222",
        ("merge-base", "HEAD", "origin/feature/test"): "1111",
    }
    monkeypatch.setattr(self_update, "_git_output", lambda args: outputs[tuple(args)])
    monkeypatch.setattr(self_update, "_git_run", lambda args: None)

    with pytest.raises(self_update.SelfUpdateError, match="disabled on developer branch"):
        self_update._run_git_self_update(check=False)


def test_git_self_update_noops_when_current_matches_upstream(monkeypatch, capsys):
    monkeypatch.setattr(self_update, "get_version", lambda: "1.2.3")
    outputs = {
        ("rev-parse", "--abbrev-ref", "HEAD"): "release_v1",
        ("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"): "origin/release_v1",
        ("rev-parse", "HEAD"): "1111",
        ("rev-parse", "origin/release_v1"): "1111",
        ("merge-base", "HEAD", "origin/release_v1"): "1111",
    }
    monkeypatch.setattr(self_update, "_git_output", lambda args: outputs[tuple(args)])
    monkeypatch.setattr(self_update, "_git_run", lambda args: None)

    result = self_update._run_git_self_update(check=False)

    assert result == 0
    assert "No update available" in capsys.readouterr().out


def test_git_self_update_pulls_main_branch(monkeypatch):
    monkeypatch.setattr(self_update, "get_version", lambda: "1.2.3")
    outputs = {
        ("rev-parse", "--abbrev-ref", "HEAD"): "main",
        ("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"): "origin/main",
        ("rev-parse", "HEAD"): "1111",
        ("rev-parse", "origin/main"): "2222",
        ("merge-base", "HEAD", "origin/main"): "1111",
        ("status", "--porcelain"): "",
        ("rev-parse", "--short", "HEAD"): "2222",
    }
    calls = []
    monkeypatch.setattr(self_update, "_git_output", lambda args: outputs[tuple(args)])
    monkeypatch.setattr(self_update, "_git_run", lambda args: calls.append(tuple(args)))

    result = self_update._run_git_self_update(check=False)

    assert result == 0
    assert ("pull", "--ff-only", "origin", "main") in calls


def test_binary_self_update_noops_when_latest_matches_current(monkeypatch, capsys):
    monkeypatch.setattr(self_update, "get_version", lambda: "1.2.3")
    monkeypatch.setattr(
        self_update,
        "read_json",
        lambda url: {"tag_name": "v1.2.3", "assets": []},
    )

    result = self_update._run_binary_self_update(check=False)

    assert result == 0
    assert "No update available" in capsys.readouterr().out


def test_binary_self_update_treats_non_release_build_as_older(monkeypatch, capsys):
    monkeypatch.setattr(self_update, "get_version", lambda: "8ca961a")
    monkeypatch.setattr(
        self_update,
        "read_json",
        lambda url: {"tag_name": "v1.2.3", "assets": []},
    )

    result = self_update._run_binary_self_update(check=True)

    assert result == 0
    assert "Update available" in capsys.readouterr().out


def test_binary_self_update_refuses_apply_from_source_checkout(monkeypatch):
    monkeypatch.setattr(self_update, "get_version", lambda: "1.2.2")
    monkeypatch.setattr(
        self_update,
        "read_json",
        lambda url: {"tag_name": "v1.2.3", "assets": []},
    )
    monkeypatch.setattr(self_update.sys, "frozen", False, raising=False)

    with pytest.raises(self_update.SelfUpdateError, match="bundled AlphaGSM binary"):
        self_update._run_binary_self_update(check=False)


def test_binary_self_update_normalizes_release_lookup_failures(monkeypatch):
    monkeypatch.setattr(
        self_update,
        "read_json",
        lambda url: (_ for _ in ()).throw(urllib.error.URLError("down")),
    )

    with pytest.raises(self_update.SelfUpdateError, match="latest AlphaGSM release metadata"):
        self_update._run_binary_self_update(check=False)

@pytest.fixture
def staged_update(monkeypatch, tmp_path):
    """Provide a real installed binary with deterministic release downloads."""
    import hashlib

    binary_update = importlib.import_module("core.binary_update")
    monkeypatch.setattr(binary_update, "running_image_sha256", lambda: hashlib.sha256(b"old executable").hexdigest(), raising=False)
    monkeypatch.setattr(self_update.sys, "platform", "linux")
    current = tmp_path / "install" / "alphagsm"
    current.parent.mkdir()
    current.write_bytes(b"old executable")
    current.chmod(0o751)
    monkeypatch.setattr(self_update.sys, "executable", str(current))
    digest = hashlib.sha256(b"new executable").hexdigest()

    def download(url, target, **_kwargs):
        target.write_bytes(b"new executable" if url == "binary" else b"{}")

    monkeypatch.setattr(self_update, "_download", download)
    trust = importlib.import_module('core.release_trust')
    monkeypatch.setattr(trust, 'verify_release_manifest', lambda *_args, **_kwargs:
                        trust.VerifiedRelease('1.2.3', 'a'*40, 'linux-x86_64', 'alphagsm-1.2.3-linux-X64', digest))
    monkeypatch.setattr(self_update, '_release_target', lambda: 'linux-x86_64')
    monkeypatch.setattr(self_update, 'get_version', lambda: '1.2.2')
    return current


@pytest.mark.parametrize('running', ['1.4.0-ci.5', '1.2.3-dev.1', '1.2.3'])
def test_replace_binary_refuses_release_not_newer_than_running(monkeypatch, staged_update, running):
    # A CI/dev build cannot be compared by the release-key check, so it must never
    # authorize installing an older or same-numbered authenticated release.
    monkeypatch.setattr(self_update, 'get_version', lambda: running)
    fetched = []
    monkeypatch.setattr(self_update, '_download', lambda url, target, **_kwargs: fetched.append(url) or target.write_bytes(b'{}'))
    with pytest.raises(self_update.SelfUpdateError, match='strictly newer'):
        self_update._replace_current_binary('binary', 'manifest', 'bundle', expected_version='1.2.3')
    assert 'binary' not in fetched
    assert staged_update.read_bytes() == b'old executable'


def test_replace_binary_stages_on_target_filesystem(monkeypatch, staged_update):
    import errno
    from pathlib import Path

    original_replace = self_update.os.replace

    def same_filesystem_replace(source, target):
        if staged_update.parent not in Path(source).parents:
            raise OSError(errno.EXDEV, "cross-device link")
        return original_replace(source, target)

    monkeypatch.setattr(self_update.os, "replace", same_filesystem_replace)
    self_update._replace_current_binary("binary", "manifest", "bundle", expected_version="1.2.3")
    assert staged_update.read_bytes() == b"new executable"
    assert staged_update.stat().st_mode & 0o777 == 0o751
    assert [path for path in staged_update.parent.iterdir() if not path.name.endswith('.self-update.lock')] == [staged_update]


def test_replace_binary_failure_keeps_original_and_cleans_stage(monkeypatch, staged_update):
    def fail_replace(_source, _target):
        raise PermissionError("destination denied")

    monkeypatch.setattr(self_update.os, "replace", fail_replace)
    with pytest.raises(PermissionError):
        self_update._replace_current_binary("binary", "manifest", "bundle", expected_version="1.2.3")
    assert staged_update.read_bytes() == b"old executable"
    assert [path for path in staged_update.parent.iterdir() if not path.name.endswith('.self-update.lock')] == [staged_update]


def test_replace_binary_checksum_failure_keeps_original(monkeypatch, staged_update):
    monkeypatch.setattr(self_update, "_download", lambda _url, target, **_kwargs: target.write_bytes(b"bad"))
    with pytest.raises(self_update.SelfUpdateError, match="SHA256"):
        self_update._replace_current_binary("binary", "manifest", "bundle", expected_version="1.2.3")
    assert staged_update.read_bytes() == b"old executable"
    assert [path for path in staged_update.parent.iterdir() if not path.name.endswith('.self-update.lock')] == [staged_update]


def test_arch_slug_without_uname(monkeypatch):
    import platform

    monkeypatch.delenv("PROCESSOR_ARCHITECTURE", raising=False)
    monkeypatch.delattr(self_update.os, "uname", raising=False)
    monkeypatch.setattr(platform, "machine", lambda: "AMD64")
    assert self_update._arch_slug() == "X64"


def test_windows_update_reports_scheduled_not_completed(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(self_update, "get_version", lambda: "1.2.2")
    monkeypatch.setattr(self_update, "read_json", lambda _url: {"tag_name": "v1.2.3"})
    monkeypatch.setattr(self_update.sys, "frozen", True, raising=False)
    monkeypatch.setattr(self_update.sys, "platform", "win32")
    asset = {"browser_download_url": "https://example.invalid/release"}
    monkeypatch.setattr(self_update, "_select_release_assets", lambda *_args: (asset, asset, asset))
    monkeypatch.setattr(self_update, "_replace_current_binary", lambda *_args, **_kwargs: tmp_path / "result.txt")
    assert self_update._run_binary_self_update() == 0
    output = capsys.readouterr().out
    assert "scheduled" in output.lower()
    assert "Updated AlphaGSM binary" not in output


def test_windows_helper_launch_failure_cleans_stage(monkeypatch, staged_update):
    binary_update = importlib.import_module("core.binary_update")
    monkeypatch.setattr(self_update.sys, "platform", "win32")

    def fail_launch(*_args, **_kwargs):
        raise OSError("helper launch denied")

    monkeypatch.setattr(binary_update.subprocess, "Popen", fail_launch)
    with pytest.raises(OSError, match="launch denied"):
        self_update._replace_current_binary("binary", "manifest", "bundle", expected_version="1.2.3")
    assert staged_update.read_bytes() == b"old executable"
    assert [path for path in staged_update.parent.iterdir() if not path.name.endswith('.self-update.lock')] == [staged_update]


def test_windows_replace_retains_stage_for_worker(monkeypatch, staged_update):
    binary_update = importlib.import_module("core.binary_update")
    monkeypatch.setattr(self_update.sys, "platform", "win32")
    monkeypatch.setattr(binary_update.subprocess, "Popen", lambda *_args, **_kwargs: None)
    result = self_update._replace_current_binary("binary", "manifest", "bundle", expected_version="1.2.3")
    assert staged_update.read_bytes() == b"old executable"
    assert result.is_file()
    assert (result.parent / "replacement.exe").read_bytes() == b"new executable"


@pytest.mark.parametrize("args", [[], ["one", "two"]])
def test_internal_helper_rejects_invalid_arguments(args, capsys):
    assert self_update.run_deferred_update(args) == 2
    assert "Invalid invocation" in capsys.readouterr().err


@pytest.mark.parametrize("machine, expected", [("AMD64", "X64"), ("x86_64", "X64"), ("aarch64", "ARM64"), ("ARM64", "ARM64")])
def test_architecture_aliases(monkeypatch, machine, expected):
    monkeypatch.setattr(self_update.platform, "machine", lambda: machine)
    assert self_update._arch_slug() == expected


def test_unsigned_release_cannot_select_update_assets(monkeypatch):
    monkeypatch.setattr(self_update, '_platform_slug', lambda: 'linux')
    monkeypatch.setattr(self_update, '_arch_slug', lambda: 'X64')
    assets = [{'name': name, 'browser_download_url': 'https://github.com/SectorAlpha/AlphaGSM/releases/download/v1.2.3/'+name}
              for name in ('alphagsm-1.2.3-linux-X64', 'alphagsm-1.2.3-linux-X64.sha256')]
    with pytest.raises(self_update.SelfUpdateError, match='authenticated'):
        self_update._select_release_assets({'assets': assets}, '1.2.3')


@pytest.mark.parametrize('url', ['http://github.com/SectorAlpha/AlphaGSM/releases/download/v1.2.3/a',
                                'https://evil.invalid/a', 'https://github.com@evil.invalid/a',
                                'https://github.com:444/a'])
def test_update_download_rejects_unsafe_urls(url, tmp_path):
    with pytest.raises(self_update.SelfUpdateError, match='URL'):
        self_update._download(url, tmp_path/'payload')


def test_rejected_release_proof_preserves_installed_executable(monkeypatch, staged_update):
    trust = importlib.import_module('core.release_trust')
    def reject(*_args, **_kwargs):
        raise trust.ReleaseTrustError('untrusted release')
    monkeypatch.setattr(trust, 'verify_release_manifest', reject)
    with pytest.raises(self_update.SelfUpdateError, match='authenticated'):
        self_update._replace_current_binary('binary', 'manifest', 'bundle', expected_version='1.2.3')
    assert staged_update.read_bytes() == b'old executable'
    assert [path for path in staged_update.parent.iterdir() if not path.name.endswith('.self-update.lock')] == [staged_update]


def test_rejected_redirect_is_stopped_before_network_access():
    handler = self_update._ReleaseRedirectHandler()
    with pytest.raises(self_update.SelfUpdateError, match='URL'):
        handler.redirect_request(None, None, 302, 'found', {}, 'https://untrusted.invalid/payload')


def test_download_rejects_oversized_response_before_read(monkeypatch, tmp_path):
    from types import SimpleNamespace
    class Response:
        headers = {'Content-Length': str(1024*1024+1)}
        def __enter__(self):
            return self
        def __exit__(self, *_):
            return False
        def geturl(self):
            return 'https://release-assets.githubusercontent.com/payload'
        def read(self, *_):
            pytest.fail('Oversized response must not be read')
    def open_response(_request, *, timeout):
        assert timeout == 30
        return Response()
    monkeypatch.setattr(self_update.urllib.request, 'build_opener', lambda *_: SimpleNamespace(open=open_response))
    with pytest.raises(self_update.SelfUpdateError, match='size limit'):
        self_update._download('https://github.com/SectorAlpha/AlphaGSM/releases/download/v1.2.3/release-manifest.json',
                              tmp_path/'manifest', max_bytes=1024*1024)


def test_source_git_dispatch_does_not_import_release_verifier(tmp_path):
    import os
    import subprocess
    import sys
    script = '''
import builtins, importlib
original_import = builtins.__import__
def guarded(name, *args, **kwargs):
    if name.startswith('sigstore'):
        raise AssertionError('Git update must not import release verifier')
    return original_import(name, *args, **kwargs)
builtins.__import__ = guarded
module = importlib.import_module('core.self_update')
module._run_git_self_update = lambda **kwargs: 0
assert module.run_self_update('alphagsm', ['--source', 'git', '--check']) == 0
'''
    env = {**os.environ, 'PYTHONPATH': str(self_update.REPO_ROOT/'src')}
    result = subprocess.run([sys.executable, '-c', script], cwd=tmp_path, env=env, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_update_rejects_target_replaced_while_release_downloads(monkeypatch, staged_update):
    original_download = self_update._download
    def download(url, destination, **kwargs):
        original_download(url, destination, **kwargs)
        if url == 'binary':
            concurrent = staged_update.with_name('newer-C')
            concurrent.write_bytes(b'newer release C')
            concurrent.replace(staged_update)
    monkeypatch.setattr(self_update, '_download', download)
    with pytest.raises((self_update.SelfUpdateError, ValueError), match='changed|running'):
        self_update._replace_current_binary('binary','manifest','bundle',expected_version='1.2.3')
    assert staged_update.read_bytes() == b'newer release C'
    assert not any(path.is_dir() for path in staged_update.parent.iterdir())


def test_stale_running_image_is_rejected_before_download(monkeypatch, staged_update):
    module = importlib.import_module('core.binary_update')
    def unavailable():
        raise ValueError('Cannot prove running executable identity; restart first.')
    monkeypatch.setattr(module, 'running_image_sha256', unavailable)
    monkeypatch.setattr(self_update, '_download', lambda *_args, **_kwargs: pytest.fail('stale image reached download'))
    with pytest.raises((self_update.SelfUpdateError, ValueError), match='running'):
        self_update._replace_current_binary('binary','manifest','bundle',expected_version='1.2.3')
    assert staged_update.read_bytes() == b'old executable'


def test_windows_scheduler_never_launches_a_copy_of_changed_target_bytes(monkeypatch, staged_update):
    module = importlib.import_module('core.binary_update')
    monkeypatch.setattr(self_update.sys, 'platform', 'win32')
    launches = []
    monkeypatch.setattr(module.subprocess, 'Popen', lambda *args, **kwargs: launches.append(args))
    monkeypatch.setattr(module.shutil, 'copy2', lambda _source, destination: destination.write_bytes(b'newer C image'))
    with pytest.raises((self_update.SelfUpdateError, ValueError), match='helper|changed'):
        self_update._replace_current_binary('binary','manifest','bundle',expected_version='1.2.3')
    assert not launches
    assert staged_update.read_bytes() == b'old executable'
