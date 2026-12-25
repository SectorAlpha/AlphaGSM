"""Top-level command-line entry points and dispatch helpers for AlphaGSM."""

from contextlib import ExitStack
from utils.cmdparse import cmdparse
from utils.output_streams import configure_output_streams
from utils.settings import ConfigError
from server import Server, ServerError, data as datamodule, runtime, server as servermodule
from . import multiplexer as mp
from . import self_update
from . import steam_auth
import subprocess as sp
import screen
import os
import re
import sys
import traceback
from . import program
from .version import get_version
from .server_names import RESERVED_SERVER_NAMES, valid_local_name
from sys import stderr, stdout
from textwrap import dedent

__all__ = ["main"]

DEBUG = bool(int(os.environ.get("ALPHAGSM_DEBUG", 0)))

EXIT_SERVER_ERROR = 1
EXIT_USAGE = 2
EXIT_OTHER = 3
EXIT_CONFIG = 4
EXIT_CORRUPT_DEFINITION = 5
EXIT_INTERRUPTED = 130

DOCKER_HINT = "Hint: Start Docker, or check that your user can reach it (docker info)."
DOCKER_MISSING_HINT = (
    "Hint: Install Docker, or set 'backend = process' under [runtime] in the AlphaGSM config."
)
DATAPATH_HINT = "Hint: Check [server] datapath in the AlphaGSM config."


class CliError(Exception):
    """A failure reported as one error line, an optional hint and an exit status."""

    def __init__(self, message, hint=None, status=EXIT_SERVER_ERROR):
        super().__init__(message)
        self.hint = hint
        self.status = status


def datapath_error(error):
    """Return the CliError for a server data folder that can't be used."""
    path = servermodule.DATAPATH
    if os.path.exists(path) and not os.path.isdir(path):
        why = "not a folder"
    else:
        why = getattr(error, "strerror", None) or format_error(error)
    return CliError(
        "Server data folder not usable: {}: {}".format(path, why), DATAPATH_HINT, EXIT_CONFIG
    )


def format_error(ex):
    """Return an exception as plain text, joining multiple arguments as "what: why"."""
    # OSError keeps (errno, message) in args, and its own string is already readable.
    if len(ex.args) > 1 and not isinstance(ex, OSError):
        text = ": ".join(
            format_error(arg) if isinstance(arg, BaseException) else str(arg)
            for arg in ex.args
        )
    else:
        text = str(ex)
    return text or type(ex).__name__


def print_error(message, hint=None):
    """Print an "Error:" message and optional next step in at most three lines."""
    # Some ServerError messages already carry their own "Error" prefix.
    message, stripped = re.subn(r"^Error(?::\s+|\s+(?=can't))", "", message)
    if stripped:
        message = message[:1].upper() + message[1:]
    lines = [line for line in message.splitlines() if line.strip()]
    limit = 2 if hint else 3
    if len(lines) > limit:
        lines[limit - 1:] = [" ".join(lines[limit - 1:])]
    if hint:
        lines.append(hint)
    print("Error: " + "\n".join(lines), file=stderr)


def print_handled_ex(ex, what=None):
    """
    Print one "Error:" line for the exception, preceded by the traceback in debug mode
    """
    if DEBUG:
        traceback.print_exc()
    why = format_error(ex)
    hint = getattr(ex, "hint", None)
    if hint and not hint.startswith("Hint: "):
        hint = "Hint: " + hint
    print_error(why if what is None else what + ": " + why, hint)


def print_parse_error(ex, tag, cmd):
    """Report a command whose arguments or options could not be parsed."""
    if DEBUG:
        traceback.print_exc()
    print_error(
        "Can't parse arguments for '{}': {}".format(cmd, format_error(ex)),
        usage_hint(tag, cmd),
    )


def usage_hint(tag=None, cmd=None):
    """Return the line telling the user where to find usage information."""
    if tag is None:
        return "Run 'alphagsm --help' for usage."
    command = "" if cmd is None else " " + cmd
    return "Run 'alphagsm {} help{}' for usage.".format(tag, command)


