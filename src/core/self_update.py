"""Top-level AlphaGSM self-update helpers."""

from __future__ import annotations

import io
import json
import os
import platform
import shutil
from pathlib import Path
import re
import stat
import subprocess as sp
import sys
import tempfile
import time
import urllib.error
import urllib.request
import urllib.parse

from utils.cmdparse import cmdparse
from utils.cmdparse.cmdspec import CmdSpec, OptSpec
from utils.github_releases import HTTP_USER_AGENT

from .version import REPO_ROOT, get_version


LATEST_RELEASE_API = "https://api.github.com/repos/SectorAlpha/AlphaGSM/releases/latest"
ALLOWED_GIT_UPDATE_BRANCHES = ("master", "main")
ALLOWED_GIT_UPDATE_PREFIXES = ("release",)
RELEASE_VERSION_PATTERN = re.compile(r"^\d+(?:\.\d+)*$")

SELF_UPDATE_CMDSPEC = CmdSpec(
    options=(
        OptSpec(
            "c",
            ["check"],
            "Check whether an AlphaGSM update is available without applying it.",
            "check",
            None,
            True,
        ),
        OptSpec(
            "s",
            ["source"],
            "Update source to use: auto, git, or binary.",
            "source",
            "SOURCE",
            str,
        ),
    )
)

SELF_UPDATE_DESCRIPTION = (
    "Check for a newer AlphaGSM release and apply it when supported.\n"
    "Source checkouts use git fast-forward updates on tracked non-developer branches\n"
    "(master/main/release* only). Standalone binaries use the latest GitHub release asset\n"
    "for the current platform and architecture."
)


class SelfUpdateError(RuntimeError):
    """Raised when self-update cannot proceed safely."""


def run_self_update(name, args, *, stderr=None):
    """Parse and execute the top-level self-update command."""

    del name
    if stderr is None:
        stderr = sys.stderr
    try:
        parsed_args, opts = cmdparse.parse(args, SELF_UPDATE_CMDSPEC)
    except Exception as ex:
        print("Error parsing arguments and options", file=stderr)
        print(ex, file=stderr)
        print(file=stderr)
        cmdparse.longhelp("self-update", SELF_UPDATE_DESCRIPTION, SELF_UPDATE_CMDSPEC, file=stderr)
        return 2
    if parsed_args:
        print("self-update does not accept positional arguments", file=stderr)
        print(file=stderr)
        cmdparse.longhelp("self-update", SELF_UPDATE_DESCRIPTION, SELF_UPDATE_CMDSPEC, file=stderr)
        return 2

    check_only = bool(opts.get("check", False))
    source = str(opts.get("source", "auto")).strip().lower() or "auto"
    try:
        resolved_source = _detect_install_source() if source == "auto" else source
        if resolved_source == "git":
            return _run_git_self_update(check=check_only)
        if resolved_source == "binary":
            return _run_binary_self_update(check=check_only)
        raise SelfUpdateError("Unsupported self-update source: %s" % (resolved_source,))
    except SelfUpdateError as ex:
        print(ex, file=stderr)
        return 1


def _detect_install_source():
    """Infer whether AlphaGSM is running from git or a bundled binary."""

    if getattr(sys, "frozen", False):
        return "binary"
    if (REPO_ROOT / ".git").exists():
        return "git"
    raise SelfUpdateError(
        "Unable to determine how AlphaGSM was installed; specify --source explicitly."
    )


