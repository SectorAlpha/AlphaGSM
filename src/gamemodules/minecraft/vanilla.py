"""Vanilla Minecraft-specific setup and install helpers."""

import os
import datetime
import json
import subprocess as sp
import re
import time
import urllib.error
import urllib.request

import screen
import downloader
from server import ServerError
import utils.updatefs
from utils.cmdparse.cmdspec import CmdSpec, OptSpec, ArgSpec
from utils.interaction import require_setup_input
from . import custom as cust
from .custom import *

import server.runtime as runtime_module

VERSION_MANIFEST_URL = "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json"
METADATA_TIMEOUT_SECONDS = 30

command_args = command_args.copy()
command_args["setup"] = command_args["setup"].combine(
    CmdSpec(
        options=(
            OptSpec(
                "v",
                ["version"],
                "Version of minecraft to download. Overriden by the url option",
                "version",
                "VERSION",
                str,
            ),
            OptSpec(
                "u",
                ["url"],
                "Url to download minecraft from. See https://minecraft.net/download for latest download.",
                "url",
                "URL",
                str,
            ),
        )
    )
)


def _reason(error):
    """Return the short cause of a failed download."""
    if isinstance(error, urllib.error.URLError) and not isinstance(error, urllib.error.HTTPError):
        return str(error.reason)
    if isinstance(error, downloader.DownloaderError):
        return str(error.args[0])
    return str(error)


def _url_hint(server):
    """Return the next step when the server jar can't be fetched."""
    return "Check your connection, or give another address with: alphagsm {} setup -u URL".format(
        getattr(server, "name", "<server>")
    )


def configure(
    server,
    ask,
    port=None,
    dir=None,
    *,
    eula=None,
    version=None,
    url=None,
    exe_name="minecraft_server.jar",
    download_name="minecraft_server.jar",
    download_data=None
):
    """Collect and store configuration values for a vanilla Minecraft server."""
    allversions = []
    latest = None
    version_urls = {}
    failure = None
    if version is not None or url is None:
        try:
            versionsfile = urllib.request.urlopen(
                VERSION_MANIFEST_URL, timeout=METADATA_TIMEOUT_SECONDS
            )
            versions = json.loads(versionsfile.read().decode("utf-8"))
            latest = versions["latest"]["release"]
            version_urls = {
                v["id"]: v["url"] for v in versions["versions"] if v["type"] in ["release", "snapshot"]
            }
            allversions = [
                v["id"]
                for v in versions["versions"]
                if v["type"] in ["release", "snapshot"]
            ]  # ditch other types as don't have servers
        except Exception as ex:
            failure = "can't get the version list: " + _reason(ex)
            print(
                "Error downloading list of versions: "
                + str(ex)
                + "\nlisting versions and latest version will fail"
            )

        if len(allversions) > 0 and version is None:
            if "version" in server.data:
                version = server.data["version"]
            else:
                version = "latest"
            if ask:
                while True:
                    require_setup_input("Minecraft version")
                    inp = input(
                        'Please specify the version of minecraft to use.\nEnter "latest" for the latest version ('
                        + str(latest)
                        + '), "None" for a custom download url or "list" to get a list of versions\n: ['
                        + str(version)
                        + "] "
                    ).strip()
                    if inp.lower() == "list":
                        print("'" + "', '".join(allversions) + "'")
                        continue
                    elif inp.lower() == "none":
                        version = None
                    elif inp.lower() == "latest":
                        version = latest
                    elif inp != "":
                        version = inp
                    if version is not None and version not in allversions:
                        if input(
                            version
                            + " is not in the list of versions. Use anyway? (y/yes or n/no): "
                        ).strip().lower() not in ("y", "yes"):
                            continue
                    break
            if version == "latest":
                version = latest
    server.data["version"] = version

    if version is not None:
        try:
            versionfile = urllib.request.urlopen(
                version_urls[version], timeout=METADATA_TIMEOUT_SECONDS
            )
            versiondata = json.loads(versionfile.read().decode("utf-8"))
            url = versiondata["downloads"]["server"]["url"]
        except KeyError:
            failure = failure or "version {} isn't in Mojang's list".format(version)
            print(
                "Version "
                + str(version)
                + " was not found in the current Mojang manifest. "
                + "Use --url if you need a custom server download."
            )
        except Exception as ex:
            failure = "can't get version {}: {}".format(version, _reason(ex))
            print(
                "Error downloading version details for "
                + str(version)
                + ": "
                + str(ex)
                + "\nUsing saved or manual URL if available."
            )

    if url is None:
        if "url" in server.data and server.data["url"] is not None:
            url = server.data["url"]
        elif latest in version_urls:
            try:
                versionfile = urllib.request.urlopen(
                    version_urls[latest], timeout=METADATA_TIMEOUT_SECONDS
                )
                versiondata = json.loads(versionfile.read().decode("utf-8"))
                url = versiondata["downloads"]["server"]["url"]
            except Exception as ex:
                failure = "can't get version {}: {}".format(latest, _reason(ex))
                url = None
        if ask:
            require_setup_input("download URL")
            inp = input(
                "Please give the download url for the minecraft server:\n["
                + str(url)
                + "]\n "
            ).strip()
            if inp != "":
                url = inp
    if url is None and failure is not None:
        print("No Minecraft server download found yet ({}); setup looks again before "
              "downloading.".format(failure))
    server.data["url"] = url

    server.data["download_name"] = download_name
    if download_data is not None:
        server.data["download"] = download_data

    return cust.configure(server, ask, port, dir, eula=eula, exe_name=exe_name)


