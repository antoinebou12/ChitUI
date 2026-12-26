#!/usr/bin/env python3
"""
Install the local image-to-3D generator used by ChitUI Studio.

    python scripts/setup_generator.py            # environment + model weights
    python scripts/setup_generator.py --check    # report what is installed

The generator gets its own virtual environment (.venv-gen) so that PyTorch and
CUDA never become dependencies of ChitUI itself. Weights go to models/.
Both folders are git-ignored and can be deleted to uninstall.

Model: tencent/Hunyuan3D-2mini (turbo), shape only.
Licence: Tencent Hunyuan 3D Community License. It does not grant rights in the
European Union, the United Kingdom or South Korea.
https://huggingface.co/tencent/Hunyuan3D-2mini/blob/main/LICENSE
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VENV = ROOT / ".venv-gen"
MODELS = ROOT / "models"

HY3D_COMMIT = "f8db63096c8282cb27354314d896feba5ba6ff8a"
HY3D_PACKAGE = f"hy3dgen @ https://github.com/Tencent-Hunyuan/Hunyuan3D-2/archive/{HY3D_COMMIT}.zip"
TORCH_INDEX = "https://download.pytorch.org/whl/cu126"
TORCH = ["torch==2.7.1", "torchvision==0.22.1"]

# Only what shape generation imports. The texture stage needs a C++/CUDA build
# and its output is useless to a resin printer, so it is left out on purpose.
DEPENDENCIES = [
    "numpy<2.3",
    "diffusers==0.34.0",
    "transformers==4.53.3",
    "accelerate==1.8.1",
    "huggingface_hub>=0.33,<1.0",
    "safetensors",
    "einops",
    "omegaconf",
    "pyyaml",
    "tqdm",
    "trimesh",
    "pymeshlab",
    "opencv-python-headless",
    "scikit-image",
    "rembg==2.0.67",
    "onnxruntime",
    "Pillow",
]

REPO = "tencent/Hunyuan3D-2mini"
WEIGHTS = [
    "hunyuan3d-dit-v2-mini-turbo/config.yaml",
    "hunyuan3d-dit-v2-mini-turbo/model.fp16.safetensors",
    "hunyuan3d-vae-v2-mini-turbo/config.yaml",
    "hunyuan3d-vae-v2-mini-turbo/model.fp16.safetensors",
    "LICENSE",
]


def venv_python() -> Path:
    return VENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def missing() -> list[str]:
    """Names of the pieces that still need installing."""
    gaps = []
    if not venv_python().exists():
        gaps.append("environment")
    base = MODELS / "Hunyuan3D-2mini"
    gaps += [name for name in WEIGHTS if not (base / name).exists()]
    return gaps


def run(*cmd) -> None:
    print("+", " ".join(str(c) for c in cmd), flush=True)
    subprocess.run([str(c) for c in cmd], check=True)


def install_environment() -> None:
    uv = shutil.which("uv")
    python = venv_python()
    if not python.exists():
        if uv:
            run(uv, "venv", "--python", "3.12", VENV)
        else:
            run(sys.executable, "-m", "venv", VENV)
    pip = [uv, "pip", "install", "--python", python] if uv else [python, "-m", "pip", "install"]
    run(*pip, *TORCH, "--index-url", TORCH_INDEX)
    run(*pip, *DEPENDENCIES)
    run(*pip, "--no-deps", HY3D_PACKAGE)


def download_weights() -> None:
    code = (
        "import sys; from huggingface_hub import hf_hub_download\n"
        "repo, target, *names = sys.argv[1:]\n"
        "for name in names:\n"
        "    print('downloading', name, flush=True)\n"
        "    hf_hub_download(repo, name, local_dir=target)\n"
    )
    run(venv_python(), "-c", code, REPO, MODELS / "Hunyuan3D-2mini", *WEIGHTS)

    # Background remover (u2net, ~170 MB), fetched now so generation works offline.
    env = dict(os.environ, U2NET_HOME=str(MODELS / "u2net"))
    subprocess.run([str(venv_python()), "-c", "from rembg import new_session; new_session()"],
                   check=True, env=env)


def main() -> int:
    parser = argparse.ArgumentParser(description="Install the local 3D generator")
    parser.add_argument("--check", action="store_true", help="only report what is missing")
    args = parser.parse_args()

    if args.check:
        gaps = missing()
        print("Generator is ready" if not gaps else "Missing: " + ", ".join(gaps))
        return 1 if gaps else 0

    MODELS.mkdir(exist_ok=True)
    install_environment()
    download_weights()
    print("Generator is ready")
    return 0


if __name__ == "__main__":
    sys.exit(main())
