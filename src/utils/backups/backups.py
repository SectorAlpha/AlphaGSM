"""Backup a folder based on profiles and a schedule

The config parameter to backup has the format:
{'profiles':
    {'name1':
        {'base':'othername',
         'targets':['list', 'of', 'targets', 'to', 'include', 'in', 'the', 'backup'],
         'exclusions':['list', 'of', 'patterns', 'that', 'match', 'files', 'and', 'folders', 'to', 'exclude'],
         'replace_targets': True/False,
         'replace_exclusions': True/False,
         'lifetime':(maximumage,ageunit)
        },
        ...
    },
    'schedule':[('profilename',timebetweenupdates,timeunit), ...]
}

Each profile describes a type of backup including what is included in the backup and how long it is kept for.
Either the 'base' entry or the 'targets' and 'exclusions' entries must be specified. If 'base' is specified
then this profiles inherits settings from the named profile. If the profile has a base and has some targets
specified then if 'replace_targets' is True the base profiles targets are replaced, otherwise the are combined.
The equivelent applies with exclusions and replace_exclusions. It is not valid to have a cycle in the 'base'
relations and if this occurs the result is unspecified.
NOTE: Profile names can only contain alphanumerics and _.

If a profile has a lifetime then any backups older than this amount of time are automatically deleted after
the update.

The schedule is an ordere list of entries. Each entry is tried in turn and if the latest backup of the
specified profile is older than the specified amount of time then that profile will be used. The last entry
should have a timeperiod of 0 so at least one entry will match.

It is also possible to call backup and manually specify a backup profile to use.

The timespecs are an amount and a unit where the unit is one of the strings 'year','month','week','day'.
Months and years are calender months and years respectively and month rounds the day down if out of
range for the resulting month.
"""

import zipfile
import stat
import subprocess as sp
import os
import datetime
import calendar
import glob
import tempfile
from server.errors import ServerError
from utils.settings import settings

BACKUPDIR = settings.user.getsection("backup").get("directory", "backup")
TIMESTAMPFORMAT = settings.user.getsection("backup").get(
    "timestamptformat", "%Y.%m.%d %H:%M:%S.%f"
)

__all__ = ["BackupError", "backup", "checkdatavalue", "list_backups", "restore"]


class BackupError(ServerError):
    """Raised when backup configuration or execution cannot be completed."""

    pass


def getprofiledata(config, profile):
    """Resolve a backup profile, including any inherited base profile settings."""
    try:
        profiledata = config["profiles"][profile]
    except KeyError as ex:
        raise BackupError("Unknown backup profile '{}'".format(profile))
    if "base" in profiledata:
        newprofiledata = getprofiledata(config, profiledata["base"]).copy()
        if "targets" in profiledata:
            if (
                "replace_targets" in profiledata
                and profiledata["replace_targets"]
                or "targets" not in newprofiledata
            ):
                newprofiledata["targets"] = profiledata["targets"]
            else:
                newprofiledata["targets"] = (
                    newprofiledata["targets"] + profiledata["targets"]
                )
        if "exclusions" in profiledata:
            if (
                "replace_exclusions" in profiledata
                and profiledata["replace_exclusions"]
                or "exclusions" not in newprofiledata
            ):
                newprofiledata["exclusions"] = profiledata["exclusions"]
            else:
                newprofiledata["exclusions"] = (
                    newprofiledata["exclusions"] + profiledata["exclusions"]
                )
        if "lifetime" in profiledata:
            newprofiledata["lifetime"] = profiledata["lifetime"]
        return newprofiledata
    else:
        return profiledata


def applydelta(timestamp, amount, unit):
    """Return a timestamp shifted by the requested calendar or fixed-time delta."""
    if amount == 0:
        return timestamp
    if unit.lower() == "year":
        return timestamp.replace(year=timestamp.year + amount)
    if unit.lower() == "month":
        year, month = divmod(timestamp.month + amount - 1, 12)
        month += 1
        year += timestamp.year
        day = min(timestamp.day, calendar.monthrange(year, month)[1])
        return timestamp.replace(year=year, month=month, day=day)
    if unit.lower() in ["week", "day"]:
        return timestamp + datetime.timedelta(**{unit.lower() + "s": amount})
    print("ERROR: Unknown time unit. Treating as 0")
    return timestamp


def doschedule(config, now, backups):
    """Select the next backup profile to run from the configured schedule."""
    schedule = config["schedule"]
    if len(schedule) <= 0:
        raise BackupError("No schedule defined.")
    for tag, maxage, ageunit in schedule:
        if tag not in backups or backups[tag][-1][1] < applydelta(
            now, -maxage, ageunit
        ):
            return tag
    return tag


