# app/api.py

from __future__ import annotations
import os
import time
import uuid
from datetime import datetime
from typing import Dict, Any

import gevent
from flask import Blueprint, current_app, request, jsonify, abort, redirect, url_for, Response
from flask_login import current_user, login_required
from loguru import logger
from marshmallow import Schema, fields, ValidationError

from app import notify, printers, sched, upload_progress
from app.api_docs import describe
from app.camera import CameraError, open_camera
from app.models import JobStatus, PrintJob, db
from app.studio.api import offload, previews_of
from app.transfer import TransferError, cancel_upload, learn, web_address
from app.printer_manager import (
    answer_to, get_printer_history,
    add_printer_manually,
    begin_print,
    debug_printer_connection,
    delete_from_printer,
    order,
    get_printer_files,
    get_printer_status,
    pause_print,
    rename_printer,
    resume_print,
    set_camera_status,
    start_print,
    stop_print,
    queue_print,
    remove_printer
)

# ─── Blueprint ────────────────────────────────────────────────────────────────

api_bp = Blueprint('api', __name__)


# ─── Schemas ──────────────────────────────────────────────────────────────────

class AddPrinterSchema(Schema):
    name = fields.String(required=True)
    ip = fields.IP(required=True)
    model = fields.String(missing="unknown")
    brand = fields.String(missing="unknown")


class PrintRequestSchema(Schema):
    filename = fields.String(required=True)
    queue = fields.Boolean(missing=False, metadata={"description": (
        "Start as soon as the current print ends. Only use this if something clears the build plate in between.")})


class CameraSchema(Schema):
    enable = fields.Boolean(required=True)


class DeleteSchema(Schema):
    filename = fields.String(required=True, metadata={"description": "The path as listed by the printer"})
    folder = fields.Boolean(load_default=False)


class RenameSchema(Schema):
    name = fields.String(required=True)


class NotifySchema(Schema):
    url = fields.String(required=True, metadata={"description": (
        "An address from ntfy, Discord or Slack, or any other that accepts JSON. Empty to stop.")})


class DiagnoseSchema(Schema):
    ip = fields.IP(required=True)


class JobCreateSchema(Schema):
    printer_id = fields.String(required=True)
    filename = fields.String(required=True)
    datetime = fields.DateTime(required=True)


# ─── Helpers ──────────────────────────────────────────────────────────────────

def make_success(data: Any = None) -> Any:
    payload = {"success": True}
    if data is not None:
        payload["data"] = data
    return jsonify(payload)


def make_error(code: str, message: str, http_status: int = 400) -> Any:
    return jsonify({"success": False, "error": {"code": code, "message": message}}), http_status


def outcome(problem: str | None, code: str, message: str = "Done") -> Any:
    """The reply for a function that returns what went wrong, or None."""
    return make_error(code, problem, 409) if problem else make_success({"message": message})


def get_last_log_lines(log_path: str, num_lines: int = 500) -> list[str]:
    """
    Read the last `num_lines` from the given log file.
    Raises FileNotFoundError if the file does not exist.
    """
    if not os.path.exists(log_path):
        raise FileNotFoundError(f"Log file not found at {log_path}")
    with open(log_path, 'r') as f:
        # read all lines and slice
        lines = f.readlines()
    return lines[-num_lines:]


# ─── Description of this API ──────────────────────────────────

@api_bp.route('/swagger.json')
def swagger_json():
    return jsonify(describe(current_app))


# ─── Endpoints ────────────────────────────────────────────────────────────────

@api_bp.route("/printer/list")
@login_required
def list_printers():
    """All printers with their state, current print and condition."""
    return make_success({pid: dict(d) for pid, d in printers.items()})


@api_bp.route('/printer/discover', methods=['POST'])
@login_required
def discover_printers():
    """Kick off discovery in background."""
    from app.socket_handlers import discovery_task
    from threading import Thread
    Thread(target=discovery_task, daemon=True).start()
    return make_success({"message": "Discovery initiated"})


@api_bp.route('/printer/<printer_id>')
@login_required
def get_printer(printer_id):
    """One printer."""
    printer = printers.get(printer_id)
    if not printer:
        return make_error("NOT_FOUND", "Printer not found", 404)
    return make_success(printer)


