"""
Mesh loading, repair, printability checks, supports and thumbnails.

Convention everywhere in Studio: millimetres, Z up, centred on X/Y, resting on Z=0.
"""
from __future__ import annotations

import zipfile
from pathlib import Path

import numpy as np
import trimesh
from loguru import logger
from PIL import Image, ImageFilter

MESH_EXTENSIONS = {".stl", ".obj", ".3mf", ".glb", ".ply"}
MAX_UNZIPPED = 1024**3
MAX_FACES = 2_000_000
OVERHANG = np.cos(np.radians(45))  # faces pointing down more steeply than this need support


class MeshError(ValueError):
    """The file cannot be used as a printable model."""


def load(path: Path) -> trimesh.Trimesh:
    """Load a mesh file, or the largest mesh inside a .zip."""
    path = Path(path)
    if path.suffix.lower() == ".zip":
        path = _largest_mesh_in_zip(path)
    if path.suffix.lower() not in MESH_EXTENSIONS:
        raise MeshError(f"Unsupported file type: {path.suffix or 'none'}")
    try:
        mesh = trimesh.load(path, force="mesh", process=True, skip_materials=True)
    except Exception as exc:
        logger.info(f"Unreadable model: {exc}")
        raise MeshError("This file cannot be read as a 3D model. It may be damaged.") from exc
    if not isinstance(mesh, trimesh.Trimesh) or not len(mesh.faces):
        raise MeshError("This file contains no 3D surfaces. It may be empty or damaged.")
    if len(mesh.faces) > MAX_FACES:
        raise MeshError(f"This model has {len(mesh.faces):,} triangles. The limit is {MAX_FACES:,}.")
    if not np.isfinite(mesh.vertices).all():
        raise MeshError("This file contains invalid coordinates. It may be damaged.")
    return trimesh.Trimesh(mesh.vertices, mesh.faces, process=True)


def _largest_mesh_in_zip(path: Path) -> Path:
    try:
        with zipfile.ZipFile(path) as archive:
            meshes = [i for i in archive.infolist()
                      if Path(i.filename).suffix.lower() in MESH_EXTENSIONS and not i.is_dir()]
            if not meshes:
                raise MeshError("The archive contains no STL, OBJ, 3MF, GLB or PLY file")
            best = max(meshes, key=lambda i: i.file_size)
            if best.file_size > MAX_UNZIPPED:
                raise MeshError("The model inside the archive is too large")
            # Fixed output name: never trust paths stored inside an archive.
            target = path.with_name("unzipped" + Path(best.filename).suffix.lower())
            with archive.open(best) as src, open(target, "wb") as dst:
                remaining = MAX_UNZIPPED
                while chunk := src.read(1 << 20):
                    remaining -= len(chunk)
                    if remaining < 0:
                        raise MeshError("The model inside the archive is too large")
                    dst.write(chunk)
            return target
    except zipfile.BadZipFile as exc:
        raise MeshError("The archive is damaged") from exc


def repair(mesh: trimesh.Trimesh) -> trimesh.Trimesh:
    """Fix what can be fixed safely: duplicates, slivers, small holes, flipped normals."""
    mesh.merge_vertices()
    mesh.update_faces(mesh.nondegenerate_faces())
    mesh.update_faces(mesh.unique_faces())
    mesh.remove_unreferenced_vertices()
    if not mesh.is_watertight:
        trimesh.repair.fill_holes(mesh)
    trimesh.repair.fix_normals(mesh, multibody=True)
    return mesh


def seat(mesh: trimesh.Trimesh, lift: float = 0.0) -> trimesh.Trimesh:
    """Centre on the plate and rest on Z=lift."""
    low, high = mesh.bounds
    centre = (low + high) / 2
    mesh.apply_translation([-centre[0], -centre[1], lift - low[2]])
    return mesh


def y_up_to_z_up(mesh: trimesh.Trimesh) -> trimesh.Trimesh:
    mesh.apply_transform(trimesh.transformations.rotation_matrix(np.pi / 2, [1, 0, 0]))
    return mesh


