"""
Printer management module for ChitUI
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import os
import platform
import socket
import subprocess
import time
import uuid
from collections import defaultdict
from pathlib import Path
from threading import Lock, Thread
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import gevent
import psutil
import requests
import websocket
from loguru import logger
import threading

from app import known_printers, notify, printers, websockets, upload_progress
from app.constants import (CAMERA_ENABLED_MODELS, CMD, MACHINE_STATUS, PARTS, PRINT_CAUSE, PRINT_STATUS,
                           PRINTER_ICONS, START_REFUSED, TASK_STATUS)

import logging


def start_log() -> None:
    """For the server only: commands that use a part of ChitUI should not leave a log file behind."""
    logging.basicConfig(
        level=logging.DEBUG,
        format='%(asctime)s | %(levelname)-8s | %(message)s',
        handlers=[
            logging.FileHandler('printer_debug.log'),
            logging.StreamHandler()
        ]
    )


# It would report every attempt to reach a printer that is off: 40,000 lines a day. _ws_error does it once.
logging.getLogger("websocket").setLevel(logging.CRITICAL)

# ─────────────────────────── Globals ──
printer_lock = Lock()
job_queues: Dict[str, List[str]] = defaultdict(list)  # printer_id → queue of filenames
unreachable: set[str] = set()  # printers whose silence is in the log already

WS_PORTS = (3030, 3031)  # Elegoo 14 K listens on 3031
UDP_DISCOVERY_PORT = 3000
UDP_LISTEN_PORT = 54781
UDP_MSG = b"M99999"
WS_TIMEOUT = 6
TRY_AGAIN_S = 5  # after a connection ended or could not be made
STAYS_BUSY_S = 45  # after a transfer, printers refuse to start a print for about 15 seconds
ASK_AGAIN_S = 3
SOCKET_TIMEOUT = 2
DEFAULT_TIMEOUT = 2
MAX_RETRIES = 2
MAX_WORKERS = 8

# ============================================================================
# Low‑level helpers
# ----------------------------------------------------------------------------

def _ping(ip: str) -> bool:
    """Return *True* if host responds to a single ICMP ping."""
    param = "-n" if platform.system().lower() == "windows" else "-c"
    return subprocess.run(["ping", param, "1", ip], capture_output=True).returncode == 0


def _ws_send(pid: str, cmd: int | str, data: dict | None = None) -> bool:
    """Serialize and send an SDCP command over the cached WebSocket."""
    if pid not in websockets:
        logger.warning(f"No WS for {pid}")
        return False
    ws = websockets[pid]
    cmd_code = CMD[cmd] if isinstance(cmd, str) else cmd
    payload = {
        "Id": printers[pid]["connection"],
        "Data": {
            "Cmd": cmd_code,
            "Data": data or {},
            "RequestID": os.urandom(8).hex(),
            "MainboardID": pid,
            "TimeStamp": int(time.time()),
            "From": 0,
        },
        "Topic": f"sdcp/request/{pid}",
    }
    try:
        ws.send(json.dumps(payload))
        logger.debug(f"→ {cmd} to {pid}")
        return True
    except Exception as exc:
        logger.error(f"Send {cmd} failed: {exc}")
        return False


# ============================================================================
# Discovery & manual‑add
# ----------------------------------------------------------------------------

def discover_printers(timeout=2):
    """Broadcast UDP packet and collect printer beacons with improved network handling."""
    logger.info("Starting enhanced printer discovery")
    
    discovered = {}
    
    try:
        network_interfaces = get_interfaces()

        # Also perform a direct scan to the specific printer IP if provided as environment variable
        specific_ip = os.environ.get('PRINTER_IP')
        if specific_ip:
            logger.info(f"Attempting direct discovery for IP: {specific_ip}")
            direct_result = discover_printer_by_ip(specific_ip, timeout)
            discovered.update(direct_result)
        
        # Scan all interfaces in parallel
        threads = []
        thread_lock = threading.Lock()
        
        for interface in network_interfaces:
            thread = threading.Thread(
                target=scan_interface,
                args=(interface, timeout, discovered, thread_lock)
            )
            thread.daemon = True
            threads.append(thread)
            thread.start()
            
        # Wait for all threads to complete
        for thread in threads:
            thread.join()
            
    except Exception as e:
        logger.error(f"Discovery failed: {e}")
    
    logger.info(f"Discovery completed: {len(discovered)} printers found")
    return discovered

def scan_interface(interface: Dict[str, str],
                   timeout: float,
                   discovered: Dict[str, Any],
                   lock: threading.Lock):
    """
    (Your original logic, unchanged)
    """
    interface_name = interface['name']
    source_ip = interface['ip']
    broadcast = interface['broadcast']
    
    logger.debug(f"Scanning {interface_name}: {source_ip} → {broadcast}")
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.settimeout(timeout)
            try:
                sock.bind((source_ip, 0))
            except socket.error as e:
                logger.warning(f"Bind {source_ip} failed: {e}; using default")
                sock.bind(('', 0))
            sock.sendto(UDP_MSG, (broadcast, UDP_DISCOVERY_PORT))
            start = time.time()
            while time.time() - start < timeout:
                try:
                    data, addr = sock.recvfrom(8192)
                    j = json.loads(data.decode('utf-8'))
                    pid = (
                        j.get('Data', {}).get('MainboardID')
                        or j.get('Data', {}).get('Attributes', {}).get('MainboardID')
                    )
                    if pid:
                        logger.info(f"Discovered {pid} at {addr[0]} via {interface_name}")
                        with lock:
                            if pid not in discovered:
                                discovered[pid] = save_discovered_printer(data, addr)
                except socket.timeout:
                    break
                except json.JSONDecodeError as je:
                    logger.warning(f"Bad JSON from {addr[0]}: {je}")
                except Exception as e:
                    logger.warning(f"Scan error from {addr[0]}: {e}")
    except Exception as e:
        logger.warning(f"Socket error on {interface_name}: {e}")

def discover_printer_by_ip(ip: str, timeout: float = DEFAULT_TIMEOUT) -> Dict[str, Any]:
    """Ask this one address which printer it is, and keep the answer."""
    logger.info(f"Attempting direct discovery for printer at {ip}")
    answer = who_is_at(ip, timeout)
    if not answer:
        return {}
    pid, data, addr = answer
    logger.info(f"Directly discovered {pid} at {addr[0]}")
    return {pid: save_discovered_printer(data, addr)}


def who_is_at(ip: str, timeout: float = DEFAULT_TIMEOUT) -> Optional[tuple]:
    """The mainboard ID of the printer at this address, with its whole answer and where that came from."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(timeout)
            sock.sendto(UDP_MSG, (ip, UDP_DISCOVERY_PORT))
            try:
                data, addr = sock.recvfrom(8192)
                j = json.loads(data.decode('utf-8'))
                pid = (
                    j.get('Data', {}).get('MainboardID')
                    or j.get('Data', {}).get('Attributes', {}).get('MainboardID')
                )
                return (pid, data, addr) if pid else None
            except socket.timeout:
                logger.warning(f"No response from {ip}")
    except Exception as e:
        logger.error(f"Direct discovery error for {ip}: {e}")
    return None


