"""
Live picture from a printer's camera.

SDCP printers answer the "video stream" command with an RTSP address, which no
browser can play. ffmpeg turns it into JPEGs that an <img> can show. Printers
allow one or two streams, so everyone watching a printer shares one.

A stream has to be ended politely. One that is cut off keeps its place in the printer until the
printer is switched off, and after two of those nobody can watch any more.
"""
from __future__ import annotations

import shutil
import subprocess
import time
from threading import Thread
from typing import Iterator
from urllib.parse import urlparse

import gevent
from gevent.lock import BoundedSemaphore
from loguru import logger

from app import printers
from app.constants import CMD
from app.printer_manager import answer_to, set_camera_status

BOUNDARY = "picture"
PATIENCE_S = 20  # for the first picture, and between pictures
GOODBYE_S = 3
REFUSED = {1: "Another app is already watching this camera. If not, switch the printer off and on.", 2: "This printer has no camera connected."}

_cameras: dict[str, "Camera"] = {}
_opening = BoundedSemaphore()


class CameraError(RuntimeError):
    """The message is shown to the user."""


def ffmpeg_command(address: str) -> list[str]:
    # Printers put wrong times into the stream, hence the clock of this computer.
    return ["ffmpeg", "-loglevel", "error", "-use_wallclock_as_timestamps", "1", "-i", address, "-an",
            "-vf", "fps=8,scale='min(1280,iw)':-2", "-c:v", "mjpeg", "-q:v", "6", "-f", "image2pipe", "pipe:1"]


class Camera:
    def __init__(self, printer_id: str, address: str):
        self.printer_id = printer_id
        self.picture: bytes | None = None
        self.count = 0
        self.watchers = 0
        self.last = time.time()
        self.process = subprocess.Popen(
            ffmpeg_command(address), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            stdin=subprocess.PIPE, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        """Cut ffmpeg's output into JPEGs. 0xFFD9 never occurs inside JPEG data, only at the end."""
        buffer = bytearray()
        while chunk := self.process.stdout.read1(1 << 16):
            buffer += chunk
            while (end := buffer.find(b"\xff\xd9")) >= 0:
                self.picture = bytes(buffer[:end + 2])
                self.count += 1
                self.last = time.time()
                del buffer[:end + 2]

    @property
    def alive(self) -> bool:
        return self.process.poll() is None and time.time() - self.last < PATIENCE_S

    def _stop(self) -> None:
        """ "q" makes ffmpeg say goodbye to the printer; killing it would not."""
        try:
            self.process.stdin.write(b"q")
            self.process.stdin.close()
            self.process.wait(GOODBYE_S)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            self.process.kill()

    def close(self) -> None:
        Thread(target=self._stop, daemon=True).start()
        if _cameras.get(self.printer_id) is self:
            del _cameras[self.printer_id]
            if self.printer_id in printers:
                set_camera_status(self.printer_id, False)
            logger.info(f"Camera of {self.printer_id} closed")

    def close_if_unwatched(self) -> None:
        if not self.watchers:
            self.close()


def open_camera(printer_id: str) -> Camera:
    """The running camera of a printer, started if needed. Returns once there is a picture."""
    with _opening:
        camera = _cameras.get(printer_id)
        if camera and camera.alive:
            return camera
        if camera:
            camera.close()
        address = _ask_for_address(printer_id)
        crowded = printers[printer_id]["acks"][str(CMD["VIDEO_STREAM"])]["ack"] == 1
        camera = _cameras[printer_id] = Camera(printer_id, address)
        while not camera.count:
            if not camera.alive:
                camera.close()
                raise CameraError(REFUSED[1] if crowded else "The camera did not send a picture.")
            gevent.sleep(0.1)
        gevent.spawn_later(PATIENCE_S, camera.close_if_unwatched)
        return camera


def _ask_for_address(printer_id: str) -> str:
    if not shutil.which("ffmpeg"):
        raise CameraError("The camera needs ffmpeg on the computer that runs ChitUI. Install it, then try again.")
    printer = printers[printer_id]
    asked = time.time()
    if not set_camera_status(printer_id, True):
        raise CameraError("The printer is not connected.")
    answer = answer_to(printer_id, "VIDEO_STREAM", asked, patience=8)
    if not answer:
        raise CameraError("The printer did not answer.")
    if answer["ack"] == 1:
        # "Too many viewers" is often about places that are long free. The stream itself knows better.
        return f"rtsp://{printer['ip']}:554/video"
    if answer["ack"]:
        raise CameraError(REFUSED.get(answer["ack"], "The printer could not start its camera."))
    return check_address(answer.get("video"), printer["ip"])


def check_address(address: str | None, printer_ip: str) -> str:
    """ffmpeg opens files and any protocol, so only hand it a stream on the printer itself."""
    try:
        parts = urlparse(address or "")
        usable = parts.scheme == "rtsp" and parts.hostname == printer_ip
    except ValueError:
        usable = False
    if not usable:
        raise CameraError("The printer gave no usable camera address.")
    return address


def pictures(camera: Camera) -> Iterator[bytes]:
    """Every new picture as a multipart part, until the browser stops listening."""
    camera.watchers += 1
    shown = 0
    try:
        while camera.alive:
            if camera.count == shown:
                gevent.sleep(0.04)
                continue
            shown, picture = camera.count, camera.picture
            yield (f"--{BOUNDARY}\r\nContent-Type: image/jpeg\r\nContent-Length: {len(picture)}\r\n\r\n".encode()
                   + picture + b"\r\n")
    finally:
        camera.watchers -= 1
        camera.close_if_unwatched()
