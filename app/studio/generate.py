"""
Turning a picture into a printable mesh.

Two engines:
  figure  a neural network (Hunyuan3D-2mini) that sculpts a full 3D object. Needs an
          NVIDIA card and `python scripts/setup_generator.py`. Runs in its own process.
  relief  a height map: plaques, coins and lithophanes. No GPU, no download, instant.
"""
from __future__ import annotations

import json
import subprocess
import tempfile
import threading
from pathlib import Path

import trimesh
from loguru import logger
from PIL import Image, UnidentifiedImageError

from app.studio import mesh as meshes
from app.studio.jobs import Cancelled, Job
from scripts import setup_generator

WORKER = Path(__file__).with_name("worker.py")
DETAIL = {"draft": 192, "standard": 256, "fine": 384}
TIMEOUT_S = 30 * 60
MAX_PIXELS = 50_000_000


class GenerateError(RuntimeError):
    pass


def engines() -> list[dict]:
    ready = not setup_generator.missing()
    return [
        {"key": "figure", "name": "3D object", "ready": ready,
         "setup": None if ready else "python scripts/setup_generator.py",
         "licence": "Hunyuan3D-2mini by Tencent. Its licence does not cover use in the EU, "
                    "the UK or South Korea."},
        {"key": "relief", "name": "Relief", "ready": True, "setup": None, "licence": None},
    ]


def check_image(path: Path) -> None:
    try:
        with Image.open(path) as image:
            if image.width * image.height > MAX_PIXELS:
                raise GenerateError("The image is too large. Use one under 50 megapixels.")
            image.verify()
    except (UnidentifiedImageError, OSError, SyntaxError) as exc:
        raise GenerateError("That file is not an image ChitUI can read. Use PNG, JPG or WebP.") from exc


def make_relief(job: Job, image: Path, *, width: float, depth: float,
                lithophane: bool) -> trimesh.Trimesh:
    job.report(0.2, "Reading the picture")
    with Image.open(image) as picture:
        job.report(0.4, "Raising the surface")
        return meshes.relief(picture, width_mm=width, depth_mm=depth, lithophane=lithophane)


def make_figure(job: Job, image: Path, *, detail: str, seed: int, height: float) -> trimesh.Trimesh:
    if gaps := setup_generator.missing():
        raise GenerateError("The 3D generator is not installed. Run "
                            f"`python scripts/setup_generator.py` (missing: {gaps[0]}).")
    with tempfile.TemporaryDirectory(prefix="chitui-") as folder:
        output = Path(folder) / "model.stl"
        run_worker(job, [
            str(setup_generator.venv_python()), str(WORKER), str(image), str(output),
            "--detail", str(DETAIL[detail]), "--seed", str(seed),
        ])
        mesh = meshes.load(output)
    return meshes.transform(meshes.y_up_to_z_up(mesh), height=height)


def run_worker(job: Job, command: list[str]) -> None:
    """Run the worker, forwarding its progress. Kills it on cancel or timeout."""
    process = subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
        errors="replace", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    # stderr must be drained or a chatty library fills the pipe and blocks the worker.
    tail: list[str] = []

    def drain():
        for line in process.stderr:
            tail.append(line.rstrip())
            del tail[:-40]

    finished = threading.Event()
    timed_out = threading.Event()

    def watch():
        waited = 0.0
        while not finished.wait(0.5):
            waited += 0.5
            if job.cancel_requested or waited > TIMEOUT_S:
                if not job.cancel_requested:
                    timed_out.set()
                process.kill()
                return

    threading.Thread(target=drain, daemon=True).start()
    threading.Thread(target=watch, daemon=True).start()
    last: dict = {}
    try:
        for line in process.stdout:
            try:
                last = json.loads(line)
            except json.JSONDecodeError:
                continue
            if "progress" in last:
                job.report(last["progress"], last.get("message"))
        process.wait()
    finally:
        finished.set()
        if process.poll() is None:
            process.kill()
            process.wait()
    if job.cancel_requested:
        raise Cancelled
    if timed_out.is_set():
        raise GenerateError("Generating took too long and was stopped.")
    if last.get("done"):
        logger.info(f"Generated a model in {last.get('seconds')}s, "
                    f"peak VRAM {last.get('peak_vram_mb')} MB")
        return
    logger.error("3D worker failed:\n" + "\n".join(tail))
    raise GenerateError(last.get("error") or "The 3D generator stopped unexpectedly.")
