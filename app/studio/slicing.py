"""
Mesh to .goo slicing.

A 12K layer is ~59 million pixels, so layers are never drawn. For each scanline
we compute where the mesh outline crosses it, track the winding number from left
to right, and emit the solid spans directly as run lengths. Overlapping shells
(a model plus its supports) merge naturally because any non-zero winding is solid.
"""
from __future__ import annotations

import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable

import numpy as np
import trimesh

from app.studio.goo import ENDING, GooHeader, PrintSettings, encode_runs, pack_header, write_layer

RESIN_DENSITY = 1.1  # g/ml, typical for standard resin


@dataclass(frozen=True)
class PrinterProfile:
    key: str
    name: str
    width_px: int
    height_px: int
    width_mm: float
    depth_mm: float
    height_mm: float
    mirror_x: bool = True  # parts hang upside down, so Elegoo screens need a flipped image


# Screen and plate sizes from the UVtools printer profiles (sn4k3/UVtools).
PROFILES = {
    p.key: p for p in (
        PrinterProfile("saturn4ultra16k", "Elegoo Saturn 4 Ultra 16K", 15120, 6230, 211.68, 118.37, 220),
        PrinterProfile("saturn4ultra", "Elegoo Saturn 4 Ultra 12K", 11520, 5120, 218.88, 122.88, 220),
        PrinterProfile("saturn4", "Elegoo Saturn 4", 11520, 5120, 218.88, 122.88, 220),
        PrinterProfile("saturn3ultra", "Elegoo Saturn 3 Ultra", 11520, 5120, 218.88, 122.88, 260),
        PrinterProfile("saturn3", "Elegoo Saturn 3", 11520, 5120, 218.88, 122.88, 250),
        PrinterProfile("mars5", "Elegoo Mars 5", 4098, 2560, 143.43, 89.6, 150),
        PrinterProfile("mars5ultra", "Elegoo Mars 5 Ultra", 8520, 4320, 153.36, 77.76, 165),
        PrinterProfile("mars4ultra", "Elegoo Mars 4 Ultra", 8520, 4320, 153.36, 77.76, 165),
        PrinterProfile("mars4", "Elegoo Mars 4", 8520, 4320, 153.36, 77.76, 175),
        PrinterProfile("mars4max", "Elegoo Mars 4 Max", 5760, 3600, 195.84, 122.4, 150),
        PrinterProfile("jupiter2", "Elegoo Jupiter 2", 15120, 6230, 302.4, 161.98, 300),
    )
}


class SliceError(ValueError):
    """The model cannot be sliced as requested."""