JOB_FIELDS = ("machine_status", "print_status", "print_progress", "current_file", "remain_time",
              "layer", "total_layers")
LIVE_FIELDS = JOB_FIELDS + ("status", "files", "acks", "resolution", "build_volume", "camera_status",
                            "supports_camera", "health", "history", "port", "file_types", "network", "parts",
                            "shares_files", "announce")

# Wear and condition, as named in status and attribute messages
HEALTH = {
    "TempOfUVLED": "uv_temp", "TempOfUVLEDMax": "uv_temp_max",  # °C
    "ReleaseFilm": "film_used", "ReleaseFilmMax": "film_max",   # layers pulled off the film
    "PrintScreen": "screen_seconds", "TempOfBox": "box_temp", "TempTargetBox": "box_target",
    "RemainingMemory": "free_bytes", "UsbDiskStatus": "usb", "TimeLapseStatus": "timelapse",
}


def update_health(printer: Dict[str, Any], message: Dict[str, Any]) -> None:
    printer.setdefault("health", {}).update({
        ours: message[theirs] for theirs, ours in HEALTH.items() if isinstance(message.get(theirs), (int, float))})


def faulty_parts(devices: Any) -> Optional[List[str]]:
    """What the printer's check of its own parts found, or None if it does not say."""
    if not isinstance(devices, dict) or not any(devices.values()):
        return None
    return [f"{name}: {wrong[devices[key]]}" for key, (name, wrong) in PARTS.items() if devices.get(key) in wrong]


def add_printer_defaults(pid: str, printer: Dict[str, Any]) -> None:
    """
    Fill in the fields that status updates and the web UI expect on every printer.

    Finding a printer again must not forget what its live connection already told us.
    """
    known = printers.get(pid, {})
    for key in JOB_FIELDS:
        printer.setdefault(key, None)
    printer.update({key: known[key] for key in LIVE_FIELDS if key in known})
    printer["id"] = pid
    model = f"{printer['brand']}_{printer['model']}".lower().replace(" ", "")
    printer.setdefault("supports_camera", False)
    for name, config in CAMERA_ENABLED_MODELS.items():
        if name in model:
            printer["supports_camera"] = True
            printer["camera_config"] = config
            break
    icon = next((path for key, path in PRINTER_ICONS.items() if key.split("_")[-1] in model),
                PRINTER_ICONS["default"])
    printer.setdefault("icon", icon)


