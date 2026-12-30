"""
A pretend SDCP 3.0.0 printer for tests, listening on this computer only.

It answers the UDP "who are you" packet, keeps a WebSocket like the real thing, accepts chunked
uploads, remembers past prints, and "prints" a layer whenever told to.

It also has the habits that owners measured on real printers and the specification does not mention:
  - it checks a file after the upload, listing it under a temporary name meanwhile
  - it rejects a file only through an error message, never in the reply to the upload
  - it refuses to print for a while after it received a file
  - it answers "done" when asked to delete a file that does not exist or cannot be deleted
  - some commands get no answer at all
  - its web server hands out the files in its storage, and also its Wi-Fi password
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import socket
import threading
import time

from flask import Flask, Response, abort, jsonify, request
from PIL import Image
from simple_websocket import ConnectionClosed, Server
from werkzeug.serving import WSGIRequestHandler, make_server

BOARD = "000000000001d354"
FOLDERS = {"/media/mmcblk0p3": "/local", "/media/sda1": "/usb"}


# Test processes that run side by side (pytest -n 3), and separate runs of them, each get a pretend printer of their own.
RUN = int(os.environ.get("PYTEST_XDIST_TESTRUNUID", "0")[:6], 16) % 250
WORKER = int(os.environ.get("PYTEST_XDIST_WORKER", "gw0")[2:]) + 1
HOST, OTHER_HOST = f"127.{RUN}.0.{WORKER}", f"127.{RUN}.1.{WORKER}"


class OneRequest:
    """What a client sends, except that werkzeug may not throw away the start of its next request."""

    def __init__(self, stream):
        self._stream = stream

    def __getattr__(self, name):
        return getattr(self._stream, name)

    def read(self, size=-1):
        return b"" if size == 10_000_000 else self._stream.read(size)


class KeepAlive(WSGIRequestHandler):
    """Several requests over one connection, which werkzeug on its own never allows."""
    protocol_version = "HTTP/1.1"

    def setup(self):
        super().setup()
        self.rfile = OneRequest(self.rfile)

    def send_header(self, keyword, value):
        if keyword != "Connection" or not self.path.startswith("/uploadFile"):
            super().send_header(keyword, value)

    def log_request(self, *_):
        pass


class MockPrinter:
    def __init__(self, resolution=(11520, 5120), name="Test Saturn", machine="Saturn 4 Ultra",
                 host=HOST, port=3030, board=BOARD):
        self.name, self.machine, self.resolution = name, machine, resolution
        self.host, self.port, self.board = host, port, board
        self.files: dict[str, bytes] = {}   # in /local; "folder/name" for files in folders
        self.usb: dict[str, bytes] = {"from_stick.goo": b"x" * 4096}
        self.commands: list[tuple[int, dict]] = []
        self.fetched: list[str] = []        # what was asked of its web server
        self.connections: set[int] = set()  # over which uploads arrived
        self.reset()
        self._uploads: dict[str, bytearray] = {}
        self._clients: list[Server] = []
        self._on = False
        self._lock = threading.Lock()

    def reset(self):
        self.machine_status, self.print_status, self.layer = [0], 0, 0
        self.total, self.printing = 0, ""
        self.refuse_print = 0       # Ack code to answer "start print" with
        self.camera_answer = 0      # Ack code for "video stream"
        self.full = False           # refuses the first part of an upload
        self.damages = None         # error code to report for files that arrive
        self.slow = 0               # seconds per part of an upload
        self.keeps_checking = False  # a file that arrived, until this is switched off
        self.locked: set[str] = set()  # files that cannot be deleted, although it says they are
        self.silent: set[int] = set()  # commands without an answer
        self.shares = True          # whether the web server hands out files
        self.busy_after = 0.6       # seconds it refuses to print after an upload
        self.started: list[str] = []  # the prints it really began
        self.history: dict[str, dict] = {}
        self.filming, self.film_used, self.devices = 0, 21400, {
            "TempSensorStatusOfUVLED": 1, "LCDStatus": 1, "SgStatus": 1, "ZMotorStatus": 1,
            "RotateMotorStatus": 0, "RelaseFilmState": 1, "XMotorStatus": 0}
        self._busy_until, self._checking = 0, None

    # ── Lifecycle ───────────────────────────────────────────
    def start(self) -> "MockPrinter":
        app = Flask("mock_printer")
        app.add_url_rule("/websocket", view_func=self._websocket, websocket=True)
        app.add_url_rule("/uploadFile/upload", view_func=self._upload, methods=["POST"])
        app.add_url_rule("/thumbnail/<name>", view_func=self._thumbnail)
        app.add_url_rule("/media/<path:path>", view_func=self._media)
        self._udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._udp.bind((self.host, 3000))
        self._http = make_server(self.host, self.port, app, threaded=True, request_handler=KeepAlive)
        self._on = True
        threading.Thread(target=self._http.serve_forever, daemon=True).start()
        self._listener = threading.Thread(target=self._answer_discovery, daemon=True)
        self._listener.start()
        return self

    def stop(self, politely=False):
        """Switch it off, `politely` with a goodbye to whoever is connected. `start` switches it on again."""
        if not self._on:
            return
        self._on = False
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as last:
            last.sendto(b"", (self.host, 3000))  # on Linux, closing a socket does not reach whoever waits for it
        self._listener.join()
        self._udp.close()
        self._http.shutdown()
        self._http.server_close()
        for client in list(self._clients):
            try:
                client.close() if politely else client.sock.shutdown(socket.SHUT_RDWR)
            except (ConnectionClosed, OSError):
                pass

    # ── What a print looks like from outside ────────────────
    def print_layer(self, layer: int, total: int = 100, status: int = 3):
        """Report progress: `status` is the SDCP sub-status, 3 means exposing."""
        self.machine_status, self.print_status, self.layer, self.total = [1], status, layer, total
        self.broadcast_status()

    def finish(self):
        self.machine_status, self.print_status = [0], 9
        self.broadcast_status()

    def broadcast_status(self):
        self._broadcast(self._status())

    def broadcast_attributes(self):
        self._broadcast(self._attributes())

    def _broadcast(self, message: dict):
        for client in list(self._clients):
            self._send(client, message)

    # ── Protocol ────────────────────────────────────────────
    def _answer_discovery(self):
        while self._on:
            try:
                packet, sender = self._udp.recvfrom(1024)
            except OSError:  # on Windows: whoever got the last answer has gone
                continue
            if packet == b"M99999":
                self._udp.sendto(json.dumps({"Id": "test", "Data": {
                    "Name": self.name, "MachineName": self.machine, "BrandName": "ELEGOO",
                    "MainboardIP": self.host, "MainboardID": self.board,
                    "ProtocolVersion": "V3.0.0", "FirmwareVersion": "V1.0.0"}}).encode(), sender)

    def _status(self) -> dict:
        return {"Topic": f"sdcp/status/{self.board}", "MainboardID": self.board, "Status": {
            "CurrentStatus": self.machine_status, "PreviousStatus": 0, "PrintScreen": 1123200,
            "ReleaseFilm": self.film_used, "TempOfUVLED": 38, "TimeLapseStatus": self.filming,
            "PrintInfo": {"Status": self.print_status, "CurrentLayer": self.layer, "TotalLayer": self.total,
                          "CurrentTicks": self.layer * 8000, "TotalTicks": self.total * 8000,
                          "Filename": self.printing, "ErrorNumber": 0, "TaskId": ""}}}

    def _attributes(self) -> dict:
        width, height = self.resolution
        return {"Topic": f"sdcp/attributes/{self.board}", "MainboardID": self.board, "Attributes": {
            "Name": self.name, "Resolution": f"{width}x{height}", "XYZsize": "218.88x122.88x220", "CameraStatus": 1,
            "ReleaseFilmMax": 60000, "TempOfUVLEDMax": 85, "RemainingMemory": 5_600_000_000, "UsbDiskStatus": 1,
            "NetworkStatus": "wlan", "SupportFileType": ["GOO", "CTB"], "FirmwareVersion": "V1.2.3",
            "DevicesStatus": self.devices}}

    def _websocket(self):
        client = Server.accept(request.environ)
        self._clients.append(client)
        try:
            while True:
                message = json.loads(client.receive())
                # A real printer ignores requests that are not addressed to it.
                if message["Topic"] == f"sdcp/request/{self.board}":
                    self._handle(client, message["Data"]["Cmd"], message["Data"]["Data"])
        except ConnectionClosed:
            self._clients.remove(client)
        return ""

    def _listing(self, folder: str) -> list[dict]:
        root = "/usb" if folder.startswith("/usb") else "/local"
        files = {f"{root}/{name}": len(body) for name, body in (self.usb if root == "/usb" else self.files).items()}
        if self._checking and folder == "/local":
            files[f"/local/{self._checking}"] = 0
        inside = {p: s for p, s in files.items() if p.startswith(folder + "/")}
        rows = [{"name": p, "usedSize": s, "type": 1} for p, s in inside.items() if "/" not in p[len(folder) + 1:]]
        deeper = {folder + "/" + p[len(folder) + 1:].split("/")[0] for p in inside if "/" in p[len(folder) + 1:]}
        return rows + [{"name": p, "usedSize": 0, "type": 0} for p in sorted(deeper)]

    def _handle(self, client: Server, cmd: int, data: dict):
        self.commands.append((cmd, data))
        if cmd in self.silent:
            return
        reply: dict = {"Ack": 0}
        if cmd == 128:
            known = data["Filename"].removeprefix("/local/") in self.files
            reply["Ack"] = 1 if time.time() < self._busy_until else self.refuse_print or (0 if known else 2)
            if not reply["Ack"]:
                self.started.append(data["Filename"])
                self.machine_status, self.printing = [1], data["Filename"]
                self.layer, self.total, self.print_status = 0, 100, 1
        elif cmd in (129, 130, 131):
            self.print_status = {129: 6, 130: 8, 131: 3}[cmd]
            self.machine_status = [0] if cmd == 130 else [1]
        elif cmd == 192:
            self.name = data["Name"]
        elif cmd == 258:
            reply["FileList"] = self._listing(data["Url"])
        elif cmd == 259:
            for path in data.get("FileList", []):
                name = path.removeprefix("/local/")
                if name not in self.locked:
                    self.files.pop(name, None)
            for folder in data.get("FolderList", []):
                for name in [n for n in self.files if n.startswith(folder.removeprefix("/local/") + "/")]:
                    del self.files[name]
        elif cmd == 320:
            reply["HistoryData"] = list(self.history)
        elif cmd == 321:
            reply["HistoryDetailList"] = [{"TaskId": i, **self.history[i]} for i in data["Id"] if i in self.history]
        elif cmd == 386:
            reply["Ack"] = self.camera_answer if data["Enable"] else 0
            reply["VideoUrl"] = f"rtsp://{self.host}:554/video"
        elif cmd == 387:
            self.filming = data["Enable"]
        self._send(client, {"Topic": f"sdcp/response/{self.board}", "Data": {
            "Cmd": cmd, "Data": reply, "MainboardID": self.board, "TimeStamp": int(time.time())}})
        if cmd == 1:
            self._send(client, self._attributes())
        if cmd in (0, 128, 129, 130, 131):
            self.broadcast_status()

    def _send(self, client: Server, message: dict):
        with self._lock:
            try:
                client.send(json.dumps(message))
            except ConnectionClosed:
                pass

    # ── Its web server ──────────────────────────────────────
    def _upload(self):
        def refuse(reason):
            return jsonify(code="111111", success=False, data=None,
                           messages=[{"field": "common_field", "message": reason}])

        self.connections.add(request.environ["REMOTE_PORT"])
        form, part = request.form, request.files["File"]
        chunk = part.read()
        time.sleep(self.slow)
        if self.full:
            return refuse(-3)
        body = self._uploads.setdefault(form["Uuid"], bytearray())
        if int(form["Offset"]) != len(body) or not chunk:
            return refuse(-2)
        body.extend(chunk)
        if len(body) == int(form["TotalSize"]):
            threading.Thread(target=self._check, args=(form["Uuid"], part.filename, form["S-File-MD5"]), daemon=True).start()
        return jsonify(code="000000", messages=None, data={}, success=True)

    def _check(self, uuid: str, name: str, checksum: str):
        body = bytes(self._uploads.pop(uuid))
        self._checking, self.machine_status = f"{uuid}_{name}", [2, 8]
        self.broadcast_status()
        time.sleep(0.5)
        while self.keeps_checking:
            time.sleep(0.05)
        problem = self.damages or (0 if hashlib.md5(body).hexdigest() == checksum else 1)
        if not problem:
            self.files[name] = body
        self._checking, self.machine_status, self._busy_until = None, [0], time.time() + self.busy_after
        self.broadcast_status()
        if problem:
            self._broadcast({"Topic": f"sdcp/error/{self.board}", "MainboardID": self.board,
                             "Data": {"Data": {"ErrorCode": str(problem)}, "MainboardID": self.board}})

    def _media(self, path: str):
        """Every file on the printer, by its place on the disk."""
        self.fetched.append(f"/media/{path}")
        if path == "mmcblk0p1/wlan_entry":
            return "ssid=home psk=secret"
        place, _, name = path.partition("/")
        store = {"mmcblk0p3": self.files, "sda1": self.usb}.get(place, {})
        if not self.shares or name not in store:
            abort(404)
        body, wanted = store[name], re.fullmatch(r"bytes=(\d+)-(\d+)", request.headers.get("Range", ""))
        if not wanted:
            return Response(body, content_type="application/octet-stream")
        first, last = int(wanted[1]), min(int(wanted[2]), len(body) - 1)
        return Response(body[first:last + 1], 206, {"Content-Range": f"bytes {first}-{last}/{len(body)}"})

    def _thumbnail(self, name: str):
        self.fetched.append(f"/thumbnail/{name}")
        picture = io.BytesIO()
        Image.linear_gradient("L").convert("RGB").resize((400, 300)).save(picture, "BMP")
        return Response(picture.getvalue(), content_type="text/plain")  # sic
