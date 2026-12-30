"""Shared helpers for Terraria-family game server modules (moved from src/gamemodules).

This file is an identical copy of the previous gamemodule helper and is
intended to live under `utils.gamemodules` so other modules can import
shared helpers without depending on `src/gamemodules`.
"""

import os
import re
import shutil
import tarfile
import urllib.request
import urllib.parse

import downloader
from server import ServerError
from server.settable_keys import SettingSpec
import server.runtime as runtime_module
from utils import backups as backup_utils
from utils.interaction import require_setup_input
from utils import github_releases
from utils.cmdparse.cmdspec import ArgSpec, CmdSpec, OptSpec
from utils.gamemodules import common as gamemodule_common

TERRARIA_HOMEPAGE = "https://terraria.org"
TERRARIA_DOWNLOAD_TEMPLATE = (
    "https://terraria.org/api/download/pc-dedicated-server/terraria-server-%s.zip"
)
TERRARIA_DEDICATED_SERVERS_API = (
    "https://terraria.org/api/get/dedicated-servers-names"
)
TSHOCK_LATEST_RELEASE_API = "https://api.github.com/repos/Pryaxis/TShock/releases/latest"
HTTP_USER_AGENT = "AlphaGSM/1.0 (+https://github.com/SectorAlpha/AlphaGSM)"


commands = ()
command_args = gamemodule_common.build_setup_version_url_command_args(
    "The port for the server to listen on",
    "The directory to install Terraria in",
)
command_args["start"] = CmdSpec(options=(
    OptSpec((), ("autocreate",), "Create the configured world only if it is missing",
            "autocreate", None, True),
))
command_descriptions = {}
command_functions = {}
setting_schema = {
    "serverpassword": SettingSpec(
        canonical_key="serverpassword",
        description="Password required to join the server.",
        secret=True,
    ),
}


def _read_json(url):
    return github_releases.read_json(url)


def _version_to_tag(version):
    return version.replace(".", "").replace("-", "")


def _head_ok(url):
    request = urllib.request.Request(
        url, method="HEAD", headers={"User-Agent": HTTP_USER_AGENT}
    )
    try:
        with urllib.request.urlopen(request) as response:
            return response.status == 200
    except urllib.error.HTTPError:
        return False


def _resolve_latest_from_metadata():
    names = _read_json(TERRARIA_DEDICATED_SERVERS_API)
    if not isinstance(names, list):
        raise ValueError("Terraria dedicated-server metadata is not a list")

    for name in names:
        if not isinstance(name, str):
            continue
        match = re.fullmatch(r"terraria-server-(\d+)\.zip", name)
        if match:
            tag = match.group(1)
            return tag, TERRARIA_DOWNLOAD_TEMPLATE % tag

    raise ValueError("Terraria dedicated-server metadata has no PC server asset")


def resolve_terraria_download(version=None):
    if version not in (None, "", "latest"):
        return version, TERRARIA_DOWNLOAD_TEMPLATE % (_version_to_tag(version),)

    try:
        tag, url = _resolve_latest_from_metadata()
        return ".".join(tag), url
    except (OSError, TypeError, ValueError):
        # Keep the numeric probe as a compatibility fallback if the metadata
        # endpoint is temporarily unavailable.
        pass

    baseline = 1449
    tag = baseline
    while _head_ok(TERRARIA_DOWNLOAD_TEMPLATE % (tag + 1,)):
        tag += 1
    if not _head_ok(TERRARIA_DOWNLOAD_TEMPLATE % (tag,)):
        raise ServerError("Unable to locate the latest Terraria server download URL")
    version = ".".join(str(tag))
    return version, TERRARIA_DOWNLOAD_TEMPLATE % (tag,)


def resolve_tshock_download(version=None):
    """Resolve the selected release tag without silently substituting latest."""
    pinned = version not in (None, "", "latest")
    api = TSHOCK_LATEST_RELEASE_API
    if pinned:
        api = api.rsplit("/", 1)[0] + "/tags/" + urllib.parse.quote(str(version), safe="")
    try:
        release_data = _read_json(api)
    except (OSError, ValueError, TypeError) as exc:
        raise ServerError("Unable to resolve TShock release: " + str(version or "latest")) from exc
    tag = release_data.get("tag_name")
    if not tag or (pinned and tag != version):
        raise ServerError("TShock release does not match selected version: " + str(version))
    assets = release_data.get("assets", [])
    zip_assets = []
    for asset in assets:
        name = asset.get("name", "").lower()
        if not name.endswith(".zip"):
            continue
        zip_assets.append((name, asset))

    for token in ("linux-x64", "linux-x86_64", "linux-amd64"):
        for name, asset in zip_assets:
            if token in name:
                return release_data.get("tag_name"), asset["browser_download_url"]

    for name, asset in zip_assets:
        if "linux" in name and all(excluded not in name for excluded in ("arm", "osx", "win")):
            return release_data.get("tag_name"), asset["browser_download_url"]

    for name, asset in zip_assets:
        if "release" in name or "terraria" in name:
            return release_data.get("tag_name"), asset["browser_download_url"]

    raise ServerError("Unable to locate a suitable TShock release asset")


