"""
Constants used throughout the ChitUI application.
"""

# Allowed file extensions for upload
ALLOWED_EXTENSIONS = {"ctb", "goo", "prz"}

# Machine statuses
MACHINE_STATUS = {
    0: {"name": "IDLE", "description": "Idle"},
    1: {"name": "PRINTING", "description": "Executing print task"},
    2: {"name": "FILE_TRANSFERRING", "description": "File transfer in progress"},
    3: {"name": "EXPOSURE_TESTING", "description": "Exposure test in progress"},
    4: {"name": "DEVICES_TESTING", "description": "Device self‑check in progress"},
    # Not in the specification: printers report [2, 8] while they check a file they received.
    8: {"name": "FILE_CHECKING", "description": "File check in progress"},
}

# Print statuses
PRINT_STATUS = {
    0: {"name": "IDLE", "description": "Idle"},
    1: {"name": "HOMING", "description": "Resetting"},
    2: {"name": "DROPPING", "description": "Descending"},
    3: {"name": "EXPOSING", "description": "Exposing"},
    4: {"name": "LIFTING", "description": "Lifting"},
    5: {"name": "PAUSING", "description": "Executing pause action"},
    6: {"name": "PAUSED", "description": "Suspended"},
    7: {"name": "STOPPING", "description": "Executing stop action"},
    8: {"name": "STOPPED", "description": "Stopped"},
    9: {"name": "COMPLETE", "description": "Print complete"},
    10: {"name": "FILE_CHECK", "description": "File checking in progress"},
}

# Print errors
PRINT_ERROR = {
    0: {"name": "NONE", "description": "Normal"},
    1: {"name": "CHECK", "description": "File MD5 Check Failed"},
    2: {"name": "FILEIO", "description": "File Read Failed"},
    3: {"name": "INVLAID_RESOLUTION", "description": "Resolution Mismatch"},
    4: {"name": "UNKNOWN_FORMAT", "description": "Format Mismatch"},
    5: {"name": "UNKNOWN_MODEL", "description": "Machine Model Mismatch"},
}

# Why a printer will not start a print (Ack of START_PRINT), in words for the user
START_REFUSED = {
    1: "it is busy", 2: "the file was not found", 3: "the file is damaged", 4: "the file could not be read",
    5: "the file was sliced for a different screen", 6: "the file format is not recognised",
    7: "the file is for another printer model",
}

# Parts that check themselves (DevicesStatus), and what their codes mean when something is wrong.
# The rotary and X motors are left out: printers without them report them as not connected.
PARTS = {
    "TempSensorStatusOfUVLED": ("UV light sensor", {0: "not connected", 2: "gives wrong readings"}),
    "LCDStatus": ("Screen", {0: "not connected"}),
    "SgStatus": ("Strain gauge", {0: "not connected", 2: "could not be calibrated"}),
    "ZMotorStatus": ("Z motor", {0: "not connected"}),
    "RelaseFilmState": ("Release film", {0: "needs a look"}),  # sic, the protocol spells it this way
}

# How a print in the history ended
TASK_STATUS = {1: "finished", 2: "failed", 3: "stopped"}

# Why a print stopped (ErrorStatusReason), in words for the user
PRINT_CAUSE = {
    1: "the UV light got too hot", 2: "the strain gauge could not be calibrated", 3: "the resin ran low",
    4: "the model needs more resin than the vat holds", 5: "no resin was detected", 6: "something is in the way",
    7: "levelling failed", 8: "the model came off the plate", 9: "the strain gauge is not connected",
    10: "the screen was not detected", 11: "the release film is worn out", 12: "the USB drive was removed",
    13: "the X axis did not reach home", 14: "the Z axis did not reach home", 15: "the resin level is too high",
    16: "the resin level is too low", 17: "an axis did not reach home", 18: "a model is still on the plate",
    19: "printing went wrong", 20: "a motor moved unexpectedly", 21: "no model was seen on the plate",
    22: "the model is warping", 23: "the Y axis did not reach home", 24: "the file is damaged",
    25: "the camera failed", 26: "the network failed", 27: "the server could not be reached",
    28: "the app disconnected", 29: "the resin feeder needs a check", 30: "the resin container is low",
    31: "the resin bottle is not connected", 32: "feeding resin took too long",
    33: "the tank temperature sensor is not connected", 34: "the tank temperature sensor failed",
}

