"""
Files between ChitUI and a printer: sending them, and reading the previews of files already there.

What real printers do, beyond the specification (thanks to everyone who wrote it down, see the README):
  - every new HTTP connection can take seconds, so one connection carries a whole file
  - the last packet is answered before the file is checked; a rejected file is only reported as an
    `sdcp/error` message, an accepted one by appearing in the file list
  - their web server on the same port hands out the files in both storages, also in part
"""
from __future__ import annotations

import hashlib
import os
import threading
import time
import uuid
from collections import defaultdict
from pathlib import Path
from urllib.parse import quote, urlparse

import requests
from loguru import logger

from app import printers, upload_progress
from app.previews import Previews
from app.printer_manager import _ws_send, answer_to, get_printer_files, update_upload_progress
from app.studio.goo import HEADER_SIZE, GooError, GooHead

CHUNK_SIZE = 1024**2        # set by the protocol
CHECK_S = 240               # the printer reads the whole file again to check it
STORAGE = {"/local": "/media/mmcblk0p3", "/usb": "/media/sda1"}  # as listed by SDCP, as served over HTTP
MAX_THUMBNAIL = 3 * 1024**2
LEARN_AT_ONCE = 12

# "message" in the answer to a packet
REFUSED = {-1: "it expected another part of the file", -2: "it expected another part of the file",
           -3: "it could not open the file. Its storage may be full"}

_cancelled: set[str] = set()
_learning: dict[str, threading.Lock] = defaultdict(threading.Lock)


class TransferError(RuntimeError):
    """The message is shown to the user."""


class TransferCancelled(Exception):
    pass


def _web(printer: dict) -> str:
    return f"http://{printer['ip']}:{printer.get('port', 3030)}"


def _names(printer: dict, folder: str) -> dict[str, dict]:
    listed = printer.get("files", {}).get(folder) or []
    return {(f.get("name") or f.get("FileName") or "").rsplit("/", 1)[-1]: f for f in listed}


# ── Sending ─────────────────────────────────────────────────────────────────

def cancel_upload(task_id: str) -> bool:
    task = upload_progress.get(task_id)
    if not task or task["status"] not in ("starting", "uploading"):
        return False
    _cancelled.add(task_id)
    return True


def upload_file_to_printer(task_id: str, pid: str, filepath: str, previews: Previews | None = None) -> None:
    """Send a sliced file and wait until the printer has checked it. The local file is deleted afterwards."""
    def report(progress: float, status: str, message: str) -> None:
        update_upload_progress(task_id, round(progress), status, message)

    done = upload_progress.get(task_id, {}).get("progress", 0)
    try:
        if pid not in printers:
            raise TransferError("The printer is no longer connected.")
        _send(task_id, pid, Path(filepath), previews, report)
        report(100, "complete", "")
        logger.info(f"{Path(filepath).name} is on {printers[pid]['name']}")
    except TransferCancelled:
        report(done, "cancelled", "Cancelled")
    except TransferError as exc:
        logger.warning(f"Upload to {pid} failed: {exc}")
        report(done, "error", str(exc))
    except Exception as exc:
        logger.exception("Upload failed")
        report(done, "error", f"Something went wrong: {exc}")
    finally:
        _cancelled.discard(task_id)
        try:
            os.remove(filepath)
        except FileNotFoundError:
            pass


def _send(task_id: str, pid: str, path: Path, previews: Previews | None, report) -> None:
    printer, name, size = printers[pid], path.name, path.stat().st_size
    if printer["status"] != "connected":
        raise TransferError(f"{printer['name']} is not connected.")
    kinds = printer.get("file_types")
    if kinds and path.suffix[1:].lower() not in kinds:
        raise TransferError(f"{printer['name']} only reads {' and '.join('.' + k for k in kinds)} files.")

    report(0, "uploading", f"Sending to {printer['name']}")
    with open(path, "rb") as fh:
        checksum = hashlib.md5(usedforsecurity=False)
        while block := fh.read(CHUNK_SIZE):
            checksum.update(block)
    if previews:
        previews.remember(path)

    before = _names(printer, "/local")
    printer.pop("file_error", None)
    form = {"S-File-MD5": checksum.hexdigest(), "Check": 1, "Uuid": str(uuid.uuid4()), "TotalSize": size}
    with requests.Session() as http, open(path, "rb") as fh:
        for offset in range(0, size, CHUNK_SIZE):
            if task_id in _cancelled:
                _ws_send(pid, "TERMINATE_FILE_TRANSFER", {"Uuid": form["Uuid"], "FileName": name})
                raise TransferCancelled
            _send_part(http, f"{_web(printer)}/uploadFile/upload", {**form, "Offset": offset}, name, fh.read(CHUNK_SIZE))
            report(95 * min(size, offset + CHUNK_SIZE) / size, "uploading", f"Sending to {printer['name']}")

    report(96, "checking", "The printer is checking the file")
    _confirm(pid, name, size, before.get(name))


