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


import calendar
import datetime
import fnmatch
import glob
import json
import os
import re
import shutil
import stat
import tempfile
import time
import zipfile
from pathlib import PureWindowsPath

from server.errors import ServerError
from utils.settings import settings
from utils.state_io import make_state_dirs

BACKUPDIR = settings.user.getsection("backup").get("directory", "backup")
# Names never contain ':' (invalid in Windows file names); older backups used it.
DEFAULT_TIMESTAMPFORMAT = "%Y.%m.%d %H-%M-%S.%f"
LEGACY_TIMESTAMPFORMAT = "%Y.%m.%d %H:%M:%S.%f"
TIMESTAMPFORMAT = settings.user.getsection("backup").get(
    "timestamptformat", DEFAULT_TIMESTAMPFORMAT
)
SAFETY_TAG = "pre-restore"
KEEP_SAFETY_COPIES = 3
# Every archive AlphaGSM writes records what it was made from in this member.
MANIFEST = ".alphagsm-manifest.json"
_CHUNK = 1 << 20
_STAGING_PREFIX = ".alphagsm-"
_RESTORE_PREFIX = _STAGING_PREFIX + "restore-"
_DONE_PREFIX = _RESTORE_PREFIX + "done-"  # a finished restore's folder that couldn't be removed
_DONE_MARKER = ".alphagsm-restore-done"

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




def _utcnow():
    """The current UTC time without a time zone, as backup names use."""
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)


def _name_formats():
    """Timestamp formats to try when reading a backup name, newest first."""
    formats = []
    for fmt in (TIMESTAMPFORMAT.replace(":", "-"), TIMESTAMPFORMAT,
                DEFAULT_TIMESTAMPFORMAT, LEGACY_TIMESTAMPFORMAT):
        if fmt not in formats:
            formats.append(fmt)
    return formats


def _parse_name(filename):
    """Return (tag, timestamp) for a backup file name, or None if it isn't one."""
    if not filename.endswith(".zip") or filename.startswith(".") or " " not in filename:
        return None
    tag, stamp = filename[:-4].split(" ", 1)
    for fmt in _name_formats():
        try:
            return tag, datetime.datetime.strptime(stamp, fmt)
        except ValueError:
            continue
    return None


def backup(dir, config, profile=None):  # pylint: disable=redefined-builtin
    """Create a backup archive for a directory using the supplied backup config."""
    now = _utcnow()
    _warn_leftovers(dir)
    backups = {}
    for tag, timestamp, filename in list_backups(dir):
        backups.setdefault(tag, []).append((filename, timestamp))

    if profile is None:
        profile = doschedule(config, now, backups)
    data = getprofiledata(config, profile)
    _write_backup(dir, profile, now, data)

    for tag, files in backups.items():
        if tag not in config.get("profiles", {}):  # e.g. pre-restore copies
            continue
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


def _write_backup(directory, tag, now, data):
    """Write a backup named after *tag* and *now*; return its file name."""
    filename = "{} {}.zip".format(tag, now.strftime(TIMESTAMPFORMAT.replace(":", "-")))
    backup_dir = os.path.join(directory, BACKUPDIR)
    make_state_dirs(backup_dir, 0o755)
    # Keep partial archives hidden and on the same filesystem as publication.
    with tempfile.TemporaryDirectory(prefix=_STAGING_PREFIX + "backup-", dir=backup_dir) as staging:
        temporary = os.path.abspath(os.path.join(staging, "archive.zip"))
        _create_archive(directory, data, temporary, os.path.join(BACKUPDIR, filename))
    return filename


def _require_relative_entries(entries, label):
    """Keep backup paths inside the server folder and refuse option-like values."""
    for entry in entries:
        if not isinstance(entry, str) or not entry or entry.startswith("-"):
            raise BackupError("Backup {} must be relative paths, not options: {!r}".format(label, entry))
        if not _split(entry):
            raise BackupError("Backup {} must stay inside the server folder: {!r}".format(label, entry))