def _run_git_self_update(*, check=False):
    """Check for or apply a git-based self-update."""

    branch = _git_output(["rev-parse", "--abbrev-ref", "HEAD"])
    if branch == "HEAD":
        raise SelfUpdateError("Git self-update is unavailable from a detached HEAD checkout.")

    upstream_ref = _git_upstream_ref(branch)
    remote_name, remote_branch = upstream_ref.split("/", 1)
    _git_run(["fetch", remote_name, remote_branch])

    local_rev = _git_output(["rev-parse", "HEAD"])
    upstream_rev = _git_output(["rev-parse", upstream_ref])
    merge_base = _git_output(["merge-base", "HEAD", upstream_ref])

    print("Current version: %s" % (get_version(),))
    print("Git branch: %s" % (branch,))
    print("Tracking ref: %s" % (upstream_ref,))

    if local_rev == upstream_rev:
        print("No update available")
        return 0

    if upstream_rev == merge_base:
        print("Local checkout is already ahead of the tracked branch")
        return 0

    if local_rev != merge_base:
        raise SelfUpdateError(
            "Local checkout has diverged from %s; refusing automatic git self-update." % (upstream_ref,)
        )

    print("Update available")
    if check:
        return 0

    if not _is_git_update_branch_allowed(branch):
        raise SelfUpdateError(
            "Git self-update is disabled on developer branch '%s'. Switch to master/main or a release* branch first." % (branch,)
        )

    if _git_output(["status", "--porcelain"]):
        raise SelfUpdateError(
            "Working tree is dirty; commit or stash local changes before running self-update."
        )

    if branch in ALLOWED_GIT_UPDATE_BRANCHES:
        _git_run(["pull", "--ff-only", remote_name, remote_branch])
    else:
        _git_run(["merge", "--ff-only", upstream_ref])
    print("Updated AlphaGSM to %s" % (_git_output(["rev-parse", "--short", "HEAD"]),))
    print("Restart AlphaGSM to use the updated codebase")
    return 0


def _is_git_update_branch_allowed(branch):
    """Return whether *branch* is eligible for automatic git self-update."""

    return branch in ALLOWED_GIT_UPDATE_BRANCHES or branch.startswith(ALLOWED_GIT_UPDATE_PREFIXES)


def _git_upstream_ref(branch):
    """Return the tracked upstream ref for *branch* or a safe origin fallback."""

    try:
        return _git_output(["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"])
    except SelfUpdateError:
        fallback = "origin/%s" % (branch,)
        _git_run(["fetch", "origin", branch])
        return fallback


def _git_output(args):
    """Run a git command and return stripped stdout."""

    try:
        return sp.check_output(["git"] + list(args), cwd=str(REPO_ROOT), stderr=sp.DEVNULL, text=True).strip()
    except (OSError, sp.CalledProcessError) as ex:
        raise SelfUpdateError("Git command failed: git %s" % (" ".join(args),)) from ex


def _git_run(args):
    """Run a git command and raise a user-facing error if it fails."""

    try:
        sp.check_call(["git"] + list(args), cwd=str(REPO_ROOT))
    except (OSError, sp.CalledProcessError) as ex:
        raise SelfUpdateError("Git command failed: git %s" % (" ".join(args),)) from ex


def _run_binary_self_update(*, check=False):
    """Check for or apply a bundled-binary self-update."""

    try:
        release_data = read_json(LATEST_RELEASE_API)
    except Exception as ex:  # pragma: no cover - exact exception type depends on transport failure
        raise SelfUpdateError("Unable to query the latest AlphaGSM release metadata.") from ex
    latest_version = _normalize_release_version(release_data.get("tag_name", ""))
    current_version = _normalize_release_version(get_version())

    if not latest_version:
        raise SelfUpdateError("Latest release metadata did not include a version tag.")

    print("Current version: %s" % (current_version or "unknown",))
    print("Latest version: %s" % (latest_version,))

    if not _is_newer_version(latest_version, current_version):
        print("No update available")
        return 0

    print("Update available")
    if check:
        return 0

    if not getattr(sys, "frozen", False):
        raise SelfUpdateError(
            "Binary self-update can only replace a bundled AlphaGSM binary. "
            "Use --check from source checkouts."
        )

    try:
        binary_asset, manifest_asset, bundle_asset = _select_release_assets(release_data, latest_version)
        deferred_result = _replace_current_binary(
            binary_asset["browser_download_url"],
            manifest_asset["browser_download_url"],
            bundle_asset["browser_download_url"],
            expected_version=latest_version,
        )
    except (OSError, urllib.error.URLError, ValueError) as ex:
        raise SelfUpdateError("Binary self-update failed.") from ex
    if deferred_result is not None:
        print("AlphaGSM binary update to %s scheduled after this process exits." % (latest_version,))
        print("Check the update result before restarting: %s" % (deferred_result,))
        return 0
    print("Updated AlphaGSM binary to %s" % (latest_version,))
    print("Restart AlphaGSM to use the new binary")
    return 0


