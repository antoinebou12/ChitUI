"""The printers ChitUI knows, kept in a file, so that a restart does not forget them."""
from __future__ import annotations

import json
import os
from pathlib import Path
from threading import Lock

from loguru import logger

from app import printers

NEEDED = ("connection", "name", "model", "brand", "ip")
KEPT = NEEDED + ("protocol", "firmware", "manually_added")

_file: Path | None = None
_lock = Lock()


def recall(path: Path) -> dict[str, dict]:
    """The printers in this file. From now on it is kept up to date."""
    global _file
    _file = Path(path)
    try:
        return {pid: p for pid, p in json.loads(_file.read_text("utf-8")).items() if all(map(p.get, NEEDED))}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, AttributeError) as exc:
        logger.error(f"The saved printers cannot be read: {exc}")
        return {}


def remember() -> None:
    """Save the printers as they are now. Called whenever one is added, found, renamed or removed."""
    if not _file:
        return
    with _lock:
        now = json.dumps({pid: {key: p[key] for key in KEPT if key in p} for pid, p in list(printers.items())}, indent=2)
        try:
            if _file.exists() and _file.read_text("utf-8") == now:
                return
            _file.parent.mkdir(parents=True, exist_ok=True)
            partial = _file.with_suffix(".part")
            partial.write_text(now, "utf-8")
            os.replace(partial, _file)
        except OSError as exc:
            logger.warning(f"The printers could not be saved, so a restart will forget the last change: {exc}")