def save_discovered_printer(data, addr=None):
    """Parse printer data with robust error handling."""
    try:
        if isinstance(data, bytes):
            j = json.loads(data.decode('utf-8'))
        else:
            j = data
        
        # Handle different response formats
        if 'Data' in j:
            if 'Attributes' in j['Data']:
                # Standard format
                printer = {
                    'connection': j['Id'],
                    'name': j['Data']['Attributes'].get('Name', 'Unknown Printer'),
                    'model': j['Data']['Attributes'].get('MachineName', 'Unknown Model'),
                    'brand': j['Data'].get('BrandName', 'ELEGOO'),
                    'ip': j['Data'].get('MainboardIP', addr[0] if addr else 'Unknown'),
                    'protocol': j['Data'].get('ProtocolVersion', 'Unknown'),
                    'firmware': j['Data'].get('FirmwareVersion', 'Unknown'),
                    'status': 'disconnected',
                    'last_seen': time.time(),
                    'files': {}  # Initialize files dictionary
                }
            else:
                # Alternative format
                printer = {
                    'connection': j['Id'],
                    'name': j['Data'].get('Name', 'Unknown Printer'),
                    'model': j['Data'].get('MachineName', 'Unknown Model'),
                    'brand': j['Data'].get('BrandName', 'ELEGOO'),
                    'ip': j['Data'].get('MainboardIP', addr[0] if addr else 'Unknown'),
                    'protocol': j['Data'].get('ProtocolVersion', 'Unknown'),
                    'firmware': j['Data'].get('FirmwareVersion', 'Unknown'),
                    'status': 'disconnected',
                    'last_seen': time.time(),
                    'files': {}  # Initialize files dictionary
                }
        else:
            # Fallback format
            printer = {
                'connection': j.get('Id', 'Unknown'),
                'name': 'Unknown Printer',
                'model': 'Unknown Model',
                'brand': 'ELEGOO',
                'ip': addr[0] if addr else 'Unknown',
                'protocol': 'Unknown',
                'firmware': 'Unknown',
                'status': 'disconnected',
                'last_seen': time.time(),
                'files': {}  # Initialize files dictionary
            }
        
        # Extract printer ID
        if 'Data' in j and 'MainboardID' in j['Data']:
            printer_id = j['Data']['MainboardID']
        elif 'Data' in j and 'Attributes' in j['Data'] and 'MainboardID' in j['Data']['Attributes']:
            printer_id = j['Data']['Attributes']['MainboardID']
        else:
            printer_id = f"unknown_{addr[0]}" if addr else f"unknown_{uuid.uuid4()}"
        
        logger.info(f"Discovered: {printer['name']} ({printer['ip']})")
        
        add_printer_defaults(printer_id, printer)
        printers[printer_id] = printer

        return printer
    except Exception as e:
        logger.error(f"Error parsing printer data: {e}")
        
        # Create minimal printer entry on error
        if addr:
            minimal_printer = {
                'connection': f"manual_{uuid.uuid4().hex[:8]}",
                'name': f"Printer at {addr[0]}",
                'model': 'Unknown Model',
                'brand': 'ELEGOO',
                'ip': addr[0],
                'protocol': 'Unknown',
                'firmware': 'Unknown',
                'status': 'disconnected',
                'last_seen': time.time(),
                'files': {}  # Initialize files dictionary
            }
            return minimal_printer
        return None


def stand_in_id(ip: str) -> str:
    """For a printer that does not say who it is, because it is off."""
    return hashlib.md5(ip.encode()).hexdigest()


def add_printer_manually(name: str, ip: str, model: str = "unknown", brand: str = "unknown") -> Dict[str, Any]:
    """Manually add a printer when UDP broadcast is disabled."""
    # Requests are addressed by mainboard ID, so ask this one address for it first.
    for found in discover_printer_by_ip(ip).values():
        found["manually_added"] = True
        Thread(target=connect_printer, args=(found["id"],), daemon=True).start()
        return found

    pid = stand_in_id(ip)

    printer: Dict[str, Any] = {
        "id": pid,
        "connection": f"manual_{uuid.uuid4().hex[:8]}",
        "name": name,
        "model": model.lower(),
        "brand": brand.lower(),
        "ip": ip,
        "protocol": "unknown",
        "firmware": "unknown",
        "status": "disconnected",
        "last_seen": time.time(),
        "machine_status": None,
        "print_status": None,
        "files": {},
        "print_progress": None,
        "current_file": None,
        "remain_time": None,
        "manually_added": True,
        "supports_camera": False,
    }

    icon_key = f"{printer['brand']}_{printer['model']}".replace(" ", "")
    printer["icon"] = PRINTER_ICONS.get(icon_key, PRINTER_ICONS["default"])

    for mdl, cfg in CAMERA_ENABLED_MODELS.items():
        if mdl in printer["model"]:
            printer["supports_camera"] = True
            printer["camera_config"] = cfg
            break

    with printer_lock:
        printers[pid] = printer
    Thread(target=lambda: connect_printer(pid), daemon=True).start()
    return printer

# ============================================================================
# Connection & WebSocket handlers
# ----------------------------------------------------------------------------

def reconnect_printers(file: Path) -> None:
    """At the start: bring back the printers in this file. One that is off is tried again until it answers."""
    for pid, printer in known_printers.recall(file).items():
        printer.update(status="disconnected", files={}, last_seen=None)
        add_printer_defaults(pid, printer)
        printers[pid] = printer
    connect_printers()


def connect_printer(pid: str) -> bool:
    """Connect to a specific printer by ID."""
    if pid not in printers:
        logger.error(f"Unknown printer {pid}")
        return False
    known_printers.remember()  # every new printer and every new address comes past here

    printer = printers[pid]
    current = websockets.get(pid)
    if current:
        if f"//{printer['ip']}:" in current.url:
            return True  # already connected, or retrying by itself
        del websockets[pid]
        current.close()

    logger.info(f"Connecting to printer: {printer['name']} ({printer['ip']})")
    
    websocket.setdefaulttimeout(WS_TIMEOUT)
    ws = websockets[pid] = _connection(pid, WS_PORTS[0])
    Thread(target=_stay_connected, args=(pid, ws), daemon=True).start()
    return True


def _connection(pid: str, port: int) -> websocket.WebSocketApp:
    return websocket.WebSocketApp(
        f"ws://{printers[pid]['ip']}:{port}/websocket",
        on_open=lambda app: _ws_open(pid, app),
        on_message=lambda _, msg: _ws_message(pid, msg),
        on_close=lambda app, c, m: _ws_close(pid, c, m, app),
        on_error=lambda app, err: _ws_error(pid, err, app),
    )


