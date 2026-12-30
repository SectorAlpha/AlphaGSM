"""Terraria vanilla server module."""

import server.runtime as runtime_module

from .common import (
    backup,
    checkvalue,
    command_args,
    command_descriptions,
    command_functions,
    commands,
    configure_base,
    do_stop,
    get_vanilla_start_command,
    get_wipe_paths,
    install_archive,
    message,
    resolve_terraria_download,
    setting_schema,
    status,
)
from utils.gamemodules import common as gamemodule_common
from utils.settings import settings
from utils.platform_info import PLATFORM
from server import ServerError

# The bundled official dedicated-server archive contains these native builds.
# Docker retains its Linux payload even when the manager runs on Windows.
process_platforms = ("linux", "windows")
process_architectures = ("x86_64",)
# A native Windows install can request the desktop host's prerequisite check.
native_prerequisite_ids = ("terraria-windows",)


def get_process_input_encoding(server):
    """Match the native game console encoding without changing output."""
    return "utf-16-le" if PLATFORM == "windows" else "utf-8"


def _default_executable():
    backend = str(settings.user.getsection("runtime").get("backend", "process")).strip().lower()
    target = "linux" if backend == "docker" else PLATFORM
    if target == "windows":
        return "Windows/TerrariaServer.exe"
    if target == "linux":
        return "Linux/TerrariaServer.bin.x86_64"
    raise ServerError("Terraria process hosting is supported on Windows x64 or Linux x64. Select a supported computer or a compatible Linux Docker engine.")


def configure(
    server,
    ask,
    port=None,
    dir=None,
    *,
    version=None,
    url=None,
    exe_name=None,
    download_name="terraria-server.zip"
):
    """Collect and store configuration values for a Terraria vanilla server."""

    if exe_name is None:
        exe_name = server.data.get("exe_name") or _default_executable()
    if url is None:
        version, url = resolve_terraria_download(version=version)
    return configure_base(
        server,
        ask,
        port,
        dir,
        exe_name=exe_name,
        version=version,
        url=url,
        download_name=download_name,
        max_players=8,
        world_name=server.name,
        world_size=2,
        backupfiles=("Worlds", "serverconfig.txt", "banlist.txt"),
    )


def install(server):
    """Download and install the Terraria vanilla server files."""

    install_archive(server)


def get_start_command(server, *, autocreate=False):
    """Build the start command for Terraria vanilla."""

    return get_vanilla_start_command(server, autocreate=autocreate)


def get_query_address(server):
    """Return the native Terraria handshake endpoint."""

    return (
        runtime_module.resolve_query_host(server),
        int(server.data["port"]),
        "terraria",
    )


def get_info_address(server):
    """Return the same native endpoint used by the query command."""

    return get_query_address(server)


get_runtime_requirements = gamemodule_common.make_runtime_requirements_builder(
        family='steamcmd-linux',
        port_definitions=({'key': 'port', 'protocol': 'udp'}, {'key': 'port', 'protocol': 'tcp'}),
)

def get_container_spec(server, *, autocreate=False):
    """Build the Docker command with the same explicit creation option."""

    mounts = get_runtime_requirements(server)["mounts"]
    return runtime_module.build_container_spec(
        server,
        family='steamcmd-linux',
        mounts=mounts,
        get_start_command=lambda current: get_vanilla_start_command(current, autocreate=autocreate, mounts=mounts),
        port_definitions=({'key': 'port', 'protocol': 'udp'}, {'key': 'port', 'protocol': 'tcp'}),
        stdin_open=True,
    )