class LayerSlicer:
    """Cuts a mesh into lit-pixel spans, one layer at a time."""

    def __init__(self, mesh: trimesh.Trimesh, profile: PrinterProfile):
        self.profile = profile
        self.triangles = np.asarray(mesh.triangles, dtype=np.float64)
        z = self.triangles[:, :, 2]
        order = np.argsort(z.min(axis=1))
        self.triangles = self.triangles[order]
        self.z_min = self.triangles[:, :, 2].min(axis=1)
        self.z_max = self.triangles[:, :, 2].max(axis=1)
        # Without consistent orientation winding numbers mean nothing; use even-odd.
        self.even_odd = not mesh.is_winding_consistent

    def segments(self, z: float) -> np.ndarray:
        """Outline of the cut at height z as directed segments, shape (n, 2, 2)."""
        candidates = slice(0, np.searchsorted(self.z_min, z, side="right"))
        tri = self.triangles[candidates][self.z_max[candidates] > z]
        if not len(tri):
            return np.empty((0, 2, 2))
        above = tri[:, :, 2] > z
        # Rotate each triangle so the vertex alone on its side of the plane is first.
        lone_above = above.sum(axis=1) == 1
        lone = np.where(lone_above, above.argmax(axis=1), (~above).argmax(axis=1))
        rows = np.arange(len(tri))
        a = tri[rows, lone]
        b = tri[rows, (lone + 1) % 3]
        c = tri[rows, (lone + 2) % 3]

        def cut(p, q):
            t = (z - p[:, 2]) / (q[:, 2] - p[:, 2])
            return p[:, :2] + t[:, None] * (q[:, :2] - p[:, :2])

        ab, ac = cut(a, b), cut(a, c)
        # Keep the solid on the same side of every segment.
        first = np.where(lone_above[:, None], ab, ac)
        second = np.where(lone_above[:, None], ac, ab)
        return np.stack([first, second], axis=1)

    def spans(self, z: float) -> tuple[np.ndarray, np.ndarray]:
        """Lit pixel ranges [start, end) of the row-major LCD image at height z."""
        p = self.profile
        empty = np.empty(0, dtype=np.int64)
        seg = self.segments(z)
        if not len(seg):
            return empty, empty

        x = (seg[:, :, 0] / p.width_mm + 0.5) * p.width_px
        if p.mirror_x:
            x = p.width_px - x
        y = (0.5 - seg[:, :, 1] / p.depth_mm) * p.height_px

        # Rows whose centre (r + 0.5) lies in [min y, max y) of each segment.
        low, high = y.min(axis=1), y.max(axis=1)
        first = np.maximum(np.ceil(low - 0.5), 0).astype(np.int64)
        last = np.minimum(np.ceil(high - 0.5), p.height_px).astype(np.int64)
        count = np.maximum(last - first, 0)
        if not count.any():
            return empty, empty
        which = np.repeat(np.arange(len(seg)), count)
        within = np.arange(count.sum()) - np.repeat(np.cumsum(count) - count, count)
        row = first[which] + within
        x0, x1, y0, y1 = x[which, 0], x[which, 1], y[which, 0], y[which, 1]
        cross = x0 + (row + 0.5 - y0) * (x1 - x0) / (y1 - y0)
        sign = np.where(y1 > y0, 1, -1)

        order = np.lexsort((cross, row))
        row, cross, sign = row[order], cross[order], sign[order]
        if self.even_odd:
            sign = np.ones_like(sign)
        total = np.cumsum(sign)
        new_row = np.empty(len(row), dtype=bool)
        new_row[0] = True
        new_row[1:] = row[1:] != row[:-1]
        # Restart the count on each row so a hole in the mesh cannot smear downwards.
        base = np.maximum.accumulate(np.where(new_row, np.arange(len(row)), 0))
        winding = total - (total[base] - sign[base])
        inside = (winding % 2 != 0) if self.even_odd else (winding != 0)
        inside[:-1] &= ~new_row[1:]
        inside[-1] = False

        pixel = np.clip(np.ceil(cross - 0.5), 0, p.width_px).astype(np.int64)
        left = np.flatnonzero(inside)
        start = row[left] * p.width_px + pixel[left]
        end = row[left] * p.width_px + pixel[left + 1]
        keep = end > start
        start, end = start[keep], end[keep]
        if len(start) > 1:  # join spans that touch
            gap = start[1:] > end[:-1]
            start = start[np.concatenate(([True], gap))]
            end = end[np.concatenate((gap, [True]))]
        return start, end


def check_fit(mesh: trimesh.Trimesh, profile: PrinterProfile) -> None:
    low, high = mesh.bounds
    over = []
    if high[0] > profile.width_mm / 2 or low[0] < -profile.width_mm / 2:
        over.append(f"width {high[0] - low[0]:.1f} mm (plate {profile.width_mm:.0f} mm)")
    if high[1] > profile.depth_mm / 2 or low[1] < -profile.depth_mm / 2:
        over.append(f"depth {high[1] - low[1]:.1f} mm (plate {profile.depth_mm:.0f} mm)")
    if high[2] > profile.height_mm:
        over.append(f"height {high[2]:.1f} mm (maximum {profile.height_mm:.0f} mm)")
    if over:
        raise SliceError("The model does not fit the printer: " + ", ".join(over))


