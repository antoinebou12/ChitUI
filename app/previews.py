"""
Pictures and facts about files on a printer.

Printers only report file names. ChitUI remembers the preview, the number of layers, the print
time and the resin of what it sent, and of what it could read on the printer (see transfer.py).
"""
from __future__ import annotations

import hashlib
import io
import json
import re
from pathlib import Path

from loguru import logger

from PIL import Image

from app.studio.goo import HEADER_SIZE, GooError, GooHead

KEEP = 300  # files per printer


class Previews:
    """The previews of one printer."""

    def __init__(self, data_folder: Path, printer_id: str):
        self.root = Path(data_folder) / "previews" / hashlib.sha1(printer_id.encode()).hexdigest()[:16]

    def remember(self, sliced: Path) -> None:
        """Called just before a file is sent. A file ChitUI cannot read simply has no picture."""
        sliced = Path(sliced)
        try:
            self.forget(sliced.name)  # the name may be in use by an older file with a different picture
            if sliced.suffix.lower() == ".goo":
                with open(sliced, "rb") as fh:
                    self.keep(sliced.name, GooHead(fh.read(HEADER_SIZE)))
        except (GooError, OSError) as exc:
            logger.info(f"No preview for {sliced.name}: {exc}")

    def _path(self, name: str) -> Path:
        return self.root / hashlib.sha1(name.encode()).hexdigest()

    def forget(self, name: str) -> None:
        for suffix in (".json", ".png"):
            self._path(name).with_suffix(suffix).unlink(missing_ok=True)

    def keep(self, name: str, goo: GooHead | None) -> None:
        """Remember a file. None means it was read and has nothing to show."""
        facts = {"layers": goo.layers, "layer_height": round(goo.layer_height, 3), "print_time": goo.print_time,
                 "resin_ml": round(goo.volume_mm3 / 1000, 1)} if goo else {}
        self._write(name, {**facts, "read": True}, goo.preview() if goo else None)

    def keep_picture(self, name: str, data: bytes) -> None:
        """Remember what a file looks like, and nothing else about it. Raises OSError if the data is not a picture."""
        try:
            facts = json.loads(self._path(name).with_suffix(".json").read_text("utf-8"))
        except (OSError, ValueError):
            facts = {}
        with Image.open(io.BytesIO(data)) as picture:
            picture.thumbnail((400, 400))
            self._write(name, facts, picture.convert("RGB"))

    def _write(self, name: str, facts: dict, picture: Image.Image | None) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        path = self._path(name)
        path.with_suffix(".png").unlink(missing_ok=True)
        if picture and any(low != high for low, high in picture.getextrema()):  # some slicers leave it empty
            picture.save(path.with_suffix(".png"))
        path.with_suffix(".json").write_text(json.dumps({**facts, "name": name}), "utf-8")
        for old in sorted(self.root.glob("*.json"), key=lambda f: f.stat().st_mtime)[:-KEEP]:
            old.with_suffix(".png").unlink(missing_ok=True)
            old.unlink(missing_ok=True)

    def all(self) -> dict[str, dict]:
        """Facts by file name, each with the key of its picture."""
        found = {}
        for file in self.root.glob("*.json"):
            try:
                info = json.loads(file.read_text("utf-8"))
                found[info["name"]] = {**info, "picture": file.stem if file.with_suffix(".png").exists() else None, "made": int(file.stat().st_mtime)}
            except (OSError, ValueError, KeyError):
                continue
        return found

    def picture(self, key: str) -> Path | None:
        path = self.root / f"{key}.png"
        return path if re.fullmatch(r"[0-9a-f]{40}", key) and path.exists() else None
