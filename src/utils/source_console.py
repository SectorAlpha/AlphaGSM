"""Terminal relay for Source engines behind the Docker runtime console FIFO."""

import os
import shlex
import shutil

from server import platform_support
from server.errors import ServerError
from utils.platform_info import PLATFORM


def build_source_container_start_command(server, command_getter):
    """Give Source a real input terminal without changing process launch commands."""
    command, working_dir = command_getter(server)
    return (["/usr/bin/script", "--quiet", "--flush", "--return", "--command",
             shlex.join(command), "/dev/null"], working_dir)


def build_source_process_start_command(server, command_getter):
    """Give Linux Source process consoles a terminal and manager-owned restart."""
    command, working_dir = command_getter(server)
    if PLATFORM != "linux":
        return command, working_dir
    # Validate the actual game before a native terminal relay can hide its format.
    platform_support.validate_process_command(server, command, working_dir)
    terminal = shutil.which("script")
    if terminal is None:
        raise ServerError("Source process console requires the script command from util-linux. Install util-linux or use the Docker runtime.")
    command = list(command)
    if os.path.basename(command[0]) in ("srcds_run", "srcds_run_64") and "-norestart" not in command:
        # Valve's wrapper otherwise restarts a requested quit if Steam shutdown
        # returns a nonzero status, leaving the manager unable to stop the game.
        command.append("-norestart")
    return ([terminal, "--quiet", "--flush", "--return", "--command",
             shlex.join(command), "/dev/null"], working_dir)
