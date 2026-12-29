"""
A message to your phone or chat when a print ends or stops by itself.

One address is all it takes. ChitUI recognises ntfy, Discord and Slack, and sends anything
else plain JSON: {"event", "printer", "file", "message"}.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from threading import Lock, Thread, Timer
from urllib.parse import urlparse

import requests
from loguru import logger

from app import printers

HISTORY_PATIENCE_S = 15  # the printer says why a print failed a moment after it ended
ASKED_FOR_S = 60         # a pause this soon after the user's own click is no news

_file: Path | None = None
_lock = Lock()


class NotifyError(RuntimeError):
    """The message is shown to the user."""


# ── The address ─────────────────────────────────────────────────────────────

def use_file(path: Path) -> None:
    global _file
    _file = Path(path)


def address() -> str:
    try:
        return json.loads(_file.read_text("utf-8")).get("url", "") if _file else ""
    except (FileNotFoundError, ValueError):
        return ""


def set_address(url: str) -> None:
    parts = urlparse(url)
    if url and not (parts.scheme in ("http", "https") and parts.hostname):
        raise NotifyError("Use a full address that starts with https://")
    with _lock:
        _file.parent.mkdir(parents=True, exist_ok=True)
        partial = _file.with_suffix(".part")
        partial.touch(mode=0o600)  # the address is a secret: whoever has it can write to you
        partial.write_text(json.dumps({"url": url}), "utf-8")
        os.replace(partial, _file)


def shown_address() -> str:
    """Enough to recognise the address, without the secret part."""
    parts = urlparse(address())
    return f"{parts.scheme}://{parts.hostname}/…" if parts.hostname else ""


# ── Sending ─────────────────────────────────────────────────────────────────

def send(url: str, event: str, printer: str, file: str, message: str) -> None:
    parts = urlparse(url)
    host, options = (parts.hostname or "").lower(), {}
    if host.endswith(("discord.com", "discordapp.com")) and "/api/webhooks/" in parts.path:
        options["json"] = {"content": message, "allowed_mentions": {"parse": []}}
    elif host == "hooks.slack.com":
        options["json"] = {"text": message}
    elif host.split(".")[0] == "ntfy":
        options = {"data": message.encode(), "headers": {"Title": "ChitUI", "Tags": {"finished": "white_check_mark"}.get(event, "warning")}}
    else:
        options["json"] = {"event": event, "printer": printer, "file": file, "message": message}
    try:
        reply = requests.post(url, timeout=(5, 15), allow_redirects=False, **options)
    except requests.RequestException as exc:
        raise NotifyError(f"{host} could not be reached.") from exc
    if not reply.ok:
        raise NotifyError(f"{host} refused the message (error {reply.status_code}).")


def _announce(pid: str, event: str, message: str, file: str) -> None:
    if not (url := address()):
        return

    def work():
        try:
            send(url, event, printers.get(pid, {}).get("name", ""), file, message)
        except NotifyError as exc:
            logger.warning(f"Message not sent: {exc}")

    Thread(target=work, daemon=True).start()


# ── What is worth a message ─────────────────────────────────────────────────

def follow(pid: str, before: dict) -> None:
    """Called after every status message, with the job as it was before."""
    p = printers[pid]
    if before["machine_status"] != "PRINTING":
        return
    file = (before["current_file"] or "").rsplit("/", 1)[-1] or "the print"
    if p["machine_status"] == "IDLE":
        p["announce"] = {"file": file, "done": (before["print_progress"] or 0) >= 99 or before["print_status"] == "COMPLETE"}
        Timer(HISTORY_PATIENCE_S, history_arrived, (pid,)).start()
    elif p["print_status"] == "PAUSED" != before["print_status"] and time.time() - p.get("paused_here", 0) > ASKED_FOR_S:
        _announce(pid, "paused", f"{p['name']} paused {file} at {p['print_progress'] or 0}%. Have a look.", file)


def history_arrived(pid: str) -> None:
    """The print that just ended is in the history now, with its reason if it failed."""
    p = printers.get(pid) or {}
    ended = p.pop("announce", None)
    if not ended:
        return
    file = ended["file"]
    task = next((t for t in p.get("history") or [] if t["name"] == file), None)
    recent = task and task["begin"] and time.time() - task["begin"] - (task["seconds"] or 0) < 3600
    result = task["result"] if recent and task["result"] != "unknown" else "finished" if ended["done"] else "stopped"
    message = {"finished": f"{p['name']} finished {file}.", "failed": f"{p['name']} failed to print {file}",
               "stopped": f"{p['name']} stopped printing {file}."}[result]
    if result == "failed":
        message += f": {task['reason']}." if task["reason"] else "."
    _announce(pid, result, message, file)