@api_bp.route("/printer/add", methods=["POST"])
@login_required
def add_printer():
    """Add a printer by its address, when finding it does not work."""
    try:
        payload = AddPrinterSchema().load(request.get_json(force=True))
    except ValidationError as err:
        return make_error("INVALID_INPUT", err.messages, 400)

    payload["ip"] = str(payload["ip"])  # the schema returns an IPv4Address
    # Asking the address who it is can take seconds; keep serving other requests meanwhile.
    printer = gevent.get_hub().threadpool.apply(add_printer_manually, kwds=payload)
    if not printer:
        return make_error("ADD_FAILED", f"Cannot reach printer at {payload['ip']}", 500)

    logger.info(f"Printer added: {printer['name']} ({printer['ip']})")
    return make_success({"printer_id": printer["id"]})


@api_bp.route('/printer/<printer_id>/files')
@login_required
def api_get_printer_files(printer_id):
    """
    Files on the printer, with what is known about them.

    `?path=` picks the folder: /local (the default), /usb or one inside them.
    """
    if printer_id not in printers:
        return make_error("NOT_FOUND", "Printer not found", 404)

    path = request.args.get('path', '/local')
    asked = time.time()
    if get_printer_files(printer_id, path):
        answer_to(printer_id, "FILE_LIST", asked)
    # With what ChitUI knows about the files it sent: layers, print time and resin.
    # Reading that from the files on the printer can take a while; the next call knows more.
    known = gevent.get_hub().threadpool.spawn(learn, printer_id, path, previews_of(printer_id))
    known.wait(8)
    known = previews_of(printer_id).all()
    return make_success([
        {**f, "facts": known.get((f.get("name") or f.get("FileName") or "").split("/")[-1])}
        for f in list(printers[printer_id].get("files", {}).get(path, []))])


@api_bp.route('/printer/<printer_id>/history')
@login_required
def api_get_printer_history(printer_id):
    """The latest prints, newest first."""
    if printer_id not in printers:
        return make_error("NOT_FOUND", "Printer not found", 404)
    asked = time.time()
    # The printer first names its past prints, then describes them.
    if get_printer_history(printer_id) and (named := answer_to(printer_id, "TASK_HISTORY", asked)):
        answer_to(printer_id, "TASK_DETAILS", named["at"])
    return make_success(printers[printer_id].get("history") or [])


@api_bp.route('/printer/<printer_id>/print', methods=['POST'])
@login_required
def api_print_file(printer_id):
    """
    Start printing a file and wait until the printer agrees.

    This takes up to a minute, as printers stay busy for a while after they received a file.
    """
    if printer_id not in printers:
        return make_error("NOT_FOUND", "Printer not found", 404)

    try:
        payload = PrintRequestSchema().load(request.get_json(force=True))
    except ValidationError as err:
        return make_error("INVALID_INPUT", err.messages, 400)

    if payload["queue"]:
        queue_print(printer_id, payload["filename"])
        return make_success({"message": "File queued"})
    else:
        return outcome(begin_print(printer_id, payload["filename"]), "PRINT_FAILED", "Print started")


@api_bp.route('/printer/<printer_id>/pause', methods=['POST'])
@login_required
def api_pause_print(printer_id):
    if printer_id not in printers:
        return make_error("NOT_FOUND", "Printer not found", 404)
    if not pause_print(printer_id):
        return make_error("PAUSE_FAILED", "Failed to pause print", 500)
    return make_success()


@api_bp.route('/printer/<printer_id>/resume', methods=['POST'])
@login_required
def api_resume_print(printer_id):
    if printer_id not in printers:
        return make_error("NOT_FOUND", "Printer not found", 404)
    if not resume_print(printer_id):
        return make_error("RESUME_FAILED", "Failed to resume print", 500)
    return make_success()


@api_bp.route('/printer/<printer_id>/stop', methods=['POST'])
@login_required
def api_stop_print(printer_id):
    if printer_id not in printers:
        return make_error("NOT_FOUND", "Printer not found", 404)
    if not stop_print(printer_id):
        return make_error("STOP_FAILED", "Failed to stop print", 500)
    return make_success()


@api_bp.route('/printer/<printer_id>/skip-preheating', methods=['POST'])
@login_required
def api_skip_preheating(printer_id):
    """Start printing before the vat has reached its temperature."""
    if printer_id not in printers:
        return make_error("NOT_FOUND", "Printer not found", 404)
    return outcome(order(printer_id, "SKIP_PREHEATING"), "REFUSED", "Preheating skipped")


@api_bp.route('/printer/<printer_id>/stop-feeding', methods=['POST'])
@login_required
def api_stop_feeding(printer_id):
    """Stop the automatic resin feeder."""
    if printer_id not in printers:
        return make_error("NOT_FOUND", "Printer not found", 404)
    return outcome(order(printer_id, "STOP_FEEDING"), "REFUSED", "Resin feeder stopped")