def _release_target():
    """Map release asset architecture names to the canonical target identity."""
    return _platform_slug()+'-'+{'X64': 'x86_64', 'ARM64': 'aarch64'}[_arch_slug()]


def _select_release_assets(release_data, latest_version):
    """Require a binary plus authenticated manifest and public Sigstore bundle."""
    raw = 'alphagsm-%s-%s-%s' % (latest_version, _platform_slug(), _arch_slug())
    if _platform_slug() == 'windows':
        raw += '.exe'
    names = (raw, 'release-manifest.json', 'release-manifest.sigstore.json')
    assets = {}
    for asset in release_data.get('assets', []):
        name = asset.get('name')
        if name in names:
            if name in assets:
                raise SelfUpdateError('Duplicate authenticated release assets.')
            expected = 'https://github.com/SectorAlpha/AlphaGSM/releases/download/v'+latest_version+'/'+name
            if asset.get('browser_download_url') != expected:
                raise SelfUpdateError('Release asset URL does not match the selected version.')
            assets[name] = asset
    if set(assets) != set(names):
        raise SelfUpdateError('Unable to locate authenticated release assets for this platform.')
    return tuple(assets[name] for name in names)


def _replace_current_binary(binary_url, manifest_url, bundle_url, *, expected_version):
    """Authenticate metadata and bytes before touching the installed executable."""
    from .release_trust import ReleaseTrustError, verify_release_manifest  # pylint: disable=import-outside-toplevel

    from . import binary_update
    from .update_transaction import guarded_installation
    current_path = Path(sys.executable).resolve()
    try:
        expected_image = binary_update.running_image_sha256()
    except ValueError as error:
        raise SelfUpdateError(str(error)) from error
    if not current_path.is_file():
        raise SelfUpdateError('Current executable path does not exist: %s' % (current_path,))
    temp_dir = Path(tempfile.mkdtemp(prefix='.alphagsm-self-update-', dir=current_path.parent))
    deferred = False
    try:
        downloaded_binary = temp_dir / 'replacement.exe'
        manifest = temp_dir / 'release-manifest.json'
        bundle = temp_dir / 'release-manifest.sigstore.json'
        _download(manifest_url, manifest, max_bytes=1024*1024)
        _download(bundle_url, bundle, max_bytes=1024*1024)
        target = _release_target()
        try:
            verified = verify_release_manifest(manifest.read_bytes(), bundle.read_bytes(),
                                               expected_version=expected_version, expected_target=target)
        except ReleaseTrustError as error:
            raise SelfUpdateError('Release could not be authenticated; current executable retained.') from error
        # The discovery check cannot order CI/dev versions, so apply the Windows
        # helper's strict rule here too: never install an older or equal release.
        try:
            binary_update._require_newer_release(verified.version, get_version())  # pylint: disable=protected-access
        except ValueError as error:
            raise SelfUpdateError(str(error)) from error
        _download(binary_url, downloaded_binary)
        try:
            with guarded_installation(current_path, expected_image, downloaded_binary, verified.sha256):
                os.chmod(downloaded_binary, stat.S_IMODE(current_path.stat().st_mode))
                if sys.platform.startswith('win'):
                    result = binary_update.schedule_update(current_path, temp_dir, verified.sha256,
                                                           version=expected_version, release_target=target)
                    deferred = True
                    return result
                os.replace(downloaded_binary, current_path)
                return None
        except ValueError as error:
            raise SelfUpdateError(str(error)) from error

    finally:
        if not deferred:
            shutil.rmtree(temp_dir)


def run_deferred_update(args, *, stderr=None):
    """Dispatch the private executable-replacement helper without normal CLI parsing."""

    if stderr is None:
        stderr = sys.stderr
    if len(args) != 1 or not getattr(sys, "frozen", False) or not sys.platform.startswith("win"):
        print("Invalid invocation of the internal self-update helper.", file=stderr)
        return 2
    from .binary_update import complete_update

    return complete_update(Path(args[0]))


