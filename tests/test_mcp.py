"""
The MCP server, used the way an AI assistant uses it: started as a program, spoken to over stdio.

It has its own environment, because FastMCP needs newer packages than ChitUI. These tests start it
with uv, or with the Python named in CHITUI_MCP_PYTHON.
"""
import base64
import io
import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest
import requests
from PIL import Image
from playwright.sync_api import expect
from test_printers import commands

from mock_printer import BOARD

SERVER = Path(__file__).parent.parent / "chitui_mcp.py"
PYTHON = os.environ.get("CHITUI_MCP_PYTHON")
COMMAND = [PYTHON, str(SERVER)] if PYTHON else ["uv", "run", "--script", str(SERVER)]
pytestmark = pytest.mark.skipif(not (PYTHON or shutil.which("uv")), reason="the MCP server is started with uv")

OLD, NEW = "2025-11-25", "2026-07-28"  # since NEW, servers no longer send requests to the client


class ToolFailed(Exception):
    pass


class Assistant:
    """As much of MCP as an assistant needs: JSON-RPC, one message per line."""

    def __init__(self, address, key, protocol=OLD, can_ask=True, patience=60):
        self.protocol, self.can_ask, self._id, self._greeted = protocol, can_ask, 0, protocol == NEW
        self.forget()
        self.process = subprocess.Popen(
            COMMAND, stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding="utf-8",
            env={**os.environ, "CHITUI_URL": address, "CHITUI_KEY": key, "CHITUI_PATIENCE": str(patience)})
        self.inbox = queue.Queue()
        threading.Thread(target=lambda: [self.inbox.put(json.loads(line)) for line in self.process.stdout], daemon=True).start()

    def forget(self):
        self.agrees, self.questions, self.progress = True, [], []

    def close(self):
        self.process.stdin.close()
        self.process.wait(20)

    @property
    def _capabilities(self):
        return {"elicitation": {"form": {}}} if self.can_ask else {}

    def _send(self, **message):
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        self.process.stdin.flush()

    def _answer(self, question):
        self.questions.append(question["message"])
        return {"action": "accept", "content": {"value": True}} if self.agrees else {"action": "decline"}

    def request(self, method, **params):
        if not self._greeted:
            self._greeted = True
            self.request("initialize", protocolVersion=OLD, capabilities=self._capabilities,
                         clientInfo={"name": "test", "version": "1"})
            self._send(method="notifications/initialized")
        self._id += 1
        meta = {"progressToken": self._id}
        if self.protocol == NEW:
            prefix = "io.modelcontextprotocol/"
            meta |= {f"{prefix}protocolVersion": NEW, f"{prefix}clientInfo": {"name": "test", "version": "1"},
                     f"{prefix}clientCapabilities": self._capabilities}
        self._send(id=self._id, method=method, params={**params, "_meta": meta})
        while True:
            message = self.inbox.get(timeout=90)
            if message.get("method") == "elicitation/create":
                self._send(id=message["id"], result=self._answer(message["params"]))
            elif message.get("method") == "notifications/progress":
                self.progress.append(message["params"].get("message"))
            elif message.get("id") == self._id:
                assert "error" not in message, message
                return message["result"]

    def use(self, tool, **arguments):
        """The tool's data, or its picture."""
        result = self.request("tools/call", name=tool, arguments=arguments)
        if result.get("resultType") == "input_required":
            answers = {k: self._answer(q["params"]) for k, q in result["inputRequests"].items()}
            again = {"requestState": result["requestState"]} if result.get("requestState") else {}
            result = self.request("tools/call", name=tool, arguments=arguments, inputResponses=answers, **again)
        first = result["content"][0] if result["content"] else {}
        if result.get("isError"):
            raise ToolFailed(first["text"])
        if first.get("type") == "image":
            return Image.open(io.BytesIO(base64.b64decode(first["data"]))).convert("RGB")
        data = result.get("structuredContent")
        if data is None:
            return first.get("text")
        return data["result"] if set(data) == {"result"} else data


@pytest.fixture(scope="module")
def key(server, signed_in):
    """An access key, taken from the page that makes it."""
    page = requests.post(f"{server[0]}/auth/account/key", data={"action": "create"},
                         cookies={c["name"]: c["value"] for c in signed_in}).text
    return re.search(r"chitui_[\w-]{43}", page)[0]


