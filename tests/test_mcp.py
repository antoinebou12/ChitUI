"""
The MCP server, used the way an AI assistant uses it: at ChitUI's own address, or started as a program.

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
import zipfile
from pathlib import Path

import pytest
import requests
from PIL import Image
from playwright.sync_api import expect
from test_printers import commands

from mock_printer import BOARD, HOST

SERVER = Path(__file__).parent.parent / "chitui_mcp.py"
PYTHON = os.environ.get("CHITUI_MCP_PYTHON")
COMMAND = [PYTHON, str(SERVER)] if PYTHON else ["uv", "run", "--script", str(SERVER)]
pytestmark = pytest.mark.skipif(not (PYTHON or shutil.which("uv")), reason="the MCP server is started with uv")

OLD, NEW = "2025-11-25", "2026-07-28"  # since NEW, servers no longer send requests to the client


HTTP, HTTP_NEW = "http", "http, new protocol"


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
            message = self.inbox.get(timeout=240)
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


class OverHttp(Assistant):
    """The same, but over HTTP: every message is a request, and answers may come as a stream of events."""

    def __init__(self, address, key, protocol=OLD, can_ask=True, **headers):
        self.protocol, self.can_ask, self._id, self._greeted = protocol, can_ask, 0, protocol == NEW
        self.forget()
        self.address, self.inbox = f"{address}/mcp", queue.Queue()
        self.headers = {"Authorization": f"Bearer {key}", "Accept": "application/json, text/event-stream",
                        "MCP-Protocol-Version": protocol, **headers}

    def close(self):
        pass

    def _send(self, **message):
        threading.Thread(target=self._post, args=(message,), daemon=True).start()

    def _post(self, message):
        about = {"Mcp-Method": message.get("method"), "Mcp-Name": message.get("params", {}).get("name")}
        with requests.post(self.address, json={"jsonrpc": "2.0", **message}, stream=True, timeout=300,
                           headers={**self.headers, **({k: v for k, v in about.items() if v} if self.protocol == NEW else {})}) as reply:
            if session := reply.headers.get("Mcp-Session-Id"):
                self.headers["Mcp-Session-Id"] = session
            if "event-stream" not in reply.headers.get("Content-Type", ""):
                if reply.text:
                    self.inbox.put(reply.json())
                return
            for line in reply.iter_lines(chunk_size=1):
                if line.startswith(b"data: {"):
                    self.inbox.put(json.loads(line[6:]))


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
        HTTP: OverHttp(server[0], key), HTTP_NEW: OverHttp(server[0], key, protocol=NEW),
        "elsewhere": OverHttp(server[0], key, **{"X-Forwarded-For": "192.168.1.50"}),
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
        assert requests.post(f"{server[0]}/api/printer/add", json={"ip": HOST, "name": "Test Saturn"}, **api).ok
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
    assert len(tools) == 24
    assert all(len(t["description"]) > 20 and "readOnlyHint" in t["annotations"] for t in tools.values())
    assert {n for n, t in tools.items() if t["annotations"].get("destructiveHint")} == {"start_print", "stop_print", "delete_file"}
    prompts = assistant().request("prompts/list")["prompts"]
    assert {p["name"] for p in prompts} == {"print_an_idea", "check_my_printers"}
    asked = assistant().request("prompts/get", name="print_an_idea", arguments={"idea": "a small dragon"})
    assert "a small dragon" in asked["messages"][0]["content"]["text"]


def test_the_address_needs_a_key(base_url, key):
    hello = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    for headers in ({}, {"Authorization": "Bearer chitui_wrong"}, {"Authorization": key}):
        reply = requests.post(f"{base_url}/mcp", json=hello, headers=headers)
        assert reply.status_code == 401 and f"{base_url}/auth/account" in reply.json()["error"]


@pytest.mark.parametrize("protocol", [OLD, NEW, HTTP, HTTP_NEW])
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
    assert me.progress and all(me.progress)  # which steps it hears of depends on when it asks

    layer = me.use("look_at_layer", model=model["id"], layer=100)
    assert layer.getextrema()[2] == (0, 255)
    assert me.use("look_at_model", model=model["id"]).width > 100

    online.busy_after = 2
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
    # A printer that is still busy with the upload is asked again, but prints once.
    asked = commands(online, 128)[before:]
    assert asked == [{"Filename": f"/local/{file}", "StartLayer": 0}] * len(asked)
    assert online.started == [f"/local/{file}"]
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


def test_files_from_another_computer(assistant, base_url, files):
    """The path means nothing to ChitUI then, so it gives out a link that takes the file."""
    me = assistant("elsewhere")
    for tool, name, options in (("add_model_file", "pawn.stl", {}), ("make_model_from_picture", "coin.png", {"kind": "relief"})):
        given = me.use(tool, path=str(files / name), **options)
        link = re.search(rf"{base_url}/api/studio/upload-link/\S+", given["command"])[0]
        assert given["valid_minutes"] == 10 and str(files / name) in given["command"]
        reply = requests.post(link, files={"file": (name, (files / name).read_bytes())}).json()
        assert me.use("check_on", job=reply["data"]["id"])["name"] == name.split(".")[0]
        again = requests.post(link, files={"file": (name, b"x")})  # it works only once
        assert again.status_code == 404 and "already used" in again.json()["error"]["message"]
    # In a container ChitUI is on the same computer, but does not see the file.
    assert "in a container" in assistant(HTTP).use("add_model_file", path="/home/me/pawn.stl")["file_is_elsewhere"]
    with pytest.raises(ToolFailed, match="Rename the file first"):
        me.use("add_model_file", path="/home/me/$(reboot).stl")
    with pytest.raises(ToolFailed, match="There is no file at"):
        assistant().use("add_model_file", path=str(files / "missing.stl"))


@pytest.fixture
def meshy_key(server, signed_in):
    options = {"cookies": {c["name"]: c["value"] for c in signed_in}}
    address = f"{server[0]}/api/studio/keys/meshy"
    assert requests.put(address, json={"key": "good-key"}, **options).ok
    yield
    requests.delete(address, **options)


@pytest.mark.parametrize("protocol", [NEW, HTTP])
def test_online_generators_need_a_yes(assistant, server, files, meshy_key, protocol):
    def orders():
        log = server[1] / "makers.jsonl"
        lines = [json.loads(line) for line in log.read_text("utf-8").splitlines()] if log.exists() else []
        return [line for line in lines if line["what"] == "order"]

    me, before = assistant(protocol), len(orders())
    wish = {"description": "a sleeping dragon", "made_by": "meshy"}
    me.agrees = False
    with pytest.raises(ToolFailed, match="did not agree"):
        me.use("make_model_from_words", **wish)
    with pytest.raises(ToolFailed, match="did not agree"):
        me.use("make_model_from_picture", path=str(files / "coin.png"), made_by="meshy")
    assert len(orders()) == before
    assert me.questions == ["Send \u201ca sleeping dragon\u201d to Meshy and use about 20 of your Meshy credits?",
                            "Send coin.png to Meshy and use about 20 of your Meshy credits?"]
    me.agrees = True
    model = me.use("make_model_from_words", **wish)
    assert (model["made_by"], model["from"], model["prompt"]) == ("Meshy", "words", "a sleeping dragon")
    assert len(orders()) == before + 1
    with pytest.raises(ToolFailed, match="Tripo has no API key yet.*Ready to use: meshy"):
        me.use("make_model_from_words", description="a dragon", made_by="tripo")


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


def wait_until(true, patience=10):
    deadline = time.time() + patience
    while not true():
        assert time.time() < deadline
        time.sleep(0.1)


def test_looking_after_a_printer(assistant, online):
    me = assistant(HTTP)
    online.files = {"minis/knight.goo": b"x", "old.goo": b"x"}
    assert {"folder": "minis"} in me.use("list_files")
    assert [f["file"] for f in me.use("list_files", folder="minis")] == ["knight.goo"]
    assert "is gone" in me.use("delete_file", file="knight.goo", folder="minis")
    assert list(online.files) == ["old.goo"] and me.questions == ["Delete knight.goo from Test Saturn? It cannot be brought back."]
    assert "films its next prints" in me.use("record_timelapse", on=True)
    wait_until(lambda: me.use("list_printers")[0].get("records_timelapse"))
    online.silent = {133}
    online.print_layer(0, status=1)
    wait_until(lambda: me.use("list_printers")[0]["state"] == "printing")
    with pytest.raises(ToolFailed, match="did not answer. Its firmware may not support this"):
        me.use("skip_warming_up")
    assert me.use("connect_printer")[0]["name"] == "Test Saturn"


def test_watching_a_printer(assistant, online):
    me = assistant()
    online.history = {"a": {"TaskName": "/local/castle.goo", "BeginTime": 1790100000, "EndTime": 1790101800, "TaskStatus": 2,
                            "AlreadyPrintLayer": 120, "CurrentLayerTalVolume": 9.2, "ErrorStatusReason": 3}}
    past = me.use("past_prints", printer="test saturn")
    assert (past[0]["result"], past[0]["minutes"], past[0]["resin_ml"]) == ("failed", 30, 9.2)
    assert "resin" in past[0]["reason"]
    assert me.use("list_files", storage="usb")[0]["file"] == "from_stick.goo"
    online.devices = {**online.devices, "LCDStatus": 0}
    online.broadcast_attributes()
    wait_until(lambda: "Screen: not connected." in me.use("list_printers")[0].get("warnings", []))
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
    made = page.locator("#accessKey").inner_text()
    shot(page, "10-connect-an-assistant")
    assert command == f'claude mcp add --transport http --scope user chitui {base_url}/mcp --header "Authorization: Bearer {made}"'
    settings = json.loads(page.locator("#otherApps").inner_text())["mcpServers"]["chitui"]
    assert settings == {"type": "http", "url": f"{base_url}/mcp", "headers": {"Authorization": f"Bearer {made}"}}
    page.get_by_text("For apps that can only start a program").click()
    program = json.loads(page.locator("#program").inner_text())["mcpServers"]["chitui"]
    assert program["args"][-1] == SERVER.as_posix() and program["env"] == {"CHITUI_URL": base_url, "CHITUI_KEY": made}

    with page.expect_download() as download:
        page.get_by_role("link", name="Download extension").click()
    assert download.value.suggested_filename == "chitui.mcpb"
    with zipfile.ZipFile(download.value.path()) as extension:
        assert made not in "".join(extension.read(n).decode() for n in extension.namelist())  # it asks for the key
        manifest = json.loads(extension.read("manifest.json"))
        assert manifest["user_config"]["address"]["default"] == base_url and manifest["user_config"]["key"]["sensitive"]
        assert extension.read(manifest["server"]["entry_point"]) == SERVER.read_bytes().replace(b"\r\n", b"\n")
        assert "fastmcp" in extension.read("pyproject.toml").decode()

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
