"""
On-disk library of models. Each model is a folder:

    data/library/<id>/original.stl   as imported or generated
                      model.stl      after rotation and scaling, ready to slice
                      supports.stl   optional
                      print.goo      latest slice
                      thumb.png, source.<ext>, meta.json
"""
from __future__ import annotations

import json
import re
import shutil
import threading
import time
import uuid
from pathlib import Path

import trimesh
from PIL import Image

from app.studio import mesh as meshes

LIFT_MM = 5.0  # gap under a supported model
_ID = re.compile(r"[0-9a-f]{32}")
FILES = {"original.stl", "model.stl", "supports.stl", "print.goo", "thumb.png", "source.png"}


class NotFound(KeyError):
    pass


class Library:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()

    # ── Access ──────────────────────────────────────────────────────────────
    def folder(self, model_id: str) -> Path:
        path = self.root / model_id
        if not _ID.fullmatch(model_id or "") or not (path / "meta.json").exists():
            raise NotFound(model_id)
        return path

    def get(self, model_id: str) -> dict:
        folder = self.folder(model_id)
        meta = json.loads((folder / "meta.json").read_text("utf-8"))
        meta["id"] = model_id
        meta["has_supports"] = (folder / "supports.stl").exists()
        meta["has_picture"] = (folder / "source.png").exists()
        if not (folder / "print.goo").exists():
            meta["slice"] = None
        return meta

    def list(self) -> list[dict]:
        found = []
        for path in self.root.iterdir():
            try:
                found.append(self.get(path.name))
            except (NotFound, json.JSONDecodeError):
                continue  # half-written or foreign folder
        return sorted(found, key=lambda m: m["created"], reverse=True)

    def file(self, model_id: str, name: str) -> Path:
        path = self.folder(model_id) / name
        if name not in FILES or not path.exists():
            raise NotFound(name)
        return path

    def update(self, model_id: str, **changes) -> dict:
        with self._lock:
            folder = self.folder(model_id)
            meta = json.loads((folder / "meta.json").read_text("utf-8"))
            meta.update(changes)
            partial = folder / "meta.json.part"
            partial.write_text(json.dumps(meta, indent=2), "utf-8")
            partial.replace(folder / "meta.json")
        return self.get(model_id)

    def delete(self, model_id: str) -> None:
        with self._lock:
            shutil.rmtree(self.folder(model_id))

    # ── Changes ─────────────────────────────────────────────────────────────
    def add(self, mesh: trimesh.Trimesh, name: str, origin: dict,
            source_image: Path | None = None) -> dict:
        """Store a new model. `origin` says where it came from, including its licence."""
        mesh = meshes.seat(meshes.repair(mesh))
        folder = self.root / uuid.uuid4().hex
        folder.mkdir()
        mesh.export(folder / "original.stl")
        mesh.export(folder / "model.stl")
        if source_image:
            with Image.open(source_image) as image:
                image.thumbnail((1024, 1024))
                image.convert("RGBA").save(folder / "source.png")
        self._save_thumbnail(folder, mesh)
        meta = {
            "name": name.strip()[:120] or "Untitled model",
            "created": time.time(),
            "origin": origin,
            "rotate": [0, 0, 0],
            "report": meshes.analyse(mesh),
            "slice": None,
        }
        (folder / "meta.json").write_text(json.dumps(meta, indent=2), "utf-8")
        return self.get(folder.name)

    def reshape(self, model_id: str, rotate, height: float | None) -> dict:
        """
        Rebuild model.stl from the original with a new rotation and height.
        Without a height the model keeps the scale it already has.
        """
        folder = self.folder(model_id)
        mesh = meshes.transform(meshes.load(folder / "original.stl"), rotate)
        scale = height / mesh.extents[2] if height else self.get(model_id).get("scale", 1.0)
        mesh = meshes.transform(mesh, height=float(mesh.extents[2] * scale))
        self._clear(folder, "supports.stl", "print.goo")
        mesh.export(folder / "model.stl")
        self._save_thumbnail(folder, mesh)
        return self.update(model_id, rotate=list(rotate), scale=scale, report=meshes.analyse(mesh), slice=None)

    def set_supports(self, model_id: str, enabled: bool, spacing: float = 3.0) -> dict:
        folder = self.folder(model_id)
        mesh = meshes.load(folder / "model.stl")
        self._clear(folder, "supports.stl", "print.goo")
        supports = None
        if enabled:
            supports = meshes.build_supports(meshes.seat(mesh, LIFT_MM), spacing)
        if supports is None:
            meshes.seat(mesh)
        else:
            supports.export(folder / "supports.stl")
        mesh.export(folder / "model.stl")
        report = meshes.analyse(mesh)
        if supports is not None:
            report["issues"] = [i for i in report["issues"] if i["code"] != "overhang"]
        return self.update(model_id, report=report, slice=None)

    def printable(self, model_id: str) -> trimesh.Trimesh:
        """The model and its supports as one mesh, exactly as it will be printed."""
        folder = self.folder(model_id)
        parts = [meshes.load(folder / "model.stl")]
        if (folder / "supports.stl").exists():
            parts.append(meshes.load(folder / "supports.stl"))
        return trimesh.util.concatenate(parts)

    @staticmethod
    def _clear(folder: Path, *names: str) -> None:
        for name in names:
            (folder / name).unlink(missing_ok=True)

    @staticmethod
    def _save_thumbnail(folder: Path, mesh: trimesh.Trimesh) -> None:
        meshes.thumbnail(mesh).save(folder / "thumb.png")
