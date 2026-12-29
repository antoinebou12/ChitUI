"""
The MCP server at /mcp: an assistant only needs the address of ChitUI and an access key.

FastMCP needs a newer Python and newer packages than ChitUI, so chitui_mcp.py is a program of its
own, for which uv fetches both. ChitUI starts it when the first request comes in and passes requests
on. It listens on this computer only, holds no key of its own, and ends together with ChitUI.
"""
from __future__ import annotations

import http.client
import io
import json
import os
import shutil
import socket
import subprocess
import time
import zipfile
from pathlib import Path

import gevent
import gevent.socket
from flask import Blueprint, Response, current_app, jsonify, request, send_file
from flask_login import login_required
from gevent.lock import BoundedSemaphore
from loguru import logger

from app.studio.api import access_keys, data_folder

mcp_bp = Blueprint("mcp", __name__)

SCRIPT = Path(__file__).resolve().parent.parent / "chitui_mcp.py"
PATIENCE_S = 180  # the first start downloads FastMCP
PASS_ON = ("accept", "authorization", "content-type", "last-event-id")  # and everything that starts with mcp-
GIVE_BACK = ("content-type", "cache-control", "allow")                  # likewise

_program: subprocess.Popen | None = None
_port = 0
_starting = BoundedSemaphore()


class BridgeError(RuntimeError):
    """The message is shown to the user."""


def _command() -> list[str] | None:
    if python := os.environ.get("CHITUI_MCP_PYTHON"):
        return [python, str(SCRIPT)]
    uv = shutil.which("uv")
    return [uv, "run", "--script", str(SCRIPT)] if uv else None


def available() -> bool:
    return _command() is not None


def _listens() -> bool:
    try:
        gevent.socket.create_connection(("127.0.0.1", _port), timeout=1).close()
        return True
    except OSError:
        return False


def _start(chitui: str, log: Path) -> None:
    """Make sure that the program runs. Everyone who asks meanwhile waits for the same start."""
    global _program, _port
    with _starting:
        if _program and _program.poll() is None and _listens():
            return
        if not (command := _command()):
            raise BridgeError("Assistants need uv on the computer that runs ChitUI: "
                              "https://docs.astral.sh/uv/getting-started/installation/")
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            _port = probe.getsockname()[1]
        logger.info("Starting the MCP server")
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "wb") as output:
            _program = subprocess.Popen(
                [*command, "--http", str(_port)], stdin=subprocess.PIPE,  # it ends when this closes, however ChitUI ends
                stdout=output, stderr=output, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                env={k: v for k, v in os.environ.items() if k != "CHITUI_KEY"} | {"CHITUI_URL": chitui})
        deadline = time.time() + PATIENCE_S
        while not _listens():
            if _program.poll() is not None or time.time() > deadline:
                raise BridgeError(f"The MCP server did not start. {log} says why.")
            gevent.sleep(0.2)


def _surroundings() -> tuple[str, Path]:
    host = current_app.config.get("HOST")
    host = "127.0.0.1" if host in (None, "", "0.0.0.0", "::", "localhost") else host
    return f"http://{host}:{request.environ['SERVER_PORT']}", data_folder() / "mcp.log"


def warm_up() -> None:
    """Start it before it is needed, so the first download does not keep an assistant waiting."""
    def work(*where):
        try:
            _start(*where)
        except BridgeError as exc:
            logger.warning(str(exc))

    gevent.spawn(work, *_surroundings())


class _Connection(http.client.HTTPConnection):
    def connect(self):
        self.sock = gevent.socket.create_connection((self.host, self.port))


@mcp_bp.route("/mcp", methods=["GET", "POST", "DELETE"])
def mcp():
    scheme, _, key = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not access_keys().owner(key.strip()):
        reply = jsonify(error=f"Send an access key from {request.host_url}auth/account as Authorization: Bearer <key>.")
        return reply, 401, {"WWW-Authenticate": "Bearer"}
    try:
        _start(*_surroundings())
    except BridgeError as exc:
        return jsonify(error=str(exc)), 503

    headers = {k: v for k, v in request.headers if k.lower() in PASS_ON or k.lower().startswith("mcp-")}
    # Behind a proxy everyone seems to be on this computer, so then nobody is.
    here = request.remote_addr in ("127.0.0.1", "::1") and not {"X-Forwarded-For", "Forwarded"} & {k for k, _ in request.headers}
    headers |= {"X-ChitUI-Address": request.host_url.rstrip("/"), "X-ChitUI-Local": "yes" if here else "no"}
    connection = _Connection("127.0.0.1", _port)
    try:
        connection.request(request.method, "/mcp", request.get_data() or None, headers)
        answer = connection.getresponse()
    except OSError:
        connection.close()
        return jsonify(error="The MCP server stopped. Try again."), 502

    def body():
        try:
            while chunk := answer.read1(1 << 16):
                yield chunk
        finally:
            connection.close()

    return Response(body(), answer.status, {
        k: v for k, v in answer.getheaders() if k.lower() in GIVE_BACK or k.lower().startswith("mcp-")})


# ── Claude Desktop ──────────────────────────────────────────────────────────

@mcp_bp.route("/chitui.mcpb")
@login_required
def desktop_extension():
    """An extension that Claude Desktop installs with a double click. It asks for the key and brings its own Python."""
    manifest = {
        "manifest_version": "0.4", "name": "chitui", "display_name": "ChitUI", "version": "2.0.0",
        "description": "Find or make 3D models, slice them, print them on your resin printer and follow the print.",
        "author": {"name": "ChitUI"},
        "server": {"type": "uv", "entry_point": "chitui_mcp.py", "mcp_config": {
            "command": "uv", "args": ["run", "--directory", "${__dirname}", "chitui_mcp.py"],
            "env": {"CHITUI_URL": "${user_config.address}", "CHITUI_KEY": "${user_config.key}"}}},
        "user_config": {
            "address": {"type": "string", "title": "Address of ChitUI", "description": "As in your browser",
                        "default": request.host_url.rstrip("/"), "required": True},
            "key": {"type": "string", "title": "Access key", "description": "From ChitUI > Your account",
                    "sensitive": True, "required": True}},
        "compatibility": {"platforms": ["darwin", "win32", "linux"], "runtimes": {"python": ">=3.11"}},
    }
    script = SCRIPT.read_text("utf-8")
    needs = next(line for line in script.splitlines() if line.startswith("# dependencies = "))[2:]
    project = f'[project]\nname = "chitui-mcp"\nversion = "2.0.0"\nrequires-python = ">=3.11"\n{needs}\n'
    bundle = io.BytesIO()
    with zipfile.ZipFile(bundle, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", json.dumps(manifest, indent=2))
        archive.writestr("chitui_mcp.py", script)
        archive.writestr("pyproject.toml", project)
    bundle.seek(0)
    return send_file(bundle, "application/octet-stream", as_attachment=True, download_name="chitui.mcpb")