def _validate_url(url):
    """Restrict every request and redirect to GitHub's HTTPS release transport."""
    value = urllib.parse.urlsplit(url)
    hosts = {'github.com', 'api.github.com', 'release-assets.githubusercontent.com', 'objects.githubusercontent.com'}
    if any((value.scheme != 'https', value.hostname not in hosts, value.username, value.password,
            value.port not in (None, 443), value.fragment)):
        raise SelfUpdateError('Unsafe release download URL.')
    if value.hostname == 'github.com' and not value.path.startswith('/SectorAlpha/AlphaGSM/releases/download/'):
        raise SelfUpdateError('Unsafe release download URL path.')
    if value.hostname == 'api.github.com' and url != LATEST_RELEASE_API:
        raise SelfUpdateError('Unsafe release metadata URL.')


class _ReleaseRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Validate redirects before urllib opens the redirected endpoint."""
    max_redirections = 5
    max_repeats = 1

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _validate_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _fetch_url(url, handle, max_bytes):
    _validate_url(url)
    request = urllib.request.Request(url, headers={'User-Agent': HTTP_USER_AGENT, 'Accept-Encoding': 'identity'})
    opener = urllib.request.build_opener(_ReleaseRedirectHandler())
    started, total = time.monotonic(), 0
    with opener.open(request, timeout=30) as response:
        _validate_url(response.geturl())
        length = response.headers.get('Content-Length')
        if length is not None and (not length.isdecimal() or int(length) > max_bytes):
            raise SelfUpdateError('Release download exceeds its size limit.')
        while True:
            if time.monotonic()-started > 180:
                raise SelfUpdateError('Release download timed out.')
            chunk = response.read(min(1024*1024, max_bytes-total+1))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise SelfUpdateError('Release download exceeds its size limit.')
            handle.write(chunk)


def read_json(url):
    """Read bounded unauthenticated discovery metadata; it never authorizes bytes."""
    handle = io.BytesIO()
    _fetch_url(url, handle, 1024*1024)
    return json.loads(handle.getvalue())


def _download(url, target_path, *, max_bytes=512*1024**2):
    """Download a bounded release asset with validated HTTPS redirects."""
    _validate_url(url)
    with open(target_path, 'wb') as handle:
        _fetch_url(url, handle, max_bytes)


def _platform_slug():
    """Return the release workflow's platform slug for this runtime."""

    if sys.platform.startswith("linux"):
        return "linux"
    if sys.platform == "darwin":
        return "macos"
    if sys.platform.startswith("win"):
        return "windows"
    raise SelfUpdateError("Unsupported platform for binary self-update: %s" % (sys.platform,))


def _arch_slug():
    """Return the release workflow's architecture slug for this runtime."""

    machine = platform.machine().strip().lower()
    if machine in ("x86_64", "amd64"):
        return "X64"
    if machine in ("aarch64", "arm64"):
        return "ARM64"
    raise SelfUpdateError("Unsupported architecture for binary self-update: %s" % (machine,))


def _normalize_release_version(version):
    """Normalize git tag or release version strings for display and comparison."""

    version = str(version or "").strip()
    return version[1:] if version.startswith("v") else version


def _is_newer_version(latest_version, current_version):
    """Return whether *latest_version* is newer than *current_version*."""

    latest_version = _normalize_release_version(latest_version)
    current_version = _normalize_release_version(current_version)
    if not latest_version:
        return False
    if not current_version:
        return True
    if latest_version == current_version:
        return False
    latest_release_key = _release_version_key(latest_version)
    current_release_key = _release_version_key(current_version)
    if latest_release_key is None:
        return latest_version != current_version
    if current_release_key is None:
        return True
    width = max(len(latest_release_key), len(current_release_key))
    latest_release_key = latest_release_key + (0,) * (width - len(latest_release_key))
    current_release_key = current_release_key + (0,) * (width - len(current_release_key))
    return latest_release_key > current_release_key


def _release_version_key(version):
    """Return integer release components for dotted numeric versions."""

    version = _normalize_release_version(version)
    if not RELEASE_VERSION_PATTERN.fullmatch(version):
        return None
    return tuple(int(part) for part in version.split("."))