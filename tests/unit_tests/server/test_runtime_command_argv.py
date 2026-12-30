"""Configured dependency commands keep Windows paths and paths with spaces."""
import pytest

import server.runtime as runtime


def test_windows_paths_keep_their_backslashes():
    command = r"C:\hostedtoolcache\windows\Java_Temurin-Hotspot_jdk\25.0.5\x64\bin\java.exe"
    assert runtime._command_argv(command, windows=True) == [command]


def test_quoted_windows_path_with_arguments():
    argv = runtime._command_argv(r'"C:\Program Files\Java\bin\java.exe" -version', windows=True)
    assert argv == [r"C:\Program Files\Java\bin\java.exe", "-version"]


def test_an_existing_executable_path_with_spaces_is_one_argument(tmp_path):
    java = tmp_path / "my java" / "java"
    java.parent.mkdir()
    java.write_text("")
    assert runtime._command_argv(str(java)) == [str(java)]


@pytest.mark.parametrize("command,expected", [
    ("java", ["java"]),
    ("/usr/bin/java -Xmx1G", ["/usr/bin/java", "-Xmx1G"]),
    (["java", "", "-version"], ["java", "-version"]),
    ("", []),
])
def test_posix_commands_still_split_like_a_shell(command, expected):
    assert runtime._command_argv(command, windows=False) == expected
