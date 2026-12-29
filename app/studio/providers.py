"""
Online 3D generators, used with your own API key: Meshy, Tripo and Hunyuan3D (Tencent Cloud).

All three work alike: send a picture or a description, wait, download a GLB. Only the shape is
ordered, because resin prints have one colour and textures cost extra.

A request that makes a model costs credits, so it is sent once and never repeated by itself.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import math
import time
from dataclasses import dataclass
from pathlib import Path

import requests
from loguru import logger
from PIL import Image, ImageOps

from app.studio import sources
from app.studio.jobs import Cancelled, Job

POLL_S = 5.0
TIMEOUT_S = 25 * 60
MAX_PROMPT = 800
PICTURE_PX = 2048


class ProviderError(RuntimeError):
    """
    `kind` says what to do about it:
      trouble   no answer, or not now: asking again may help
      key       the key is wrong
      credits   nothing left to pay with
      failed    this request will not work, but another generator may manage
      declined  against the provider's content rules, so no other generator should be tried
    """

    def __init__(self, message: str, kind: str = "failed"):
        super().__init__(message)
        self.kind = kind


@dataclass
class Task:
    progress: float | None = None  # None when the provider does not say
    model_url: str = ""


class Provider:
    key = name = key_url = note = ""
    fields: tuple[str, ...] = ("key",)
    hosts: tuple[str, ...] = ()       # only these may be downloaded from
    credits: dict[str, int] = {}      # what one model costs, by detail

    def __init__(self, secrets: dict):
        self.secrets = secrets

    # What each provider fills in. `detail` is draft, standard or fine.
    def submit(self, image: bytes | None, prompt: str, detail: str) -> str: ...
    def look(self, task: str) -> Task: ...
    def balance(self) -> int | None: ...

    def withdraw(self, task: str) -> None:
        """Called when the user cancels. Most providers finish, and charge for, what they started."""

    # ── Shared ──────────────────────────────────────────────────────────────

    def _send(self, method: str, url: str, **options) -> tuple[int, dict]:
        headers = {"User-Agent": sources.USER_AGENT, "Accept": "application/json", **options.pop("headers", {})}
        try:
            reply = requests.request(method, url, headers=headers, timeout=(10, 90), allow_redirects=False, **options)
        except requests.RequestException as exc:
            raise ProviderError(f"Could not reach {self.name}. Check the internet connection.", "trouble") from exc
        if reply.status_code in (429, 503):
            raise ProviderError(f"{self.name} is busy or limiting requests. Try again in a minute.", "trouble")
        try:
            body = reply.json()
        except ValueError:
            body = None
        if reply.status_code >= 500 or not isinstance(body, dict):
            raise ProviderError(f"{self.name} is not working properly right now (error {reply.status_code}).", "trouble")
        return reply.status_code, body

    def _wrong_key(self) -> ProviderError:
        return ProviderError(f"{self.name} did not accept the API key.", "key")

    def _no_credits(self) -> ProviderError:
        return ProviderError(f"Your {self.name} account has no credits left, or its plan does not include the API.", "credits")

    def _declined(self) -> ProviderError:
        return ProviderError(f"{self.name} declined this under its content rules, so no model was made.", "declined")

    def _failed(self, reason) -> ProviderError:
        reason = " ".join(str(reason or "").split())[:200].rstrip(".")
        return ProviderError(f"{self.name} could not make this model{f': {reason}' if reason else ''}.")


class Meshy(Provider):
    # https://docs.meshy.ai/en/api/v2/image-to-3d
    key, name = "meshy", "Meshy"
    key_url = "https://www.meshy.ai/developers/keys"
    note = "The API needs a paid Meshy plan"
    hosts = ("meshy.ai",)
    credits = {"draft": 5, "standard": 20, "fine": 25}

    BASE = "https://api.meshy.ai/openapi/v2"

    def _call(self, method: str, path: str, **options) -> dict:
        status, body = self._send(method, self.BASE + path,
                                  headers={"Authorization": f"Bearer {self.secrets['key']}"}, **options)
        if status < 400:
            return body
        code = str(body.get("code") or "")
        if code.startswith("moderation_blocked"):
            raise self._declined()
        if status == 401:
            raise self._wrong_key()
        if status == 402 or code == "plan_upgrade_required":
            raise self._no_credits()
        raise self._failed(body.get("message"))

    def submit(self, image, prompt, detail):
        options = {"should_texture": False, "target_formats": ["glb"], "should_remesh": True,
                   "target_polycount": 100_000 if detail == "draft" else 300_000,  # 300,000 is the most it takes
                   "ai_model": "meshy-6-lite" if detail == "draft" else "latest"}
        if detail == "fine":
            options["geometry_resolution"] = "2k"
        if image is None:
            return self._call("POST", "/text-to-3d", json={"prompt": prompt, **options})["id"]
        picture = "data:image/jpeg;base64," + base64.b64encode(image).decode()
        return self._call("POST", "/image-to-3d", json={"image_url": picture, **options})["id"]

    def look(self, task):
        data = self._call("GET", f"/tasks/{task}")
        if data["status"] in ("FAILED", "CANCELED"):
            error = data.get("task_error") or {}
            if "moderation" in str(error.get("code") or ""):
                raise self._declined()
            raise self._failed(error.get("message"))
        done = data["status"] == "SUCCEEDED"
        return Task((data.get("progress") or 0) / 100, data["output"]["model_urls"]["glb"] if done else "")

    def balance(self):
        return self._call("GET", "/balance")["balance"]

    def withdraw(self, task):
        self._call("DELETE", f"/tasks/{task}")  # refunded while it is still waiting in line


class Tripo(Provider):
    # https://developers.tripo3d.ai/en/docs
    key, name = "tripo", "Tripo"
    key_url = "https://developers.tripo3d.ai/en/keys"
    hosts = ("tripo3d.ai", "tripo3d.com")
    credits = {"draft": 30, "standard": 30, "fine": 45}

    BASE = "https://openapi.tripo3d.ai/v3"
    MODEL = "v3.5-20261108"

    def _call(self, method: str, path: str, **options) -> dict:
        status, body = self._send(method, self.BASE + path,
                                  headers={"Authorization": f"Bearer {self.secrets['key']}"}, **options)
        code = body.get("code")
        if status < 400 and code == 0:
            return body["data"]
        if code == 2008:
            raise self._declined()
        if status == 401 or code in (2, 1002):
            raise self._wrong_key()
        if code == 2010:
            raise self._no_credits()
        raise self._failed(body.get("message"))

    def submit(self, image, prompt, detail):
        options = {"model": self.MODEL, "texture": False, "pbr": False,
                   "geometry_quality": "detailed" if detail == "fine" else "standard",
                   "face_limit": {"draft": 100_000, "standard": 500_000, "fine": 1_000_000}[detail]}
        if image is None:
            return self._call("POST", "/generation/text-to-model", json={"prompt": prompt, **options})["task_id"]
        sent = self._call("POST", "/files", files={"file": ("picture.jpg", image, "image/jpeg")})
        return self._call("POST", "/generation/image-to-model", json={"input": sent["file_token"], **options})["task_id"]

    def look(self, task):
        data = self._call("GET", f"/tasks/{task}")
        status = data["status"]
        if status == "banned" or data.get("error_code") == 2008:
            raise self._declined()
        if status in ("failed", "cancelled", "expired"):
            raise self._failed(data.get("error_message"))
        return Task((data.get("progress") or 0) / 100, data["output"]["model_url"] if status == "success" else "")

    def balance(self):
        return int(self._call("GET", "/account/balance")["balance"])


class Hunyuan(Provider):
    # https://www.tencentcloud.com/document/product/1284/75540
    key, name = "hunyuan", "Hunyuan3D"
    key_url = "https://console.tencentcloud.com/cam/capi"
    note = "From Tencent Cloud International, which gives a SecretId and a SecretKey"
    fields = ("secret_id", "secret_key")
    hosts = ("myqcloud.com", "tencentcos.cn", "tencentcos.com")
    credits = {"draft": 15, "standard": 15, "fine": 15}

    HOST, SERVICE, VERSION, REGION = "hunyuan.intl.tencentcloudapi.com", "hunyuan", "2023-09-01", "ap-singapore"
    SMALLEST_PX = 128

    @staticmethod
    def sign(secret_id: str, secret_key: str, host: str, service: str, body: bytes, now: int) -> str:
        """Tencent's TC3-HMAC-SHA256 `Authorization` header for a JSON POST."""
        day = time.strftime("%Y-%m-%d", time.gmtime(now))
        signed = "content-type;host"
        request = (f"POST\n/\n\ncontent-type:application/json; charset=utf-8\nhost:{host}\n\n{signed}\n"
                   f"{hashlib.sha256(body).hexdigest()}")
        scope = f"{day}/{service}/tc3_request"
        text = f"TC3-HMAC-SHA256\n{now}\n{scope}\n{hashlib.sha256(request.encode()).hexdigest()}"
        key = f"TC3{secret_key}".encode()
        for part in (day, service, "tc3_request"):
            key = hmac.new(key, part.encode(), hashlib.sha256).digest()
        signature = hmac.new(key, text.encode(), hashlib.sha256).hexdigest()
        return f"TC3-HMAC-SHA256 Credential={secret_id}/{scope}, SignedHeaders={signed}, Signature={signature}"

    def _call(self, action: str, **values) -> dict:
        body, now = json.dumps(values).encode(), int(time.time())
        _, answer = self._send("POST", f"https://{self.HOST}", data=body, headers={
            "Authorization": self.sign(self.secrets["secret_id"], self.secrets["secret_key"], self.HOST, self.SERVICE, body, now),
            "Content-Type": "application/json; charset=utf-8", "X-TC-Action": action, "X-TC-Version": self.VERSION,
            "X-TC-Region": self.REGION, "X-TC-Timestamp": str(now)})
        answer = answer.get("Response") or {}
        if "Error" in answer:
            self._raise(answer["Error"].get("Code"), answer["Error"].get("Message"))
        return answer

    def _raise(self, code, message):
        code = str(code or "")
        if "Illegal" in code or "Moderation" in code:
            raise self._declined()
        if code.startswith(("AuthFailure", "UnauthorizedOperation")):
            if "Expire" in code:
                raise ProviderError("Hunyuan3D refused the request because this computer's clock is wrong.", "key")
            raise self._wrong_key()
        if any(word in code for word in ("Exhausted", "ServiceNotActivated", "InArrears", "NotEnough")):
            raise self._no_credits()
        if code.startswith(("RequestLimitExceeded", "LimitExceeded", "ResourceInsufficient")):
            raise ProviderError("Hunyuan3D is busy with your other models. Try again in a minute.", "trouble")
        raise self._failed(message)

    def submit(self, image, prompt, detail):
        source = {"Prompt": prompt} if image is None else {"ImageBase64": base64.b64encode(image).decode()}
        return self._call("SubmitHunyuanTo3DProJob", GenerateType="Geometry", Model="3.1",
                          FaceCount={"draft": 100_000, "standard": 500_000, "fine": 1_000_000}[detail], **source)["JobId"]

    def look(self, task):
        data = self._call("QueryHunyuanTo3DProJob", JobId=task)
        if data["Status"] == "FAIL":
            self._raise(data.get("ErrorCode"), data.get("ErrorMessage"))
        if data["Status"] != "DONE":
            return Task()
        files = data.get("ResultFile3Ds") or []
        return Task(1, next(f["Url"] for f in files if str(f.get("Type")).upper() == "GLB"))

    def balance(self):
        # Tencent has no way to ask for the balance. Asking for a job that does not exist checks the key.
        try:
            self._call("QueryHunyuanTo3DProJob", JobId="0")
        except ProviderError as exc:
            if exc.kind != "failed":
                raise
        return None