@api_bp.route('/printer/<printer_id>/timelapse', methods=['POST'])
@login_required
def api_set_timelapse(printer_id):
    """Let the printer film its prints, or not. Applies from the next print on."""
    if printer_id not in printers:
        return make_error("NOT_FOUND", "Printer not found", 404)
    try:
        enable = CameraSchema().load(request.get_json(force=True))["enable"]
    except ValidationError as err:
        return make_error("INVALID_INPUT", err.messages, 400)
    problem = order(printer_id, "TIMELAPSE", {"Enable": int(enable)})
    get_printer_status(printer_id)
    return outcome(problem, "REFUSED", "Time-lapse setting saved")


@api_bp.route('/printer/<printer_id>/download')
@login_required
def api_download_file(printer_id):
    """
    Get a sliced file back from the printer.

    `?path=` is its path as listed. The reply sends you to the printer itself, so you have to be on its network.
    """
    if printer_id not in printers:
        return make_error("NOT_FOUND", "Printer not found", 404)
    try:
        return redirect(web_address(printers[printer_id], request.args.get("path", "")))
    except TransferError as exc:
        return make_error("INVALID_INPUT", str(exc))


@api_bp.route('/printer/<printer_id>/camera', methods=['POST'])
@login_required
def api_set_camera(printer_id):
    if printer_id not in printers:
        return make_error("NOT_FOUND", "Printer not found", 404)
    enable = (request.get_json(silent=True) or {}).get("enable")
    if not isinstance(enable, bool):
        return make_error("INVALID_INPUT", "enable must be true or false", 400)

    if not set_camera_status(printer_id, enable):
        return make_error("CAMERA_FAILED", "Failed to update camera", 500)
    return make_success()


@api_bp.route('/printer/<printer_id>/delete', methods=['POST'])
@login_required
def api_delete_file(printer_id):
    """Delete a file or folder and check that it is gone."""
    if printer_id not in printers:
        return make_error("NOT_FOUND", "Printer not found", 404)
    try:
        payload = DeleteSchema().load(request.get_json(force=True))
    except ValidationError as err:
        return make_error("INVALID_INPUT", err.messages, 400)
    return outcome(delete_from_printer(printer_id, payload["filename"], payload["folder"]), "DELETE_FAILED", "Deleted")


@api_bp.route('/printer/<printer_id>/rename', methods=['POST'])
@login_required
def api_rename_printer(printer_id):
    if printer_id not in printers:
        return make_error("NOT_FOUND", "Printer not found", 404)
    new_name = request.json.get("name")
    if not new_name:
        return make_error("INVALID_INPUT", "Name is required", 400)

    if not rename_printer(printer_id, new_name):
        return make_error("RENAME_FAILED", "Failed to rename printer", 500)
    return make_success()


@api_bp.route('/printer/diagnostics', methods=['POST'])
@login_required
def api_diagnostics():
    """Test the connection to an address step by step."""
    try:
        payload = DiagnoseSchema().load(request.get_json(force=True))
    except ValidationError as err:
        return make_error("INVALID_INPUT", err.messages, 400)

    results = gevent.get_hub().threadpool.apply(debug_printer_connection, (str(payload["ip"]),))
    return make_success(results)


@api_bp.route("/camera/<printer_id>/frame")
@login_required
def api_camera_frame(printer_id):
    """One picture from the camera."""
    if printer_id not in printers:
        abort(404)
    try:
        return Response(open_camera(printer_id).picture, mimetype="image/jpeg")
    except CameraError as exc:
        return make_error("CAMERA", str(exc), 409)


@api_bp.route("/camera/<printer_id>/stream")
@login_required
def api_camera_stream(printer_id):
    return redirect(url_for("routes.camera_stream", printer_id=printer_id))


@api_bp.route("/uploads")
@login_required
def api_list_uploads():
    """Files on their way to a printer."""
    return make_success(upload_progress)


@api_bp.route("/uploads/<task_id>/cancel", methods=["POST"])
@login_required
def api_cancel_upload(task_id):
    """Stop sending a file. Once all of it has arrived, it is too late."""
    return outcome(None if cancel_upload(task_id) else "This file is no longer being sent.", "TOO_LATE", "Cancelled")


@api_bp.route("/notifications")
@login_required
def get_notifications():
    """Where messages about finished and failed prints go, without the secret part."""
    return make_success({"address": notify.shown_address()})