def transform(mesh: trimesh.Trimesh, rotate=(0, 0, 0), height: float | None = None) -> trimesh.Trimesh:
    """Rotate by degrees around X, Y, Z, then scale uniformly to a height in mm."""
    for angle, axis in zip(rotate, np.eye(3)):
        if angle:
            mesh.apply_transform(trimesh.transformations.rotation_matrix(np.radians(angle), axis))
    if height:
        mesh.apply_scale(height / mesh.extents[2])
    return seat(mesh)


def analyse(mesh: trimesh.Trimesh) -> dict:
    """Facts and plain-language warnings about printing this mesh in resin."""
    size = mesh.extents
    closed = bool(mesh.is_watertight and mesh.is_winding_consistent)
    down = (mesh.face_normals[:, 2] < -OVERHANG) & (mesh.triangles_center[:, 2] > 0.3)
    overhang = float(mesh.area_faces[down].sum())
    bodies = int(trimesh.graph.connected_component_labels(
        mesh.face_adjacency, node_count=len(mesh.faces)).max() + 1)

    issues = []
    if not closed:
        issues.append({"level": "warning", "code": "open",
                       "text": "The surface has holes, so some layers may slice incorrectly."})
    if overhang > 5:
        issues.append({"level": "warning", "code": "overhang",
                       "text": f"{overhang:.0f} mm² of steep overhang. Add supports before printing."})
    if size.min() < 0.5:
        issues.append({"level": "warning", "code": "thin",
                       "text": f"Only {size.min():.2f} mm thick at its thinnest side."})
    return {
        "size_mm": [round(float(v), 2) for v in size],
        "triangles": len(mesh.faces),
        "bodies": bodies,
        "closed": closed,
        "volume_ml": round(abs(float(mesh.volume)) / 1000, 2) if closed else None,
        "overhang_mm2": round(overhang, 1),
        "issues": issues,
    }


# ── Supports ────────────────────────────────────────────────────────────────

def support_points(mesh: trimesh.Trimesh, spacing: float) -> np.ndarray:
    """Points on the underside that would otherwise print in mid-air."""
    centres = mesh.triangles_center
    down = np.flatnonzero((mesh.face_normals[:, 2] < -OVERHANG) & (centres[:, 2] > 0.3))
    points = np.empty((0, 3))
    if len(down):
        area = mesh.area_faces[down]
        count = int(min(np.ceil(area.sum() / spacing**2) * 6, 20_000))
        rng = np.random.default_rng(0)
        picked = down[rng.choice(len(down), size=count, p=area / area.sum())]
        a, b = np.sort(rng.random((2, count)), axis=0)
        weights = np.stack([a, b - a, 1 - b], axis=1)
        points = np.einsum("ij,ijk->ik", weights, mesh.triangles[picked])

    # Local low points start as islands even when they are tiny, so they go first.
    edges = mesh.edges_unique
    z = mesh.vertices[:, 2]
    lowest = np.full(len(z), np.inf)
    np.minimum.at(lowest, edges[:, 0], z[edges[:, 1]])
    np.minimum.at(lowest, edges[:, 1], z[edges[:, 0]])
    minima = mesh.vertices[(z < lowest) & (z > 0.3)]
    points = np.vstack([minima, points])

    kept: list[np.ndarray] = []
    grid: dict[tuple, list[np.ndarray]] = {}
    for p in points:
        cell = tuple(np.floor(p / spacing).astype(int))
        near = (q for dx in (-1, 0, 1) for dy in (-1, 0, 1) for dz in (-1, 0, 1)
                for q in grid.get((cell[0] + dx, cell[1] + dy, cell[2] + dz), ()))
        if all(((p - q) ** 2).sum() >= spacing**2 for q in near):
            grid.setdefault(cell, []).append(p)
            kept.append(p)
    return np.array(kept).reshape(-1, 3)