# File transfer
FILE_TRANSFER = {
    0: {"name": "ACK_SUCCESS", "description": "Success"},
    1: {
        "name": "ACK_NOT_TRANSFER",
        "description": "The printer is not currently transferring files.",
    },
    2: {
        "name": "ACK_CHECKING",
        "description": "The printer is already in the file verification phase.",
    },
    3: {"name": "ACK_NOT_FOUND", "description": "File not found."},
}

# Print control
PRINT_CTRL = {
    0: {"name": "ACK_OK", "description": "OK"},
    1: {"name": "ACK_BUSY", "description": "Busy"},
    2: {"name": "ACK_NOT_FOUND", "description": "File Not Found"},
    3: {"name": "ACK_MD5_FAILED", "description": "MD5 Verification Failed"},
    4: {"name": "ACK_FILEIO_FAILED", "description": "File Read Failed"},
    5: {"name": "ACK_INVLAID_RESOLUTION", "description": "Resolution Mismatch"},
    6: {"name": "ACK_UNKNOW_FORMAT", "description": "Unrecognized File Format"},
    7: {"name": "ACK_UNKNOW_MODEL", "description": "Machine Model Mismatch"},
}

# Commands
CMD = {
    "STATUS": 0,
    "ATTRIBUTES": 1,
    "START_PRINT": 128,
    "PAUSE_PRINT": 129,
    "STOP_PRINT": 130,
    "RESUME_PRINT": 131,
    "STOP_FEEDING": 132,
    "SKIP_PREHEATING": 133,
    "CHANGE_PRINTER_NAME": 192,
    "TERMINATE_FILE_TRANSFER": 255,
    "FILE_LIST": 258,
    "BATCH_DELETE_FILES": 259,
    "DELETE_FILE": 259,
    "TASK_HISTORY": 320,
    "TASK_DETAILS": 321,
    "VIDEO_STREAM": 386,
    "TIMELAPSE": 387,
}

# Printer models that support camera streaming
CAMERA_ENABLED_MODELS = {
    "saturnultra16k": {
        "snapshot": "http://{ip}:8899/snapshot",
        "mjpeg": "http://{ip}:8899/stream",
        "resolution": "1280x720",
        "fps": 15,
    },
    # Elegoo Saturn Ultra 14 K – same camera API but different model string
    "saturnultra14k": {
        "snapshot": "http://{ip}:8899/snapshot",
        "mjpeg": "http://{ip}:8899/stream",
        "resolution": "1280x720",
        "fps": 15,
    },
    "saturn4ultra": {
        "snapshot": "http://{ip}:8899/snapshot",
        "mjpeg": "http://{ip}:8899/stream",
        "resolution": "1280x720",
        "fps": 15,
    },
    "saturn4": {
        "snapshot": "http://{ip}:8899/snapshot",
        "mjpeg": "http://{ip}:8899/stream",
        "resolution": "1280x720",
        "fps": 15,
    },
    "saturn3ultra": {
        "snapshot": "http://{ip}:8899/snapshot",
        "mjpeg": "http://{ip}:8899/stream",
        "resolution": "1280x720",
        "fps": 15,
    },
}

# Printer icons mapping
PRINTER_ICONS = {
    "elegoo_saturn4ultra": "/static/img/elegoo_saturn4ultra.webp",
    "elegoo_saturn4": "/static/img/elegoo_saturn4ultra.webp",
    "elegoo_saturn3ultra": "/static/img/elegoo_saturn4ultra.webp",
    "elegoo_saturnultra16k": "/static/img/elegoo_saturn4ultra.webp",
    "elegoo_saturnultra14k": "/static/img/elegoo_saturn4ultra.webp",
    "default": "/static/img/default_printer.png",
}