def docker_unavailable_cause(ex):
    """Return the DockerUnavailableError behind *ex*, if there is one."""
    while ex is not None:
        if isinstance(ex, runtime.DockerUnavailableError):
            return ex
        ex = ex.__cause__ or ex.__context__
    return None


def print_docker_unavailable(ex, cmd=None):
    """Report that Docker can't be asked and return the exit status for it."""
    if DEBUG:
        traceback.print_exc()
    missing = ex.missing
    if cmd == "status":
        why = str(ex) if missing else "Docker daemon not reachable ({})".format(ex)
        print("Server status unknown: " + why, file=stderr)
    elif missing:
        print_error(str(ex), DOCKER_MISSING_HINT)
    else:
        print_error("Docker daemon not reachable: {}".format(ex), DOCKER_HINT)
    return EXIT_CONFIG


def main(name, args):
    """
    Run the command line and turn any failure that escapes into an error line and exit code.

    See _main for the meaning of the arguments.
    """
    configure_output_streams()
    try:
        return _main(name, args)
    except KeyboardInterrupt:
        if DEBUG:
            traceback.print_exc()
        print("Interrupted.", file=stderr)
        return EXIT_INTERRUPTED
    except CliError as ex:
        if DEBUG:
            traceback.print_exc()
        print_error(str(ex), ex.hint)
        return ex.status
    except ConfigError as ex:
        if DEBUG:
            traceback.print_exc()
        print_error(str(ex), ex.hint)
        return EXIT_CONFIG
    except runtime.RuntimeConfigError as ex:
        if DEBUG:
            traceback.print_exc()
        print_error("AlphaGSM config not usable: " + format_error(ex), ex.hint)
        return EXIT_CONFIG
    except runtime.DockerUnavailableError as ex:
        return print_docker_unavailable(ex)
    except Exception as ex:  # pylint: disable=broad-exception-caught
        print_handled_ex(ex)
        return EXIT_OTHER


