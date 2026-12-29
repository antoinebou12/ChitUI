"""The program itself. The other tests start the server without main.py, so they would not notice if it did not run."""
import subprocess
import sys
from pathlib import Path

import pytest

MAIN = Path(__file__).parent.parent / "main.py"


def main(folder, *arguments):
    return subprocess.run([sys.executable, str(MAIN), *arguments], cwd=folder, capture_output=True, timeout=120)


@pytest.mark.parametrize("arguments", [[], ["run"], ["db"], ["db", "backup"]])
def test_the_command_line_works_with_the_installed_packages(tmp_path, arguments):
    ended = main(tmp_path, *arguments, "--help")
    assert ended.returncode == 0, ended.stderr.decode("utf-8", "replace")[-1500:]


def test_the_server_starts_without_naming_a_command(tmp_path):
    # A wrong port stops it before it opens anything.
    assert b"main.py run" in main(tmp_path, "--port", "none").stderr
