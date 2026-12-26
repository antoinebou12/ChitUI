"""
Image-to-3D worker. Runs inside .venv-gen, never inside the ChitUI process.

    python worker.py IMAGE OUTPUT.stl [--steps 5] [--detail 256] [--seed 0] [--faces 200000]

It writes one JSON object per line to stdout: {"progress": 0.4, "message": "..."}
and finally {"done": true} or {"error": "..."}. Exiting after each job is what
hands all GPU memory back to the desktop.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
MODELS = ROOT / "models"
MIN_FREE_GB = 2.0  # enough with the image encoder on the CPU
ROOMY_GB = 4.0     # above this every stage runs on the GPU
MIN_FREE_RAM_GB = 7.0

os.environ["HF_HUB_OFFLINE"] = "1"  # weights are already on disk; never phone home
os.environ["U2NET_HOME"] = str(MODELS / "u2net")
os.environ["HY3DGEN_MODELS"] = str(MODELS)

# Libraries print freely to stdout, so keep the real one for our messages only.
_channel = os.fdopen(os.dup(1), "w", encoding="utf-8")
os.dup2(2, 1)


def say(**message) -> None:
    _channel.write(json.dumps(message) + "\n")
    _channel.flush()


def cut_out(image):
    """Remove the background unless the image already has a transparent one."""
    if image.mode in ("RGBA", "LA") and image.getchannel("A").getextrema()[0] < 250:
        return image.convert("RGBA")
    from rembg import new_session, remove
    return remove(image.convert("RGB"), session=new_session(providers=["CPUExecutionProvider"]),
                  bgcolor=[255, 255, 255, 0])


def load_pipeline():
    """
    Load the weights with every module built in half precision from the start.

    The library builds the network in 32-bit and converts it afterwards, which
    briefly needs twice the memory (12 GB instead of about 6).
    """
    import torch
    from hy3dgen.shapegen import Hunyuan3DDiTFlowMatchingPipeline

    torch.set_default_dtype(torch.float16)
    try:
        return Hunyuan3DDiTFlowMatchingPipeline.from_pretrained(
            "Hunyuan3D-2mini", subfolder="hunyuan3d-dit-v2-mini-turbo",
            use_safetensors=True, device="cpu",
        )
    finally:
        torch.set_default_dtype(torch.float32)


def place_on_gpu(pipeline, encoder_on_cpu: bool) -> None:
    """
    Keep one stage on the GPU at a time: image encoder, diffusion, then decoder.

    hy3dgen has enable_model_cpu_offload() for this, but it reads an attribute
    that is never defined, so the same hooks are attached here. The encoder is
    over half the weights yet runs once per image, so when memory is short it
    stays on the CPU.
    """
    import torch
    from accelerate import cpu_offload_with_hook

    pipeline.device = torch.device("cuda")
    hook = None
    stages = [pipeline.model, pipeline.vae]
    if encoder_on_cpu:
        encoder = pipeline.conditioner.float()
        encode = encoder.forward

        def forward(**inputs):
            result = encode(**{k: v.to("cpu", torch.float32) if torch.is_tensor(v) else v
                               for k, v in inputs.items()})
            return {k: v.to("cuda", pipeline.dtype) for k, v in result.items()}

        encoder.forward = forward
    else:
        stages.insert(0, pipeline.conditioner)
    for stage in stages:
        _, hook = cpu_offload_with_hook(stage, "cuda", prev_module_hook=hook)


def generate(args) -> None:
    say(progress=0.02, message="Starting the 3D model")
    import psutil
    import torch
    from PIL import Image

    if not torch.cuda.is_available():
        raise RuntimeError("No CUDA graphics card is available")
    free = torch.cuda.mem_get_info()[0] / 2**30
    if free < MIN_FREE_GB:
        raise RuntimeError(f"Only {free:.1f} GB of graphics memory is free and {MIN_FREE_GB:.1f} GB "
                           "is needed. Close other programs using the graphics card and try again.")
    ram = psutil.virtual_memory().available / 2**30
    if ram < MIN_FREE_RAM_GB:
        raise RuntimeError(f"Only {ram:.1f} GB of memory is free and {MIN_FREE_RAM_GB:.0f} GB is needed. "
                           "Close some programs and try again.")

    image = Image.open(args.image)
    image.load()
    say(progress=0.08, message="Separating the subject from the background")
    image = cut_out(image)
    if image.getchannel("A").getextrema()[1] < 128:
        raise RuntimeError("No clear subject found in the image. Try one with a plain background.")
    image.save(Path(args.output).with_name("cutout.png"))

    say(progress=0.15, message="Loading the 3D model")
    from hy3dgen.shapegen import DegenerateFaceRemover, FaceReducer, FloaterRemover
    pipeline = load_pipeline()
    place_on_gpu(pipeline, encoder_on_cpu=free < ROOMY_GB)

    def on_step(step, *_):
        say(progress=0.45 + 0.2 * (step + 1) / args.steps, message="Sculpting the shape")

    say(progress=0.45, message="Sculpting the shape")
    started = time.time()
    with torch.inference_mode():
        mesh = pipeline(
            image=image, num_inference_steps=args.steps, octree_resolution=args.detail,
            num_chunks=8000, generator=torch.manual_seed(args.seed),
            output_type="trimesh", callback=on_step, callback_steps=1,
        )[0]
    if mesh is None or not len(mesh.faces):
        raise RuntimeError("The model produced no surface for this image")

    say(progress=0.92, message="Cleaning the mesh")
    mesh = DegenerateFaceRemover()(FloaterRemover()(mesh))
    if len(mesh.faces) > args.faces:
        mesh = FaceReducer()(mesh, max_facenum=args.faces)
    mesh.export(args.output)
    say(done=True, seconds=round(time.time() - started, 1),
        peak_vram_mb=round(torch.cuda.max_memory_allocated() / 2**20),
        peak_ram_mb=round(getattr(psutil.Process().memory_info(), "peak_wset", 0) / 2**20))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("image")
    parser.add_argument("output")
    parser.add_argument("--steps", type=int, default=5)
    parser.add_argument("--detail", type=int, default=256)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--faces", type=int, default=200_000)
    args = parser.parse_args()
    try:
        generate(args)
        return 0
    except Exception as exc:
        import traceback
        traceback.print_exc()
        text = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
        if "out of memory" in text.lower():
            text = "The graphics card ran out of memory. Close other apps using it, or lower the detail."
        say(error=text)
        return 1


if __name__ == "__main__":
    sys.exit(main())