def _main(name, args):
    """
    Main function called from the alphagsm executable

    name is the exectable name, whereas args are the arguments associated with the server

    args is a tuple of arguments used whilst executing the program, the infomation contains
      server names and commands to execute on those servers.
         - Typically the first argument  is the server name (the one you want to operate on),
           and this is followed by server related arguments.
           e.g "./alphagsm myserver mycommand"

         - If the first argument is a number, you then need to provide in spaces the names
           of servers you wish to operate on,
           e.g  "./alphagsm 2 myservera myserverb mycommand"

         - You can also use * to denote all servers owned by the user

      On multiusers AlphaGSM setups, AlphaGSM can aquire a limited amount of "sudo" rights should
      such a feature be requested. This provides new ways of labelling servers.
         -  "user/server" for a user owned game server
            e.g "./alphagsm someuser/someserver somecommand"
         - "./alphagsm */* somecommand" for all game servers running on the hardware

    NB: we often refer the individual assigned server name itself as the server "tag"

    The main role of this function is to sanitize the command input from the user.
    """

    if not args or args[0] in ("--welcome", "--skip-welcome"):
        from .welcome import dispatch as welcome_dispatch
        result = welcome_dispatch(name, args, main)
        if result is not None:
            return result

    if args and args[0].lower() == "agent":
        from agent.cli import run as run_agent
        return run_agent(args[1:], executable=name)

    if len(args) == 1 and args[0].lower() in ("-v", "--version", "version"):
        print("AlphaGSM %s" % (get_version(),))
        return 0

    if len(args) >= 1 and args[0].lower() == "steam-auth":
        return steam_auth.run_steam_auth(name, args[1:], stderr=stderr)

    if len(args) >= 1 and args[0].lower() == "self-update":
        return self_update.run_self_update(name, args[1:], stderr=stderr)

    if len(args) == 1 and (args[0].lower() in ("-h", "-?", "--help", "help")):
        args = ["*/*", "help"]
    #  if no arguments are called
    if len(args) < 1:
        print_error("You must specify at least a server to work on", usage_hint())
        return 2

    #  the first argument is either the server name, or the number of servers to run on.
    raw_servers = [args.pop(0)]
    #  If the first letter is a number, then this argument is the number of following arguments that are server names.
    if raw_servers[0].isdigit():
        #  How many servers?
        count = int(raw_servers[0])
        #  Seperate them from the arguments.
        raw_servers = args[:count]
        args = args[count:]
        #  Check if we don't have 0 or a negative amount of servers.
        if count < 1:
            print_error("You must specify at least one server to work on", usage_hint())
            return 2
    #  prevent servers having similar names to commnds
    for s in raw_servers:
        if s.lower() in RESERVED_SERVER_NAMES:
            print_error(
                "'{}' is a banned server name as it's too similar to a command".format(s),
                usage_hint(),
            )
            return 2

    #  If no commands to run on the server(s)
    if len(args) < 1:
        tag = raw_servers[0] if len(raw_servers) == 1 else None
        print_error("You must specify at least a command to run", usage_hint(tag))
        return 2

    #  Since we popped the servers from the args variable earlier,
    #    we now get the command, and the arguments associated with the command
    #    this command is what we operate on the server (e.g start, stop).
    #
    #  At this point in time, servers are in the form of "servername" or
    #    "username/servername" split_server_name returns (user,server)
    #     where user is None if we are that user.
    #
    #  spec is a single instance of "server" or "user/server", which
    #     we put into a tuple (user,server).  user can be None
    #     if user = None, then we operate on own server.
    #
    #  In short, here were converting the list of servers containing
    #     list items of "server" or "user/server" into (user,server)
    #
    cmd, *args = args
    cmd = cmd.lower()
    try:
        servers = [
            tuple(el if el != "all" else "*" for el in split_server_name(spec))
            for spec in raw_servers
        ]
    except ServerError as ex:
        print_error(format_error(ex), usage_hint())
        return 2

    #  servers = [(user,server)].
    #  If command is "help" and servers contains just the wild card server
    #  ("/") then show help for commands common to all servers.
    if len(servers) == 1 and servers[0] == ("*", "*") and cmd == "help":
        help(name, None, *args, file=stdout, full_help=not args)
        return 0

    #  Now we modify the server list even more.
    #  Expand any wildcards in the list into the concrete list of servers.
    all_tags = all(tag == "*" for _, tag in servers)
    servers = [s for user, tag in servers for s in expand_server_star(user, tag, cmd)]
    if len(servers) < 1:
        # Listing or checking every server when there are none is not a failure.
        if all_tags and cmd in ("list", "status"):
            return 0
        print_error("No servers found for '{}'".format(cmd))
        return 1

    #  In AlphaGSM, you can either run one command on multiple servers
    #  or multiple commands on one server
    #  of which this is determined by whether the first argument is a number.
    #
    #  Run the command on multiple servers.
    elif len(servers) > 1:
        if cmd == "list":
            return run_list_multi(name, servers, [cmd] + args)
        else:
            return run_multi(name, len(servers), servers, [cmd] + args)
    #  Just operating on one server.
    else:
        return run_one(name, servers[0], cmd, args)
    return 0


def run_one(name, server, cmd, args):
    """Serialize local commands before their datastore is loaded."""
    from utils.state_io import state_lock

    user, tag = server
    if user is not None:
        return _run_one_unlocked(name, server, cmd, args)
    if not valid_local_name(tag):
        print_error("Invalid local server name")
        return 2
    # Interactive attachment must not prevent a different CLI from stopping it.
    if cmd == "connect":
        return _run_one_unlocked(name, server, cmd, args)
    with ExitStack() as stack:
        try:
            stack.enter_context(state_lock(os.path.join(servermodule.DATAPATH, tag + ".json")))
        except TimeoutError as error:
            print_handled_ex(error)
            return 1
        except OSError as error:
            raise datapath_error(error) from error
        return _run_one_unlocked(name, server, cmd, args)


