from __future__ import annotations
import struct
from pathlib import Path
from datetime import datetime
from dataclasses import dataclass

import typer
from PIL import Image, ImageDraw
from rich.console import Console
from tqdm import tqdm
import trimesh
from shapely.geometry import Polygon
from shapely.ops import unary_union

app = typer.Typer(add_completion=False)
console = Console()

MAGIC  = b"\x07\x00\x00\x00DLP\x00"
DELIM  = b"\x0D\x0A"
ENDING = b"\x00\x00\x00\x07\x00\x00\x00DLP\x00"

@dataclass
class GooHeader:
    layers: int
    x_px: int
    y_px: int
    x_mm: float
    y_mm: float
    z_mm: float
    layer_h: float
    exp: float
    bottom_exp: float = 30.0
    bottom_layers: int = 3

    def pack(self, small_prev: bytes, big_prev: bytes) -> bytes:
        """Return a minimally‑viable Elegoo .goo header."""
        def s(txt: str, n: int) -> bytes:
            return txt.encode("ascii", "ignore").ljust(n, b"\x00")[:n]

        out = bytearray()

        # ── fixed identification block ──────────────────────────────────
        out += s("EGOO",4) + MAGIC
        out += s("py‑mslicer",0x20)
        out += s("0.3.0",0x18)
        out += s(datetime.now().strftime("%Y-%m-%d %H:%M:%S"),0x18)
        out += s("Elegoo",0x20) + s("Saturn 4 Ultra",0x20)
        out += s("Std 0.05 mm",0x20)
        out += struct.pack(">HHH",1,0,0)   # antialias=1, grey=0, blur=0

        out += small_prev + DELIM + big_prev + DELIM

        # ── core numeric block ──────────────────────────────────────────
        core_fmt = ">IHH??fff" + "fff" + "ffffff" + "fI" + "ff"*6 + "BB?Ifff"

        est = int(self.layers * (self.exp + 0.5))

        args = [
            self.layers,
            self.x_px, self.y_px,
            False, False,
            self.x_mm, self.y_mm, self.z_mm,
            self.layer_h, self.exp, 0.0,
            *([0.0]*6),
            self.bottom_exp, self.bottom_layers,
            *([0.0]*12),
            255, 255,
            False, est,
            0.0, 0.0, 0.0,
        ]
        out += struct.pack(core_fmt, *args)

        pad_len = (4096 - (len(out) % 4096)) % 4096
        out += b"\x00" * pad_len
        return bytes(out)

def rle(buf: bytes) -> bytes:
    """Elegoo RLE: 16‑bit big‑endian length + 1‑byte value."""
    out = bytearray()
    n = len(buf)
    i = 0
    while i < n:
        v = buf[i]
        j = i
        while j < n and buf[j] == v and (j - i) < 0xFFFF:
            j += 1
        run = j - i
        out += struct.pack(">H", run)
        out.append(v)
        i = j
    return bytes(out)

def raster(section: trimesh.Path3D|None,
           x_px:int, y_px:int,
           x_mm:float, y_mm:float) -> bytes:
    if not section:
        return bytes(x_px*y_px)

    planar = section.to_2D() if hasattr(section, "to_2D") else section.to_planar()[0]
    polys = planar.polygons_full
    if not polys:
        return bytes(x_px*y_px)

    union = unary_union(polys)
    img = Image.new("1", (x_px, y_px), 0)
    draw = ImageDraw.Draw(img)
    sx = x_px / x_mm
    sy = y_px / y_mm

    def draw_poly(pts_raw):
        pts = [(int((x + x_mm/2) * sx),
                int((y_mm/2 - y) * sy)) for x, y in pts_raw]
        if len(pts) >= 3:
            draw.polygon(pts, fill=1)

    if isinstance(union, Polygon):
        draw_poly(union.exterior.coords)
    else:
        for poly in union.geoms:
            draw_poly(poly.exterior.coords)

    return img.tobytes()

@app.command()
def convert(
    stl: Path = typer.Argument(..., help="Input STL"),
    output: Path = typer.Option("out.goo", "-o", "--output"),
    x_res: int = 11520,
    y_res: int = 5120,
    x_mm: float = 218.88,
    y_mm: float = 122.904,
    layer_h: float = 0.05,
    exp: float = 3.0,
):
    console.print(f"[bold]Mesh:[/] {stl}")
    mesh = trimesh.load_mesh(stl, force="mesh")

    z_height = mesh.bounds[1][2] - mesh.bounds[0][2]
    layers = int((z_height / layer_h) + 0.9999)
    console.print(f"[bold]Layers:[/] {layers}")

    header = GooHeader(
        layers, x_res, y_res,
        x_mm, y_mm, z_height,
        layer_h, exp
    ).pack(
        bytes(116*116*2),  # small RGB565 preview
        bytes(290*290*2),  # large RGB565 preview
    )

    with open(output, "wb") as fh:
        fh.write(header)
        for i in tqdm(range(layers), desc="slicing", unit="lyr"):
            z = mesh.bounds[0][2] + i * layer_h
            section = mesh.section([0, 0, z], [0, 0, 1])
            fh.write(rle(raster(section, x_res, y_res, x_mm, y_mm)))
        fh.write(ENDING)

    console.print(f"[green]✔ written:[/] {output}")

if __name__ == "__main__":
    app()
