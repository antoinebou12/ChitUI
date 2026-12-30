"""
Web routes for ChitUI
"""
import sys
import threading
from flask import Blueprint, flash, render_template, redirect, url_for, request, jsonify, Response, send_file, send_from_directory, abort
from flask_login import login_required, current_user
from werkzeug.utils import secure_filename
import os
import time
import json
import uuid
import gevent
from threading import Thread
from loguru import logger
from app import printers, upload_progress
from app.models import User
from app.camera import BOUNDARY, CameraError, open_camera, pictures
from app.studio.api import offload, previews_of
from app.transfer import learn, upload_file_to_printer
from app.utils import is_allowed_file, get_config

# Create blueprint - THIS VARIABLE NAME MUST MATCH THE IMPORT IN __init__.py
routes_bp = Blueprint('routes', __name__)


@routes_bp.route('/')
@login_required
def index():
    """Render the main application page."""
    return render_template('index.html', 
                           user=current_user, 
                           is_admin=current_user.is_admin())

@routes_bp.route('/studio')
@login_required
def studio():
    """Create, find, prepare and print models."""
    return render_template('studio.html', user=current_user, is_admin=current_user.is_admin())

@routes_bp.route('/viewer')
@login_required
def model_viewer():
    return render_template('viewer.html')

@routes_bp.route('/admin')
@login_required
def admin():
    if not current_user.is_admin():
        return redirect(url_for('routes.index'))
    users = User.query.all()
    return render_template(
        'admin.html',
        users=users,
        current_user=current_user 
    )

@routes_bp.route('/admin/restart', methods=['POST'])
@login_required
def admin_restart():
    """Restart the whole Flask process (you need a supervisor to bring it back up)."""
    if not current_user.is_admin():
        flash("You don't have permission to do that.", "danger")
        return redirect(url_for('routes.index'))

    # Spawn a daemon thread that will re-exec the Python process
    def _delayed_restart():
        time.sleep(1)  # let the HTTP response go out
        os.execv(sys.executable, [sys.executable] + sys.argv)

    threading.Thread(target=_delayed_restart, daemon=True).start()

    return jsonify({"success": True, "message": "Server is restarting…"})


@routes_bp.route('/progress')
@login_required
def progress():
    """Stream upload progress as a server-sent event."""
    def publish_progress():
        last_progress = {}
        while True:
            for task_id, task in list(upload_progress.items()):
                # Only send updates when progress changes or for new tasks
                if task_id not in last_progress or last_progress[task_id] != task['progress']:
                    last_progress[task_id] = task['progress']
                    yield f"data:{json.dumps(task)}\n\n"
            
            # Remove completed tasks after a while
            current_time = time.time()
            for task_id in list(upload_progress.keys()):
                task = upload_progress[task_id]
                if task['status'] in ['complete', 'error', 'cancelled'] and current_time - task['updated_at'] > 60:
                    del upload_progress[task_id]
                    if task_id in last_progress:
                        del last_progress[task_id]
            
            gevent.sleep(1)  # time.sleep would stop the whole server
    
    return Response(publish_progress(), mimetype="text/event-stream")


@routes_bp.route('/upload', methods=['POST'])
@login_required
def upload_file():
    """Handle file upload to a printer."""
    if 'file' not in request.files:
        logger.error("No 'file' parameter in request.")
        return jsonify({"success": False, "error": "No file part"}), 400
    
    file = request.files['file']
    if file.filename == '':
        logger.error("No file selected to be uploaded.")
        return jsonify({"success": False, "error": "No file selected"}), 400
    
    printer_id = request.form.get('printer')
    if not printer_id or printer_id not in printers:
        logger.error(f"Invalid printer ID: {printer_id}")
        return jsonify({"success": False, "error": "Invalid printer ID"}), 400
    
    if not is_allowed_file(file.filename):
        logger.error(f"Invalid file type: {file.filename}")
        return jsonify({"success": False, "error": "Invalid file type"}), 400
    
    # Save file temporarily
    filename = secure_filename(file.filename)
    
    # Get upload folder from config
    config = get_config()
    upload_folder = config.get('upload_folder', 'uploads')
    os.makedirs(upload_folder, exist_ok=True)
    
    filepath = os.path.join(upload_folder, filename)
    try:
        file.save(filepath)
        
        # Check if file was saved successfully
        if not os.path.exists(filepath):
            logger.error(f"Failed to save file: {filepath}")
            return jsonify({"success": False, "error": "Failed to save file"}), 500
            
        # Check file size
        file_size = os.path.getsize(filepath)
        if file_size == 0:
            logger.error(f"File is empty: {filepath}")
            os.remove(filepath)
            return jsonify({"success": False, "error": "File is empty"}), 400
            
        logger.info(f"File saved successfully: {filepath} ({file_size} bytes)")
        
        # Start upload in background thread
        task_id = str(uuid.uuid4())
        upload_progress[task_id] = {
            'id': task_id,
            'filename': filename,
            'printer_id': printer_id,
            'printer_name': printers[printer_id]['name'],
            'status': 'starting',
            'progress': 0,
            'created_at': time.time(),
            'updated_at': time.time()
        }
        
        Thread(target=upload_file_to_printer, args=(task_id, printer_id, filepath, previews_of(printer_id)), daemon=True).start()
        
        return jsonify({
            "success": True, 
            "message": "Upload started", 
            "task_id": task_id,
            "file_size": file_size
        })
        
    except Exception as e:
        logger.error(f"Error during file upload: {e}")
        # Clean up partial file if it exists
        if os.path.exists(filepath):
            try:
                os.remove(filepath)
            except:
                pass
        return jsonify({"success": False, "error": f"Upload error: {str(e)}"}), 500


@routes_bp.route('/camera/<printer_id>/start', methods=['POST'])
@login_required
def camera_start(printer_id):
    """Start the camera and say in words what is wrong if it does not work."""
    if printer_id not in printers:
        abort(404)
    try:
        open_camera(printer_id)
    except CameraError as exc:
        return jsonify({"success": False, "error": {"message": str(exc)}}), 409
    return jsonify({"success": True, "data": None})


@routes_bp.route('/camera/<printer_id>/stream')
@login_required
def camera_stream(printer_id):
    """The camera as a series of JPEGs for an <img>."""
    if printer_id not in printers:
        abort(404)
    try:
        camera = open_camera(printer_id)
    except CameraError as exc:
        abort(409, str(exc))
    return Response(pictures(camera), content_type=f"multipart/x-mixed-replace; boundary={BOUNDARY}",
                    headers={"Cache-Control": "no-store"})


@routes_bp.route('/printers/<printer_id>/previews')
@login_required
def file_previews(printer_id):
    """What ChitUI knows about files on this printer. With `?folder=` it first looks at those it does not know."""
    if printer_id not in printers:
        abort(404)
    previews, folder = previews_of(printer_id), request.args.get('folder')
    files = offload(learn, printer_id, folder, previews) if folder else previews.all()
    printer = printers.get(printer_id, {})  # reading takes a while, so it may have been removed
    return jsonify({"success": True, "data": {"files": files, "shared": bool(printer.get("shares_files"))}})


@routes_bp.route('/printers/<printer_id>/previews/<key>.png')
@login_required
def file_preview(printer_id, key):
    path = previews_of(printer_id).picture(key)
    return send_file(path, max_age=86400) if path else abort(404)


@routes_bp.route('/static/<path:filename>')
def static_files(filename):
    return send_from_directory('../static', filename)