def surface_below(mesh: trimesh.Trimesh, points: np.ndarray, clearance: float = 0.5) -> np.ndarray:
    """Height of the first surface under each point, or 0 for the build plate."""
    tri = mesh.triangles
    a, b, c = tri[:, 0], tri[:, 1], tri[:, 2]
    det = (b[:, 1] - c[:, 1]) * (a[:, 0] - c[:, 0]) + (c[:, 0] - b[:, 0]) * (a[:, 1] - c[:, 1])
    usable = np.abs(det) > 1e-12
    a, b, c, det = a[usable], b[usable], c[usable], det[usable]
    low, high = tri[usable].min(axis=1), tri[usable].max(axis=1)
    floor = np.zeros(len(points))
    for i, (px, py, pz) in enumerate(points):
        hit = np.flatnonzero((low[:, 0] <= px) & (high[:, 0] >= px) & (low[:, 1] <= py)
                             & (high[:, 1] >= py) & (low[:, 2] < pz - clearance))
        if not len(hit):
            continue
        A, B, C, D = a[hit], b[hit], c[hit], det[hit]
        u = ((B[:, 1] - C[:, 1]) * (px - C[:, 0]) + (C[:, 0] - B[:, 0]) * (py - C[:, 1])) / D
        v = ((C[:, 1] - A[:, 1]) * (px - C[:, 0]) + (A[:, 0] - C[:, 0]) * (py - C[:, 1])) / D
        w = 1 - u - v
        inside = (u >= 0) & (v >= 0) & (w >= 0)
        z = (u * A[:, 2] + v * B[:, 2] + w * C[:, 2])[inside]
        z = z[z < pz - clearance]
        if len(z):
            floor[i] = z.max()
    return floor


def _lathe(rings: list[tuple[float, float]], sides: int = 10) -> trimesh.Trimesh:
    """Closed solid of revolution from (radius, z) rings, bottom to top."""
    angle = np.linspace(0, 2 * np.pi, sides, endpoint=False)
    circle = np.stack([np.cos(angle), np.sin(angle)], axis=1)
    vertices = [np.column_stack([circle * r, np.full(sides, z)]) for r, z in rings]
    vertices += [[[0, 0, rings[0][1]]], [[0, 0, rings[-1][1]]]]
    i = np.arange(sides)
    j = (i + 1) % sides
    faces = []
    for k in range(len(rings) - 1):
        lower, upper = k * sides, (k + 1) * sides
        faces.append(np.stack([lower + i, lower + j, upper + j], axis=1))
        faces.append(np.stack([lower + i, upper + j, upper + i], axis=1))
    bottom, top = len(rings) * sides, len(rings) * sides + 1
    faces.append(np.stack([np.full(sides, bottom), j, i], axis=1))
    last = (len(rings) - 1) * sides
    faces.append(np.stack([np.full(sides, top), last + i, last + j], axis=1))
    return trimesh.Trimesh(np.vstack(vertices), np.vstack(faces), process=False)


def build_supports(mesh: trimesh.Trimesh, spacing: float = 3.0) -> trimesh.Trimesh | None:
    """Vertical support pillars with narrow tips. The mesh must already be lifted."""
    points = support_points(mesh, spacing)
    if not len(points):
        return None
    pillars = []
    for (x, y, z), floor in zip(points, surface_below(mesh, points)):
        height = z - floor
        if height < 0.8:
            continue
        shaft = 0.5 if height < 25 else 0.8
        cone = min(2.0, height * 0.4)
        top = z + 0.15                                # sink the tip slightly into the model
        if floor == 0:
            pad = min(0.6, height * 0.3)
            rings = [(shaft * 4, 0), (shaft * 3, pad), (shaft, pad + 0.05)]
        else:                                         # standing on the model: narrow foot too
            foot = min(1.0, height * 0.25)
            rings = [(0.25, floor - 0.15), (shaft, floor + foot)]
        if z - cone > rings[-1][1] + 0.05:
            rings.append((shaft, z - cone))
        rings.append((0.2, top))
        pillar = _lathe(rings)
        pillar.apply_translation([x, y, 0])
        pillars.append(pillar)
    return trimesh.util.concatenate(pillars) if pillars else None


# ── Relief: image to height map ─────────────────────────────────────────────

