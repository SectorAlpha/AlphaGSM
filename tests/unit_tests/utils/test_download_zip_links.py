"""Portable extraction of links in published game releases."""
import os
import stat
from types import SimpleNamespace
import zipfile

import pytest

from utils import download_zip


def write_member(archive, name, payload, kind=stat.S_IFREG, mode=0o644):
    info = zipfile.ZipInfo(name)
    info.create_system = 3
    info.external_attr = (kind | mode) << 16
    archive.writestr(info, payload)


def test_xonotic_dedicated_entrypoint_and_framework_links_materialize_on_retry(tmp_path):
    bundle = tmp_path / "game.zip"
    framework = "Xonotic/Xonotic.app/Contents/Frameworks/SDL2.framework/"
    with zipfile.ZipFile(bundle, "w") as archive:
        write_member(archive, "Xonotic/xonotic-linux-dedicated.sh", b"xonotic-linux-sdl.sh", stat.S_IFLNK)
        write_member(archive, framework + "Headers", b"Versions/Current/Headers", stat.S_IFLNK)
        write_member(archive, framework + "Versions/Current", b"A", stat.S_IFLNK)
        write_member(archive, framework + "Versions/A/Headers/SDL.h", b"header")
        write_member(archive, "Xonotic/xonotic-linux-sdl.sh", b"launcher", mode=0o755)
    for _ in range(2):
        download_zip.extract_release_zip(bundle, tmp_path)
        launcher = tmp_path / "Xonotic/xonotic-linux-dedicated.sh"
        assert launcher.is_file() and not launcher.is_symlink()
        assert launcher.read_bytes() == b"launcher"
        if os.name != "nt":
            assert launcher.stat().st_mode & stat.S_IXUSR
        for alias in ("Headers", "Versions/Current/Headers"):
            assert (tmp_path / framework / alias / "SDL.h").read_bytes() == b"header"
            assert not (tmp_path / framework / alias).is_symlink()
        launcher.write_bytes(b"stale")


@pytest.mark.parametrize("target", ["missing", "../outside", "/absolute", "loop", "tree"])
def test_invalid_link_graph_is_rejected_before_cached_files_change(tmp_path, target):
    with zipfile.ZipFile(tmp_path / "game.zip", "w") as archive:
        write_member(archive, "cached", b"new")
        if target == "tree":
            write_member(archive, "tree/alias", b".", stat.S_IFLNK)
        else:
            write_member(archive, "loop", target.encode(), stat.S_IFLNK)
    cached = tmp_path / "cached"
    cached.write_bytes(b"original")
    with pytest.raises(download_zip.DownloaderError):
        download_zip.extract_release_zip(tmp_path / "game.zip", tmp_path)
    assert cached.read_bytes() == b"original"


@pytest.mark.parametrize("budget", ["disk", "size", "entries"])
def test_materialized_aliases_count_toward_extraction_limits(tmp_path, monkeypatch, budget):
    bundle = tmp_path / "game.zip"
    with zipfile.ZipFile(bundle, "w") as archive:
        write_member(archive, "dir/file", b"x" * 100)
        write_member(archive, "alias", b"dir", stat.S_IFLNK)
    if budget == "disk":
        monkeypatch.setattr(download_zip.shutil, "disk_usage", lambda _: SimpleNamespace(free=150))
    elif budget == "size":
        monkeypatch.setattr(download_zip, "_MAX_SIZE", 150)
    else:
        monkeypatch.setattr(download_zip, "_MAX_ENTRIES", 3)
    with pytest.raises(download_zip.DownloaderError):
        download_zip.extract_release_zip(bundle, tmp_path)
    assert {p.name for p in tmp_path.iterdir()} == {"game.zip"}


def test_external_cache_content_cannot_be_an_archive_link_target(tmp_path):
    (tmp_path / "other").write_bytes(b"belongs to an earlier download")
    with zipfile.ZipFile(tmp_path / "game.zip", "w") as archive:
        write_member(archive, "alias", b"other", stat.S_IFLNK)
    with pytest.raises(download_zip.DownloaderError, match="target is missing"):
        download_zip.extract_release_zip(tmp_path / "game.zip", tmp_path)
    assert not (tmp_path / "alias").exists()


@pytest.mark.parametrize("name", ["./server.cfg", "././server.cfg", "config/./server.cfg"])
def test_current_directory_components_extract_normally(tmp_path, name):
    with zipfile.ZipFile(tmp_path / "game.zip", "w") as archive:
        write_member(archive, "./", b"", stat.S_IFDIR)
        write_member(archive, name, b"configuration")
    download_zip.extract_release_zip(tmp_path / "game.zip", tmp_path)
    assert (tmp_path / name).read_bytes() == b"configuration"


@pytest.mark.parametrize("second", ["server.cfg", "././server.cfg", "SERVER.cfg"])
def test_normalized_current_directory_paths_still_reject_collisions(tmp_path, second):
    with zipfile.ZipFile(tmp_path / "game.zip", "w") as archive:
        write_member(archive, "./server.cfg", b"one")
        write_member(archive, second, b"two")
    with pytest.raises(download_zip.DownloaderError):
        download_zip.extract_release_zip(tmp_path / "game.zip", tmp_path)
    assert not (tmp_path / "server.cfg").exists()