def _fetch_json(url):
    """Fetch and decode one Mojang metadata document."""
    with urllib.request.urlopen(url, timeout=METADATA_TIMEOUT_SECONDS) as response:
        return json.loads(response.read().decode("utf-8"))


def _resolve_download_url(server):
    """Find the server jar address for the saved version (or the latest release).

    configure only looks the address up when Mojang's list is reachable; the download
    needs it, so this looks again and raises a ServerError naming why it can't.
    """
    def fail(reason, cause=None):
        raise ServerError(
            "Can't find a Minecraft server download: " + reason, hint=_url_hint(server)
        ) from cause

    try:
        versions = _fetch_json(VERSION_MANIFEST_URL)
        latest = versions["latest"]["release"]
        version_urls = {
            v["id"]: v["url"] for v in versions["versions"] if v["type"] in ["release", "snapshot"]
        }
    except Exception as ex:  # pylint: disable=broad-exception-caught
        fail("can't get the version list: " + _reason(ex), ex)
    version = server.data.get("version") or latest
    if version not in version_urls:
        fail("version {} isn't in Mojang's list".format(version))
    try:
        url = _fetch_json(version_urls[version])["downloads"]["server"]["url"]
    except Exception as ex:  # pylint: disable=broad-exception-caught
        fail("can't get version {}: {}".format(version, _reason(ex)), ex)
    server.data["version"] = version
    server.data["url"] = url


def install(server, *, eula=False):
    """Download or validate the selected vanilla Minecraft server jar."""
    if server.data.get("url") is None:
        _resolve_download_url(server)
    if not os.path.isdir(server.data["dir"]):
        os.makedirs(server.data["dir"])
    mcjar = os.path.join(server.data["dir"], server.data["exe_name"])
    mcdwl = os.path.join(server.data["dir"], server.data["download_name"])

    # if URL has changed, or the executable does not exist, redownload the server
    if (
        "current_url" not in server.data
        or server.data["current_url"] != server.data["url"]
        or not os.path.isfile(mcjar)
    ):
        download_name, download_extension = os.path.splitext(
            server.data["download_name"]
        )
        decompress = ()
        if download_extension == ".zip":
            decompress = ("zip",)
        try:
            downloadpath = downloader.getpath(
                "url", (server.data["url"], server.data["download_name"]) + decompress
            )
            if decompress == ():
                try:
                    os.remove(mcjar)
                except FileNotFoundError:
                    pass
                os.symlink(os.path.join(downloadpath, server.data["exe_name"]), mcjar)
            else:
                basetagpath = os.path.join(server.data["dir"], ".~basetag")
                try:
                    oldpath = os.readlink(basetagpath)
                except FileNotFoundError:
                    oldpath = "/dev/null/INVALID"
                else:
                    os.remove(basetagpath)
                utils.updatefs.update(
                    oldpath,
                    downloadpath,
                    server.data["dir"],
                    server.data["download"]["linkdir"],
                    server.data["download"]["copy"],
                )
                os.symlink(downloadpath, basetagpath)
        except downloader.DownloaderError as ex:
            raise ServerError(
                "Can't download {}: {}".format(
                    server.data["url"], _reason(ex.__cause__ or ex)
                ),
                hint=_url_hint(server),
            ) from ex
        server.data["current_url"] = server.data["url"]
    else:
        print("Skipping download")
    server.data.save()

    cust.install(server, eula=eula)

def get_runtime_requirements(server):
    java_major = server.data.get("java_major")
    if java_major is None:
        java_major = runtime_module.infer_minecraft_java_major(
            server.data.get("version")
        )
    return runtime_module.build_runtime_requirements(
        server,
        family="java",
        port_definitions=({'key': 'port', 'protocol': 'tcp'},),
        env={
            "ALPHAGSM_JAVA_MAJOR": str(java_major),
            "ALPHAGSM_SERVER_JAR": server.data.get("exe_name", "server.jar"),
        },
        extra={"java": int(java_major)},
    )

def get_container_spec(server):
    requirements = get_runtime_requirements(server)
    return runtime_module.build_container_spec(
        server,
        family="java",
        get_start_command=get_start_command,
        port_definitions=({'key': 'port', 'protocol': 'tcp'},),
        env=requirements.get("env", {}),
        stdin_open=True,
        tty=True,
    )


def status(server, verbose):
    """Report Minecraft server status information."""
    try:
        if verbose:
            server.info(as_json=False, detailed=False)
        else:
            server.query()
    except Exception as exc:
        print("Status check failed: " + str(exc))