def relief(image: Image.Image, width_mm: float = 60, depth_mm: float = 3, base_mm: float = 1,
           lithophane: bool = False, resolution: int = 320) -> trimesh.Trimesh:
    """
    Turn an image into a solid plaque. Bright areas rise, or for a lithophane
    dark areas are thicker so the picture appears when lit from behind.
    """
    from PIL import ImageOps

    flat = Image.new("RGB", image.size, "black" if not lithophane else "white")
    rgba = image.convert("RGBA")
    flat.paste(rgba, mask=rgba.getchannel("A"))
    grey = ImageOps.autocontrast(ImageOps.grayscale(flat), cutoff=1)
    grey.thumbnail((resolution, resolution))
    grey = grey.filter(ImageFilter.GaussianBlur(0.8))
    level = np.asarray(grey, dtype=np.float64)[::-1] / 255  # row 0 at the front edge
    if min(level.shape) < 2:
        raise MeshError("The image is too small")
    if lithophane:
        level = 1 - level
    rows, cols = level.shape
    pitch = width_mm / (cols - 1)
    x, y = np.meshgrid(np.arange(cols) * pitch, np.arange(rows) * pitch)
    top = np.column_stack([x.ravel(), y.ravel(), (base_mm + level * depth_mm).ravel()])

    index = np.arange(rows * cols).reshape(rows, cols)
    a, b = index[:-1, :-1].ravel(), index[:-1, 1:].ravel()
    c, d = index[1:, 1:].ravel(), index[1:, :-1].ravel()
    surface = np.vstack([np.column_stack([a, b, c]), np.column_stack([a, c, d])])

    # Counter-clockwise outline, dropped to Z=0 to make walls, closed by a fan.
    outline = np.concatenate([index[0, :-1], index[:-1, -1], index[-1, :0:-1], index[:0:-1, 0]])
    n, m = len(top), len(outline)
    skirt = top[outline] * [1, 1, 0]
    centre = [[x.max() / 2, y.max() / 2, 0]]
    i = np.arange(m)
    j = (i + 1) % m
    walls = np.vstack([np.column_stack([n + i, n + j, outline[j]]),
                       np.column_stack([n + i, outline[j], outline[i]])])
    floor = np.column_stack([np.full(m, n + m), n + j, n + i])
    solid = trimesh.Trimesh(np.vstack([top, skirt, centre]),
                            np.vstack([surface, walls, floor]), process=False)
    return seat(solid)


# ── Thumbnails ──────────────────────────────────────────────────────────────

def repeat(mesh: trimesh.Trimesh, places) -> trimesh.Trimesh:
    """The mesh once at every (x, y) in `places`, as one mesh."""
    copies = []
    for x, y in places:
        copy = mesh.copy()
        copy.apply_translation([x, y, 0])
        copies.append(copy)
    return copies[0] if len(copies) == 1 else trimesh.util.concatenate(copies)


def thumbnail(mesh: trimesh.Trimesh, size: int = 400, background=(29, 36, 48),
              colour=(201, 207, 214)) -> Image.Image:
    """Small shaded picture of the mesh, drawn on the CPU as a depth-sorted point cloud."""
    count = size * size * 3
    rng = np.random.default_rng(0)
    area = mesh.area_faces
    face = rng.choice(len(area), size=count, p=area / area.sum())
    a, b = np.sort(rng.random((2, count)), axis=0)
    points = np.einsum("ij,ijk->ik", np.stack([a, b - a, 1 - b], axis=1), mesh.triangles[face])
    points -= mesh.bounds.mean(axis=0)

    spin = trimesh.transformations.rotation_matrix(np.radians(-32), [0, 0, 1])
    tilt = trimesh.transformations.rotation_matrix(np.radians(-68), [1, 0, 0])
    turn = (tilt @ spin)[:3, :3]
    view = points @ turn.T
    normal = mesh.face_normals[face] @ turn.T
    light = np.array([-0.4, 0.6, 0.7]) / np.linalg.norm([-0.4, 0.6, 0.7])
    shade = 0.28 + 0.72 * np.clip(normal @ light, 0, 1)

    extent = np.abs(view[:, :2]).max() or 1
    pixel = np.clip((view[:, :2] / extent * 0.44 + 0.5) * size, 0, size - 1).astype(int)
    order = np.argsort(view[:, 2])  # far to near: later points overwrite earlier ones
    canvas = np.empty((size, size, 3), dtype=np.uint8)
    canvas[:] = background
    flat = (size - 1 - pixel[order, 1]) * size + pixel[order, 0]
    canvas.reshape(-1, 3)[flat] = np.clip(shade[order, None] * colour, 0, 255)
    return Image.fromarray(canvas).filter(ImageFilter.MedianFilter(3))  # close pinholes between points
