# Everyday Commands

This is the full AlphaGSM command surface operators actually get. The first
table is the shared lifecycle. The rest is day-two work: console, backups,
boot, and discovery.

Every server also has `alphagsm <name> --help` for the exact flags of that
game.

## Optional setup tour

Run `alphagsm` with no command in a terminal for the first-run offer.
`alphagsm --welcome` replays the tour; `alphagsm --skip-welcome` remembers a skip
and works without a terminal. Press Enter to skip. The tour offers local server
setup, common commands and optional Sector Alpha enrollment/binding, with
separate confirmations before creation, downloads or remote enrollment.
It never starts a game or enables reporting/management. Ordinary commands and
scripts run directly. `alphagsm agent run` runs the Sector Alpha agent in
the foreground. On Linux, `alphagsm agent install-service` enables and starts
a user service for that command. `install-service --system` enables and starts
it as a system service for your account. Neither changes reporting or
management.
See [First-run setup](first-run-setup.md).

## Lifecycle

| Command | What it does |
| --- | --- |
| `alphagsm '*' list` | Print this user's servers, one per line |
| `alphagsm <name> create <module>` | Register a new server |
| `alphagsm <name> setup` | Download files and write config |
| `alphagsm <name> start` | Launch the dedicated server |
| `alphagsm <name> status` | Running or not; `-v` for more detail |
| `alphagsm <name> query` | Network health check |
| `alphagsm <name> info` | Player/map/version style details; `--json` for scripts |
| `alphagsm <name> stop` | Graceful shutdown |
| `alphagsm <name> restart` | Stop, then start |
| `alphagsm <name> kill` | Immediate force-kill if stop is stuck |

`setup -n` disables prompts; supply the required game values as well as port
and directory. For fresh Minecraft, after accepting the game's EULA, use
`alphagsm mymc setup -n -l 25565 "$HOME/minecraft-server"`.
Without that EULA choice, setup can finish while the game still refuses to start.

## Console and logs

| Command | What it does |
| --- | --- |
| `alphagsm <name> message "hello"` | In-game broadcast when the game supports it |
| `alphagsm <name> send "sv_cheats 0"` | One line to the **server console**, not player chat |
| `alphagsm <name> connect` | Attach to the live console (screen/tmux/Docker). Subprocess `connect` only follows logs |
| `alphagsm <name> logs` | Last 50 log lines; `-n 200` for more |

## Settings

```bash
alphagsm mytf2 set --list
alphagsm mytf2 set gamemap --describe
alphagsm mytf2 set gamemap --values
alphagsm mytf2 set gamemap cp_dustbowl
alphagsm mytf2 set rconpassword secret
```

`--list` shows schema-backed keys. `--describe` / `--values` inspect one key.
Passwords and other secret keys go into a mode-0600 secrets file, not the
normal datastore.

`alphagsm <name> dump` prints the raw datastore. That is a debug tool, not
something you need for daily use.

## Backups and worlds

```bash
alphagsm mymc backup
alphagsm mymc restore          # list available backups
alphagsm mymc restore 0        # restore by index
alphagsm mymc restore backup-filename.zip
```

Backups use ZIP archives, written and read by AlphaGSM itself (no `zip` or
`unzip` program needed). Check the module's backup support: TF2 currently
advertises the shared command but has no backup hook.
Restore checks the whole archive before changing anything, stops the server,
saves the current files as a `pre-restore <time>.zip` backup (listed and
restorable like any other; restoring it undoes the restore, and the newest 3
are kept), then replaces each of the backup's targets with its contents, so
files added since the backup are removed. Live files matching the profile's
exclusions are kept, and targets the backup doesn't hold are left as they are.
Backups holding entries or symlinks that point outside the server folder
(including absolute symlinks in older backups) are refused. If a restore is
interrupted, its hidden `.alphagsm-restore-*` folder is named in a warning on
the next backup or restore; restore the newest pre-restore backup or re-run the
restore, then delete that folder. A server stopped for the restore
stays stopped until you start it again. `reset-world` / `wipe` default to `--mode soft`
and delete world data, with a confirmation prompt (`-Y` skips it).
`--mode hard` reinstalls the server files and puts declared configuration back.
`set memory 2g` and `set cpus 1.5` cap a Docker game container. A Java server
with no `-Xmx` then uses 75 percent of that memory limit. See
[World creation and reset](world-management.md).

To copy a server onto another machine, back it up, copy the install tree,
`create` on the new host, then restore or re-run `setup`.

## Start on boot

```bash
alphagsm mymc activate          # crontab + start now
alphagsm mymc activate --delay  # crontab only
alphagsm mymc deactivate
```

`activate` needs a working user crontab on Unix. Standalone Windows binaries
do not install a boot scheduler.
The current generated job does not preserve a custom `ALPHAGSM_CONFIG_LOCATION`
and does not robustly handle executable paths containing spaces. Check that
the job can find your intended installation before relying on boot startup.

## Runtime check

```bash
alphagsm mymc doctor
alphagsm mymc doctor --json
```

Use this before `start` when you care which backend, image, or container
AlphaGSM will use.

## Mods, maps, and updates

- Mods: [Installing Mods](installing-mods.md)
- Game files and the AlphaGSM binary: [Updating Servers And AlphaGSM](updating.md)

TF2 also has a map command with the same add-then-apply shape:

```bash
alphagsm mytf2 map add curated cp_granary_pro_rc8
alphagsm mytf2 map apply
alphagsm mytf2 map list
```

## Support labels

[Game Server Support](game-server-support.md) uses three operator-facing
states besides a plain pass:

- **PASSED** — AlphaGSM can provision and run it on the documented Linux path
- **ENABLED (AUTH)** — you still need a Steam login, license key, token, or similar
- **ENABLED (BYO)** — you still supply owned files, staged game assets, or a download URL

`DISABLED` means AlphaGSM will refuse `create` for that module.

## More than one server

```bash
alphagsm '*' list
alphagsm '*' status
```

`*` means every server for the current user. `username/server` runs as that
user through `sudo` when permitted.

## SteamCMD session profiles

SteamCMD session profiles support explicit owned-file setup for declared BYO
Steam sources. See [SteamCMD session profiles](steamcmd-auth.md) for their scope;
legacy AUTH-gated modules are not automatically migrated.


## Game-specific BYO files

```bash
alphagsm myserver assets requirements
alphagsm myserver assets check --json
alphagsm myserver assets import /path/to/owned-game
alphagsm steam-auth login owned your_steam_username
alphagsm myserver setup --auth-profile owned
alphagsm myserver setup --steam-dir /path/to/SteamLibrary/steamapps
alphagsm myserver assets fetch steam-owned --auth-profile owned
alphagsm steam-auth status owned
alphagsm steam-auth logout owned
```

Only recipes that declare managed import support can import or fetch files.
The server must be stopped for those actions. `requirements` explains the
game-specific source, files and destinations without login. `check` validates
files, not server readiness. See [BYO files](byo-files.md) and
[private SteamCMD sessions](steamcmd-auth.md).

`setup --auth-profile NAME` remembers the profile name per server and downloads
missing declared files. `setup --steam-dir PATH` locates the installed source
app by AppID and imports its allowlisted files. It overrides remembered auth
for that run, as does `--assets PATH`; explicit source options are mutually
exclusive. Clear remembered auth with `set steam_auth_profile DELETE`.

The same commands apply to a host binary and to a Python library call. When
game servers use Docker, the login still runs in that AlphaGSM process and the
private profile is not mounted into the game container. Inside the manager
container, run `./alphagsm-docker steam-auth login owned your_steam_username`
from a terminal. A non-terminal login is rejected. See
[SteamCMD session profiles](steamcmd-auth.md). Live auth and BYO tests run
locally with `./run_local_tests.sh`.

## Desktop protocol

The desktop client invokes the local AlphaGSM executable directly. Query
`alphagsm desktop capabilities` for `protocolVersion`, `alphaGsmVersion` and
the supported `operations`. Protocol version 1 supports the following commands.
Pass each argument separately. A successful read writes one UTF-8 JSON object
to standard output.

| Arguments following `alphagsm desktop` | Result |
| --- | --- |
| `catalog` | Canonical module IDs, alias targets, disabled reasons and known installer platform restrictions |
| `game-requirements MODULE` | Guided setup fields, publisher and runtime declarations, agreement requirements and nativePrerequisiteIds |
| `first-start MODULE` | Canonical module ID and support for guided world creation |
| `first-start inspect SERVER` | Check a registered server’s existing world, eligible first-world action, name and size choices, and native prerequisite IDs |
| `connection SERVER` | Observed running state and selected runtime |
| `settings read SERVER` | Registered server settings, their schemas and current values |
| `settings write SERVER KEY VALUE` | Result of applying a single setting |
| `module-commands read SERVER` | Game-specific commands and argument declarations |
| `module-commands run SERVER COMMAND ARGS_JSON` | Execution result including `success`, `exitCode`, `stdout` and `stderr`. Pass an array of arguments as JSON |
| `module-commands stream SERVER COMMAND ARGS_JSON` | Stream a declared game command's stdout and stderr and return its exit status. Invalid arguments exit with code 2 |
| `mod-state SERVER [read]` | Desired and installed mods plus the latest application status |
| `mod-state SERVER remove SOURCE INDEX` | Updated mod state after removal of one desired entry |
| `first-start run ROOT SYSTEM_CONFIG USER_CONFIG SERVER OPTIONS_JSON` | Prepare and start the first Terraria world, stream progress, and verify a nonempty saved world while the game is running |

First-world inspection reports `worldState` as `missing`, `present` or `unknown`. Clients can offer creation when `canCreateWorld` is true and render the limits and choices from `options`. An executable-relative world from a previous installation sets `legacyWorldDetected` and requires operator review. Native prerequisite IDs identify checks a host client can perform for its operating system and runtime.

The first-start run operation accepts explicit config paths. Its first positional
argument preserves the desktop runtime-root field from the original helper.
Code and module resources come from the invoked AlphaGSM installation.
`OPTIONS_JSON` carries `worldName` and `worldSize` (1, 2 or 3).
Use the exit status before consuming a result. A successfully dispatched
module command also reports the outcome of the game command in its JSON.
Command descriptors include `repeatable` for the final positional argument
and `options` with `shortForms`, `longForms`, `description` and `valueName`.
Send a flag including its dash prefix and, when `valueName` is present, its
value as the following token. Invalid arguments return `success: false` and
`exitCode: 2` before the game command runs.
Server settings and game command output are private local data.
