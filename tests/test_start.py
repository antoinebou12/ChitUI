"""The program itself. The other tests start the server without main.py, so they would not notice if it did not run."""
import socket
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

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


def test_printers_are_looked_for_on_every_connected_network(monkeypatch):
    from app import printer_manager
    at = lambda ip, mask, family=socket.AF_INET: SimpleNamespace(family=family, address=ip, netmask=mask)
    adapters = {
        "Ethernet": [at("fe80::1", None, socket.AF_INET6), at("192.168.4.20", "255.255.252.0")],
        "Wi-Fi": [at("10.0.7.5", "255.255.255.0")],
        "Unplugged": [at("169.254.3.4", "255.255.0.0")],
        "Tunnel": [at("10.9.0.2", "255.255.255.255")],
        "Loopback": [at("127.0.0.1", "255.0.0.0")],
    }
    monkeypatch.setattr(printer_manager.psutil, "net_if_addrs", lambda: adapters)
    monkeypatch.setattr(printer_manager.psutil, "net_if_stats",
                        lambda: {name: SimpleNamespace(isup=name != "Unplugged") for name in adapters})
    assert printer_manager.get_interfaces() == [
        {"name": "Ethernet", "ip": "192.168.4.20", "broadcast": "192.168.7.255"},
        {"name": "Wi-Fi", "ip": "10.0.7.5", "broadcast": "10.0.7.255"},
    ]
    adapters.clear()
    assert [found["broadcast"] for found in printer_manager.get_interfaces()] == ["255.255.255.255"]