def _sync_tree(source, target):
    os.makedirs(target, exist_ok=True)
    for root, dirs, files in os.walk(source):
        rel_root = os.path.relpath(root, source)
        target_root = target if rel_root == "." else os.path.join(target, rel_root)
        os.makedirs(target_root, exist_ok=True)
        for dirname in dirs:
            os.makedirs(os.path.join(target_root, dirname), exist_ok=True)
        for filename in files:
            shutil.copy2(os.path.join(root, filename), os.path.join(target_root, filename))


def _is_archive_wrapper(path):
    lower = path.lower()
    return lower.endswith((".zip", ".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz"))


def _resolve_archive_root(downloadpath):
    entries = [os.path.join(downloadpath, entry) for entry in os.listdir(downloadpath)]
    directories = [entry for entry in entries if os.path.isdir(entry)]
    files = [entry for entry in entries if os.path.isfile(entry)]
    if len(directories) == 1 and all(_is_archive_wrapper(entry) for entry in files):
        return directories[0]
    return downloadpath


def _extract_nested_tar(tar_path, destination):
    """Extract a release's inner tar without letting entries leave *destination*.

    Uses the stdlib "data" filter where available, which also refuses links that
    point outside and device files while keeping executable bits. Older Pythons
    get the same path checks by hand.
    """
    root = os.path.realpath(destination)
    try:
        with tarfile.open(tar_path) as archive:
            members = archive.getmembers()
            for member in members:
                target = os.path.realpath(os.path.join(root, member.name))
                if (os.path.isabs(member.name) or os.path.commonpath([root, target]) != root
                        or not (member.isfile() or member.isdir())):
                    raise ServerError("Refusing unsafe entry in the downloaded archive: " + member.name)
            if hasattr(tarfile, "data_filter"):
                archive.extractall(root, members=members, filter="data")
            else:
                archive.extractall(root, members=members)  # nosec: every member checked above
    except tarfile.TarError as exc:
        raise ServerError("Could not extract the downloaded archive: {}".format(exc)) from exc


def _resolve_install_source(downloadpath):
    archive_root = _resolve_archive_root(downloadpath)
    entries = [os.path.join(archive_root, entry) for entry in os.listdir(archive_root)]
    files = [entry for entry in entries if os.path.isfile(entry)]
    tar_files = [entry for entry in files if tarfile.is_tarfile(entry)]
    if len(tar_files) != 1:
        return archive_root

    extracted_root = os.path.join(archive_root, ".alphagsm-nested-archive")
    if not os.path.isdir(extracted_root):
        os.makedirs(extracted_root, exist_ok=True)
        _extract_nested_tar(tar_files[0], extracted_root)
    return _resolve_archive_root(extracted_root)


def install_archive(server):
    if not os.path.isdir(server.data["dir"]):
        os.makedirs(server.data["dir"])
    if (
        "current_url" not in server.data
        or server.data["current_url"] != server.data["url"]
        or not os.path.isfile(os.path.join(server.data["dir"], server.data["exe_name"]))
    ):
        downloadpath = downloader.getpath(
            "url", (server.data["url"], server.data["download_name"], "zip")
        )
        _sync_tree(_resolve_install_source(downloadpath), server.data["dir"])
        server.data["current_url"] = server.data["url"]
    else:
        print("Skipping download")
    exe_path = os.path.join(server.data["dir"], server.data["exe_name"])
    if os.path.isfile(exe_path):
        os.chmod(exe_path, os.stat(exe_path).st_mode | 0o111)
    server.data.save()


def configure_base(
    server,
    ask,
    port=None,
    dir=None,
    *,
    exe_name,
    version=None,
    url=None,
    download_name,
    max_players=8,
    world_name="world",
    world_size=2,
    backupfiles=None,
    java_runtime=None,
):
    if "backup" not in server.data:
        server.data["backup"] = {
            "profiles": {
                "default": {"targets": list(backupfiles or ("Worlds", "serverconfig.txt")),},
            },
            "schedule": [("default", 0, "days")],
        }
    server.data.setdefault("backupfiles", list(backupfiles or ("Worlds", "serverconfig.txt")))
    server.data.setdefault("maxplayers", str(max_players))
    server.data.setdefault("worldname", world_name)
    server.data.setdefault("worldsize", str(world_size))
    server.data.setdefault("world", world_name + ".wld")
    server.data.setdefault("serverpassword", "")

    gamemodule_common.configure_port(
        server,
        ask,
        port,
        default_port=7777,
        prompt="Please specify the port to use for this server:",
    )

    if dir is None:
        dir = server.data.get("dir") or os.path.expanduser(os.path.join("~", server.name))
        if ask:
            require_setup_input("install directory")
            inp = input(
                "Where would you like to install the Terraria server: [%s] " % (dir,)
            ).strip()
            if inp:
                dir = inp
    server.data["dir"] = dir

    server.data["exe_name"] = server.data.get("exe_name", exe_name)
    server.data["download_name"] = download_name
    server.data["version"] = version
    server.data["url"] = url
    if java_runtime is not None:
        server.data.setdefault("dotnetpath", java_runtime)
    server.data.save()
    return (), {}