def _stay_connected(pid: str, ws: websocket.WebSocketApp) -> None:
    """
    Connect, and again whenever the connection ends, until the printer is removed or has another address.

    The library can try again by itself, but not after the printer closed the connection, and it does not say
    when it lost one. Its connections cannot be used twice either.
    """
    while websockets.get(pid) is ws:
        ws.run_forever(ping_interval=60, ping_timeout=30)
        time.sleep(TRY_AGAIN_S)
        with printer_lock:
            if pid not in printers or websockets.get(pid) is not ws:
                return
            ws = websockets[pid] = _connection(pid, urlparse(ws.url).port)


# — WebSocket event callbacks —

def _ws_open(pid: str, ws: websocket.WebSocketApp):
    """WebSocket open event handler."""
    if pid not in printers:  # removed while connecting
        ws.close()
        return
    unreachable.discard(pid)
    with printer_lock:
        printers[pid]["status"] = "connected"
        printers[pid].pop("shares_files", None)
        printers[pid]["port"] = urlparse(websockets[pid].url).port if pid in websockets else WS_PORTS[0]
        printers[pid]["last_seen"] = time.time()
    
    logger.info(f"WS connected: {printers[pid]['name']}")
    from app import socketio
    socketio.emit("printers", printers)  # an open page asks for its files and past prints now
    Thread(target=_check_identity, args=(pid, ws), daemon=True).start()

    # Request initial status and attributes
    _ws_send(pid, "STATUS")
    _ws_send(pid, "ATTRIBUTES")
    get_printer_files(pid)


def _check_identity(pid: str, ws: websocket.WebSocketApp):
    """
    Make sure that this is the printer we think it is.

    Its address may belong to another printer by now. And one that was added while it was off only has a
    stand-in ID, which it does not listen to.
    """
    ip = printers[pid]["ip"]
    answer = who_is_at(ip)
    if not answer or answer[0] == pid or websockets.get(pid) is not ws or pid not in printers:
        return
    there, data, addr = answer
    came_from = printers.get(there, {}).get("ip")
    logger.warning(f"The printer at {ip} is {there}, not {pid}")
    if pid == stand_in_id(ip):
        remove_printer(pid)
    else:
        del websockets[pid]
        ws.close()
        printers[pid]["status"] = "disconnected"
    save_discovered_printer(data, addr)
    connect_printer(there)
    if pid in printers and came_from not in (None, ip):
        printers[pid]["ip"] = came_from  # often the two have swapped. If not, that is noticed there.
        connect_printer(pid)
    from app import socketio
    socketio.emit("printers", printers)


def _ws_close(pid: str, code: int, msg: str, ws: websocket.WebSocketApp):
    """WebSocket close event handler."""
    if pid not in printers or websockets.get(pid) is not ws:  # removed by the user, or connected elsewhere by now
        return
    if printers[pid]["status"] != "connected":  # just another attempt that failed
        return
    with printer_lock:
        printers[pid]["status"] = "disconnected"
    logger.info(f"WS closed ({code}): {printers[pid]['name']} – {msg}")
    from app import socketio
    socketio.emit("printers", printers)


def _ws_error(pid: str, err: Exception, ws: Optional[websocket.WebSocketApp] = None):
    """WebSocket error event handler."""
    if pid not in unreachable:
        logger.error(f"WS error for {pid}: {err}. Trying again until it answers.")
        unreachable.add(pid)
    if ws and isinstance(err, ConnectionRefusedError):
        # Somebody is home, but not at this door: the next try, a few seconds from now, uses the other port.
        port = urlparse(ws.url).port
        ws.url = ws.url.replace(f":{port}/", f":{WS_PORTS[port == WS_PORTS[0]]}/")


def _ws_message(pid: str, raw: str):
    """WebSocket message handler."""
    if pid not in printers:
        logger.warning(f"Received message for unknown printer: {pid}")
        return

    try:
        # Parse message with error handling
        try:
            packet = json.loads(raw)
        except json.JSONDecodeError as json_err:
            logger.error(f"Failed to parse JSON message for printer {pid}: {json_err}")
            logger.error(f"Problematic message: {raw}")
            return

        # Log full message for debugging
        logger.debug(f"Received message from printer {pid}: {json.dumps(packet, indent=2)}")

        # Process message topic
        topic = packet.get("Topic", "")
        
        HANDLERS = {
            "sdcp/status/": _on_status,
            "sdcp/attributes/": _on_attributes,
            "sdcp/response/": _on_response,
            "sdcp/error/": _on_error,
            "sdcp/notice/": _on_notice,
        }
        
        # Route message to correct handler
        for prefix, handler in HANDLERS.items():
            if topic.startswith(prefix):
                try:
                    handler(pid, packet)
                except Exception as process_err:
                    logger.error(f"Error processing {topic} message for printer {pid}: {process_err}")
                    logger.error(f"Problematic message data: {json.dumps(packet, indent=2)}")
                return
                
        logger.warning(f"Received unknown message topic: {topic}")

    except Exception as e:
        logger.error(f"Unexpected error in WebSocket message handler for printer {pid}: {e}")
        logger.error(f"Original message: {raw}")


# ============================================================================
# Message processors
# ----------------------------------------------------------------------------