def _run_one_unlocked(name, server, cmd, args):
    """
    Run a single command or list of commands on a single server.
    """

    user, tag = server
    #  are we acting upon another user?
    if user is not None:
        #  run the command for a server another user owns.
        if cmd == "list":
            # list is a special case so it outputs correctly.
            return run_list_multi(name, [server], [cmd] + args)
        else:
            return run_as(name, user, tag, [cmd] + args)
    else:
        #  Can now execute a command on a game server
        #    for the current user.
        #  Are we making a new server? If so make it before
        #    we run any subsequent commands
        if cmd == "create":
            #  Need a game type for the server
            #  e.g "minecraft.vanilla" for a minecraft vanilla game server
            #  or "tf2" for a team fortress 2 server.
            #  If no name, return the error.
            if len(args) < 1:
                print_error("Type of server to create is a required argument", usage_hint(tag, cmd))
                return 2
            #  Try making a new AlphaGSM game server object.
            #  This makes the game server directory and appends the information
            #  to the data directory
            definition = os.path.join(servermodule.DATAPATH, tag + ".json")
            if os.path.lexists(definition):
                print_error("Can't create server: this instance is already registered. Open it to continue setup.")
                return 1
            try:
                server = Server(tag, args[0])
            except ServerError as ex:
                print_handled_ex(ex, "Can't create server")
                return 1
            print("Server created", flush=True)
            #  call subsequent commands
            #  but we must run setup before any other command
            if len(args) > 1:
                cmd, *args = args[1:]
                # our new command
                cmd = cmd.lower()
                if cmd != "setup":
                    print_error("Only setup can be called after create", usage_hint(tag, "create"))
                    return 2
            else:
                #  We are just setting up the server, run no more commands
                cmd = None
                args = ()
        else:
            #  Here we are running a command on a server that already exists.
            #  First check to see if the server exists
            quiet = cmd == "doctor" and any(arg in ("--json", "-j") for arg in args)
            server = load_server(tag, quiet=quiet)
        #  The server exists, check if we wish for help, or wish to list the server
        if cmd is None:
            #  create without a follow-up command has nothing more to do
            return 0
        if cmd == "help":
            help(name, server, *args, file=stdout, full_help=True)
        elif cmd == "list":
            #  TODO: I am assuming list makes more sense if you are listing a users servers?
            print(tag)
        else:
            #  parse the command for the respected server
            #  get the game servers possible commands and arguments
            try:
                cmdargs = server.get_command_args(cmd)
            except cmdparse.OptionError as ex:
                #  otherwise it does not exist
                print_parse_error(ex, tag, cmd)
                return 2
            #  unrecognised command
            if cmdargs is None:
                print_error("Unknown command '{}'".format(cmd), usage_hint(tag))
                return 2
            #  from the game servers possible commands and arguments
            #  parse the command input by the  user of alphagsm to create something
            #  that the game server can understand. Otherwise raise an error.
            try:
                #  Essentially here we translate our "universal" alphagsm commands
                #  (e.g start, stop),
                #  Into something that makes sense to the server
                #  (e.g java minecraft.jar)
                args, opts = cmdparse.parse(args, cmdargs)
            except cmdparse.OptionError as ex:
                print_parse_error(ex, tag, cmd)
                return 2
            #  needed by activate and deactivate
            program.PATH = os.path.join(
                os.path.dirname(
                    os.path.dirname(os.path.dirname(os.path.realpath(os.path.abspath(__file__))))
                ),
                "alphagsm",
            )
            if getattr(sys, "frozen", False):
                program.PATH = sys.executable
            #  now we have the commands that the game server understands,
            #  try running the command
            try:
                server.run_command(cmd, *args, **opts)
                if cmd in ("set", "start", "stop", "restart", "setup"):
                    from agent.cli import notify_success
                    notify_success(tag)
                #  developers: be sure to check if command_functions dictionary
                #  has been filled, otherwise the error called here will make
                #  no sense
            except runtime.DockerUnavailableError as ex:
                return print_docker_unavailable(ex, cmd)
            except ServerError as ex:
                # Server code turns runtime errors into ServerError on the way up.
                docker_error = docker_unavailable_cause(ex)
                if docker_error is not None:
                    return print_docker_unavailable(docker_error, cmd)
                print_handled_ex(ex)
                return 1
            except ConfigError:
                raise  # main() reports environment problems with exit status 4
            except Exception as ex:
                print_handled_ex(ex, "Command '{}' failed".format(cmd))
                return 3
    return 0


