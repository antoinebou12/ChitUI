"""
Stand-ins for Meshy, Tripo and Hunyuan3D, strict about what their documentation asks for.

The key decides what happens, so a test can choose:
  good-key      a model after a few questions
  empty-key     no credits left
  unsure-key    two failed answers while waiting, then a model
  prude-key     the picture is declined
  anything else is refused as a wrong key
Every request is written down, one JSON object per line, for tests to look at.
"""
from __future__ import annotations

import base64
import io
import json
import re
from pathlib import Path

import trimesh
from PIL import Image

from app.studio.providers import Hunyuan

KEYS = {"good-key", "empty-key", "unsure-key", "prude-key"}


def _teapot() -> bytes:
    """An upright shape as GLB files hold them: Y is up."""
    return trimesh.creation.cylinder(3, 12).apply_transform(
        trimesh.transformations.rotation_matrix(-1.5707963, [1, 0, 0])).export(file_type="glb")


def _picture(data: bytes) -> dict:
    with Image.open(io.BytesIO(data)) as image:
        assert image.format == "JPEG" and min(image.size) >= 128, (image.format, image.size)
        return {"size": image.size, "exif": len(image.getexif())}


class FakeMakers:
    def __init__(self, log: Path):
        self.log = log
        self.asked: dict[str, int] = {}

    def note(self, maker: str, what: str, **facts) -> None:
        with open(self.log, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"maker": maker, "what": what, **facts}) + "\n")

    def _state(self, task: str, key: str) -> str:
        """running, hiccup or done"""
        if (self.log.parent / "unfinished").exists():
            return "running"
        n = self.asked[task] = self.asked.get(task, 0) + 1
        if key == "unsure-key" and n in (2, 3):
            return "hiccup"
        return "done" if n > (5 if key == "unsure-key" else 3) else "running"

    def download(self, url: str, options: dict) -> bytes | None:
        if url in ("https://assets.meshy.ai/a/model.glb", "https://cdn.tripo3d.ai/a/model.glb",
                   "https://hunyuan-1.cos.ap-singapore.myqcloud.com/a/model.glb"):
            assert "Authorization" not in options["headers"], "a key was sent to a download address"
            return _teapot()
        return None

    def answer(self, method: str, url: str, options: dict) -> tuple[int, dict] | None:
        for host, maker in (("https://api.meshy.ai/openapi/v2", self.meshy), ("https://openapi.tripo3d.ai/v3", self.tripo),
                            ("https://hunyuan.intl.tencentcloudapi.com", self.hunyuan)):
            if url.startswith(host):
                return maker(method, url[len(host):], options)
        return None

    # ── https://docs.meshy.ai/en/api/v2 ─────────────────────────────────────
    def meshy(self, method, path, options):
        key = options["headers"]["Authorization"].removeprefix("Bearer ")
        if key not in KEYS:
            return 401, {"message": "Invalid API key", "code": "api_key_invalid"}
        if path == "/balance":
            return 200, {"balance": 0 if key == "empty-key" else 1240, "monthly_credits": 0}
        if method == "POST":
            body = options["json"]
            if key == "empty-key":
                return 402, {"message": "Insufficient credits", "code": "insufficient_credits"}
            if key == "prude-key":
                return 403, {"message": "Blocked", "code": "moderation_blocked_nsfw"}
            assert body["should_texture"] is False and 100 <= body["target_polycount"] <= 300_000 and "model_type" not in body
            assert body["ai_model"] == "latest" or "geometry_resolution" not in body
            if path == "/image-to-3d":
                facts = _picture(base64.b64decode(re.fullmatch(r"data:image/jpeg;base64,(.+)", body["image_url"])[1]))
            else:
                assert path == "/text-to-3d" and 0 < len(body["prompt"]) <= 800
                facts = {"prompt": body["prompt"]}
            self.note("meshy", "order", model=body["ai_model"], **facts)
            return 202, {"id": f"m-{key}-{len(self.asked)}", "status": "PENDING", "progress": 0}
        task = path.removeprefix("/tasks/")
        if method == "DELETE":
            self.note("meshy", "withdraw")
            return 200, {}
        state = self._state(task, key)
        if state == "hiccup":
            return 503, {"message": "Unavailable", "code": "service_unavailable"}
        if state == "running":
            return 200, {"id": task, "status": "IN_PROGRESS", "progress": 40, "output": None}
        return 200, {"id": task, "status": "SUCCEEDED", "progress": 100, "consumed_credits": 20,
                     "output": {"model_urls": {"glb": "https://assets.meshy.ai/a/model.glb"}}}

    # ── https://developers.tripo3d.ai/en/docs ───────────────────────────────
    def tripo(self, method, path, options):
        key = options["headers"]["Authorization"].removeprefix("Bearer ")
        if key not in KEYS:
            return 401, {"code": 1002, "message": "Authentication failed"}
        good = lambda data: (200, {"code": 0, "data": data})  # noqa: E731
        if path == "/account/balance":
            return good({"balance": 0 if key == "empty-key" else 900.0, "frozen": 0})
        if path == "/files":
            name, data, kind = options["files"]["file"]
            assert kind == "image/jpeg"
            _picture(data)
            return good({"file_token": "file-1"})
        if method == "POST":
            body = options["json"]
            if key == "empty-key":
                return 403, {"code": 2010, "message": "Insufficient balance"}
            if key == "prude-key":
                return 400, {"code": 2008, "message": "The input is rejected due to violation of content policy"}
            assert body["model"] == "v3.5-20261108" and body["texture"] is False and body["pbr"] is False
            assert 20_000 <= body["face_limit"] <= 2_000_000
            assert (path, "input" in body) in (("/generation/image-to-model", True), ("/generation/text-to-model", False))
            assert body.get("input", "file-1") == "file-1"
            self.note("tripo", "order", prompt=body.get("prompt"), quality=body["geometry_quality"])
            return good({"task_id": f"t-{key}-{len(self.asked)}"})
        task = path.removeprefix("/tasks/")
        state = self._state(task, key)
        if state == "hiccup":
            return 500, {"code": 1000, "message": "Unknown error on server side"}
        if state == "running":
            return good({"task_id": task, "status": "running", "progress": 55})
        return good({"task_id": task, "status": "success", "progress": 100,
                     "output": {"model_url": "https://cdn.tripo3d.ai/a/model.glb"}})

    # ── https://www.tencentcloud.com/document/product/1284/75540 ────────────
    def hunyuan(self, method, path, options):
        headers, body = options["headers"], options["data"]
        key = re.search(r"Credential=([^/]+)/", headers["Authorization"])[1]
        wrong = lambda code, message: (200, {"Response": {"Error": {"Code": code, "Message": message}, "RequestId": "1"}})  # noqa: E731
        expected = Hunyuan.sign(key, "good-secret", "hunyuan.intl.tencentcloudapi.com", "hunyuan", body, int(headers["X-TC-Timestamp"]))
        if key not in KEYS or headers["Authorization"] != expected:
            return wrong("AuthFailure.SignatureFailure", "The provided credentials could not be validated.")
        assert headers["X-TC-Version"] == "2023-09-01" and headers["X-TC-Region"] == "ap-singapore"
        body = json.loads(body)
        if headers["X-TC-Action"] == "SubmitHunyuanTo3DProJob":
            if key == "empty-key":
                return wrong("ResourceUnavailable.ResourcePackExhausted", "The resource pack is used up.")
            if key == "prude-key":
                return wrong("OperationDenied.ImageIllegalDetected", "The image contains illegal content.")
            assert body["GenerateType"] == "Geometry" and 3000 <= body["FaceCount"] <= 1_500_000
            assert ("Prompt" in body) != ("ImageBase64" in body)
            if "ImageBase64" in body:
                _picture(base64.b64decode(body["ImageBase64"]))
            self.note("hunyuan", "order", prompt=body.get("Prompt"))
            return 200, {"Response": {"JobId": f"h-{key}-{len(self.asked)}", "RequestId": "1"}}
        if body["JobId"] == "0":
            return wrong("InvalidParameterValue", "The job does not exist.")
        state = self._state(body["JobId"], key)
        if state == "hiccup":
            return wrong("RequestLimitExceeded", "Too many requests.")
        done = {"Status": "DONE", "ResultFile3Ds": [
            {"Type": "GLB", "Url": "https://hunyuan-1.cos.ap-singapore.myqcloud.com/a/model.glb"}]}
        return 200, {"Response": done if state == "done" else {"Status": "RUN"}}
