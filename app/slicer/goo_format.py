"""
Slice a model into an Elegoo .goo file without opening the web page.

    python app/slicer/goo_format.py model.stl -o model.goo --printer saturn4ultra

This is only the command. The slicing and the file format are the Studio's.
"""
from __future__ import annotations

import sys
from dataclasses import replace
from enum import Enum
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from tqdm import tqdm

if not __package__:  # started as a file, so Python does not know where ChitUI is
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.studio import mesh as meshes
from app.studio.goo import PrintSettings
from app.studio.slicing import PROFILES, SliceError, slice_to_goo

app = typer.Typer(add_completion=False)
console = Console()

Printer = Enum("Printer", {key: key for key in PROFILES}, type=str)


@app.command()
def convert(
    model: Path = typer.Argument(..., exists=True, dir_okay=False, help="STL, OBJ, 3MF, GLB or PLY file"),
    output: Path = typer.Option("out.goo", "-o", "--output", dir_okay=False),
    printer: Printer = typer.Option("saturn4ultra", help="Sets the screen and plate size"),
    turn: float = typer.Option(0, help="Degrees to turn the model on the plate, for example 90 if it is too deep"),
    x_res: Optional[int] = typer.Option(None, min=1, help="Screen width in pixels, for a printer not in the list"),
    y_res: Optional[int] = typer.Option(None, min=1, help="Screen height in pixels"),
    x_mm: Optional[float] = typer.Option(None, min=1, help="Plate width"),
    y_mm: Optional[float] = typer.Option(None, min=1, help="Plate depth"),
    layer_h: float = typer.Option(0.05, min=0.01, max=0.2, help="Layer height in mm"),
    exp: float = typer.Option(3.0, min=0.5, max=60, help="Seconds of light per layer"),
    bottom_exp: float = typer.Option(30.0, min=1, max=200, help="Seconds of light for the bottom layers"),
    bottom_layers: int = typer.Option(3, min=1, max=30),
):
    """Slice a model into an Elegoo .goo file. It is centred and stands on the plate; supports are not added."""
    own = {"width_px": x_res, "height_px": y_res, "width_mm": x_mm, "depth_mm": y_mm}
    profile = replace(PROFILES[printer.value], **{name: value for name, value in own.items() if value})
    settings = PrintSettings(layer_height=layer_h, exposure=exp, bottom_exposure=bottom_exp, bottom_layers=bottom_layers)
    try:
        mesh = meshes.seat(meshes.transform(meshes.repair(meshes.load(model)), rotate=(0, 0, turn)))
        with tqdm(total=100, desc="slicing", unit="%") as bar:
            info = slice_to_goo(mesh, output, profile, settings, preview=meshes.thumbnail(mesh, size=290),
                                progress=lambda part: bar.update(round(part * 100) - bar.n))
    except (meshes.MeshError, SliceError, OSError) as problem:
        console.print(f"[red]Not written:[/] {problem}")
        raise typer.Exit(1)

    minutes = round(info["print_time"] / 60)
    console.print(f"[green]Written:[/] {output} for the {profile.name}")
    console.print(f"{info['layers']} layers, about {minutes // 60} h {minutes % 60} min, {info['resin_ml']} ml of resin")


if __name__ == "__main__":
    app()