def _wrapped_error(ex):
    """Return the exception a ServerError was raised about, if it carries one."""
    for arg in ex.args:
        if isinstance(arg, BaseException):
            return arg
    return ex.__cause__


def corrupt_hint(path):
    """Return the next step for a server definition file that can't be used."""
    return "Hint: Check {} for invalid JSON or values.".format(path)


def load_server(tag, quiet=False):
    """
    Load an existing server, raising a CliError that says why it can't be loaded.

    A missing definition is an unknown server, an unreadable one is an environment problem
    and one that can't be parsed or holds values of the wrong type is corrupt.
    """
    definition = tag + ".json"
    path = os.path.join(servermodule.DATAPATH, definition)
    corrupt = "Server definition {} is corrupt".format(definition)
    fix_hint = corrupt_hint(path)
    try:
        if quiet:
            from contextlib import redirect_stdout
            from io import StringIO
            with redirect_stdout(StringIO()):
                return Server(tag)
        return Server(tag)
    except ServerError as ex:
        cause = _wrapped_error(ex)
        if isinstance(cause, datamodule.CorruptDefinitionError):
            raise CliError(
                "Server definition {} is corrupt: {}".format(
                    os.path.basename(cause.filename), cause.reason),
                corrupt_hint(cause.filename), EXIT_CORRUPT_DEFINITION,
            ) from ex
        if isinstance(cause, OSError):
            raise CliError(
                "Can't read server definition {}: {}".format(
                    definition, cause.strerror or format_error(cause)),
                "Hint: Check the permissions of {}.".format(path), EXIT_CONFIG,
            ) from ex
        if not os.path.lexists(path):
            raise CliError("Can't find server '{}'".format(tag),
                           "Hint: Run \"alphagsm '*' list\" to see your servers.") from ex
        raise CliError("Can't load server '{}': {}".format(tag, format_error(ex))) from ex
    except (runtime.RuntimeConfigError, runtime.DockerUnavailableError):
        raise
    except (runtime.RuntimeError, ValueError, TypeError) as ex:
        raise CliError(corrupt + ": " + format_error(ex), fix_hint,
                       EXIT_CORRUPT_DEFINITION) from ex


def split_server_name(name):
    """
    This is used to select a server owned by a user

    name:
       - if name is a string without "/", then this represents
          the server name, and thus this server is owned by
          the current user
       - if name is a string with "/" we split it, the left
          hand side is the user name and the right hand side is
          the server owned by that user

    returns
         User, server

    if User = None, then we act upon the server owned by the current user
    """

    split = name.split("/")
    if len(split) == 1:
        #  server is owned by user
        return None, split[0]
    elif len(split) == 2:
        #  server is owned by another user
        #  split[0] = user, split[1] is the server
        return split[0], split[1]
    else:
        #  invalid input, raise error
        raise ServerError("Invalid server name. Only one / allowed")


def get_all_all_servers(command):
    """
    Get all servers for all users. What exactly this means is
    command dependent.

    If command is "stop", "status", "message", "backup" or "list"
    then uses the list of all currently running servers.
    If command is "start" then this returns the list of servers
    stopped by the most recent "stop" command issued by the current user.

    For all other commands this is not supported and returns an empty list
    """

    if command in {"stop", "status", "message", "backup", "list"}:
        servers = list(screen.list_all_screens())
        if command == "stop":
            print("Saving server list", file=stderr)
            with open(".alphagsmserverlist", "w") as f:
                for server in servers:
                    f.write("{}\n".format(server))
        if servers:
            print("Using servers for '*/*':", *servers, file=stderr)
        return servers
    elif command == "start":
        servers = []
        try:
            with open(".alphagsmserverlist", "r") as f:
                for line in f:
                    servers.append(line.strip())
        except FileNotFoundError:
            raise CliError(
                "No saved server list for '*/* start'",
                "Hint: Run 'alphagsm */* stop' first; it saves the running servers to start.",
            ) from None
        print("Using servers for '*/*':", *servers, file=stderr)
        return servers
    return []


