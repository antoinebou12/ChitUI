"""HTTP API for Studio, mounted at /api/studio."""
from __future__ import annotations

import io
import re
import shutil
import tempfile
import time
import uuid
from functools import wraps
from pathlib import Path
from threading import Thread

import gevent
import numpy as np
from flask import Blueprint, current_app, jsonify, request, send_file
from flask_login import current_user
from marshmallow import Schema, ValidationError, fields, validate
from PIL import Image, ImageDraw
from werkzeug.utils import secure_filename

from app import printers, upload_progress
from app.access import AccessKeys
from app.constants import PRINT_CTRL
from app.previews import Previews
from app.printer_manager import answer_to, start_print, upload_file_to_printer
from app.studio import generate, sources
from app.studio import mesh as meshes
from app.studio.goo import GooError, GooReader, PrintSettings
from app.studio.jobs import JobRunner
from app.studio.library import Library, NotFound
from app.studio.slicing import PROFILES, SliceError, arrange, slice_to_goo

studio_bp = Blueprint("studio", __name__)

ROOT = Path(__file__).resolve().parent.parent.parent
EXPECTED = (meshes.MeshError, generate.GenerateError, sources.SourceError, SliceError, NotFound)
jobs = JobRunner(expected_errors=EXPECTED)


def data_folder() -> Path:
    return Path(current_app.config.get("DATA_FOLDER") or ROOT / "data")


def library() -> Library:
    return Library(data_folder() / "library")


def keys() -> sources.KeyStore:
    return sources.KeyStore(data_folder() / "keys.json")


def access_keys() -> AccessKeys:
    return AccessKeys(data_folder() / "access.json")


def previews_of(printer_id: str) -> Previews:
    return Previews(data_folder(), printer_id)


def offload(function, *args):
    """
    Run blocking work on a thread. The server is one gevent loop, so anything slow
    inside a request would otherwise freeze every other user.
    """
    return gevent.get_hub().threadpool.apply(function, args)


def ok(data=None):
    return jsonify({"success": True, "data": data})


def fail(message: str, status: int = 400):
    return jsonify({"success": False, "error": {"message": message}}), status