def backup(dir, config, profile=None):
    """Create a backup archive for a directory using the supplied backup config."""
    now = datetime.datetime.utcnow()
    if not os.path.exists(os.path.join(dir, BACKUPDIR)):
        os.mkdir(os.path.join(dir, BACKUPDIR))
    backups = {}
    for f in os.listdir(os.path.join(dir, BACKUPDIR)):
        if f[-4:] != ".zip" or f[0] == ".":
            continue
        tag, timestamp = f[:-4].split(" ", 1)
        timestamp = datetime.datetime.strptime(timestamp, TIMESTAMPFORMAT)
        if tag not in backups:
            backups[tag] = []
        backups[tag].append((f, timestamp))
    for key, val in backups.items():
        val.sort(key=lambda ft: ft[1])

    if profile == None:
        profile = doschedule(config, now, backups)
    data = getprofiledata(config, profile)
    targetname = os.path.join(
        BACKUPDIR, profile + " " + now.strftime(TIMESTAMPFORMAT) + ".zip"
    )
    # Keep partial archives hidden and on the same filesystem as publication.
    with tempfile.TemporaryDirectory(prefix=".alphagsm-backup-", dir=os.path.join(dir, BACKUPDIR)) as staging:
        temporary = os.path.abspath(os.path.join(staging, "archive.zip"))
        _create_archive(dir, data, temporary, targetname)

    for tag, files in backups.items():
        profile = getprofiledata(config, tag)
        if "lifetime" not in profile:
            continue
        maxage, ageunit = profile["lifetime"]
        earliesttimestamp = applydelta(now, -maxage, ageunit)
        for filename, timestamp in files:
            if timestamp < earliesttimestamp:
                print("Removing out of date backup: {}".format(filename))
                os.remove(os.path.join(os.path.join(dir, BACKUPDIR), filename))
            else:
                # sorted by date so can't have "newer" ones be older
                break


def _require_relative_entries(entries, label):
    """Refuse values zip would read as options, or paths that leave the server folder."""
    for entry in entries:
        if not isinstance(entry, str) or not entry or entry.startswith("-"):
            raise BackupError("Backup {} must be relative paths, not options: {!r}".format(label, entry))
        normalised = entry.replace("\\", "/")
        if os.path.isabs(entry) or normalised.startswith("/") or ".." in normalised.split("/"):
            raise BackupError("Backup {} must stay inside the server folder: {!r}".format(label, entry))


def _create_archive(directory, data, temporary, targetname):
    """Publish an archive only after the archiver exits successfully."""
    _require_relative_entries(data["targets"], "targets")
    _require_relative_entries(data.get("exclusions", []), "exclusions")
    cmd = (
        ["zip", "-ry", temporary]
        + data["targets"]
        + ["-x", os.path.join(BACKUPDIR, "*")]
    )
    if "exclusions" in data and len(data["exclusions"]) > 0:
        cmd += data["exclusions"]
    try:
        returncode, output = _run_zip(cmd, directory)
        if returncode == 0:
            os.replace(temporary, os.path.join(directory, targetname))
            return
    except FileNotFoundError as exc:
        if exc.filename != "zip":
            raise BackupError("Can't back up: {}".format(exc)) from exc
        raise BackupError(
            "Can't back up: the zip program isn't installed",
            hint="Install zip and run the backup again.",
        ) from exc
    except OSError as exc:
        raise BackupError("Can't back up: {}".format(exc)) from exc
    raise BackupError("Can't back up: " + _zip_reason(directory, data, returncode, output))


def _run_zip(cmd, directory):
    """Run zip, showing its output as it arrives, and return its exit code and lines."""
    lines = []
    with sp.Popen(cmd, cwd=directory, stdout=sp.PIPE, stderr=sp.STDOUT,
                  text=True, errors="replace") as proc:
        try:
            for line in proc.stdout:
                lines.append(line.strip())
                print(line, end="", flush=True)
        except BaseException:
            proc.kill()
            raise
    return proc.returncode, lines


def _zip_reason(directory, data, returncode, output):
    """Say why zip failed."""
    if returncode == 12:  # zip's "nothing to do"
        missing = [
            target for target in data["targets"]
            if not glob.glob(os.path.join(glob.escape(directory), target))
        ]
        if missing:
            return "nothing to back up, these don't exist in {}: {}".format(
                directory, ", ".join(missing))
        return "nothing to back up, every target is excluded"
    errors = [line for line in output if "error:" in line]
    if errors:
        return "; ".join(errors)
    # Unreadable files are only reported as warnings, followed by statistics.
    warnings = [
        line.split("zip warning:", 1)[1].strip()
        for line in output if "zip warning:" in line
    ]
    return (_unreadable_reason(warnings) or "; ".join(warnings)
            or "zip exited with code {}".format(returncode))


def _unreadable_reason(warnings):
    """Name the first file zip couldn't open, or return "" if there was none."""
    prefix = "could not open for reading: "
    unreadable = [index for index, text in enumerate(warnings) if text.startswith(prefix)]
    if not unreadable:
        return ""
    first = unreadable[0]
    reason = "zip couldn't read " + warnings[first][len(prefix):]
    if first:  # zip prints the system's reason on the line before
        reason += " ({})".format(warnings[first - 1])
    if len(unreadable) > 1:
        reason += " and {} more".format(len(unreadable) - 1)
    return reason