def get_all_user_servers():
    """
    Get the list of all known servers for the current user from the datapath.
    """

    try:
        servers = [
            (None, el[:-5])
            for el in os.listdir(servermodule.DATAPATH)
            if el.endswith(".json") and not el.endswith(".secrets.json")
        ]
    except FileNotFoundError:
        return []
    except OSError as error:
        raise datapath_error(error) from error
    if servers:
        print("Using servers for '*':", *(tag for user, tag in servers), file=stderr)
    return servers


def expand_server_star(user, tag, cmd):
    """
    Expand any wild cards "*" in either user or tag into the list
    of concrete servers to use.

    inputs
       user: the user (None if we are using the current logged in users servers)
       tag: the server name
       cmd: the command or list of commands

    Output:
       A list of users and server tags turples
          [(user,server)]
    """

    #  If user is "*" then should use all servers for all users.
    if user == "*":
        #  are we acting on all servers?
        #  we don't know every server owned by a user trivially
        #  We support this for commands that we can support this on! :
        if tag != "*":
            # if not acting on all servers, then this is ambiguous
            print_error("Can't specify a server but '*' user")
            return ()
        else:
            #  get all users and servers
            return [split_server_name(s) for s in get_all_all_servers(cmd)]

    #  We are acting on all of the servers owned by the user
    elif tag == "*" and user is None:
        return get_all_user_servers()
    #  Otherwise don't change much.
    else:
        return [(user, tag)]


def get_run_as_cmd(name, user, server, args, multi=False):
    """
    Get the executable location for a game server as a different user.
    For this to work, the AlphaGSM user needs to have (limited) sudo rights.

    This function is called by either run_list_multi or run_multi methods or run_as

    Return a list suitable to run in sp.subprocess
    """

    return ["sudo", "-Hu", user] + get_run_cmd(name, server, args, multi=multi)


def get_run_cmd(name, server, args, multi=False):
    """
    Get the executable location for a game server.

    Return a list suitable to run in sp.subprocess
    """

    if getattr(sys, "frozen", False):
        return [sys.executable, "--_run-command", "1" if multi else "0", name, server] + list(args)
    scriptpath = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(os.path.abspath(__file__))))),
        "alphagsm-internal",
    )
    return [scriptpath, "1" if multi else "0", name, server] + args


def run_as(name, user, server, args):
    """
    Run a game server in a screen as another user.
    """

    ret = sp.call(get_run_as_cmd(name, user, server, args))
    print("Command finished with return status", ret, file=stderr)
    return ret


def run_list_multi(name, servers, args):
    """
    Run the list command on multiple servers
    """

    finalret = 0
    for user, server in servers:
        #  get the command for a different user?
        if user is not None:
            cmd = get_run_as_cmd(name, user, server, args)
        else:
            cmd = get_run_cmd(name, server, args)
        proc = sp.Popen(cmd, stdout=sp.PIPE)
        output, _ = proc.communicate()
        output = [
            line.strip()
            for line in output.decode(stdout.encoding).splitlines()
            if line and not line.isspace()
        ]
        for el in output:
            if user is not None:
                print("{}/{}".format(user, el))
            else:
                print(el)
        if proc.returncode != 0:
            print("Command finished with return status", proc.returncode, file=stderr)
            if finalret == 0 or finalret == proc.returncode:
                finalret = proc.returncode
            else:
                finalret = 10
    return finalret


