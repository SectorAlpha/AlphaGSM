"""Helpers for starting, controlling, and inspecting GNU screen sessions."""

import subprocess as sp
import os
import re
from utils.settings import settings
from utils.state_io import make_state_dirs
from .backend import ProcessError
from .screen_backend import escape_screenrc_log_directory

SESSIONTAG = settings.system.getsection("screen").get("sessiontag", "AlphaGSM#")
LOGPATH = os.path.expanduser(
    settings.user.getsection("screen").get(
        "screenlog_path",
        os.path.join(
            settings.user.getsection("core").get("alphagsm_path", "~/.alphagsm"), "logs"
        ),
    )
)
SCREENRC = (
    os.path.join(
        os.path.expanduser(
            settings.user.getsection("core").get("alphagsm_path", "~/.alphagsm")
        ),
        "",
    )
    + "screenrc"
)

SCREENRC_TEMPLATE = "screenrc_template.txt"

try:
    KEEPLOGS = int(settings.user.getsection("screen").get("keeplogs", 5))
except:
    KEEPLOGS = 5


class ScreenError(Exception):
    """Raised when a screen command cannot be completed successfully."""

    pass


def rotatelogs(dirn, name):
    """Rotate screen log files for a server, keeping the configured history."""
    if not os.path.exists(os.path.join(dirn, name)):
        return
    match = name + "."
    length = len(match)
    logs = [
        (int(el[length:]), el)
        for el in os.listdir(dirn)
        if el[:length] == match and el[length:].isdigit()
    ]
    logs.sort()
    logs = [(i, 1 if i == j else 0, f) for j, (i, f) in enumerate(logs)]
    oldlogs = (f for i, j, f in logs if i + j >= KEEPLOGS)
    for f in oldlogs:
        os.remove(os.path.join(dirn, f))
    logstoshift = [(i, f) for i, j, f in logs if j == 1 and i + j < KEEPLOGS]
    # only care if logs are in order and start correctly with index 0
    for i, f in reversed(logstoshift):
        os.rename(os.path.join(dirn, f), os.path.join(dirn, match + str(i + 1)))
    os.rename(os.path.join(dirn, name), os.path.join(dirn, name + ".0"))


def start_screen(name, command, cwd=None):
    """
    Function to start a screen session.
    Note: this will throw if for any reason it can't start the request screen session
        (it already exists or screen is unavailable or something) but will succeed
        even if the program to run inside of screen is invalid in which case the session
        will immediately shut down again.

    If you need to ensure the session started successfully try waiting a short amount
    of time (1s say) and then check if the screen session exists.
    """
    write_screenrc()
    if not os.path.isdir(os.path.expanduser(LOGPATH)):
        try:
            make_state_dirs(os.path.expanduser(LOGPATH))
        except OSError as ex:
            raise ScreenError("Log dir doesn't exist and can't create it", ex.args)
    rotatelogs(os.path.expanduser(LOGPATH), SESSIONTAG + name + ".log")
    extraargs = {}
    if cwd is not None:
        extraargs["cwd"] = cwd
    try:
        out = sp.check_output(
            ["screen", "-dmLS", SESSIONTAG + name, "-c", SCREENRC] + list(command),
            stderr=sp.STDOUT,
            shell=False,
            **extraargs
        )
    except sp.CalledProcessError as ex:
        raise ScreenError(
            "Screen failed with return value: "
            + str(ex.returncode)
            + " and output: '"
            + ex.output
            + "'",
            ex.returncode,
            ex.output,
        )
    except FileNotFoundError as ex:
        raise ScreenError(
            "Can't change to directory '" + cwd + "' while starting screen", ex
        )
    except OSError as ex:
        raise ScreenError("Error executing screen: " + str(ex))
    else:
        # returning.
        return out


def send_to_screen(name, command):
    """Send a raw command list to an existing screen session."""
    try:
        out = sp.check_output(
            ["screen", "-S", SESSIONTAG + name, "-p", "0", "-X"] + list(command),
            stderr=sp.STDOUT,
            shell=False,
        )
    except sp.CalledProcessError as ex:
        raise ScreenError(
            "Screen failed with return value: "
            + str(ex.returncode)
            + " and output: '"
            + ex.output.decode()
            + "'",
            ex.returncode,
            ex.output,
        )
    except OSError as ex:
        raise ScreenError("Error executing screen: " + str(ex))
    else:
        return out


def send_to_server(name, inp):
    """Send text input to the server process running inside a screen session."""
    return send_to_screen(name, ["stuff", inp])


def check_screen_exists(name):
    """Return whether the named screen session currently exists."""
    try:
        send_to_screen(name, ["select", "."])
        return True
    except ScreenError:
        return False


def connect_to_screen(name):
    """Attach the current terminal to an existing screen session."""
    try:
        sp.check_call(
            ["script", "/dev/null", "-c", "screen -rS '" + SESSIONTAG + name + "'"],
            shell=False,
        )
    except sp.CalledProcessError as ex:
        raise ScreenError(
            "Screen Failed with return value: " + str(ex.returncode), ex.returncode
        )
    except OSError as ex:
        raise ScreenError("Error executing screen: " + str(ex))


def list_all_screens():
    """Yield every AlphaGSM screen session visible on the current host."""
    import pwd

    curruser = pwd.getpwuid(os.getuid())[0]
    filepat = re.compile(r"\d+\." + re.escape(SESSIONTAG) + "(.*)$")
    for path, dirs, files in os.walk("/var/run/screen/"):
        user = os.path.split(path)[1]
        if user[:2] != "S-":
            continue
        user = user[2:]
        for f in files:
            match = filepat.match(f)
            if match is not None:
                if user == curruser:
                    yield match.group(1)
                else:
                    yield user + "/" + match.group(1)


def write_screenrc(force=False):
    """Ensure the per-user AlphaGSM screen configuration file exists."""
    file_path = os.path.expanduser(
        settings.user.getsection("core").get("alphagsm_path", "~/.alphagsm")
    )
    if not os.path.isdir(file_path):
        make_state_dirs(file_path)
    file_name = SCREENRC
    if not os.path.isfile(file_name) or (force == True):
        screenrc_text = open(
            os.path.join(os.path.abspath(os.path.dirname(__file__)), SCREENRC_TEMPLATE),
            "r",
        ).read()
        # adds the game server logpath directory to the screenrc_text
        try:
            screenrc_text = screenrc_text % escape_screenrc_log_directory(LOGPATH)
        except ProcessError as ex:
            raise ScreenError(str(ex)) from ex
        f = open(file_name, "w")
        f.write(screenrc_text)
        f.close()


def logpath(name):
    """Return the log file path used for a server's screen session."""
    return os.path.join(os.path.expanduser(LOGPATH), SESSIONTAG + name + ".log")


__all__ = [
    "ScreenError",
    "start_screen",
    "send_to_screen",
    "send_to_server",
    "check_screen_exists",
    "connect_to_screen",
    "list_all_screens",
    "logpath",
]