def endpoint(view):
    """Require login and turn expected problems into readable JSON errors."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not current_user.is_authenticated:
            return fail("Your session has ended. Log in again.", 401)
        try:
            return view(*args, **kwargs)
        except NotFound:
            return fail("That model no longer exists.", 404)
        except ValidationError as exc:
            field, problems = next(iter(exc.messages.items()))
            return fail(f"{field.replace('_', ' ').capitalize()}: {problems[0]}" if isinstance(problems, list)
                        else str(problems))
        except EXPECTED as exc:
            return fail(str(exc))
    return wrapped


# ── Request shapes ──────────────────────────────────────────────────────────

def number(low, high, default):
    return fields.Float(load_default=default, allow_nan=False, validate=validate.Range(low, high))


class GenerateSchema(Schema):
    engine = fields.String(required=True, validate=validate.OneOf(["figure", "relief"]))
    name = fields.String(load_default="", validate=validate.Length(max=120))
    height = number(5, 300, 60)
    detail = fields.String(load_default="standard", validate=validate.OneOf(list(generate.DETAIL)))
    seed = fields.Integer(load_default=0, validate=validate.Range(0, 2**31 - 1))
    width = number(10, 300, 60)
    depth = number(0.4, 20, 3)
    lithophane = fields.Boolean(load_default=False)


class ReshapeSchema(Schema):
    rotate = fields.List(fields.Float(allow_nan=False), load_default=[0, 0, 0],
                         validate=validate.Length(equal=3))
    height = fields.Float(load_default=None, allow_none=True, allow_nan=False,
                          validate=validate.Range(1, 400))


class SupportSchema(Schema):
    enabled = fields.Boolean(required=True)
    spacing = number(1.5, 10, 3)


class SliceSchema(Schema):
    profile = fields.String(required=True, validate=validate.OneOf(list(PROFILES)))
    layer_height = number(0.01, 0.2, 0.05)
    exposure = number(0.5, 60, 2.5)
    bottom_exposure = number(1, 200, 30)
    bottom_layers = fields.Integer(load_default=5, validate=validate.Range(1, 30))
    copies = fields.Integer(load_default=1, validate=validate.Range(1, 60))


class SendSchema(Schema):
    printer_id = fields.String(required=True)


class PrintSchema(Schema):
    printer_id = fields.String(required=True)
    filename = fields.String(required=True, validate=validate.Regexp(r"[^/\\]+\.(goo|ctb|prz)$"))


# ── Status and jobs ─────────────────────────────────────────────────────────

@studio_bp.route("/status")
@endpoint
def status():
    return ok({
        "engines": generate.engines(),
        "sources": sources.describe(keys()),
        "profiles": [{"key": p.key, "name": p.name, "size_mm": [p.width_mm, p.depth_mm, p.height_mm],
                      "resolution": [p.width_px, p.height_px]} for p in PROFILES.values()],
        "is_admin": current_user.is_admin(),
    })


@studio_bp.route("/jobs/<job_id>")
@endpoint
def job_status(job_id):
    job = jobs.get(job_id)
    return ok(job.to_dict()) if job else fail("That job is no longer available.", 404)


@studio_bp.route("/jobs/<job_id>/cancel", methods=["POST"])
@endpoint
def job_cancel(job_id):
    job = jobs.get(job_id)
    if not job:
        return fail("That job is no longer available.", 404)
    job.cancel()
    return ok(job.to_dict())


# ── Library ─────────────────────────────────────────────────────────────────

@studio_bp.route("/models")
@endpoint
def list_models():
    return ok(library().list())


@studio_bp.route("/models/<model_id>")
@endpoint
def get_model(model_id):
    return ok(library().get(model_id))


@studio_bp.route("/models/<model_id>", methods=["DELETE"])
@endpoint
def delete_model(model_id):
    library().delete(model_id)
    return ok()


@studio_bp.route("/models/<model_id>/file/<name>")
@endpoint
def model_file(model_id, name):
    shelf = library()
    path = shelf.file(model_id, name)
    if request.args.get("download"):
        title = secure_filename(shelf.get(model_id)["name"]) or "model"
        return send_file(path, as_attachment=True, download_name=title + path.suffix)
    return send_file(path, max_age=0)


def _stash(upload, suffix: str) -> Path:
    """Save an upload to a private temporary folder; the job deletes it when done."""
    folder = Path(tempfile.mkdtemp(prefix="chitui-"))
    path = folder / f"upload{suffix}"
    upload.save(path)
    return path


@studio_bp.route("/models", methods=["POST"])
@endpoint
def upload_model():
    upload = request.files.get("file")
    if not upload or not upload.filename:
        return fail("Choose a model file first.")
    suffix = Path(upload.filename).suffix.lower()
    if suffix not in meshes.MESH_EXTENSIONS | {".zip"}:
        return fail("Use an STL, OBJ, 3MF, GLB, PLY or ZIP file.")
    path, shelf = _stash(upload, suffix), library()
    name = Path(upload.filename).stem

    def work(job):
        try:
            job.report(0.2, "Reading the model")
            mesh = meshes.load(path)
            if suffix == ".glb":  # GLB is Y-up and in metres; STL and friends are Z-up in mm
                mesh = meshes.y_up_to_z_up(mesh)
                mesh.apply_scale(1000)
            job.report(0.5, "Checking and repairing")
            return shelf.add(mesh, name, {"type": "upload"})
        finally:
            shutil.rmtree(path.parent, ignore_errors=True)

    return ok(jobs.start("import", work).to_dict())


@studio_bp.route("/generate", methods=["POST"])
@endpoint
def generate_model():
    options = GenerateSchema().load(request.form.to_dict())
    upload = request.files.get("image")
    if not upload or not upload.filename:
        return fail("Choose a picture first.")
    image, shelf = _stash(upload, ".img"), library()
    try:
        generate.check_image(image)
    except generate.GenerateError:
        shutil.rmtree(image.parent, ignore_errors=True)
        raise
    name = options["name"] or Path(upload.filename).stem

    def work(job):
        try:
            if options["engine"] == "relief":
                mesh = generate.make_relief(job, image, width=options["width"],
                                            depth=options["depth"], lithophane=options["lithophane"])
            else:
                mesh = generate.make_figure(job, image, detail=options["detail"],
                                            seed=options["seed"], height=options["height"])
            job.report(0.95, "Saving to the library")
            return shelf.add(mesh, name, {"type": "generated", "engine": options["engine"]}, image)
        finally:
            shutil.rmtree(image.parent, ignore_errors=True)

    return ok(jobs.start("generate", work).to_dict())


# ── Prepare ─────────────────────────────────────────────────────────────────

@studio_bp.route("/models/<model_id>/reshape", methods=["POST"])
@endpoint
def reshape(model_id):
    options = ReshapeSchema().load(request.get_json(silent=True) or {})
    shelf = library()
    shelf.folder(model_id)

    def work(job):
        job.report(0.3, "Resizing")
        return shelf.reshape(model_id, options["rotate"], options["height"])

    return ok(jobs.start("reshape", work).to_dict())


@studio_bp.route("/models/<model_id>/supports", methods=["POST"])
@endpoint
def supports(model_id):
    options = SupportSchema().load(request.get_json(silent=True) or {})
    shelf = library()
    shelf.folder(model_id)

    def work(job):
        job.report(0.3, "Placing supports" if options["enabled"] else "Removing supports")
        return shelf.set_supports(model_id, options["enabled"], options["spacing"])

    return ok(jobs.start("supports", work).to_dict())


# ── Slice ───────────────────────────────────────────────────────────────────

@studio_bp.route("/models/<model_id>/slice", methods=["POST"])
@endpoint
def slice_model(model_id):
    options = SliceSchema().load(request.get_json(silent=True) or {})
    profile = PROFILES[options.pop("profile")]
    copies = options.pop("copies")
    settings = PrintSettings(**options)
    shelf = library()
    folder = shelf.folder(model_id)

    def work(job):
        job.report(0.0, "Reading the model")
        mesh = shelf.printable(model_id)
        places = arrange(mesh.extents[:2], copies, profile) if copies > 1 else [[0, 0]]
        mesh = meshes.repeat(mesh, places)
        info = slice_to_goo(mesh, folder / "print.goo", profile, settings,
                            preview=meshes.thumbnail(mesh, size=290),
                            progress=lambda f: job.report(f, "Slicing"))
        return shelf.update(model_id, slice={**info, "profile_name": profile.name, "places": places})

    return ok(jobs.start("slice", work).to_dict())


def _show_layer(goo: GooReader, index: int, bounds) -> Image.Image:
    if bounds:
        margin = 0.04 * max(np.subtract(bounds[1], bounds[0])) + 0.5
        bounds = np.subtract(bounds[0], margin), np.add(bounds[1], margin)
    shown = Image.fromarray((goo.layer_view(index, bounds) * 255).round().astype(np.uint8))
    if not bounds:  # show where the plate ends
        ImageDraw.Draw(shown).rectangle((0, 0, shown.width - 1, shown.height - 1), outline=110)
    # Dark to 405 nm violet: what the resin sees.
    shown.putpalette([round(c * i / 255) for i in range(256) for c in (164, 147, 255)])
    return shown


@studio_bp.route("/models/<model_id>/layer/<int:index>.png")
@endpoint
def layer_png(model_id, index):
    """
    One layer read back from the finished .goo file, seen from above (not mirrored).
    With ?plate=1 the whole build plate, otherwise zoomed in on the model.
    """
    shelf = library()
    path, bounds = shelf.file(model_id, "print.goo"), shelf.get(model_id)["slice"].get("bounds_mm")
    if request.args.get("plate"):
        bounds = None

    def render():
        goo = GooReader(path)
        if not 0 <= index < goo.layers:
            return None
        out = io.BytesIO()
        _show_layer(goo, index, bounds).save(out, "PNG", compress_level=1)
        out.seek(0)
        return out

    try:
        picture = offload(render)
    except GooError as exc:
        return fail(f"The sliced file is damaged: {exc}", 500)
    if picture is None:
        return fail("There is no such layer.", 404)
    return send_file(picture, mimetype="image/png", max_age=3600)  # the address changes with every slice


# ── Print ───────────────────────────────────────────────────────────────────

def _resolution(printer: dict) -> tuple[int, int] | None:
    match = re.fullmatch(r"\s*(\d+)\s*[x×*]\s*(\d+)\s*", str(printer.get("resolution") or ""))
    return (int(match[1]), int(match[2])) if match else None


@studio_bp.route("/models/<model_id>/send", methods=["POST"])
@endpoint
def send_to_printer(model_id):
    """Copy the sliced file to a printer. Starting the print is a separate, explicit step."""
    printer_id = SendSchema().load(request.get_json(silent=True) or {})["printer_id"]
    printer = printers.get(printer_id)
    if not printer:
        return fail("That printer is not connected.", 404)
    model = library().get(model_id)
    if not model["slice"]:
        return fail("Slice the model first.")
    profile = PROFILES[model["slice"]["profile"]]
    actual = _resolution(printer)
    if actual and actual != (profile.width_px, profile.height_px):
        return fail(f"This file was sliced for {profile.name} ({profile.width_px}×{profile.height_px}), "
                    f"but {printer['name']} has a {actual[0]}×{actual[1]} screen. "
                    "Pick the matching printer and slice again.")

    task_id = str(uuid.uuid4())
    filename = f"{secure_filename(model['name'])[:60] or 'model'}_{model_id[:6]}.goo"
    outbox = Path(tempfile.mkdtemp(prefix="chitui-")) / filename
    shutil.copyfile(library().file(model_id, "print.goo"), outbox)
    now = time.time()
    upload_progress[task_id] = {
        "id": task_id, "filename": filename, "printer_id": printer_id,
        "printer_name": printer["name"], "status": "starting", "progress": 0,
        "created_at": now, "updated_at": now,
    }

    known = previews_of(printer_id)

    def work():
        try:
            upload_file_to_printer(task_id, printer_id, str(outbox), known)
        finally:
            shutil.rmtree(outbox.parent, ignore_errors=True)

    Thread(target=work, daemon=True).start()
    return ok({"task_id": task_id, "filename": filename})


@studio_bp.route("/uploads/<task_id>")
@endpoint
def upload_status(task_id):
    task = upload_progress.get(task_id)
    return ok(task) if task else fail("That upload is no longer available.", 404)


@studio_bp.route("/print", methods=["POST"])
@endpoint
def print_file():
    """Start printing a file that is already on the printer, and wait for its answer."""
    body = PrintSchema().load(request.get_json(silent=True) or {})
    printer = printers.get(body["printer_id"])
    if not printer:
        return fail("That printer is not connected.", 404)
    if printer.get("machine_status") not in (None, "IDLE"):
        return fail(f"{printer['name']} is busy. Wait until it is idle.")
    # Printers list files with their folder; use the name exactly as this one reports it.
    listed = [f.get("name") or f.get("FileName") or "" for f in printer.get("files", {}).get("/local", [])]
    filename = next((n for n in listed if n.rsplit("/", 1)[-1] == body["filename"]), body["filename"])

    asked = time.time()
    if not start_print(body["printer_id"], filename):
        return fail(f"{printer['name']} is not connected.")
    answer = answer_to(body["printer_id"], "START_PRINT", asked, patience=8)
    if not answer:
        return fail(f"{printer['name']} did not answer. Check its screen before trying again.")
    if answer["ack"]:
        reason = PRINT_CTRL.get(answer["ack"], {}).get("description", f"code {answer['ack']}")
        return fail(f"{printer['name']} refused to print: {reason}.")
    return ok({"filename": filename})


# ── Model sites ─────────────────────────────────────────────────────────────

@studio_bp.route("/search")
@endpoint
def search():
    source, query = request.args.get("source", ""), request.args.get("q", "").strip()
    if source not in sources.SOURCES:
        return fail("Unknown site.")
    if not 2 <= len(query) <= 100:
        return fail("Type at least two letters to search.")
    page = sources.search_page(source, query)
    if sources.SOURCES[source].kind == "link":
        return ok({"results": [], "page": page})
    return ok({"results": offload(sources.search, source, query, keys()), "page": page})


@studio_bp.route("/import", methods=["POST"])
@endpoint
def import_model():
    body = request.get_json(silent=True) or {}
    source, item = str(body.get("source", "")), str(body.get("id", ""))
    if source not in sources.SOURCES or not item:
        return fail("Unknown model.")
    shelf, store = library(), keys()
    origin = {"type": "site", "site": sources.SOURCES[source].name,
              **{k: str(body.get(k) or "")[:300] for k in ("url", "creator", "licence")}}
    if not origin["url"].startswith("https://"):
        origin["url"] = ""
    name = str(body.get("title") or "Imported model")

    def work(job):
        with tempfile.TemporaryDirectory(prefix="chitui-") as folder:
            job.report(0.02, "Downloading")
            path = sources.fetch(source, item, Path(folder), store,
                                 progress=lambda f: job.report(f * 0.7, "Downloading"))
            job.report(0.75, "Reading the model")
            mesh = meshes.load(path)
            if source in ("smithsonian", "sketchfab"):  # Y-up scans in arbitrary units
                mesh = meshes.transform(meshes.y_up_to_z_up(mesh), height=60)
            job.report(0.85, "Checking and repairing")
            return shelf.add(mesh, name, origin)

    return ok(jobs.start("import", work).to_dict())


@studio_bp.route("/keys/<source>", methods=["PUT", "DELETE"])
@endpoint
def set_key(source):
    if not current_user.is_admin():
        return fail("Only an administrator can change API keys.", 403)
    info = sources.SOURCES.get(source)
    if not info or not info.fields:
        return fail("This site does not use an API key.")
    if request.method == "DELETE":
        keys().set(source, None)
    else:
        body = request.get_json(silent=True) or {}
        values = {f: str(body.get(f) or "").strip() for f in info.fields}
        if not all(values.values()):
            return fail("Fill in every field.")
        keys().set(source, values)
    return ok(sources.describe(keys()))
