"""HTTP API for Studio, mounted at /api/studio."""
from __future__ import annotations

import io
import re
import secrets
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
from app.previews import Previews
from app.printer_manager import begin_print
from app.studio import generate, providers, sources
from app.studio import mesh as meshes
from app.studio.goo import GooError, GooReader, PrintSettings
from app.studio.jobs import JobRunner
from app.studio.library import Library, NotFound
from app.studio.slicing import PROFILES, SliceError, arrange, slice_to_goo
from app.transfer import upload_file_to_printer

studio_bp = Blueprint("studio", __name__)

ROOT = Path(__file__).resolve().parent.parent.parent
EXPECTED = (meshes.MeshError, generate.GenerateError, providers.ProviderError, sources.SourceError, SliceError, NotFound)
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
    checked = readable(view)

    @wraps(view)
    def wrapped(*args, **kwargs):
        if not current_user.is_authenticated:
            return fail("Your session has ended. Log in again.", 401)
        return checked(*args, **kwargs)
    return wrapped


def readable(view):
    """Turn expected problems into readable JSON errors."""
    @wraps(view)
    def wrapped(*args, **kwargs):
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
    # Nothing leaves this computer unless a request names an online generator.
    maker = fields.String(load_default="local", validate=validate.OneOf(["local", *providers.PROVIDERS]))
    backup = fields.Boolean(load_default=True)
    prompt = fields.String(load_default="", validate=validate.Length(max=providers.MAX_PROMPT))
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


class LinkSchema(Schema):
    options = fields.Dict(keys=fields.String(), load_default=None, allow_none=True, metadata={"description": (
        "For a picture: how to turn it into a model, with the fields of /generate. Leave out for a model file.")})


class SendSchema(Schema):
    printer_id = fields.String(required=True)


class PrintSchema(Schema):
    printer_id = fields.String(required=True)
    filename = fields.String(required=True, validate=validate.Regexp(r"[^/\\]+\.(goo|ctb|prz)$"))


# ── Status and jobs ─────────────────────────────────────────────────────────

def connections() -> dict:
    """The model sites and online generators, and which of them have a key."""
    return {"sources": sources.describe(keys()), "makers": providers.describe(keys())}


@studio_bp.route("/status")
@endpoint
def status():
    return ok({
        "engines": generate.engines(),
        **connections(),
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
    """Add a 3D file (`file`) to the library. It is checked and repaired."""
    return _add_model(request.files.get("file"))


def _add_model(upload):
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
    """A model from a picture (`image`), or from words (`prompt`) with an online generator."""
    return _generate(request.form.to_dict(), request.files.get("image"))


def _generate(form: dict, upload):
    options = GenerateSchema().load(form)
    prompt = " ".join(options["prompt"].split())
    online = options["engine"] == "figure" and options["maker"] != "local"
    if prompt and not online:
        return fail("Only an online generator can make a model from words. Choose Meshy, Tripo or Hunyuan3D.")
    if not prompt and not (upload and upload.filename):
        return fail("Choose a picture or describe the model first.")
    provider, shelf, image = providers.connect(options["maker"], keys()) if online else None, library(), None
    if not prompt:
        image = _stash(upload, ".img")
        try:
            generate.check_image(image)
        except generate.GenerateError:
            shutil.rmtree(image.parent, ignore_errors=True)
            raise
    name = options["name"] or (prompt[:60] if prompt else Path(upload.filename).stem)

    def work(job):
        origin = {"type": "generated", "engine": options["engine"], **({"prompt": prompt} if prompt else {})}
        try:
            if provider:
                mesh, made = generate.make_online(job, provider, image=image, prompt=prompt, **{
                    k: options[k] for k in ("detail", "seed", "height", "backup")})
                origin.update(made)
            elif options["engine"] == "relief":
                mesh = generate.make_relief(job, image, width=options["width"],
                                            depth=options["depth"], lithophane=options["lithophane"])
            else:
                mesh = generate.make_figure(job, image, detail=options["detail"],
                                            seed=options["seed"], height=options["height"])
            job.report(0.95, "Saving to the library")
            return shelf.add(mesh, name, origin, image)
        finally:
            if image:
                shutil.rmtree(image.parent, ignore_errors=True)

    return ok(jobs.start("generate", work).to_dict())


# ── Files from another computer ─────────────────────────────────────────────

LINK_MINUTES = 10
_links: dict[str, dict] = {}


@studio_bp.route("/upload-link", methods=["POST"])
@endpoint
def upload_link():
    """
    Get an address that takes one file without signing in.

    An assistant can hand it to a program that has the file but no access key. It works once, for ten minutes.
    """
    options = LinkSchema().load(request.get_json(silent=True) or {})["options"]
    if options is not None:
        GenerateSchema().load(options)  # better to find a mistake now than when the picture arrives
    now = time.time()
    for old in [t for t, link in _links.items() if link["until"] < now]:
        del _links[old]
    token = secrets.token_urlsafe(24)
    _links[token] = {"until": now + 60 * LINK_MINUTES, "options": options}
    return ok({"path": f"/api/studio/upload-link/{token}", "minutes": LINK_MINUTES})


@studio_bp.route("/upload-link/<token>", methods=["POST"])
@readable
def upload_by_link(token):
    """Send the file (`file`) that an upload link was made for. Needs no key."""
    link = _links.pop(token, None)
    if not link or link["until"] < time.time():
        return fail("This link was already used, or it is too old. Ask for a new one.", 404)
    upload, options = request.files.get("file"), link["options"]
    return _add_model(upload) if options is None else _generate(options, upload)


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
    if printer.get("machine_status") == "PRINTING":
        return fail(f"{printer['name']} is already printing.")
    # Printers list files with their folder; use the name exactly as this one reports it.
    listed = [f.get("name") or f.get("FileName") or "" for f in printer.get("files", {}).get("/local", [])]
    filename = next((n for n in listed if n.rsplit("/", 1)[-1] == body["filename"]), body["filename"])
    problem = begin_print(body["printer_id"], filename)
    return fail(problem) if problem else ok({"filename": filename})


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


@studio_bp.route("/makers/<key>/credits")
@endpoint
def maker_credits(key):
    if key not in providers.PROVIDERS:
        return fail("Unknown generator.", 404)
    return ok({"credits": offload(providers.balance, providers.connect(key, keys()))})


@studio_bp.route("/keys/<source>", methods=["PUT", "DELETE"])
@endpoint
def set_key(source):
    """Add, replace or forget the key of a model site or an online generator. Keys are never sent back."""
    if not current_user.is_admin():
        return fail("Only an administrator can change API keys.", 403)
    info = sources.SOURCES.get(source) or providers.PROVIDERS.get(source)
    if not info or not info.fields:
        return fail("This site does not use an API key.")
    if request.method == "DELETE":
        keys().set(source, None)
    else:
        body = request.get_json(silent=True) or {}
        values = {f: str(body.get(f) or "").strip() for f in info.fields}
        if not all(values.values()):
            return fail("Fill in every field.")
        if source in providers.PROVIDERS:  # better to find a typing mistake now than while making a model
            offload(providers.balance, providers.PROVIDERS[source](values))
        keys().set(source, values)
    return ok(connections())