def arrange(size: tuple[float, float], copies: int, profile: PrinterProfile, gap: float = 3.0) -> list[list[float]]:
    """Where to put `copies` of a part of this width and depth: centred rows, as square as the plate allows."""
    width, depth = size
    plate = profile.width_mm, profile.depth_mm

    def block(columns):
        rows = -(-copies // columns)
        return columns * (width + gap) - gap, rows * (depth + gap) - gap

    fitting = [c for c in range(1, copies + 1) if block(c)[0] <= plate[0] and block(c)[1] <= plate[1]]
    if not fitting:
        room = int((plate[0] + gap) // (width + gap)) * int((plate[1] + gap) // (depth + gap))
        raise SliceError(f"{copies} copies do not fit the plate. There is room for {room}." if room
                         else "The model is larger than the plate of this printer.")
    columns = min(fitting, key=lambda c: max(block(c)))
    rows = -(-copies // columns)
    return [[((i % columns) - (columns - 1) / 2) * (width + gap), ((rows - 1) / 2 - i // columns) * (depth + gap)]
            for i in range(copies)]


def slice_to_goo(
    mesh: trimesh.Trimesh,
    output: Path,
    profile: PrinterProfile,
    settings: PrintSettings,
    preview=None,
    progress: Callable[[float], None] = lambda fraction: None,
) -> dict:
    """Slice `mesh` (millimetres, Z up, resting on Z=0) and write a .goo file."""
    check_fit(mesh, profile)
    layers = int(np.ceil(round(mesh.bounds[1][2] / settings.layer_height, 4)))
    if layers < 1:
        raise SliceError("The model is thinner than one layer")

    slicer = LayerSlicer(mesh, profile)
    pixels = profile.width_px * profile.height_px
    pixel_area = profile.width_mm / profile.width_px * profile.depth_mm / profile.height_px
    header = GooHeader(
        layers=layers,
        width_px=profile.width_px, height_px=profile.height_px,
        width_mm=profile.width_mm, depth_mm=profile.depth_mm, height_mm=profile.height_mm,
        mirror_x=profile.mirror_x, settings=settings, printer_name=profile.name,
        print_time=settings.print_time(layers),
    )

    output = Path(output)
    partial = output.with_suffix(".part")
    areas = []
    empty_layers = 0
    with open(partial, "wb") as fh:
        fh.write(pack_header(header, preview))
        for i in range(layers):
            start, end = slicer.spans((i + 0.5) * settings.layer_height)
            solid = int((end - start).sum())
            areas.append(solid * pixel_area)
            empty_layers += solid == 0
            write_layer(fh, i, settings, encode_runs(start, end, pixels))
            if i % 10 == 0:
                progress(i / layers)
        fh.write(ENDING)
        # Volume is only known now; the header has a fixed size, so rewrite it.
        header.volume_mm3 = sum(areas) * settings.layer_height
        header.weight_g = header.volume_mm3 / 1000 * RESIN_DENSITY
        fh.seek(0)
        fh.write(pack_header(header, preview))
    if not any(areas):
        partial.unlink()
        raise SliceError("Nothing to print: every layer came out empty")
    partial.replace(output)
    progress(1.0)
    sampled = np.unique(np.linspace(0, layers - 1, 240).round().astype(int))
    low, high = mesh.bounds
    return {
        "layers": layers,
        "empty_layers": empty_layers,
        "print_time": header.print_time,
        "resin_ml": round(header.volume_mm3 / 1000, 2),
        "file_size": output.stat().st_size,
        "profile": profile.key,
        "layer_height": settings.layer_height,
        "settings": asdict(settings),
        "made": time.time(),
        "bounds_mm": [low[:2].tolist(), high[:2].tolist()],
        # Lit area in mm² of evenly spread layers: [layer number, area]
        "areas": [[int(i) + 1, round(areas[i], 1)] for i in sampled],
        "largest_mm2": round(max(areas), 1),
    }