def get_world_path(server):
    return os.path.join(server.data["dir"], "Worlds", server.data.get("world", server.name + ".wld"))


def get_wipe_paths(server):
    """Return the configured world and its native backup files."""

    name = server.data.get("world", server.name + ".wld")
    if not name or not name.lower().endswith(".wld"):
        raise ServerError("World wipe requires a configured .wld file")
    world = os.path.join("Worlds", name)
    return [world, world + ".bak", world + ".bak2"]


def _world_launch_paths(server, mounts):
    """Return the host save path and its actual runtime-visible paths."""
    host_world = os.path.abspath(get_world_path(server))
    host_worlds = os.path.dirname(host_world)
    if mounts is None:
        return host_world, host_world, host_worlds
    world = runtime_module.map_host_path_into_container(mounts, host_world)
    worlds = runtime_module.map_host_path_into_container(mounts, host_worlds)
    if world is None or worlds is None:
        raise ServerError("The configured world folder is not mounted in the game container")
    return host_world, world, worlds


def _autocreate_world_args(server, autocreate, host_world, world):
    """Opt into native world creation without changing existing worlds."""

    if os.path.lexists(host_world):
        return ["-world", world]
    if not autocreate:
        return []
    return [
        "-autocreate", str(server.data.get("worldsize", "2")),
        "-world", world,
        "-worldname", server.data.get("worldname", server.name),
    ]


def get_vanilla_start_command(server, *, autocreate=False, mounts=None):
    exe_path = os.path.join(server.data["dir"], server.data["exe_name"])
    if not os.path.isfile(exe_path):
        raise ServerError("Executable file not found")
    host_world, world, world_directory = _world_launch_paths(server, mounts)
    cmd = [
        "./" + server.data["exe_name"],
        "-noupnp",
        "-port",
        str(server.data["port"]),
        "-maxplayers",
        str(server.data["maxplayers"]),
        "-worldpath",
        world_directory,
    ]
    cmd.extend(_autocreate_world_args(server, autocreate, host_world, world))
    if server.data.get("serverpassword"):
        cmd.extend(["-password", server.data["serverpassword"]])
    return cmd, server.data["dir"]


def get_tshock_start_command(server, *, autocreate=False, mounts=None):
    exe_path = os.path.join(server.data["dir"], server.data["exe_name"])
    if not os.path.isfile(exe_path):
        raise ServerError("Executable file not found")
    host_world, world, world_directory = _world_launch_paths(server, mounts)
    if server.data["exe_name"].endswith(".dll"):
        dotnet = server.data.get("dotnetpath", "dotnet")
        cmd = [dotnet, server.data["exe_name"], "-port", str(server.data["port"])]
    else:
        cmd = ["./" + server.data["exe_name"], "-port", str(server.data["port"])]
    cmd.extend(_autocreate_world_args(server, autocreate, host_world, world))
    cmd.extend(["-worldpath", world_directory, "-maxplayers", str(server.data.get("maxplayers", "8"))])
    if server.data.get("serverpassword"):
        cmd.extend(["-password", server.data["serverpassword"]])
    return cmd, server.data["dir"]


def get_start_command(server):
    raise NotImplementedError(
        "terraria.common is a helper module; call terraria.vanilla or terraria.tshock"
    )


def do_stop(server, j):
    runtime_module.send_to_server(server, "\nexit\n")


def status(server, verbose):
    try:
        if verbose:
            server.info(as_json=False, detailed=False)
        else:
            server.query()
    except Exception as exc:
        print("Status check failed: " + str(exc))


status.__doc__ = "Detailed Terraria-family status is not implemented yet."


message = gamemodule_common.make_server_message_hook(command="say")
message.__doc__ = "Send a Terraria-family server message through the console."


def backup(server, profile=None):
    gamemodule_common.run_backup(server, profile, backup_module=backup_utils)


def checkvalue(server, key, *value):
    if len(key) == 0:
        raise ServerError("Invalid key")
    if key[0] == "backup":
        return backup_utils.checkdatavalue(server.data["backup"], key, *value)
    if len(value) == 0:
        raise ServerError("No value specified")
    if key[0] in ("port", "worldsize"):
        return int(value[0])
    if key[0] in (
        "exe_name",
        "url",
        "version",
        "world",
        "worldname",
        "serverpassword",
        "dotnetpath",
        "dir",
    ):
        return str(value[0])
    if key[0] == "maxplayers":
        return str(int(value[0]))
    raise ServerError("Unsupported key")


def get_runtime_requirements(server):
    raise NotImplementedError("terraria.common is a helper module; call terraria.vanilla or terraria.tshock")


def get_container_spec(server):
    raise NotImplementedError("terraria.common is a helper module; call terraria.vanilla or terraria.tshock")