def _send_part(http: requests.Session, url: str, form: dict, name: str, part: bytes) -> None:
    for attempt in range(3):
        try:
            reply = http.post(url, data=form, files={"File": (name, part)}, timeout=(10, 60))
            break
        except requests.RequestException as exc:
            logger.warning(f"Part at {form['Offset']} failed: {exc}")
            if attempt == 2:
                raise TransferError("The connection to the printer was lost.") from exc
            time.sleep(2)
    try:
        answer = reply.json()
    except ValueError:  # some printers answer with an empty page
        answer = {"success": reply.ok}
    if answer.get("success"):
        return
    try:
        code = int(answer["messages"][0]["message"])
    except (KeyError, IndexError, TypeError, ValueError):
        code = None
    if attempt and code == -2:
        return  # the first try did arrive, only its answer was lost
    raise TransferError(f"The printer refused the file{': ' + REFUSED[code] if code in REFUSED else ''}.")


def _confirm(pid: str, name: str, size: int, replaced: dict | None) -> None:
    """Wait for the verdict of the printer. A lost connection comes back by itself."""
    started = time.time()
    while (waited := time.time() - started) < CHECK_S:
        printer = printers.get(pid)
        if not printer:
            raise TransferError("The printer was removed from ChitUI.")
        if printer.get("file_error"):
            raise TransferError(printer.pop("file_error"))
        asked = time.time()
        get_printer_files(pid, "/local")
        time.sleep(0.3 if waited < 3 else 2)
        answered = printer.get("acks", {}).get("258", {}).get("at", 0) >= asked
        listed = _names(printer, "/local").get(name)
        # A file of the same name was there before: its size tells them apart, or else some patience.
        fresh = listed and (not replaced or size in (listed.get("usedSize"), listed.get("FileSize")) or waited > 20)
        if answered and fresh and printer.get("machine_status") not in ("FILE_TRANSFERRING", "FILE_CHECKING"):
            return
    raise TransferError("The printer received the file but does not list it. Its screen may say why.")


# ── Looking at files that are already on the printer ────────────────────────

def _still_there(pid: str, folder: str, name: str) -> bool:
    """Ask the printer itself: files can be deleted on its own screen."""
    asked = time.time()
    answered = pid in printers and get_printer_files(pid, folder) and answer_to(pid, "FILE_LIST", asked, patience=6)
    return bool(answered) and name in _names(printers[pid], folder)


def learn(pid: str, folder: str, previews: Previews) -> dict[str, dict]:
    """
    Read the previews of files ChitUI did not send, and of past prints. Returns all that is known.

    Only the first 200 KB of a .goo file are needed. A printer that does not offer its files is not
    asked again until it reconnects.
    """
    printer = printers[pid]
    with _learning[pid]:
        known = previews.all()
        if printer.get("shares_files") is False or printer["status"] != "connected" or any(
                t["printer_id"] == pid and t["status"] in ("uploading", "checking") for t in list(upload_progress.values())):
            return known
        with requests.Session() as http:
            wanted = [n for n, f in _names(printer, folder).items() if f.get("type") != 0 and n.lower().endswith(".goo")
                      and not known.get(n, {}).get("read") and "layers" not in known.get(n, {})]  # only a picture is not enough
            for name in wanted[:LEARN_AT_ONCE]:
                try:
                    head = _fetch(http, printer, f"{folder}/{name}", HEADER_SIZE)
                except (requests.RequestException, TransferError) as exc:
                    logger.info(f"{printer['name']} did not hand out {name}: {exc}")
                    if not printer.get("shares_files") and _still_there(pid, folder, name):
                        printer["shares_files"] = False
                        break
                    continue
                printer["shares_files"] = True
                try:
                    previews.keep(name, GooHead(head))
                except GooError as exc:
                    logger.info(f"No preview for {name}: {exc}")
                    previews.keep(name, None)
            known = previews.all()
            for task in [t for t in printer.get("history") or [] if t.get("picture") and not known.get(t["name"], {}).get("picture")][:LEARN_AT_ONCE]:
                try:
                    reply = http.get(task["picture"], timeout=(10, 20), stream=True, allow_redirects=False)
                    reply.raise_for_status()
                    previews.keep_picture(task["name"], reply.raw.read(MAX_THUMBNAIL))
                except (requests.RequestException, OSError) as exc:
                    logger.info(f"No picture of {task['name']}: {exc}")
        return previews.all()


def web_address(printer: dict, path: str) -> str:
    """
    Where the printer's web server has a file from its lists. That server hands out everything on
    the printer, its Wi-Fi password included, so only sliced files inside the two storages are asked for.
    """
    root = next((r for r in STORAGE if path.startswith(r + "/")), None)
    inside = path[len(root) + 1:] if root else ""
    if not inside.lower().endswith((".goo", ".ctb", ".prz")) or any(part in ("", ".", "..") for part in inside.split("/")):
        raise TransferError("That is not a sliced file on the printer.")
    return f"{_web(printer)}{STORAGE[root]}/{quote(inside)}"


def _fetch(http: requests.Session, printer: dict, path: str, size: int) -> bytes:
    with http.get(web_address(printer, path), headers={"Range": f"bytes=0-{size - 1}"}, timeout=(10, 30),
                  stream=True, allow_redirects=False) as reply:
        if reply.status_code not in (200, 206):
            raise TransferError(f"error {reply.status_code}")
        return reply.raw.read(size)


def on_printer(url, printer: dict) -> str | None:
    """`url` if it points to the printer itself, else nothing. Printers send addresses that ChitUI opens or links."""
    try:
        parts = urlparse(str(url or ""))
        return url if parts.scheme == "http" and parts.hostname == printer["ip"] else None
    except ValueError:
        return None