@pytest.fixture(scope="module")
def assistants(server, key):
    """One server of each kind, all started at once: loading FastMCP takes seconds."""
    kinds = {
        OLD: Assistant(server[0], key), NEW: Assistant(server[0], key, protocol=NEW),
        "cannot ask": Assistant(server[0], key, can_ask=False), "impatient": Assistant(server[0], key, patience=0.5),
        "wrong key": Assistant(server[0], "chitui_wrong"), "no ChitUI": Assistant("http://127.0.0.1:9", key),
    }
    yield kinds
    for one in kinds.values():
        one.close()


@pytest.fixture
def assistant(assistants):
    def get(kind=OLD):
        assistants[kind].forget()
        return assistants[kind]
    return get


@pytest.fixture
def online(server, key, printer):
    """The mock printer, added and idle."""
    api = {"headers": {"Authorization": f"Bearer {key}"}}
    printer.reset()
    if BOARD not in (requests.get(f"{server[0]}/api/printer/list", **api).json().get("data") or {}):
        assert requests.post(f"{server[0]}/api/printer/add", json={"ip": "127.0.0.1", "name": "Test Saturn"}, **api).ok
    for _ in range(100):
        printer.broadcast_status()
        now = requests.get(f"{server[0]}/api/printer/{BOARD}", **api).json()["data"]
        if (now["status"], now["machine_status"], bool(now.get("resolution"))) == ("connected", "IDLE", True):
            return printer
        time.sleep(0.1)
    pytest.fail(f"The mock printer did not come online: {now}")


# ── Tools ───────────────────────────────────────────────────

def test_what_is_wrong_is_explained(assistant):
    with pytest.raises(ToolFailed, match="did not accept the access key"):
        assistant("wrong key").use("list_printers")
    with pytest.raises(ToolFailed, match="does not answer at http://127.0.0.1:9"):
        assistant("no ChitUI").use("list_models")


def test_tools_say_what_they_do(assistant):
    tools = {t["name"]: t for t in assistant().request("tools/list")["tools"]}
    assert len(tools) == 19
    assert all(len(t["description"]) > 20 and "readOnlyHint" in t["annotations"] for t in tools.values())
    assert {n for n, t in tools.items() if t["annotations"].get("destructiveHint")} == {"start_print", "stop_print"}


@pytest.mark.parametrize("protocol", [OLD, NEW])
def test_from_file_to_print(assistant, online, files, protocol):
    me = assistant(protocol)
    model = me.use("add_model_file", path=str(files / "pawn.stl"))
    assert model["size_mm"] == [24, 24, 38.5]
    assert "steep overhang" in model["problems"][0]

    model = me.use("prepare_model", model=model["id"], height_mm=30, supports=True)
    assert model["has_supports"] and "problems" not in model
    # The printer model follows from the connected printer's screen.
    sliced = me.use("slice_model", model=model["id"], layer_height_mm=0.1, exposure_s=2.2, copies=2)["sliced"]
    assert (sliced["for"], sliced["copies"], sliced["exposure_s"]) == ("Elegoo Saturn 4 Ultra 12K", 2, 2.2)
    assert "Slicing" in me.progress

    layer = me.use("look_at_layer", model=model["id"], layer=100)
    assert layer.getextrema()[2] == (0, 255)
    assert me.use("look_at_model", model=model["id"]).width > 100

    file = me.use("send_to_printer", model=model["id"])["file"]
    assert file in online.files
    listed = next(f for f in me.use("list_files") if f["file"] == file)
    assert listed["layers"] == sliced["layers"]

    before = len(commands(online, 128))
    me.agrees = False
    with pytest.raises(ToolFailed, match="did not agree"):
        me.use("start_print", file=file)
    assert len(commands(online, 128)) == before
    me.agrees = True
    assert "is printing" in me.use("start_print", file=file)
    assert commands(online, 128)[before:] == [{"Filename": f"/local/{file}", "StartLayer": 0}]
    assert me.questions == [f"Print {file} on Test Saturn?"] * 2

    online.print_layer(40, 100)
    for _ in range(50):
        now = me.use("list_printers")[0]
        if now.get("print", {}).get("layer") == 40:
            break
    assert now["state"] == "printing" and now["print"]["percent"] == 40 and now["print"]["minutes_left"] == 8

    me.use("pause_print")
    me.use("resume_print")
    me.use("stop_print")
    assert [len(commands(online, c)) > 0 for c in (129, 131, 130)] == [True] * 3
    assert "cannot be continued" in me.questions[-1]