def _on_status(pid: str, packet: Dict[str, Any]):
    """Process printer status messages."""
    status = packet.get("Status", {})
    
    # Several things can go on at once. Printing matters most, then whatever keeps the printer busy.
    current = status.get("CurrentStatus")
    codes = {int(c) for c in (current if isinstance(current, list) else [current]) if str(c).isdigit()}
    machine_status_code = 1 if 1 in codes else max((c for c in codes if c in MACHINE_STATUS), default=0)
    
    # Get machine status name
    machine_status_name = MACHINE_STATUS.get(
        machine_status_code,
        {"name": "UNKNOWN"}
    )["name"]
    
    # Detect finish transition
    finished = False

    with printer_lock:
        p = printers[pid]
        prev, before = p.get("machine_status"), {k: p.get(k) for k in JOB_FIELDS}
        p["machine_status"] = machine_status_name
        update_health(p, status)
        
        if machine_status_name == "PRINTING":
            # Field names from the SDCP 3.0.0 specification; ticks are milliseconds.
            info = status.get("PrintInfo", {})
            p["print_status"] = PRINT_STATUS.get(info.get("Status"), {}).get("name")
            p["current_file"] = info.get("Filename")
            
            # Calculate progress safely
            try:
                p["layer"] = int(info.get("CurrentLayer", 0))
                p["total_layers"] = int(info.get("TotalLayer", 0))
                p["print_progress"] = round(p["layer"] / (p["total_layers"] or 1) * 100)
            except (TypeError, ValueError):
                p["print_progress"] = None
            try:
                ticks = int(info.get("TotalTicks", 0)) - int(info.get("CurrentTicks", 0))
                p["remain_time"] = max(0, ticks // 1000) or None
            except (TypeError, ValueError):
                p["remain_time"] = None

        elif machine_status_name == "IDLE":
            finished = prev == "PRINTING"  # Just completed a job
            p["print_status"] = None
            p["current_file"] = None
            p["print_progress"] = None
            p["remain_time"] = None
            p["layer"] = p["total_layers"] = None
    
    # Emit status update to all clients
    from app import socketio
    socketio.emit("printer_status", {
        "id": pid,
        "status": printers[pid]["status"],
        "machine_status": printers[pid]["machine_status"],
        "print_status": printers[pid]["print_status"],
        "print_progress": printers[pid]["print_progress"],
        "current_file": printers[pid]["current_file"],
        "remain_time": printers[pid]["remain_time"],
        "layer": printers[pid].get("layer"),
        "total_layers": printers[pid].get("total_layers"),
        "health": printers[pid]["health"],
    })
    
    notify.follow(pid, before)

    # Auto-start next in queue after completion
    if finished:
        get_printer_history(pid)
        _start_next(pid)


def _on_attributes(pid: str, packet: Dict[str, Any]):
    """Process printer attributes messages."""
    attrs = packet.get("Attributes", {})
    
    with printer_lock:
        # Update printer attributes
        printers[pid].update({
            "resolution": attrs.get("Resolution"),
            "build_volume": attrs.get("XYZsize"),
            "camera_status": attrs.get("CameraStatus") == 1,
            "network": {"wlan": "Wi-Fi", "eth": "Cable"}.get(str(attrs.get("NetworkStatus")).strip("'")),
            "file_types": [str(t).lower().lstrip(".") for t in attrs.get("SupportFileType") or []],
            "parts": faulty_parts(attrs.get("DevicesStatus")),
            "firmware": attrs.get("FirmwareVersion") or printers[pid].get("firmware"),
        })
        if attrs.get("CameraStatus") == 1:
            printers[pid]["supports_camera"] = True
        update_health(printers[pid], attrs)
    
    # Emit attributes update to all clients
    from app import socketio
    socketio.emit("printer_attributes", {
        "id": pid, "attributes": attrs, "health": printers[pid]["health"],
        **{key: printers[pid].get(key) for key in ("supports_camera", "network", "file_types", "parts", "firmware")}})


def _on_response(pid: str, packet: Dict[str, Any]):
    """Process printer response messages."""
    arrived = time.time()
    cmd_data = packet.get("Data", {})
    cmd = cmd_data.get("Cmd")
    response_data = cmd_data.get("Data", {})
    try:
        _keep_response(pid, cmd, response_data)
    finally:
        # Only now: whoever waits for this reply reads what is in it right away.
        with printer_lock:
            printers[pid].setdefault("acks", {})[str(cmd)] = {
                "ack": response_data.get("Ack"), "at": arrived, "video": response_data.get("VideoUrl")}


def _keep_response(pid: str, cmd: int, response_data: Dict[str, Any]):
    """Remember what the printer answered and pass it on to the pages."""
    if cmd == CMD["TASK_HISTORY"]:
        # The specification does not say which end is the newest, so take both.
        tasks = response_data.get("HistoryData") or []
        _ws_send(pid, "TASK_DETAILS", {"Id": tasks if len(tasks) <= 60 else tasks[:30] + tasks[-30:]})
        return
    if cmd == CMD["TASK_DETAILS"]:
        _on_history(pid, response_data.get("HistoryDetailList") or [])
        return

    # Process file list response
    if cmd == CMD["FILE_LIST"]:
        # While a printer checks what it received, it lists the copy as <uuid>_<name>. That is not a file to print yet.
        listed = response_data["FileList"] = [
            f for f in response_data.get("FileList") or [] if not UNFINISHED.match((f.get("name") or "").rpartition("/")[2])]
        # The specification does not include the folder in the answer.
        names = [f.get("name") or "" for f in listed]
        url = response_data["Url"] = (response_data.get("Url") or next(
            (n.rpartition("/")[0] for n in names if "/" in n), printers[pid].get("asked_folder", "/local")))
        with printer_lock:
            printers[pid]["files"][url] = listed
    
    # Emit response to all clients
    from app import socketio
    socketio.emit("printer_response", {
        "id": pid,
        "cmd": cmd,
        "data": response_data
    })


def _on_history(pid: str, tasks: List[Dict[str, Any]]):
    """Keep the latest prints in our own words."""
    def number(value):
        return value if isinstance(value, (int, float)) else 0

    from app.transfer import on_printer
    history = []
    for task in tasks:
        begin, end = number(task.get("BeginTime")), number(task.get("EndTime"))
        history.append({
            "name": str(task.get("TaskName") or "").split("/")[-1],
            "begin": begin,
            "seconds": max(0, end - begin) if end else None,
            "result": TASK_STATUS.get(task.get("TaskStatus"), "unknown"),
            "reason": PRINT_CAUSE.get(task.get("ErrorStatusReason")),
            "layers": number(task.get("AlreadyPrintLayer")),
            "resin_ml": round(number(task.get("CurrentLayerTalVolume")), 1),
            "video": on_printer(task.get("TimeLapseVideoUrl"), printers[pid]) if task.get("TimeLapseVideoStatus") == 1 else None,
            "picture": on_printer(task.get("Thumbnail"), printers[pid]),
        })
    history.sort(key=lambda t: t["begin"], reverse=True)
    with printer_lock:
        printers[pid]["history"] = history[:30]
    from app import socketio
    socketio.emit("printer_history", {"id": pid, "history": history[:30]})
    notify.history_arrived(pid)


def _on_error(pid: str, packet: Dict[str, Any]):
    """Process printer error messages."""
    error_data = packet.get("Data", {}).get("Data", {})
    error_code = error_data.get("ErrorCode")
    known = {"1": "The file arrived damaged. Send it again.", "2": "The printer cannot read this file format."}
    error_str = error_data.get("ErrorStr") or known.get(str(error_code), f"Error code: {error_code}")
    
    logger.error(f"Printer error ({pid}): {error_str}")
    if str(error_code) in known and any(
            t["printer_id"] == pid and t["status"] in ("uploading", "checking") for t in upload_progress.values()):
        printers[pid]["file_error"] = error_str  # reported once, with the upload it belongs to
        return

    # Emit error to all clients
    from app import socketio
    socketio.emit("printer_error", {
        "id": pid,
        "error_code": error_code,
        "error_message": error_str
    })


def _on_notice(pid: str, packet: Dict[str, Any]):
    """Process printer notice messages."""
    notice_data = packet.get("Data", {}).get("Data", {})
    message = notice_data.get("Message", "Notification from printer")
    
    logger.info(f"Printer notice ({pid}): {message}")
    if notice_data.get("Type") == 1:  # "history synchronised", nothing the user has to know
        return
    
    # Emit notice to all clients
    from app import socketio
    socketio.emit("printer_notice", {
        "id": pid,
        "message": message
    })


# ============================================================================
# Job‑queue helpers
# ----------------------------------------------------------------------------

def queue_print(pid: str, filename: str):
    """Enqueue *filename*; start immediately if printer idle."""
    with printer_lock:
        if printers[pid]["machine_status"] not in ("PRINTING", "PAUSED"):
            # Idle → print immediately
            logger.info(f"Queue empty, starting {filename} on {pid}")
            _ws_send(pid, "START_PRINT", {"Filename": filename, "StartLayer": 0})
        else:
            # Add to queue
            job_queues[pid].append(filename)
            logger.info(f"Queued {filename} on {pid} (len={len(job_queues[pid])})")
    
    _broadcast_queue(pid)


def _start_next(pid: str):
    """Start the next print job in the queue."""
    with printer_lock:
        if job_queues[pid]:
            nxt = job_queues[pid].pop(0)
            logger.info(f"Auto‑starting next job {nxt} on {pid}")
            _ws_send(pid, "START_PRINT", {"Filename": nxt, "StartLayer": 0})
    
    _broadcast_queue(pid)


def _broadcast_queue(pid: str):
    """Broadcast current queue status to clients."""
    from app import socketio
    socketio.emit("printer_queue", {"id": pid, "queue": list(job_queues[pid])})
    
    if not job_queues[pid]:
        socketio.emit("queue_empty", {"id": pid})


# ============================================================================
# Public API wrappers
# ----------------------------------------------------------------------------

def get_printer_status(pid: str) -> bool:
    """Request printer status."""
    return _ws_send(pid, "STATUS")


def get_printer_attributes(pid: str) -> bool:
    """Request printer attributes."""
    return _ws_send(pid, "ATTRIBUTES")


def answer_to(pid: str, command: str, asked: float, patience: float = 3) -> Optional[Dict[str, Any]]:
    """Wait for the printer's reply to a command sent at `asked`, without blocking the server."""
    while time.time() - asked < patience:
        answer = printers.get(pid, {}).get("acks", {}).get(str(CMD[command]))
        if answer and answer["at"] >= asked:
            return answer
        gevent.sleep(0.05)
    return None


UNFINISHED = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}_", re.I)