def checkdatavalue(data, key, *value):
    """Validate backup-related values before they are stored in server data."""
    if key[0] == "profiles":
        if not key[1].isidentifier():
            raise BackupError("Invalid backup profile name")
        if len(key) == 2:
            if value == ("DELETE",):
                return "DELETE"
        if len(key) != 3:
            raise BackupError(
                "Must specify what profile and key within the profile to set"
            )
        if key[2] in ("targets", "exclusions"):
            if len(value) == 1 and value == ("DELETE",):
                return "DELETE"
            else:
                return list(value)
        elif key[2] in ("replace_targets", "replace_exclusions"):
            if len(value) != 1:
                raise BackupError("key only takes one value")
            if value[0].lower() in ("t", "y", "true", "yes", "on"):
                return True
            elif value[0].lower() in ("f", "n", "false", "no", "off"):
                return False
            else:
                raise BackupError("Invalid value for key. Only boolean values allowed")
        elif key[2] == "base":
            if len(value) != 1:
                raise BackupError("key only takes one value")
            if value == ("DELETE",):
                return "DELETE"
            if value[0] not in data["profiles"]:
                raise BackupError("Profile base must be a valid profile")
            return value[0]
        elif key[2] == "lifetime":
            if len(value) != 2:
                raise BackupError("lifetime must have two values")
            amount, unit = value
            try:
                amount = int(amount)
            except ValueError:
                raise BackupError("The first value must be an integer")
            if unit.lower() not in ("year", "month", "week", "day"):
                raise BackupError(
                    "The second value must be a valid time unit: 'year', 'month', 'week' or 'day'"
                )
            return [amount, unit]
        else:
            raise BackupError("Unknown key")
    elif key[0] == "schedule":
        if len(key) != 2:
            raise BackupError("Must specify an entry in the schedule to set")
        if value == ("DELETE",):
            return "DELETE"
        if len(value) != 3:
            raise BackupError("A schedule entry must have three values")
        profile, amount, unit = value
        if profile not in data["profiles"]:
            raise BackupError("The first value must be a valid profile")
        try:
            amount = int(amount)
        except ValueError:
            raise BackupError("The second value must be an integer")
        if unit.lower() not in ("year", "month", "week", "day"):
            raise BackupError(
                "The third value must be a valid time unit: 'year', 'month', 'week' or 'day'"
            )
        return [profile, amount, unit]
    else:
        raise BackupError("Invalid key")


def list_backups(dir):
    """Return a sorted list of (tag, datetime, filename) for all backups in *dir*."""
    result = []
    backup_dir = os.path.join(dir, BACKUPDIR)
    if not os.path.isdir(backup_dir):
        return result
    for f in os.listdir(backup_dir):
        if not f.endswith(".zip") or f.startswith("."):
            continue
        try:
            tag, timestamp_str = f[:-4].split(" ", 1)
            timestamp = datetime.datetime.strptime(timestamp_str, TIMESTAMPFORMAT)
        except ValueError:
            continue
        result.append((tag, timestamp, f))
    result.sort(key=lambda x: x[1])
    return result


def restore(dir, filename):
    """Restore the backup archive *filename* (basename only) into *dir*.

    Raises BackupError if the file does not exist or extraction fails.
    """
    backup_dir = os.path.join(dir, BACKUPDIR)
    filepath = os.path.join(backup_dir, filename)
    if not os.path.isfile(filepath):
        raise BackupError("Backup file not found: " + filename)
    _check_restore_paths(dir, filepath)
    result = sp.run(["unzip", "-o", filepath, "-d", dir], check=False)
    if result.returncode != 0:
        raise BackupError("Failed to restore backup: " + filename)


def _check_restore_paths(directory, filepath):
    """Refuse a restore that could write outside *directory*.

    The server folder is writable by the game process, which may run in a
    container. A symlink it planted, or one stored in the archive, must not let
    the host-side extractor write elsewhere. Stop the server before restoring:
    this check cannot stop a process that keeps changing the folder meanwhile.
    """
    try:
        with zipfile.ZipFile(filepath) as archive:
            members = archive.infolist()
    except (OSError, zipfile.BadZipFile) as exc:
        raise BackupError("Backup is not a readable zip archive") from exc
    archived_links = set()
    names = []
    for member in members:
        name = member.filename
        parts = [part for part in name.replace("\\", "/").split("/") if part]
        if (not parts or name.startswith(("/", "\\")) or os.path.isabs(name)
                or ".." in parts or ":" in parts[0]):
            raise BackupError("Backup entry leaves the server folder: {!r}".format(name))
        if stat.S_ISLNK(member.external_attr >> 16):
            archived_links.add(tuple(parts))
        names.append(parts)
    for parts in names:
        for depth in range(1, len(parts)):
            if tuple(parts[:depth]) in archived_links:
                raise BackupError("Backup entry is inside an archived symlink: {}".format("/".join(parts)))
        current = directory
        for index, part in enumerate(parts):
            current = os.path.join(current, part)
            replaces_link = index == len(parts) - 1 and tuple(parts) in archived_links
            if os.path.islink(current) and not replaces_link:
                raise BackupError(
                    "Refusing to restore through an existing symlink: {}".format(current)
                )
            if not os.path.lexists(current):
                break