def test_apps_that_cannot_ask_do_not_start_prints(assistant, online):
    before = len(commands(online, 128))
    with pytest.raises(ToolFailed, match="only the user can do this"):
        assistant("cannot ask").use("start_print", file="x.goo")
    assert len(commands(online, 128)) == before


def test_turning_keeps_the_scale(assistant, files):
    me = assistant()
    model = me.use("add_model_file", path=str(files / "pawn.stl"))
    assert me.use("prepare_model", model=model["id"], turn=[90, 0, 0])["size_mm"] == pytest.approx([24, 38.5, 24], abs=0.1)
    assert me.use("prepare_model", model=model["id"], height_mm=48)["size_mm"] == pytest.approx([48, 77, 48], abs=0.1)


def test_long_work_is_handed_back(assistant, files):
    me = assistant("impatient")
    waiting = me.use("make_model_from_picture", path=str(files / "coin.png"), name="Coin figure")
    assert waiting["still_working"]
    while "still_working" in waiting:
        waiting = me.use("check_on", job=waiting["job"])
    assert waiting["name"] == "Coin figure" and waiting["size_mm"][2] == 60


def test_relief_from_a_picture(assistant, files):
    model = assistant().use("make_model_from_picture", path=str(files / "coin.png"), kind="relief", size_mm=40, depth_mm=2)
    assert model["size_mm"][0] == pytest.approx(40, abs=0.1) and model["from"] == "a picture"


def test_search_and_import(assistant):
    me = assistant()
    found = me.use("search_models", query="mammoth")
    hit = found["results"][0]
    model = me.use("import_model", site="smithsonian", **hit)
    assert (model["licence"], model["creator"]) == ("CC0", "Smithsonian Institution")
    page = me.use("search_models", query="chess knight", site="printables")
    assert page["search_page"].startswith("https://www.printables.com/") and "only be searched on its own page" in page["note"]


def test_only_models_and_pictures_are_read(assistant, tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("private")
    me = assistant()
    for tool in ("add_model_file", "make_model_from_picture"):
        with pytest.raises(ToolFailed, match="Use one of these file types"):
            me.use(tool, path=str(secret))


def test_watching_a_printer(assistant, online):
    me = assistant()
    online.history = {"a": {"TaskName": "/local/castle.goo", "BeginTime": 1790100000, "EndTime": 1790101800, "TaskStatus": 2,
                            "AlreadyPrintLayer": 120, "CurrentLayerTalVolume": 9.2, "ErrorStatusReason": 3}}
    past = me.use("past_prints", printer="test saturn")
    assert (past[0]["result"], past[0]["minutes"], past[0]["resin_ml"]) == ("failed", 30, 9.2)
    assert "resin" in past[0]["reason"]
    assert me.use("list_files", storage="usb")[0]["file"] == "from_stick.goo"
    with pytest.raises(ToolFailed, match="Choose a printer: Test Saturn"):
        me.use("list_files", printer="Mars")
    if shutil.which("ffmpeg"):
        assert me.use("look_at_camera").size == (640, 400)


# ── Signing in ──────────────────────────────────────────────

# Last, because making a new key ends the one used above.
def test_connecting_from_the_account_page(page, base_url, shot):
    page.goto("/auth/account")
    page.get_by_role("button", name=re.compile("access key")).click()
    command = page.locator("#claudeCode").inner_text()
    shot(page, "10-connect-an-assistant")
    assert SERVER.as_posix() in command and f"CHITUI_URL={base_url}" in command
    settings = json.loads(page.locator("#otherApps").inner_text())["mcpServers"]["chitui"]
    made = settings["env"]["CHITUI_KEY"]
    assert f"CHITUI_KEY={made}" in command

    ask = {"headers": {"Authorization": f"Bearer {made}"}, "allow_redirects": False}
    assert requests.get(f"{base_url}/api/printer/list", **ask).status_code == 200
    # The key works for printing, not for accounts.
    for path in ("/auth/users", "/auth/account", "/admin"):
        assert requests.get(base_url + path, **ask).status_code == 302

    page.goto("/auth/account")
    expect(page.locator("#assistant")).not_to_contain_text("chitui_")
    page.get_by_role("button", name="Remove access").click()
    expect(page.get_by_text("Access key removed.")).to_be_visible()
    assert requests.get(f"{base_url}/api/printer/list", **ask).status_code == 302
    assert requests.get(f"{base_url}/api/studio/models", **ask).status_code == 401