def get_printer_files(pid: str, url: str = "/local") -> bool:
    """Request printer files."""
    printers[pid]["asked_folder"] = url
    return _ws_send(pid, "FILE_LIST", {"Url": url})


def get_printer_history(pid: str) -> bool:
    """Request the list of past prints; their details follow by themselves."""
    return _ws_send(pid, "TASK_HISTORY")


def set_timelapse(pid: str, enable: bool) -> bool:
    """Let the printer film its next prints, or stop doing so."""
    return _ws_send(pid, "TIMELAPSE", {"Enable": int(enable)}) and get_printer_status(pid)


def start_print(pid: str, filename: str) -> bool:
    """Start a print job."""
    return _ws_send(pid, "START_PRINT", {"Filename": filename, "StartLayer": 0})


def begin_print(pid: str, path: str) -> Optional[str]:
    """
    Start a print and wait for the printer's answer. Returns what went wrong, in words, or None.

    Only a clear "busy" is asked again. After no answer the print may well have started, so the
    user has to look.
    """
    name, deadline = printers[pid]["name"], time.time() + STAYS_BUSY_S
    while True:
        asked = time.time()
        if not start_print(pid, path):
            return f"{name} is not connected."
        answer = answer_to(pid, "START_PRINT", asked, patience=8)
        if not answer:
            return f"{name} did not answer. Check its screen before trying again."
        if not answer["ack"]:
            return None
        if answer["ack"] != 1 or printers[pid].get("machine_status") == "PRINTING" or time.time() > deadline:
            return f"{name} refused to print: {START_REFUSED.get(answer['ack'], 'code ' + str(answer['ack']))}."
        logger.info(f"{name} is still busy, asking again")
        gevent.sleep(ASK_AGAIN_S)