PROVIDERS: dict[str, type[Provider]] = {p.key: p for p in (Meshy, Tripo, Hunyuan)}


def describe(keys: sources.KeyStore) -> list[dict]:
    return [{"key": p.key, "name": p.name, "note": p.note, "fields": list(p.fields), "key_url": p.key_url,
             "credits": p.credits, "connected": bool(keys.get(p.key))} for p in PROVIDERS.values()]


def connect(key: str, keys: sources.KeyStore) -> Provider:
    if not (secrets := keys.get(key)):
        raise ProviderError(f"Add your {PROVIDERS[key].name} API key first.")
    return PROVIDERS[key](secrets)


def balance(provider: Provider) -> int | None:
    """Credits left, or None when the provider does not say. Also the way to check a key: it costs nothing."""
    with _readable(provider):
        return provider.balance()


class _readable:
    """A reply without the expected fields means the provider changed something."""

    def __init__(self, provider: Provider):
        self.name = provider.name

    def __enter__(self):
        return self

    def __exit__(self, kind, exc, trace):
        if kind and issubclass(kind, (KeyError, TypeError, ValueError, AttributeError, StopIteration)):
            raise ProviderError(f"{self.name} sent a reply ChitUI does not understand.") from exc


def picture_for(path: Path) -> bytes:
    """
    The picture as every provider takes it. Encoding it again also leaves out what a photo
    says about itself, such as the place and the camera.
    """
    with Image.open(path) as image:
        image = ImageOps.exif_transpose(image).convert("RGBA")
    image.thumbnail((PICTURE_PX, PICTURE_PX))
    if min(image.size) < 256:
        grow = 256 / min(image.size)
        image = image.resize([min(PICTURE_PX, round(side * grow)) for side in image.size], Image.LANCZOS)
    flat = Image.new("RGB", image.size, "white")
    flat.paste(image, mask=image.getchannel("A"))
    out = io.BytesIO()
    flat.save(out, "JPEG", quality=92)
    return out.getvalue()


