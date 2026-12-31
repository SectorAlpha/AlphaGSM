"""MX Bikes dedicated server lifecycle helpers."""

import os

from server import ServerError
from utils.archive_install import detect_compression, install_archive
from utils.interaction import require_setup_input
from utils.backups import backups as backup_utils

import server.runtime as runtime_module
from utils.gamemodules import common as gamemodule_common

commands = ()
command_args = gamemodule_common.build_setup_download_command_args(
    "The game port to use for the MX Bikes server",
    "The directory to install MX Bikes in",
)
command_descriptions = {}
command_functions = {}
max_stop_wait = 1


def configure(
    server,
    ask,
    port=None,
    dir=None,
    *,
    url=None,
    download_name=None,
    exe_name="mxbikes_dedicated",
):
    """Collect and store configuration values for an MX Bikes server."""

    gamemodule_common.ensure_backup_config(
        server,
        backupfiles=["profiles", "mods", "server"],
        targets=["profiles", "mods", "server"],
    )
    gamemodule_common.configure_port(
        server,
        ask,
        port,
        default_port=54210,
        prompt="Please specify the game port to use for this server:",
    )
    gamemodule_common.configure_install_dir(
        server,
        ask,
        dir,
        prompt="Where would you like to install the MX Bikes server:",
    )
    if url is not None:
        server.data["url"] = url
    elif "url" not in server.data and ask:
        require_setup_input("download URL")
        inp = input("Direct archive URL for the MX Bikes server: ").strip()
        if inp:
            server.data["url"] = inp
    gamemodule_common.configure_download_source(
        server,
        ask=False,
        url=server.data.get("url"),
        download_name=download_name,
        default_name="mxbikes-dedicated.zip",
        prompt="",
    )
    gamemodule_common.configure_executable(server, exe_name=exe_name)
    return gamemodule_common.finalize_configure(server)


def install(server):
    """Download and install the MX Bikes server archive."""

    if "url" not in server.data or not server.data["url"]:
        gamemodule_common.raise_byo_requirement(
            "mxbikesserver",
            "a direct dedicated-server archive URL",
            actions=(
                "Set url to a real MX Bikes dedicated-server archive before rerunning setup",
                "Retry setup once url points at the archive you want to install",
            ),
            docs_slug="mxbikesserver",
        )
    install_archive(server, detect_compression(server.data["download_name"]))


def get_start_command(server):
    """Build the command used to launch an MX Bikes dedicated server."""

    exe_path = os.path.join(server.data["dir"], server.data["exe_name"])
    if not os.path.isfile(exe_path):
        raise ServerError("Executable file not found")
    return (
        [
            "./" + server.data["exe_name"],
            str(server.data["port"]),
        ],
        server.data["dir"],
    )


def do_stop(server, j):
    """Stop MX Bikes by interrupting the foreground server process."""

    runtime_module.send_to_server(server, "\003")


def status(server, verbose):
    """Detailed MX Bikes status is not implemented yet."""


def message(server, msg):
    """MX Bikes has no simple generic message console support here."""

    gamemodule_common.print_unsupported_message()


def backup(server, profile=None):
    """Run the shared backup implementation for an MX Bikes server."""

    gamemodule_common.run_backup(server, profile, backup_module=backup_utils)


def checkvalue(server, key, *value):
    """Validate supported MX Bikes datastore edits."""

    return gamemodule_common.handle_basic_checkvalue(
        server,
        key,
        *value,
        int_keys=("port",),
        str_keys=("url", "download_name", "exe_name", "dir"),
    )

get_runtime_requirements = gamemodule_common.make_runtime_requirements_builder(
        family='steamcmd-linux',
        port_definitions=({'key': 'port', 'protocol': 'udp'}, {'key': 'port', 'protocol': 'tcp'}),
)

get_container_spec = gamemodule_common.make_container_spec_builder(
        family='steamcmd-linux',
        get_start_command=get_start_command,
        port_definitions=({'key': 'port', 'protocol': 'udp'}, {'key': 'port', 'protocol': 'tcp'}),
        stdin_open=True,
)


def get_asset_requirements(server):
    """Describe this game's owned files, acquisition routes and staging limits."""
    from utils.byo_files import load_requirements
    return load_requirements(server, __file__, 'byo_assets.json')