def order(pid: str, command: str, data: Optional[dict] = None) -> Optional[str]:
    """Send a command that not every firmware knows. Returns what went wrong, or None."""
    name, asked = printers[pid]["name"], time.time()
    if not _ws_send(pid, command, data):
        return f"{name} is not connected."
    answer = answer_to(pid, command, asked, patience=6)
    if not answer:
        return f"{name} did not answer. Its firmware may not support this."
    return f"{name} refused (code {answer['ack']})." if answer["ack"] else None


def delete_from_printer(pid: str, path: str, folder: bool = False) -> Optional[str]:
    """Delete a file or folder and make sure it is gone. Returns what went wrong, or None."""
    name, asked = printers[pid]["name"], time.time()
    if not _ws_send(pid, "DELETE_FILE", {"FolderList" if folder else "FileList": [path]}):
        return f"{name} is not connected."
    if not answer_to(pid, "DELETE_FILE", asked, patience=6):
        return f"{name} did not answer."
    # Printers answer "done" even for files that do not exist, so look.
    asked, parent = time.time(), path.rpartition("/")[0] or "/local"
    if not get_printer_files(pid, parent) or not answer_to(pid, "FILE_LIST", asked, patience=6):
        return f"{name} did not confirm that it is gone."
    left = [f.get("name") or f.get("FileName") for f in printers[pid]["files"].get(parent) or []]
    return f"{name} did not delete it. It may be in use." if path in left else None


def pause_print(pid: str) -> bool:
    """Pause a print job."""
    printers[pid]["paused_here"] = time.time()
    return _ws_send(pid, "PAUSE_PRINT")


def resume_print(pid: str) -> bool:
    """Resume a paused print job."""
    return _ws_send(pid, "RESUME_PRINT")


def stop_print(pid: str) -> bool:
    """Stop a print job."""
    return _ws_send(pid, "STOP_PRINT")


def delete_file(pid: str, filename: str) -> bool:
    """Delete a file from the printer."""
    return _ws_send(pid, "DELETE_FILE", {"FileList": [filename]})


def set_camera_status(pid: str, enable: bool = True) -> bool:
    """Enable or disable the camera."""
    return _ws_send(pid, "VIDEO_STREAM", {"Enable": 1 if enable else 0})


def rename_printer(pid: str, new_name: str) -> bool:
    """Rename a printer."""
    result = _ws_send(pid, "CHANGE_PRINTER_NAME", {"Name": new_name})
    
    if result and pid in printers:
        with printer_lock:
            printers[pid]['name'] = new_name
        known_printers.remember()

    return result


# ============================================================================
# Upload and diagnostics utilities
# ----------------------------------------------------------------------------

def update_upload_progress(task_id: str, progress: int, status: str, message: str = ""):
    """
    Update upload progress.
    
    Args:
        task_id (str): Upload task ID
        progress (int): Progress percentage (0-100)
        status (str): Status string (starting, uploading, complete, error)
        message (str, optional): Progress message
    """
    if task_id not in upload_progress:
        logger.warning(f"Cannot update progress for unknown task {task_id}")
        return

    with printer_lock:
        upload_progress[task_id].update({
            'progress': progress,
            'status': status,
            'message': message,
            'updated_at': time.time()
        })

    # Emit progress to all clients
    from app import socketio
    socketio.emit('upload_progress', upload_progress[task_id])