def _create_archive(directory, data, temporary, targetname):
    """Write the profile's files to *temporary* and publish it only when complete."""
    exclusions = list(data.get("exclusions") or [])
    _require_relative_entries(data["targets"], "targets")
    _require_relative_entries(exclusions, "exclusions")
    entries = _archive_entries(directory, data["targets"], exclusions)
    if not entries and not data.get("absent"):
        raise BackupError("Can't back up: " + _nothing_reason(directory, data["targets"]))
    record = {"version": 1, "targets": list(data["targets"]), "exclusions": exclusions,
              "absent": list(data.get("absent") or [])}
    try:
        with zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(MANIFEST, json.dumps(record))
            for path, arcname in entries:
                print("  adding: " + arcname, flush=True)
                _add_entry(archive, path, arcname)
        os.replace(temporary, os.path.join(directory, targetname))
    except OSError as exc:
        raise BackupError("Can't back up: couldn't write the archive ({})".format(
            exc.strerror or exc)) from exc


def _nothing_reason(directory, targets):
    """Say why there was nothing to put in the archive."""
    missing = [target for target in targets if not _expand(directory, target)]
    if missing:
        return "nothing to back up, these don't exist in {}: {}".format(
            directory, ", ".join(missing))
    return "nothing to back up, every target is excluded"


def _unreadable(arcname, exc):
    return BackupError("Can't back up: couldn't read {} ({})".format(
        arcname, exc.strerror or exc))


def _archive_entries(directory, targets, exclusions):
    """Return (path, name in archive) for every file and folder to back up."""
    excluded = list(exclusions) + [_posix(BACKUPDIR) + "/*", _STAGING_PREFIX + "*"]
    seen = set()
    entries = []
    for target in targets:
        for parts in _expand(directory, target):
            for path, arcname in _walk(os.path.join(directory, *parts), "/".join(parts)):
                if arcname in seen or any(
                        fnmatch.fnmatchcase(arcname, pattern) for pattern in excluded):
                    continue
                seen.add(arcname)
                entries.append((path, arcname))
    return entries