def generate(provider: Provider, job: Job, folder: Path, *, image: Path | None, prompt: str, detail: str) -> Path:
    """Order a model, wait for it and download it. Returns the GLB file."""
    with _readable(provider):
        job.report(0.02, f"Sending to {provider.name}")
        task = provider.submit(picture_for(image) if image else None, prompt, detail)
        # Written down, because a paid model can still be fetched on the provider's site if ChitUI stops now.
        logger.info(f"{provider.name} is making a model, task {task}")
        try:
            url = _wait(provider, job, task)
        except Cancelled:
            try:
                provider.withdraw(task)
            except ProviderError as exc:
                logger.info(f"Cancelled, but {provider.name} keeps going: {exc}")
            raise
        target = folder / "model.glb"
        for attempt in range(3):
            try:
                sources.download(provider, url, target, progress=lambda f: job.report(0.85 + f * 0.08, "Downloading the model"))
                return target
            except sources.SourceError as exc:
                if attempt == 2:
                    raise ProviderError(f"{provider.name} made the model, but it could not be downloaded. "
                                        f"It is still in your {provider.name} account.") from exc
                _pause(job, POLL_S)
    raise AssertionError("unreachable")


def _pause(job: Job, seconds: float) -> None:
    until = time.monotonic() + seconds
    while (left := until - time.monotonic()) > 0:
        if job.cancel_requested:
            raise Cancelled
        time.sleep(min(left, 0.25))


def _wait(provider: Provider, job: Job, task: str) -> str:
    started, missed = time.monotonic(), 0
    while (waited := time.monotonic() - started) < TIMEOUT_S:
        _pause(job, POLL_S)
        try:
            state, missed = provider.look(task), 0
        except ProviderError as exc:
            # A hiccup while asking does not stop the work on their side.
            missed += 1
            if exc.kind != "trouble" or missed >= 6:
                raise
            continue
        if state.model_url:
            return state.model_url
        done = state.progress if state.progress is not None else 1 - math.exp(-waited / 120)
        job.report(0.05 + 0.8 * done, f"{provider.name} is sculpting the shape")
    raise ProviderError(f"{provider.name} took too long. The model may still appear in your {provider.name} account.")