def debug_printer_connection(ip: str) -> dict:
    """
    Debug printer connection issues.
    
    Args:
        ip (str): Printer IP address
        
    Returns:
        dict: Diagnostic results
    """
    try:
        logger.info(f"Testing connection to printer at {ip}")
        results = {
            "ping": {"status": "not_tested", "message": ""},
            "http": {"status": "not_tested", "message": ""},
            "websocket": {"status": "not_tested", "message": ""},
            "overall": {"status": "not_tested", "message": ""}
        }

        # Test ping
        try:
            logger.info(f"Pinging {ip}...")
            if _ping(ip):
                results["ping"]["status"] = "success"
                results["ping"]["message"] = "Ping successful"
                logger.info(f"Ping successful")
            else:
                results["ping"]["status"] = "failed"
                results["ping"]["message"] = "Ping failed"
                logger.warning(f"No answer to ping from {ip}")
        except Exception as ping_err:
            results["ping"]["status"] = "error"
            results["ping"]["message"] = f"Error: {str(ping_err)}"
            logger.error(f"Ping error: {ping_err}")

        # Test HTTP connection
        try:
            http_url = f"http://{ip}:3030/"
            logger.info(f"Testing HTTP connection to {http_url}")
            response = requests.get(http_url, timeout=5)
            results["http"]["status"] = "success" if response.status_code < 400 else "failed"
            results["http"]["message"] = f"HTTP status: {response.status_code}"
            logger.info(f"HTTP response: {response.status_code}")
        except Exception as http_err:
            results["http"]["status"] = "error"
            results["http"]["message"] = f"Error: {str(http_err)}"
            logger.error(f"HTTP connection failed: {http_err}")

        # Test WebSocket connection
        try:
            ws_url = f"ws://{ip}:3030/websocket"
            logger.info(f"Testing WebSocket connection to {ws_url}")
            websocket.setdefaulttimeout(10)
            ws = websocket.create_connection(ws_url)
            results["websocket"]["status"] = "success"
            results["websocket"]["message"] = "WebSocket connection successful"
            logger.info("WebSocket connection successful")
            ws.close()
        except Exception as ws_err:
            results["websocket"]["status"] = "error"
            results["websocket"]["message"] = f"Error: {str(ws_err)}"
            logger.error(f"WebSocket connection failed: {ws_err}")

        # Determine overall status
        if results["ping"]["status"] == "success" and (
           results["http"]["status"] == "success" or
           results["websocket"]["status"] == "success"):
            results["overall"]["status"] = "success"
            results["overall"]["message"] = "Printer is reachable"
        elif results["ping"]["status"] == "success":
            results["overall"]["status"] = "partial"
            results["overall"]["message"] = "Printer is reachable but SDCP services are not responding"
        else:
            results["overall"]["status"] = "failed"
            results["overall"]["message"] = "Printer is not reachable"

        return results

    except Exception as e:
        logger.error(f"Debug connection error: {e}")
        return {
            "ping": {"status": "error", "message": "Test failed"},
            "http": {"status": "error", "message": "Test failed"},
            "websocket": {"status": "error", "message": "Test failed"},
            "overall": {"status": "error", "message": f"Error during diagnostics: {str(e)}"}
        }
    

def connect_printers():
    """Connect to all printers in the registry."""
    connected = 0
    for printer_id in list(printers.keys()):
        if connect_printer(printer_id):
            connected += 1
    
    logger.info(f"Connected to {connected}/{len(printers)} printers")
    return connected

def remove_printer(printer_id: str) -> bool:
    """
    Remove a printer from the system.
    
    Args:
        printer_id (str): Printer ID to remove
        
    Returns:
        bool: True if successful, False otherwise
    """
    try:
        # Check if printer exists
        if printer_id not in printers:
            logger.warning(f"Attempt to remove non-existent printer: {printer_id}")
            return False
            
        # Close any active WebSocket connection
        if ws := websockets.pop(printer_id, None):
            try:
                ws.close()
            except Exception as ws_err:
                logger.warning(f"Error closing WebSocket for printer {printer_id}: {ws_err}")
        
        # Remove from any job queues
        if printer_id in job_queues:
            del job_queues[printer_id]
        
        # Get printer info for logging
        printer_name = printers[printer_id].get('name', 'Unknown printer')
        
        # Remove printer from in-memory registry
        del printers[printer_id]
        known_printers.remember()

        logger.info(f"Printer {printer_name} (ID: {printer_id}) removed successfully")
        
        # Emit socket event
        from app import socketio
        socketio.emit('printer_removed', {'id': printer_id, 'name': printer_name})
        
        return True
    except Exception as e:
        logger.error(f"Error removing printer {printer_id}: {e}")
        return False
    
def get_interfaces() -> List[Dict[str, str]]:
    """The networks this computer is on: name, its own address there, and the address that reaches every device."""
    found, adapters = [], psutil.net_if_stats()
    for name, addresses in psutil.net_if_addrs().items():
        for address in addresses:
            connected = name not in adapters or adapters[name].isup
            if address.family != socket.AF_INET or not address.netmask or not connected:
                continue
            network = ipaddress.ip_interface(f"{address.address}/{address.netmask}").network
            if network.prefixlen < 31 and not network.is_loopback:  # others have nobody to ask
                found.append({'name': name, 'ip': address.address, 'broadcast': str(network.broadcast_address)})
    return found or [{'name': 'default', 'ip': '0.0.0.0', 'broadcast': '255.255.255.255'}]


def scan_broadcast(iface: Dict[str,str], timeout: float, discovered: Dict[str,str], lock: threading.Lock):
    """
    Send UDP discovery on one broadcast address, collect JSON beacons,
    retrying once if nothing comes back.
    """
    for attempt in range(1, 3):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                sock.settimeout(timeout)
                sock.bind((iface['ip'], 0))
                sock.sendto(UDP_MSG, (iface['broadcast'], UDP_DISCOVERY_PORT))

                start = time.time()
                while time.time() - start < timeout:
                    try:
                        raw, addr = sock.recvfrom(8192)
                        payload = json.loads(raw.decode('utf-8'))
                        pid = (payload.get('Data', {}) .get('MainboardID')
                               or payload.get('Data', {}) .get('Attributes', {}) .get('MainboardID'))
                        if pid:
                            with lock:
                                if pid not in discovered:
                                    discovered[pid] = addr[0]
                    except socket.timeout:
                        break
                    except Exception:
                        continue

            # if we found at least one, no need to retry
            if discovered:
                return
        except Exception:
            continue