def _internal_is_running(line):
    """Return whether a subprocess emitted the AlphaGSM internal ready marker."""
    return line.decode().strip() == "#%AlphaGSM-INTERNAL%#"


def run_multi(name, count, servers, args):
    """
    Run a single command on multiple servers

    This is used for e.g start and stop commands, anything that is trivial
    to run as a bulk action.

    This is achieved by a multiplexer.
    """

    if os.name == "nt":
        return _run_multi_windows(name, servers, args)
    multi = mp.Multiplexer()
    for user, server in servers:
        if user is not None:
            cmd = get_run_as_cmd(name, user, server, args, True)
        else:
            cmd = get_run_cmd(name, server, args, True)
        mp.addtomultiafter(
            multi,
            (user + "/" if user is not None else "") + server,
            _internal_is_running,
            cmd,
            stdin=sp.DEVNULL,
            stdout=sp.PIPE,
            stderr=sp.STDOUT,
        )
    #  run the command on all of the servers
    multi.processall()
    #  check the status
    retvals = list(multi.checkreturnvalues().values())
    if len(retvals) != len(servers):
        print("Warning: Not all servers have returned", file=stderr)
        return 1
    if all(val == 0 for val in retvals):
        return 0
    retvalsnon0 = [val for val in retvals if val != 0]
    if all(val == retvalsnon0[0] for val in retvalsnon0):
        return retvalsnon0[0]
    else:
        return 10


def _run_multi_windows(name, servers, args):
    """Windows selectors cannot monitor subprocess pipes; drain with threads."""
    from concurrent.futures import ThreadPoolExecutor

    def run_target(target):
        user, tag = target
        if user is not None:
            return tag, 1, "Cross-user commands require a Unix sudo environment."
        try:
            process = sp.run(get_run_cmd(name, tag, args), stdin=sp.DEVNULL,
                             stdout=sp.PIPE, stderr=sp.STDOUT, text=True, check=False)
            return tag, process.returncode, process.stdout
        except OSError as error:
            return tag, 1, str(error)

    codes = []
    with ThreadPoolExecutor(max_workers=min(8, len(servers))) as executor:
        for tag, code, output in executor.map(run_target, servers):
            for line in output.splitlines():
                print(tag + ": " + line)
            codes.append(code)
    failures = set(code for code in codes if code)
    return 0 if not failures else next(iter(failures)) if len(failures) == 1 else 10


HELP_COMMAND_GROUPS = (
    ("Lifecycle", ("setup", "start", "stop", "restart", "kill")),
    ("Check", ("status", "query", "info", "doctor")),
    ("Console", ("send", "message", "connect", "logs")),
    ("Settings", ("set", "dump")),
    ("Backup and worlds", ("backup", "restore", "wipe", "reset-world")),
    ("Start on boot", ("activate", "deactivate")),
)


def _print_command_shorthelp(command, server, file):
    """Print one command's short usage line from a server or the defaults."""
    if command == "self-update":
        cmdparse.shorthelp(
            command,
            self_update.SELF_UPDATE_DESCRIPTION,
            self_update.SELF_UPDATE_CMDSPEC,
            file=file,
        )
        return
    if server is None:
        cmdparse.shorthelp(
            command,
            Server.default_command_descriptions.get(command, None),
            Server.default_command_args[command],
            file=file,
        )
        return
    cmdparse.shorthelp(
        command,
        server.get_command_description(command),
        server.get_command_args(command),
        file=file,
    )


def _print_grouped_command_help(server, file):
    """Print default commands in operator groups, then any extra module commands."""
    listed = set()
    commands = Server.default_commands if server is None else server.get_commands()
    for title, group in HELP_COMMAND_GROUPS:
        present = [command for command in group if command in commands]
        if not present:
            continue
        print(title + ":", file=file)
        for command in present:
            _print_command_shorthelp(command, server, file)
            listed.add(command)
        print(file=file)
    extras = [command for command in commands if command not in listed]
    if extras:
        print("Game extras:", file=file)
        for command in extras:
            _print_command_shorthelp(command, server, file)
        print(file=file)


