"""
A pretend SDCP 3.0.0 printer for tests, listening on this computer only (127.0.0.1).

It answers the UDP "who are you" packet, keeps a WebSocket like the real thing,
accepts chunked uploads after checking them, remembers past prints, and "prints"
a layer whenever told to.
"""
from __future__ import annotations

import hashlib
import json
import socket
import threading
import time

from flask import Flask, jsonify, request
from simple_websocket import ConnectionClosed, Server
from werkzeug.serving import make_server

HOST = "127.0.0.1"
BOARD = "000000000001d354"


class MockPrinter:
    def __init__(self, resolution=(11520, 5120), name="Test Saturn", machine="Saturn 4 Ultra"):
        self.name, self.machine, self.resolution = name, machine, resolution
        self.files: dict[str, bytes] = {}
        self.commands: list[tuple[int, dict]] = []
        self.refuse_print = 0       # Ack code to answer "start print" with
        self.fail_uploads = False
        self.history: dict[str, dict] = {}
        self.camera_answer = 0      # Ack code for "video stream"
        self.reset()
        self._uploads: dict[str, bytearray] = {}
        self._clients: list[Server] = []
        self._lock = threading.Lock()

    def reset(self):
        self.machine_status, self.print_status, self.layer = 0, 0, 0
        self.total, self.printing, self.refuse_print, self.fail_uploads = 0, "", 0, False
        self.camera_answer, self.filming, self.film_used = 0, 0, 21400

    # ── Lifecycle ───────────────────────────────────────────
    def start(self) -> "MockPrinter":
        app = Flask("mock_printer")
        app.add_url_rule("/websocket", view_func=self._websocket, websocket=True)
        app.add_url_rule("/uploadFile/upload", view_func=self._upload, methods=["POST"])
        self._http = make_server(HOST, 3030, app, threaded=True)
        self._udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._udp.bind((HOST, 3000))
        for work in (self._http.serve_forever, self._answer_discovery):
            threading.Thread(target=work, daemon=True).start()
        return self

    def stop(self):
        self._udp.close()
        self._http.shutdown()

    # ── What a print looks like from outside ────────────────
    def print_layer(self, layer: int, total: int = 100, status: int = 3):
        """Report progress: `status` is the SDCP sub-status, 3 means exposing."""
        self.machine_status, self.print_status, self.layer, self.total = 1, status, layer, total
        self.broadcast_status()

    def finish(self):
        self.machine_status, self.print_status = 0, 9
        self.broadcast_status()

    def broadcast_status(self):
        for client in list(self._clients):
            self._send(client, self._status())

    # ── Protocol ────────────────────────────────────────────
    def _answer_discovery(self):
        while True:
            try:
                packet, sender = self._udp.recvfrom(1024)
            except OSError:
                return
            if packet == b"M99999":
                self._udp.sendto(json.dumps({"Id": "test", "Data": {
                    "Name": self.name, "MachineName": self.machine, "BrandName": "ELEGOO",
                    "MainboardIP": HOST, "MainboardID": BOARD,
                    "ProtocolVersion": "V3.0.0", "FirmwareVersion": "V1.0.0"}}).encode(), sender)

    def _status(self) -> dict:
        return {"Topic": f"sdcp/status/{BOARD}", "MainboardID": BOARD, "Status": {
            "CurrentStatus": [self.machine_status], "PreviousStatus": 0, "PrintScreen": 1123200,
            "ReleaseFilm": self.film_used, "TempOfUVLED": 38, "TimeLapseStatus": self.filming,
            "PrintInfo": {"Status": self.print_status, "CurrentLayer": self.layer, "TotalLayer": self.total,
                          "CurrentTicks": self.layer * 8000, "TotalTicks": self.total * 8000,
                          "Filename": self.printing, "ErrorNumber": 0, "TaskId": ""}}}

    def _attributes(self) -> dict:
        width, height = self.resolution
        return {"Topic": f"sdcp/attributes/{BOARD}", "MainboardID": BOARD, "Attributes": {
            "Name": self.name, "Resolution": f"{width}x{height}", "XYZsize": "218.88x122.88x220", "CameraStatus": 1,
            "ReleaseFilmMax": 60000, "TempOfUVLEDMax": 85, "RemainingMemory": 5_600_000_000, "UsbDiskStatus": 1}}

    def _websocket(self):
        client = Server.accept(request.environ)
        self._clients.append(client)
        try:
            while True:
                message = json.loads(client.receive())
                # A real printer ignores requests that are not addressed to it.
                if message["Topic"] == f"sdcp/request/{BOARD}":
                    self._handle(client, message["Data"]["Cmd"], message["Data"]["Data"])
        except ConnectionClosed:
            self._clients.remove(client)
        return ""

    def _handle(self, client: Server, cmd: int, data: dict):
        self.commands.append((cmd, data))
        reply: dict = {"Ack": 0}
        if cmd == 128:
            reply["Ack"] = self.refuse_print or (0 if data["Filename"].split("/")[-1] in self.files else 2)
            if not reply["Ack"]:
                self.machine_status, self.printing = 1, data["Filename"]
                self.layer, self.total, self.print_status = 0, 100, 1
        elif cmd in (129, 130, 131):
            self.print_status = {129: 6, 130: 8, 131: 3}[cmd]
            self.machine_status = 0 if cmd == 130 else 1
        elif cmd == 192:
            self.name = data["Name"]
        elif cmd == 258:
            reply["Url"] = data["Url"]
            reply["FileList"] = [{"name": f"/local/{n}", "usedSize": len(b), "type": 1} for n, b in self.files.items()]
            if data["Url"].startswith("/usb"):
                reply["FileList"] = [{"name": "/usb/from_stick.goo", "usedSize": 4096, "type": 1}]
        elif cmd == 259:
            for path in data["FileList"]:
                self.files.pop(path.split("/")[-1], None)
        elif cmd == 320:
            reply["HistoryData"] = list(self.history)
        elif cmd == 321:
            reply["HistoryDetailList"] = [{"TaskId": i, **self.history[i]} for i in data["Id"]]
        elif cmd == 386:
            reply["Ack"] = self.camera_answer if data["Enable"] else 0
            reply["VideoUrl"] = f"rtsp://{HOST}:554/video"
        elif cmd == 387:
            self.filming = data["Enable"]
        self._send(client, {"Topic": f"sdcp/response/{BOARD}", "Data": {
            "Cmd": cmd, "Data": reply, "MainboardID": BOARD, "TimeStamp": int(time.time())}})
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

    def _upload(self):
        def refuse(reason):
            return jsonify(code="111111", success=False, data=None,
                           messages=[{"field": "common_field", "message": reason}])

        if self.fail_uploads:
            return refuse(-4)
        form, part = request.form, request.files["File"]
        body = self._uploads.setdefault(form["Uuid"], bytearray())
        if int(form["Offset"]) != len(body):
            return refuse(-2)
        body.extend(part.read())
        if len(body) == int(form["TotalSize"]):
            if hashlib.md5(body).hexdigest() != form["S-File-MD5"]:
                return refuse(-4)
            self.files[part.filename] = bytes(self._uploads.pop(form["Uuid"]))
        return jsonify(code="000000", messages=None, data={}, success=True)
