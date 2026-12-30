"""The program itself. The other tests start the server without main.py, so they would not notice if it did not run."""
import gzip
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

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


def test_messages_from_other_threads_arrive_at_once():
    """Printers and uploads report from their own threads. On Linux, nobody saw it until the next request came in."""
    import socketio
    from flask import Flask
    from app.live import LiveSocketIO
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    app, live = Flask("messages"), LiveSocketIO()

    def serve():
        live.init_app(app, async_mode="gevent")
        live.run(app, host="127.0.0.1", port=port)

    threading.Thread(target=serve, daemon=True).start()
    arrived = []
    page = socketio.Client()
    page.on("upload", lambda message: arrived.append(message["progress"]))
    for attempt in range(50):
        with socket.socket() as probe:
            if probe.connect_ex(("127.0.0.1", port)) == 0:
                break
        time.sleep(0.1)
    page.connect(f"http://127.0.0.1:{port}", transports=["websocket"])
    message = {}
    for progress in range(5):
        time.sleep(0.5)  # long enough for the server to doze off
        message["progress"] = progress
        live.emit("upload", message)
    message["progress"] = "changed later"
    for _ in range(150):  # less than the 25 seconds after which the page itself would wake the server
        if len(arrived) == 5:
            break
        time.sleep(0.1)
    in_time = list(arrived)
    page.disconnect()
    assert in_time == [0, 1, 2, 3, 4]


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


@pytest.fixture
def accounts(tmp_path, monkeypatch):
    """A ChitUI folder with one account, seen from another folder. Returns a function that reads or changes its name."""
    from app.database import db_config
    monkeypatch.setattr(db_config, "ROOT", tmp_path / "chitui")
    monkeypatch.delenv("DATABASE_URI", raising=False)
    (tmp_path / "elsewhere").mkdir()
    monkeypatch.chdir(tmp_path / "elsewhere")
    file = tmp_path / "chitui" / "instance" / "chitui.db"
    file.parent.mkdir(parents=True)

    def name(new=None):
        with sqlite3.connect(file) as database:
            database.execute("CREATE TABLE IF NOT EXISTS user (name)")
            if new:
                database.execute("DELETE FROM user")
                database.execute("INSERT INTO user VALUES (?)", (new,))
            found = database.execute("SELECT name FROM user").fetchall()
        database.close()
        return found[0][0]

    name("before")
    return name


def test_backups_hold_the_accounts(accounts):
    """They used to be copies of an empty file in the folder ChitUI was started from."""
    from app.database.db_backup import DatabaseBackup
    backups = DatabaseBackup({"backup_folder": "backups"})
    made = backups.create_backup()
    accounts("after")
    assert backups.restore_backup(made["id"])
    assert accounts() == "before"
    assert not Path("chitui.db").exists()


def test_an_empty_backup_deletes_nothing(accounts):
    from app.database.db_backup import DatabaseBackup
    backups = DatabaseBackup({"backup_folder": "backups"})
    made = backups.create_backup()
    with gzip.open(Path("backups") / made["filename"], "wb"):
        pass
    assert not backups.restore_backup(made["id"])
    assert accounts() == "before"


def test_docker_keeps_what_chitui_remembers():
    [service] = yaml.safe_load((MAIN.parent / "docker-compose.yml").read_text("utf-8"))["services"].values()
    kept = {volume.split(":")[1] for volume in service["volumes"]}
    assert {"/app/instance", "/app/data", "/app/backups"} <= kept


def test_a_reply_counts_once_it_is_stored(monkeypatch):
    """ChitUI said the past prints had arrived before it kept them, so a busy computer could hand out the old ones."""
    from app import printer_manager, socketio, transfer
    monkeypatch.setattr(socketio, "emit", lambda *_, **__: None)  # there is no server here
    printer = {"name": "Test", "ip": "127.0.0.1", "history": [], "files": {}}
    monkeypatch.setitem(printer_manager.printers, "test", printer)
    already_said, asked = [], time.time()
    monkeypatch.setattr(transfer, "on_printer", lambda *_: already_said.append("acks" in printer))  # called while storing
    printer_manager._on_response("test", {"Data": {"Cmd": printer_manager.CMD["TASK_DETAILS"], "Data": {
        "Ack": 0, "HistoryDetailList": [{"TaskName": "/local/castle.goo", "BeginTime": 1, "EndTime": 2, "TaskStatus": 1}]}}})
    assert already_said and not any(already_said)
    assert printer_manager.answer_to("test", "TASK_DETAILS", asked) and printer["history"][0]["name"] == "castle.goo"