def help(name, server, cmd=None, *, file=stderr, full_help=False):
    """
    The help function, which lists all of the commands used in AlphaGSM

    Parameters
    ------------
    server: The name of the server that was used to execute the command.
    cmd : The command in question.
    * : left for any future arguments.
    full_help: Return a more expanded help list.
    """

    #  if there is no command.
    if cmd is None:
        if full_help:
            print(
                "AlphaGSM — create, set up, start, check, and stop game servers.",
                file=file,
            )
        print(file=file)
        print(name, "SERVER COMMAND [ARGS...]", file=file)
        print(name, "COUNT SERVER... COMMAND [ARGS...]", file=file)
        if full_help:
            print(
                dedent("""
                Everyday flow: create -> setup -> start -> status/query/info -> stop.

                SERVER is the server or servers to process. username/server runs
                as that user through sudo when permitted. "*" is every server
                for the current user. "*/*" is a command-dependent "all servers"
                form used by a few commands such as help.

                If the second calling form is specified there must be EXACTLY
                COUNT servers specified.

                Longer operator guides: README.md, docs/commands.md,
                docs/installing-mods.md, and docs/updating.md.
            """),
                file=file,
            )

        print(name, "--welcome : Replay the optional setup tour.", file=file)
        print(name, "--skip-welcome : Skip the first-run tour.", file=file)
        print("Top-level commands:", file=file)
        print(
            dedent("""
          help [COMMAND] : Print a help message. Without a command print
                           this message or with a command print detailed help
                           for that command.
          create TYPE [setup ARGS] : Create a new server of the specified
                           type. If setup is specified then will call setup on
                           the new server immediately. ARGS is passed directly
                           on to setup so see there for the format and options
                           available.
          list : list the servers this is run on one per line. Useful for
                           checking what servers a wildcard matched or in
                           scripts to list the servers in a script processable
                           way.
          desktop capabilities : Show the desktop protocol version and operations as JSON.
          steam-auth login|status|logout : Manage local SteamCMD sessions.
          agent COMMAND : Optional Sector Alpha connection. install-service
                           keeps alphagsm agent run running for this user.
                           install-service --system installs that same command
                           as a system service. Neither changes reporting
                           or management.
          self-update [OPTION]... : Check for a newer AlphaGSM release and
                           apply it when supported.
        """).rstrip(),
            file=file,
        )
        print(file=file)
        _print_grouped_command_help(server, file)
    else:
        #  if we have a command, return help relating to the command to the
        #  specific command
        if server is None:
            if cmd == "steam-auth":
                steam_auth.print_usage(name, file)
                return
            if cmd == "self-update":
                cmdparse.longhelp(
                    cmd,
                    self_update.SELF_UPDATE_DESCRIPTION,
                    self_update.SELF_UPDATE_CMDSPEC,
                    file=file,
                )
                return
            if cmd not in Server.default_commands:
                print("Unknown Command", file=file)
                print(file=file)
                help(name, server, file=file, full_help=full_help)
                return
            cmdparse.longhelp(
                cmd,
                Server.default_command_descriptions.get(cmd, None),
                Server.default_command_args[cmd],
            )
        else:
            if cmd not in server.get_commands():
                print("Unknown Command", file=file)
                print(file=file)
                help(name, server, file=file, full_help=full_help)
                return
            cmdparse.longhelp(
                cmd, server.get_command_description(cmd), server.get_command_args(cmd)
            )

    if full_help:
        # print the copyright and information notice.
        print(
            dedent("""
            AlphaGSM Copyright (C) 2016-2026 by Sector Alpha.
            Licensed under GPL v3.0. See the LICENSE file for details.
            Developed by Cosmosquark and Staircase27. See the CREDITS file for a
            full list of contributors.

            Source and issues: https://github.com/SectorAlpha/AlphaGSM
            Docs: README.md, docs/commands.md, DEVELOPERS.md
            Contact: cosmosquark@sector-alpha.net
        """),
            file=file,
        )