@api_bp.route("/notifications", methods=["PUT"])
@login_required
def set_notifications():
    """Choose where messages about finished and failed prints go. Administrators only."""
    if not current_user.is_admin():
        return make_error("FORBIDDEN", "Only an administrator can change this.", 403)
    try:
        notify.set_address(NotifySchema().load(request.get_json(force=True))["url"].strip())
    except ValidationError as err:
        return make_error("INVALID_INPUT", err.messages, 400)
    except notify.NotifyError as exc:
        return make_error("INVALID_INPUT", str(exc))
    return make_success({"address": notify.shown_address()})


@api_bp.route("/notifications/test", methods=["POST"])
@login_required
def test_notifications():
    """Send a test message. Administrators only."""
    if not current_user.is_admin():
        return make_error("FORBIDDEN", "Only an administrator can do this.", 403)
    if not notify.address():
        return make_error("INVALID_INPUT", "Save an address first.")
    try:
        offload(notify.send, notify.address(), "test", "", "", "ChitUI can reach you here.")
    except notify.NotifyError as exc:
        return make_error("SEND_FAILED", str(exc), 502)
    return make_success({"message": "Sent"})


@api_bp.route("/jobs", methods=["POST"])
@login_required
def api_create_job():
    """Start a print at a set time. Make sure that the build plate is clear by then."""
    try:
        payload = JobCreateSchema().load(request.get_json(force=True))
    except ValidationError as err:
        return make_error("INVALID_INPUT", err.messages, 400)

    try:
        # The database keeps no time zone, so a restart would take this for the time here.
        when = payload["datetime"]
        when = when.astimezone().replace(tzinfo=None) if when.tzinfo else when
        job = PrintJob(
            id=str(uuid.uuid4()),
            printer_id=payload["printer_id"],
            user_id=current_user.id,
            file_name=payload["filename"],
            status=JobStatus.QUEUED,
            scheduled=when,
        )
        db.session.add(job)
        db.session.commit()

        sched.add_job(
            func=start_print,
            trigger="date",
            run_date=job.scheduled,
            args=[job.printer_id, job.file_name],
            id=str(job.id),
        )
        return make_success({"job_id": job.id})
    except Exception as e:
        logger.error(f"Job creation failed: {e}")
        return make_error("JOB_FAILED", str(e), 500)


@api_bp.route("/jobs")
@login_required
def api_list_jobs():
    """Scheduled prints. `?history=true` includes past ones."""
    history = request.args.get("history", "false").lower() == "true"
    q = PrintJob.query
    if not history:
        q = q.filter(PrintJob.status == JobStatus.QUEUED)
    jobs = q.order_by(PrintJob.scheduled.desc()).all()
    return make_success([j.to_dict() for j in jobs])


@api_bp.route('/printer/<printer_id>/remove', methods=['POST'])
@login_required
def api_remove_printer(printer_id):
    if printer_id not in printers:
        return make_error("NOT_FOUND", "Printer not found", 404)
    name = printers[printer_id].get("name", printer_id)
    if not remove_printer(printer_id):
        return make_error("REMOVE_FAILED", "Failed to remove printer", 500)

    # Clean up in DB as well
    try:
        from app.models import Printer as DBPrinter
        dbp = DBPrinter.query.get(printer_id)
        if dbp:
            db.session.delete(dbp)
            db.session.commit()
    except Exception as db_e:
        logger.warning(f"DB cleanup failed: {db_e}")

    return make_success({"message": f"Printer '{name}' removed"})


@api_bp.route('/logs')
@login_required
def api_get_logs():
    """
    Return the last N lines of the application log.
    Configuration key: LOG_FILE (must be set in app.config).
    """
    log_path = current_app.config.get('LOG_FILE', 'logs/chitui.log')
    try:
        lines = get_last_log_lines(log_path, num_lines=500)
    except FileNotFoundError as e:
        return make_error('NOT_FOUND', str(e), 404)

    return make_success({'lines': lines})


@api_bp.route("/health")
def api_health():
    """Whether ChitUI runs, for how long, and how many printers it knows."""
    start = current_app.config.get('_start_time', time.time())
    uptime = round(time.time() - start)
    return make_success({
        "uptime": uptime,
        "printers": len(printers),
    })


@api_bp.route('/printer/<printer_id>/camera/status')
@login_required
def api_camera_status(printer_id):
    p = printers.get(printer_id)
    if not p:
        return make_error('NOT_FOUND', "Printer not found", 404)
    if 'camera_config' not in p:
        return make_error('BAD_REQUEST', "Printer has no camera", 400)
    return make_success({'enabled': p.get('camera_config', {}).get('enabled', False)})