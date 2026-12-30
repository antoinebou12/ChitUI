"""ChitUI remembers its printers: after a restart, while they are off, and when their addresses change."""
import json
import time
from datetime import datetime, timedelta, timezone

import pytest
import requests
from flask import Flask

from app import known_printers, routes, transfer
from mock_printer import RUN, WORKER, MockPrinter

A, B = "00000000000000aa", "00000000000000bb"


def address(number):
    return f"127.{RUN}.{number}.{WORKER}"


class Api:
    """ChitUI, as a program sees it."""

    def __init__(self, url):
        self.url, self.session = url, requests.Session()
        self.session.post(f"{url}/auth/login", data={"username": "admin", "password": "test-password"})

    def __call__(self, path, **data):
        reply = self.session.post(self.url + path, json=data) if data else self.session.get(self.url + path)
        assert reply.ok, reply.text
        return reply.json()["data"]

    def add(self, ip, name="Mine"):
        return self("/api/printer/add", ip=ip, name=name)["printer_id"]

    def remove(self, *ids):
        for pid in ids:
            self.session.post(f"{self.url}/api/printer/{pid}/remove")

    def ready(self):
        """{ID: address} of the printers that are connected and have said what they are doing."""
        return {pid: p["ip"] for pid, p in self("/api/printer/list").items() if (p["status"], p["machine_status"]) == ("connected", "IDLE")}

    def wait_for(self, printers, patience=40):
        deadline = time.time() + patience
        while (now := self.ready()) != printers:
            assert time.time() < deadline, f"{now} instead of {printers}: {self('/api/printer/list')}"
            time.sleep(0.2)


@pytest.fixture
def pretend():
    """Makes pretend printers and switches them off in the end."""
    made = []

    def make(board, number, name):
        made.append(MockPrinter(host=address(number), board=board, name=name).start())
        return made[-1]

    yield make
    for printer in made:
        printer.stop()


def test_a_restart_forgets_nothing(start_chitui, tmp_path, pretend):
    printer = pretend(A, 2, "Workshop")
    with start_chitui(tmp_path) as url:
        api = Api(url)
        assert api.add(address(2)) == A
        api.wait_for({A: address(2)})
        # Somebody else's morning: a time zone that this computer is not in.
        there = (datetime.now(timezone.utc) + timedelta(hours=1)).astimezone(timezone(timedelta(hours=5, minutes=45)))
        api("/api/jobs", printer_id=A, filename="/local/later.goo", datetime=there.isoformat())
        api("/api/jobs", printer_id=A, filename="/local/missed.goo", datetime=(datetime.now() + timedelta(seconds=4)).isoformat())
        due = time.time() + 4
    printer.stop()
    time.sleep(max(0, due + 2 - time.time()))

    with start_chitui(tmp_path) as url:  # the printer is off
        api = Api(url)
        [known] = api("/api/printer/list").values()
        assert (known["id"], known["name"], known["model"], known["status"]) == (A, "Workshop", "Saturn 4 Ultra", "disconnected")
        later = next(job for job in api("/api/jobs") if job["file_name"] == "/local/later.goo")
        assert datetime.fromisoformat(later["scheduled"]) == there.astimezone().replace(tzinfo=None)
        printer.start()
        api.wait_for({A: address(2)})
        # Nobody expects a print that was due while ChitUI was off to start now: the plate may not be clear.
        time.sleep(1.5)
        assert printer.started == [] and not any(command == 128 for command, _ in printer.commands)
        api.remove(A)

    with start_chitui(tmp_path) as url:
        assert Api(url)("/api/printer/list") == {}


def test_a_printer_added_while_it_is_off(server, pretend):
    """It cannot say its ID yet, and it ignores everything that is sent to another one."""
    api = Api(server[0])
    before = api.ready()
    added = api.add(address(3), "Not on yet")
    try:
        assert added not in api.ready()
        pretend(A, 3, "Now on")
        api.wait_for({**before, A: address(3)})
        assert added not in api("/api/printer/list")
    finally:
        api.remove(added, A)


def test_printers_that_swapped_addresses(server, pretend):
    api = Api(server[0])
    before = api.ready()
    first, second = pretend(A, 4, "First"), pretend(B, 5, "Second")
    try:
        api.add(address(4))
        api.add(address(5))
        api.wait_for({**before, A: address(4), B: address(5)})
        for printer in (first, second):
            printer.stop()
        api.wait_for(before)
        pretend(A, 5, "First")
        pretend(B, 4, "Second")
        api.wait_for({**before, A: address(5), B: address(4)})
        saved = json.loads((server[1] / "data" / "printers.json").read_text("utf-8"))
        assert (saved[A]["ip"], saved[B]["ip"]) == (address(5), address(4))
    finally:
        api.remove(A, B)


def test_the_page_says_that_a_printer_is_off(page, server, pretend, shot):
    from playwright.sync_api import expect
    api = Api(server[0])
    printer = pretend(A, 6, "Attic")
    try:
        api.add(address(6))
        api.wait_for({**api.ready(), A: address(6)})
        page.goto("/")
        page.locator(f"[data-printer-id='{A}']").click()
        head = page.locator("#head")
        expect(head).to_contain_text("Ready")
        printer.stop(politely=True)
        expect(head).to_contain_text("ChitUI connects by itself as soon as it is on")
        expect(page.locator("#files")).to_contain_text("They appear here when the printer is on")
        expect(page.locator("#uploadFile")).to_have_count(0)
        shot(page, "15-printer-off")
        printer.files["new.goo"] = b"x"
        printer.start()
        expect(head).not_to_contain_text("ChitUI connects by itself")
        expect(page.locator("#files")).to_contain_text("new.goo")
        expect(page.get_by_text("Upload a sliced file")).to_be_visible()
    finally:
        api.remove(A)


@pytest.mark.parametrize("content", ["", "[1, 2]", '{"x": 1}', '{"x": {"name": "no address"}}'])
def test_a_damaged_file_does_not_stop_chitui(tmp_path, monkeypatch, content):
    monkeypatch.setattr(known_printers, "_file", None)
    (tmp_path / "printers.json").write_text(content)
    assert known_printers.recall(tmp_path / "printers.json") == {}


def test_removing_a_printer_while_its_files_are_read(monkeypatch):
    monkeypatch.setitem(routes.printers, "gone", {"name": "Gone"})
    monkeypatch.setattr(routes, "previews_of", lambda pid: None)
    monkeypatch.setattr(routes, "offload", lambda *_: routes.printers.pop("gone") and {})
    with Flask("test").test_request_context("/?folder=/local"):
        reply = routes.file_previews.__wrapped__("gone")
    assert reply.json["data"] == {"files": {}, "shared": False}
    assert transfer._still_there("gone", "/local", "castle.goo") is False
