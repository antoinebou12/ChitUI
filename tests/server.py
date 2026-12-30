"""
ChitUI for browser tests: a throwaway database and library, and no way out to the network.

    python server.py PORT FOLDER

Started by conftest.py with FOLDER as the working directory, so nothing in the
project (database, logs, library) is touched.
"""
from __future__ import annotations

import io
import json
import sys
import threading
import time
import zipfile
from pathlib import Path

port, folder = int(sys.argv[1]), Path(sys.argv[2])
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import requests  # noqa: E402
import trimesh  # noqa: E402

from app import camera, create_app, notify, printer_manager, socket_handlers  # noqa: E402
from app.studio import generate, providers, sources  # noqa: E402
from fake_makers import FakeMakers  # noqa: E402
from mock_printer import HOST  # noqa: E402

# Never broadcast on the real network: "find printers" only asks this computer.
socket_handlers.discover_printers = lambda timeout=1: printer_manager.discover_printer_by_ip(HOST, 1)


class FakeWeb:
    """Canned replies for the model sites and online generators. Anything else is an error, never a real request."""
    RequestException = requests.RequestException

    def request(self, method, url, params=None, **kwargs):
        if answer := makers.answer(method, url, kwargs):
            return self._reply(json.dumps(answer[1]), answer[0])
        if url.startswith("https://3d-api.si.edu/"):
            package = "3d_package:test-mammoth"
            row = {"title": "Woolly mammoth <b>skull</b>", "content": {
                "model_url": package, "model_type": "obj", "quality": "Low_resolution", "file_size": 1000,
                "uri": "https://3d-api.si.edu/content/document/mammoth.zip"}}
            query = (params or {}).get("q", "mammoth")
            return self._reply(json.dumps({"rows": [row] if "mammoth" in query or "model_url" in params else []}))
        if url.startswith("https://api.thingiverse.com/"):
            known = kwargs["headers"].get("Authorization") == "Bearer good-key"
            thing = {"id": 7, "name": "Calibration cube", "public_url": "https://www.thingiverse.com/thing:7"}
            return self._reply(json.dumps({"hits": [thing]}), 200 if known else 401)
        raise requests.ConnectionError(f"Tests may not reach {url}")

    def get(self, url, **kwargs):
        if model := makers.download(url, kwargs):
            return self._reply(model)
        if url != "https://3d-api.si.edu/content/document/mammoth.zip":
            raise requests.ConnectionError(f"Tests may not reach {url}")
        bundle = io.BytesIO()
        with zipfile.ZipFile(bundle, "w") as archive:
            archive.writestr("mammoth.obj", trimesh.creation.torus(20, 8).export(file_type="obj"))
        return self._reply(bundle.getvalue())

    @staticmethod
    def _reply(body, code=200):
        reply = requests.Response()
        reply.status_code = code
        body = body.encode() if isinstance(body, str) else body
        reply.raw = io.BytesIO(body)
        reply.headers["Content-Length"] = str(len(body))
        return reply


makers = FakeMakers(folder / "makers.jsonl")
sources.requests = providers.requests = FakeWeb()
providers.POLL_S = printer_manager.ASK_AGAIN_S = 0.3
notify.HISTORY_PATIENCE_S, notify.ASKED_FOR_S = 1, 2


def fake_worker(job, command):
    """Stands in for the GPU process: same progress messages, a small shape instead of a network."""
    if "777" in command:
        raise generate.GenerateError("Only 0.3 GB of graphics memory is free and 2.0 GB is needed.")
    step = 0
    while step < 20 or (folder / "unfinished").exists():
        job.report(min(step, 19) / 20, "Sculpting the shape")
        step += 1
        time.sleep(0.1)
    trimesh.creation.annulus(8, 16, 40).export(command[3])


# The real generator needs a graphics card. test_generator.py runs it when there is one.
generate.run_worker = fake_worker
generate.setup_generator.missing = lambda: ["models"] if (folder / "no-generator").exists() else []

# There is no RTSP camera here: ffmpeg draws a test card, but does everything else as usual.
real_command = camera.ffmpeg_command
camera.ffmpeg_command = lambda address: [
    part for given in real_command("nothing" if (folder / "no-camera").exists() else address)
    for part in (["-re", "-f", "lavfi", "-i"] if given == "-i" else ["testsrc=size=640x400:rate=8"] if given == address else [given])]

app, socketio = create_app({
    "secret_key": "test", "admin_user": "admin", "admin_password": "test-password",
    "database_uri": f"sqlite:///{(folder / 'test.db').as_posix()}",
    "data_folder": str(folder / "data"), "log_folder": str(folder / "logs"), "upload_folder": str(folder / "uploads"),
})

# Closing stdin (when pytest ends, however it ends) stops the server.
threading.Thread(target=lambda: (sys.stdin.read(), __import__("os")._exit(0)), daemon=True).start()
socketio.run(app, host="127.0.0.1", port=port)
