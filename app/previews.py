"""
Pictures and facts about files on a printer.

Printers only report file names. ChitUI remembers what it sent: the preview, the
number of layers, the print time and the resin, read from the .goo file itself.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from loguru import logger

from app.studio.goo import GooError, GooReader

KEEP = 300  # files per printer


class Previews:
    """The previews of one printer."""

    def __init__(self, data_folder: Path, printer_id: str):
        self.root = Path(data_folder) / "previews" / hashlib.sha1(printer_id.encode()).hexdigest()[:16]

    def remember(self, sliced: Path) -> None:
        """Called just before a file is sent. A file ChitUI cannot read simply has no picture."""
        sliced = Path(sliced)
        path = self.root / hashlib.sha1(sliced.name.encode()).hexdigest()
        try:
            # The name may be in use by an older file with a different picture.
            path.with_suffix(".json").unlink(missing_ok=True)
            if sliced.suffix.lower() != ".goo":
                return
            goo = GooReader(sliced)
            self.root.mkdir(parents=True, exist_ok=True)
            picture = goo.preview()
            path.with_suffix(".png").unlink(missing_ok=True)
            if any(low != high for low, high in picture.getextrema()):  # some slicers leave it empty
                picture.save(path.with_suffix(".png"))
            path.with_suffix(".json").write_text(json.dumps({
                "name": sliced.name, "layers": goo.layers, "layer_height": round(goo.layer_height, 3),
                "print_time": goo.print_time, "resin_ml": round(goo.volume_mm3 / 1000, 1),
            }), "utf-8")
            for old in sorted(self.root.glob("*.json"), key=lambda f: f.stat().st_mtime)[:-KEEP]:
                old.with_suffix(".png").unlink(missing_ok=True)
                old.unlink(missing_ok=True)
        except (GooError, OSError) as exc:
            logger.info(f"No preview for {sliced.name}: {exc}")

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