def _is_link(path):
    """Recognize symlinks and Windows reparse points, including junctions on Python 3.10."""
    try:
        status = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISLNK(status.st_mode) or bool(
        getattr(status, "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def _walk(path, arcname):
    """Yield a path and, for a real folder, everything under it; links aren't followed."""
    if _is_link(path) and not os.path.islink(path):
        raise BackupError("Can't back up: refusing Windows reparse point " + arcname)
    if os.path.islink(path) or not os.path.isdir(path):
        yield path, arcname
        return
    yield path, arcname + "/"
    try:
        names = sorted(os.listdir(path))
    except OSError as exc:
        raise _unreadable(arcname, exc) from exc
    for name in names:
        yield from _walk(os.path.join(path, name), arcname + "/" + name)


def _zip_info(arcname, status):
    """A ZipInfo carrying the file's mode and modification time."""
    when = time.localtime(status.st_mtime)[:6]
    info = zipfile.ZipInfo(arcname, when if when[0] >= 1980 else (1980, 1, 1, 0, 0, 0))
    info.external_attr = (status.st_mode & 0xFFFF) << 16
    return info


def _add_entry(archive, path, arcname):
    """Add one file, folder or symlink (stored as a link, like zip -y)."""
    try:
        status = os.lstat(path)
    except OSError as exc:
        raise _unreadable(arcname, exc) from exc
    info = _zip_info(arcname, status)
    if stat.S_ISLNK(status.st_mode):
        info.create_system = 3  # Unix, so the link mode is honoured on restore (even from Windows)
        archive.writestr(info, os.readlink(path))
        return
    if stat.S_ISDIR(status.st_mode):
        info.external_attr |= 0x10  # MS-DOS folder flag
        archive.writestr(info, b"")
        return
    if not stat.S_ISREG(status.st_mode):
        print("  skipping {}: not a regular file".format(arcname))
        return
    info.compress_type = zipfile.ZIP_DEFLATED
    info.file_size = status.st_size
    try:
        source = open(path, "rb")  # pylint: disable=consider-using-with
    except OSError as exc:
        raise _unreadable(arcname, exc) from exc
    with source, archive.open(info, "w") as target:
        while True:
            try:
                chunk = source.read(_CHUNK)
            except OSError as exc:
                raise _unreadable(arcname, exc) from exc
            if not chunk:
                break
            target.write(chunk)


def _posix(path):
    return path.replace(os.sep, "/").strip("/")


def _split(name):
    """Split an archive or target path into its parts, or None if it leaves the folder."""
    if name.startswith(("/", "\\")) or PureWindowsPath(name).drive or os.path.isabs(name):
        return None
    parts = [part for part in re.split(r"[\\/]", name) if part not in ("", ".")]
    if ".." in parts or any(":" in part for part in parts):
        return None
    return tuple(parts)


def _expand(directory, target, *, restoring=False):
    """Return the parts of each existing path in *directory* that *target* matches."""
    parts = _split(target)
    if not parts:
        raise BackupError("Backup target {} isn't inside {}".format(target, directory))
    found = [()]
    for part in parts:
        matches = []
        for prefix in found:
            base = os.path.join(directory, *prefix)
            if prefix and _is_link(base):
                if restoring:
                    continue  # _refuse_linked_parents checks the archive's planned paths
                raise BackupError("Can't back up: target {} goes through a link".format(target))
            if not glob.has_magic(part):
                if os.path.lexists(os.path.join(base, part)):
                    matches.append(prefix + (part,))
                continue
            if not os.path.isdir(base):
                continue
            matches.extend(prefix + (name,) for name in sorted(os.listdir(base))
                           if fnmatch.fnmatchcase(name, part))
        found = matches
    return found


def list_backups(dir):  # pylint: disable=redefined-builtin
    """Return a sorted list of (tag, datetime, filename) for all backups in *dir*."""
    result = []
    backup_dir = os.path.join(dir, BACKUPDIR)
    if not os.path.isdir(backup_dir):
        return result
    for filename in os.listdir(backup_dir):
        parsed = _parse_name(filename)
        if parsed:
            result.append(parsed + (filename,))
    result.sort(key=lambda x: x[1])
    return result


def restore(dir, filename, targets=None, prepare=None, exclusions=None):  # pylint: disable=redefined-builtin,too-many-arguments
    """Replace the targets of the backup *filename* in *dir* with its contents.

    *filename* must be a name from ``list_backups``. The archive is checked
    before anything is written, then *prepare* (if given) is called, the current
    targets are saved as a ``pre-restore`` backup, the archive is extracted into a
    hidden folder inside *dir* and each target is swapped in by renaming. Live
    files matching the exclusions are kept. Targets the archive holds nothing for
    are left as they are, unless its record says they didn't exist.

    The targets and exclusions recorded in the archive win; *targets* and
    *exclusions* (the profile's) are used for older archives without a record,
    and without those the deepest folder each top-level entry shares.
    """
    _warn_leftovers(dir)
    if filename not in [entry[2] for entry in list_backups(dir)]:
        raise BackupError("No backup named " + filename)
    try:
        archive = zipfile.ZipFile(os.path.join(dir, BACKUPDIR, filename))
    except (zipfile.BadZipFile, OSError, EOFError, ValueError) as exc:
        raise BackupError("Backup {} is damaged: it isn't a readable zip archive ({})".format(
            filename, exc)) from exc
    with archive:
        members, record = _checked_members(archive, filename, dir)
        if record is not None:
            targets, exclusions = record["targets"], record["exclusions"]
        elif targets is None:
            targets = _deepest_common(members)
        exclusions = list(exclusions or [])
        plan = _plan(dir, targets, members, record["absent"] if record else [])
        if not plan:
            raise BackupError("Backup {} holds nothing to restore".format(filename))
        _refuse_linked_parents(dir, filename, plan)
        if prepare is not None:
            prepare()
        safety_copy = _save_current(dir, filename, plan)
        try:
            staging = tempfile.mkdtemp(prefix=_RESTORE_PREFIX, dir=dir)
        except OSError as exc:
            raise BackupError("Can't restore {}: couldn't make a folder in {} ({})".format(
                filename, dir, exc.strerror or exc)) from exc
        keep = finished = False
        try:
            try:
                _extract(archive, members, os.path.join(staging, "new"), plan)
            except OSError as exc:
                raise BackupError("Can't restore {}: couldn't extract it ({})".format(
                    filename, exc.strerror or exc)) from exc
            _swap(dir, staging, plan, filename, exclusions)
            finished = True
        except BackupError as exc:
            keep = getattr(exc, "keep_staging", False)
            raise
        finally:
            if not keep:
                _discard_staging(staging, finished)
    _prune_safety_copies(dir, safety_copy)


def _discard_staging(staging, finished):
    """Remove a restore's hidden folder, or mark it as not left by an interrupted restore."""
    if _remove_tree(staging):
        return
    head, name = os.path.split(staging)
    done = os.path.join(head, _DONE_PREFIX + name[len(_RESTORE_PREFIX):])
    try:
        os.rename(staging, done)
    except OSError:
        done = staging
        try:
            with open(os.path.join(staging, _DONE_MARKER), "w", encoding="utf-8"):
                pass
        except OSError:
            pass
    print("{}, but couldn't remove {}. You can delete it.".format(
        "Restore finished" if finished else "Restore stopped", done))


def _remove_tree(path):
    """Delete *path*, making read-only folders and files writable if needed; True if it's gone."""
    for attempt in range(2):
        try:
            shutil.rmtree(path)
            return True
        except FileNotFoundError:
            return True
        except OSError:
            if attempt:
                return False
            _make_tree_writable(path)
    return False


def _make_tree_writable(path):
    """Give the owner write access through *path* (clears the read-only attribute on Windows)."""
    def writable(entry, folder):
        try:
            mode = stat.S_IMODE(os.lstat(entry).st_mode)
            os.chmod(entry, mode | stat.S_IRWXU if folder else mode | stat.S_IWUSR | stat.S_IRUSR)
        except OSError:
            pass
    if _is_link(path):
        return
    writable(path, True)
    for current, folders, files in os.walk(path):
        folders[:] = [name for name in folders if not _is_link(os.path.join(current, name))]
        for name in folders:
            writable(os.path.join(current, name), True)
        for name in files:
            if not _is_link(os.path.join(current, name)):
                writable(os.path.join(current, name), False)


def _inside(root, path):
    """True if *path* is *root* or under it; paths on another drive are outside."""
    try:
        return os.path.commonpath([root, path]) == root
    except ValueError:
        return False


def _refuse_linked_parents(root, filename, plan):
    """Refuse plan paths whose live parent folders include a link.

    A link as the path itself is fine: it is replaced, its target left alone.
    """
    real_root = os.path.realpath(root)
    for parts in plan:
        for length in range(1, len(parts)):
            parent = os.path.join(root, *parts[:length])
            if not _is_link(parent):
                continue
            link = "/".join(parts[:length])
            real = os.path.realpath(parent)
            inside = _inside(real_root, real)
            why = "goes through the link " + link if inside else (
                "goes through a link that points outside the server folder")
            raise BackupError(
                "Can't restore {}: {} {}".format(filename, "/".join(parts), why),
                hint="Replace the link {} with a real folder, or remove it, "
                     "and run the restore again.".format(os.path.join(root, link)),
            )


def _warn_leftovers(root):
    """Name staging folders a killed restore left behind."""
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return
    for name in names:
        if not name.startswith(_RESTORE_PREFIX):
            continue
        path = os.path.join(root, name)
        if name.startswith(_DONE_PREFIX) or os.path.exists(os.path.join(path, _DONE_MARKER)):
            print("Note: {} is left over from a finished restore. You can delete it.".format(path))
        else:
            print("Warning: an earlier restore was interrupted and left {}. If files are "
                  "missing, restore the newest pre-restore backup or run that restore again; "
                  "delete the folder once everything looks right.".format(path))


def _prune_safety_copies(root, newest):
    """Keep *newest* and the newest other pre-restore backups, KEEP_SAFETY_COPIES in all."""
    copies = [entry[2] for entry in list_backups(root)
              if entry[0] == SAFETY_TAG and entry[2] != newest]
    for name in copies[:len(copies) - (KEEP_SAFETY_COPIES - 1)]:
        print("Removing old pre-restore backup: " + name)
        try:
            os.remove(os.path.join(root, BACKUPDIR, name))
        except OSError as exc:
            print("Warning: couldn't remove {} ({})".format(name, exc.strerror or exc))


def _deepest_common(members):
    """For each top-level entry, the deepest path all its stored members share."""
    groups = {}
    for _, parts, _ in members:
        shared = groups.setdefault(parts[0], parts)
        length = 0
        while length < min(len(shared), len(parts)) and shared[length] == parts[length]:
            length += 1
        groups[parts[0]] = shared[:length]
    return [glob.escape("/".join(parts)) for parts in groups.values()]


def _read_record(archive, filename):
    """Return the archive's record of its targets, exclusions and absent paths."""
    damaged = BackupError("Backup {} is damaged: its {} can't be read".format(filename, MANIFEST))
    try:
        record = json.loads(archive.read(MANIFEST).decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise damaged from exc
    if not isinstance(record, dict):
        raise damaged
    for key in ("targets", "exclusions", "absent"):
        value = record.setdefault(key, [])
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise damaged
    return record


def _checked_members(archive, filename, root):
    """Read every member to check it, and refuse members that leave *root*."""
    for info in archive.infolist():
        try:
            with archive.open(info) as member:
                while member.read(_CHUNK):
                    pass
        except Exception as exc:  # pylint: disable=broad-except
            raise BackupError("Backup {} is damaged: {} failed its check".format(
                filename, info.filename)) from exc
    unsafe = "Backup {} is unsafe to restore: {} ".format
    members = []
    links = {}
    seen = set()
    record = None
    for info in archive.infolist():
        if info.filename == MANIFEST:
            record = _read_record(archive, filename)
            continue
        parts = _split(info.filename)
        if parts is None:
            raise BackupError(unsafe(filename, info.filename) + "is outside the server folder")
        if not parts:
            continue
        if parts in seen:
            raise BackupError(unsafe(filename, info.filename) + "appears more than once")
        seen.add(parts)
        is_link = info.create_system == 3 and stat.S_ISLNK(info.external_attr >> 16)
        if is_link:
            target = archive.read(info).decode("utf-8", "surrogateescape")
            if not _link_inside(root, parts, target):
                raise BackupError(unsafe(filename, info.filename)
                                  + "links outside the server folder")
            links[parts] = info.filename
        members.append((info, parts, is_link))
    for info, parts, _ in members:
        for length in range(1, len(parts)):
            if parts[:length] in links:
                raise BackupError(unsafe(filename, info.filename)
                                  + "is inside the link " + links[parts[:length]])
    return members, record


def _link_inside(root, parts, target):
    if PureWindowsPath(target).drive:
        return False
    root = os.path.abspath(root)
    resolved = os.path.normpath(os.path.join(root, *parts[:-1], target))
    return _inside(root, resolved)


def _matches(parts, pattern):
    return len(parts) == len(pattern) and all(
        fnmatch.fnmatchcase(part, wanted) for part, wanted in zip(parts, pattern))


def _plan(root, targets, members, absent):
    """Return the paths (as parts) to replace, outermost only.

    *absent* paths didn't exist when the backup was made, so they are removed.
    """
    backup_parts = _split(_posix(BACKUPDIR)) if not os.path.isabs(BACKUPDIR) else None
    plan = set()
    missing = []
    for target in targets:
        pattern = _split(target)
        if not pattern:
            raise BackupError("Can't restore: target {} isn't inside {}".format(target, root))
        stored = {parts[:len(pattern)] for _, parts, _ in members
                  if _matches(parts[:len(pattern)], pattern)}
        if not stored:
            missing.append(target)
            continue
        plan.update(stored, _expand(root, target, restoring=True))
    for path in absent:
        parts = _split(path)
        if not parts:
            raise BackupError("Can't restore: {} isn't inside {}".format(path, root))
        plan.add(parts)
    if missing:
        print("Not in this backup, left as is: " + ", ".join(missing))
    for parts in list(plan):
        if parts[0].startswith(_STAGING_PREFIX) or (
                backup_parts and parts[:len(backup_parts)] == backup_parts):
            plan.discard(parts)
        elif backup_parts and backup_parts[:len(parts)] == parts:
            raise BackupError("Can't restore: target {} holds the backup folder".format(
                "/".join(parts)))
    return sorted(parts for parts in plan
                  if not any(parts[:length] in plan for length in range(1, len(parts))))


def _save_current(root, filename, plan):
    """Back up what the restore is about to replace, recording what didn't exist."""
    current, absent = [], []
    for parts in plan:
        exists = os.path.lexists(os.path.join(root, *parts))
        if exists:
            current.append(glob.escape("/".join(parts)))
        else:
            absent.append("/".join(parts))  # literal paths, not patterns
    try:
        name = _write_backup(root, SAFETY_TAG, _utcnow(),
                             {"targets": current, "absent": absent})
    except BackupError as exc:
        reason = str(exc).replace("Can't back up: ", "", 1)
        raise BackupError("Can't restore {}: couldn't make the pre-restore backup: {}".format(
            filename, reason)) from exc
    print("Made a pre-restore backup of the current files: " + name)
    return name


def _under(parts, plan):
    return any(parts[:len(entry)] == entry for entry in plan)


def _extract(archive, members, new_root, plan):
    """Write the planned members under *new_root*, keeping modes, times and links."""
    folder_modes = []
    for info, parts, is_link in members:
        if not _under(parts, plan):
            continue
        dest = os.path.join(new_root, *parts)
        mode = (info.external_attr >> 16) & 0o7777
        if info.is_dir():
            make_state_dirs(dest, 0o755)
            if mode:
                folder_modes.append((dest, mode))
            continue
        make_state_dirs(os.path.dirname(dest), 0o755)
        if is_link:
            os.symlink(archive.read(info).decode("utf-8", "surrogateescape"), dest)
            continue
        with archive.open(info) as source, open(dest, "wb") as target:
            shutil.copyfileobj(source, target, _CHUNK)
        if mode and os.name != "nt":
            os.chmod(dest, mode)
        stamp = time.mktime(info.date_time + (0, 0, -1))
        os.utime(dest, (stamp, stamp))
    if os.name != "nt":
        for dest, mode in reversed(folder_modes):
            os.chmod(dest, mode)


def _keep_excluded(root, new_root, plan, exclusions, journal):
    """Move live files matching *exclusions* into the restored tree so they survive."""
    if not exclusions:
        return
    pending = [parts for parts in plan if os.path.lexists(os.path.join(root, *parts))]
    while pending:
        parts = pending.pop()
        live = os.path.join(root, *parts)
        new = os.path.join(new_root, *parts)
        name = "/".join(parts)
        folder = os.path.isdir(live) and not _is_link(live)
        names = [name, name + "/"] if folder else [name]
        if any(fnmatch.fnmatchcase(candidate, pattern)
               for candidate in names for pattern in exclusions):
            if os.path.lexists(new):
                raise BackupError("Can't restore: archived entry conflicts with excluded live path " + name)
            make_state_dirs(os.path.dirname(new), 0o755)
            os.rename(live, new)
            journal.append((new, live))
        elif folder:
            if os.path.lexists(new) and (not os.path.isdir(new) or _is_link(new)):
                raise BackupError("Can't restore: archived entry conflicts with live folder "
                                  + name + " while preserving exclusions")
            pending.extend(parts + (child,) for child in os.listdir(live))


def _swap(root, staging, plan, filename, exclusions=()):
    """Move each live path aside and the restored one in; undo all of it on failure.

    If undoing fails, the error has ``keep_staging`` set: the replaced files are
    still in *staging*.
    """
    journal = []
    try:
        _keep_excluded(root, os.path.join(staging, "new"), plan, exclusions, journal)
        for parts in plan:
            live = os.path.join(root, *parts)
            new = os.path.join(staging, "new", *parts)
            if os.path.lexists(live):
                old = os.path.join(staging, "old", *parts)
                make_state_dirs(os.path.dirname(old), 0o700)
                os.rename(live, old)
                journal.append((old, live))
            if os.path.lexists(new):
                make_state_dirs(os.path.dirname(live), 0o755)
                os.rename(new, live)
                journal.append((live, new))
    except BaseException as exc:
        failed = _undo(journal)
        if failed:
            why = str(exc) or type(exc).__name__
            error = BackupError(
                "Can't restore {}: {}".format(filename, why),
                hint="Some replaced files couldn't be put back; they are in " + staging,
            )
            error.keep_staging = True
            raise error from exc
        if not isinstance(exc, OSError):
            raise
        why = exc.strerror or str(exc)
        raise BackupError("Can't restore {}: {}; nothing was changed".format(
            filename, why)) from exc


def _undo(journal):
    """Reverse the renames in *journal*; return True if any could not be reversed."""
    failed = False
    for moved_to, moved_from in reversed(journal):
        try:
            os.rename(moved_to, moved_from)
        except OSError:
            failed = True
    return failed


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
