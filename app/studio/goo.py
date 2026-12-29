"""
Reader and writer for Elegoo .goo files (format V3.0).

Reference: https://github.com/elegooofficial/GOO (spec V1.2). Everything is
big-endian. A file is a fixed-size header, one block per layer, and a footer.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field
from datetime import datetime
from typing import BinaryIO, Iterator

import numpy as np
from PIL import Image

VERSION = b"V3.0"
MAGIC = b"\x07\x00\x00\x00DLP\x00"
DELIMITER = b"\r\n"
ENDING = b"\x00\x00\x00" + MAGIC
LAYER_MAGIC = 0x55
SMALL_PREVIEW = 116
BIG_PREVIEW = 290

_TEXT = struct.Struct(">4s8s32s24s24s32s32s32sHHH")
_BODY = struct.Struct(">IHH??fffff?7ffI16fHH?Ifff8sI?H")
_LAYER = struct.Struct(">H15fH2s")

HEADER_SIZE = _TEXT.size + 2 * SMALL_PREVIEW**2 + 2 + 2 * BIG_PREVIEW**2 + 2 + _BODY.size


class GooError(ValueError):
    """The data is not a valid .goo file."""


@dataclass
class PrintSettings:
    """What the printer does for each layer. Times in s, lengths in mm, speeds in mm/min."""

    layer_height: float = 0.05
    exposure: float = 2.5
    bottom_exposure: float = 30.0
    bottom_layers: int = 5
    transition_layers: int = 5
    rest_time: float = 0.5
    lift_distance: float = 7.0
    lift_speed: float = 65.0
    retract_speed: float = 150.0
    light_pwm: int = 255

    def exposure_for(self, layer: int) -> float:
        """Exposure of a layer, fading from bottom to normal over the transition layers."""
        if layer < self.bottom_layers:
            return self.bottom_exposure
        step = layer - self.bottom_layers + 1
        if step <= self.transition_layers:
            fraction = step / (self.transition_layers + 1)
            return self.bottom_exposure + (self.exposure - self.bottom_exposure) * fraction
        return self.exposure

    def print_time(self, layers: int) -> int:
        """Estimated print time in seconds."""
        motion = 60 * self.lift_distance * (1 / self.lift_speed + 1 / self.retract_speed)
        light = sum(self.exposure_for(i) for i in range(layers))
        return round(light + layers * (motion + self.rest_time))


@dataclass
class GooHeader:
    layers: int
    width_px: int
    height_px: int
    width_mm: float
    depth_mm: float
    height_mm: float
    mirror_x: bool = False
    mirror_y: bool = False
    settings: PrintSettings = field(default_factory=PrintSettings)
    printer_name: str = "standard"
    print_time: int = 0
    volume_mm3: float = 0.0
    weight_g: float = 0.0


def _rgb565(image: Image.Image | None, size: int) -> bytes:
    if image is None:
        return bytes(2 * size * size)
    rgb = np.asarray(image.convert("RGB").resize((size, size)), dtype=np.uint16)
    packed = (rgb[..., 0] >> 3 << 11) | (rgb[..., 1] >> 2 << 5) | (rgb[..., 2] >> 3)
    return packed.astype(">u2").tobytes()


def pack_header(header: GooHeader, preview: Image.Image | None = None) -> bytes:
    s = header.settings

    def text(value: str) -> bytes:
        return value.encode("ascii", "ignore")

    out = _TEXT.pack(
        VERSION, MAGIC, b"ChitUI Studio", b"2.0.0",
        text(datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
        text(header.printer_name), b"MSLA", b"ChitUI",
        1, 0, 0,  # anti-aliasing, grey, blur
    )
    out += _rgb565(preview, SMALL_PREVIEW) + DELIMITER
    out += _rgb565(preview, BIG_PREVIEW) + DELIMITER
    out += _BODY.pack(
        header.layers, header.width_px, header.height_px, header.mirror_x, header.mirror_y,
        header.width_mm, header.depth_mm, header.height_mm, s.layer_height, s.exposure,
        True,                                   # exposure delay mode: static times
        0.0,                                    # turn-off time (unused in static mode)
        0.0, 0.0, s.rest_time,                  # bottom: before lift, after lift, after retract
        0.0, 0.0, s.rest_time,                  # normal: before lift, after lift, after retract
        s.bottom_exposure, s.bottom_layers,
        s.lift_distance, s.lift_speed, s.lift_distance, s.lift_speed,
        s.lift_distance, s.retract_speed, s.lift_distance, s.retract_speed,
        *[0.0] * 8,                             # second-stage lift and retract
        s.light_pwm, s.light_pwm,
        False,                                  # per-layer settings off: use the global ones
        header.print_time, header.volume_mm3, header.weight_g, 0.0, b"$",
        HEADER_SIZE, True, s.transition_layers,
    )
    return out


def encode_runs(starts: np.ndarray, ends: np.ndarray, total: int) -> bytes:
    """
    Run-length encode a layer whose lit pixels are the half-open ranges
    [starts, ends) of the row-major image. Ranges must be sorted and disjoint.

    Each chunk is one byte `ttllnnnn` (type, extra length bytes, low 4 bits of
    the length) followed by up to three more length bytes.
    """
    bounds = np.empty(2 * len(starts) + 2, dtype=np.int64)
    bounds[0], bounds[-1] = 0, total
    bounds[1:-1:2], bounds[2:-1:2] = starts, ends
    lengths = np.diff(bounds)
    kinds = np.zeros(len(lengths), dtype=np.int64)
    kinds[1::2] = 0b11
    keep = lengths > 0
    lengths, kinds = lengths[keep], kinds[keep]

    extra = (lengths > 0xF).astype(np.int64) + (lengths > 0xFFF) + (lengths > 0xFFFFF)
    chunk = np.zeros((len(lengths), 4), dtype=np.uint8)
    chunk[:, 0] = kinds << 6 | extra << 4 | lengths & 0xF
    used = np.zeros_like(chunk, dtype=bool)
    used[:, 0] = True
    for size in (1, 2, 3):
        rows = np.flatnonzero(extra == size)
        for column in range(1, size + 1):
            chunk[rows, column] = lengths[rows] >> (4 + 8 * (size - column)) & 0xFF
            used[rows, column] = True
    return chunk[used].tobytes()


def decode_runs(data: bytes) -> tuple[np.ndarray, np.ndarray]:
    """Decode a layer into (lengths, values)."""
    lengths, values = [], []
    i, value = 0, 0
    while i < len(data):
        head = data[i]
        kind, size, low = head >> 6, head >> 4 & 3, head & 0xF
        i += 1
        if kind == 0b10:  # difference from the previous value
            length = 1
            if size & 1:
                length = data[i]
                i += 1
            value = value - low if size & 2 else value + low
        else:
            if kind == 0b01:
                value = data[i]
                i += 1
            else:
                value = 0xFF if kind else 0
            length = int.from_bytes(data[i:i + size], "big") << 4 | low
            i += size
        lengths.append(length)
        values.append(value)
    return np.array(lengths, dtype=np.int64), np.array(values, dtype=np.uint8)


def write_layer(out: BinaryIO, index: int, settings: PrintSettings, data: bytes) -> None:
    s = settings
    out.write(_LAYER.pack(
        0, 0.0, (index + 1) * s.layer_height, s.exposure_for(index),
        0.0, 0.0, 0.0, s.rest_time,
        s.lift_distance, s.lift_speed, 0.0, 0.0,
        s.lift_distance, s.retract_speed, 0.0, 0.0,
        s.light_pwm, DELIMITER,
    ))
    out.write(struct.pack(">IB", len(data) + 2, LAYER_MAGIC))
    out.write(data)
    out.write(bytes([~sum(data) & 0xFF]) + DELIMITER)


class GooHead:
    """What the first HEADER_SIZE bytes of a .goo file say: everything but the layers."""

    def __init__(self, raw: bytes):
        if len(raw) != HEADER_SIZE or raw[:12] != VERSION + MAGIC:
            raise GooError("Not a V3.0 .goo file")
        body = _BODY.unpack(raw[-_BODY.size:])
        self.layers, self.width_px, self.height_px, self.mirror_x, self.mirror_y = body[:5]
        self.width_mm, self.depth_mm, self.height_mm = body[5:8]
        self.layer_height, self.exposure = body[8:10]
        self.print_time, self.volume_mm3 = body[-8:-6]
        if body[-3] != HEADER_SIZE:
            raise GooError("Unexpected header size")
        start = _TEXT.size + 2 * SMALL_PREVIEW**2 + 2
        self._preview = raw[start:start + 2 * BIG_PREVIEW**2]

    def preview(self) -> Image.Image:
        """The large preview picture stored in the file."""
        packed = np.frombuffer(self._preview, ">u2")
        rgb = np.stack([packed >> 11 << 3, (packed >> 5 & 63) << 2, (packed & 31) << 3], axis=-1)
        return Image.fromarray(rgb.astype(np.uint8).reshape(BIG_PREVIEW, BIG_PREVIEW, 3))


class GooReader(GooHead):
    """Random access to the layers of a .goo file. Raises GooError if malformed."""

    def __init__(self, path):
        self.path = path
        self._offsets: list[tuple[int, int]] = []
        with open(path, "rb") as fh:
            super().__init__(fh.read(HEADER_SIZE))
            for _ in range(self.layers):
                fh.seek(_LAYER.size, 1)
                size, magic = struct.unpack(">IB", fh.read(5))
                if magic != LAYER_MAGIC:
                    raise GooError("Layer marker missing")
                self._offsets.append((fh.tell(), size - 2))
                fh.seek(size - 2 + 1, 1)
                if fh.read(2) != DELIMITER:
                    raise GooError("Layer delimiter missing")
            if fh.read() != ENDING:
                raise GooError("File ending missing")

    def layer_data(self, index: int) -> bytes:
        offset, size = self._offsets[index]
        with open(self.path, "rb") as fh:
            fh.seek(offset)
            data = fh.read(size)
            if fh.read(1)[0] != ~sum(data) & 0xFF:
                raise GooError(f"Layer {index} checksum mismatch")
        return data

    def layer_spans(self, index: int) -> tuple[np.ndarray, ...]:
        """Lit stretches of a layer as arrays: row, first column, end column, brightness (0 to 1)."""
        lengths, values = decode_runs(self.layer_data(index))
        ends = np.cumsum(lengths)
        if ends[-1] != self.width_px * self.height_px:
            raise GooError(f"Layer {index} does not cover the screen")
        lit = values > 0
        start, end, value = (ends - lengths)[lit], ends[lit], values[lit]
        # A run may continue on the next rows; cut it at every row.
        first = start // self.width_px
        count = (end - 1) // self.width_px - first + 1
        which = np.repeat(np.arange(len(start)), count)
        row = first[which] + np.arange(len(which)) - np.repeat(np.cumsum(count) - count, count)
        left = np.maximum(start[which] - row * self.width_px, 0)
        right = np.minimum(end[which] - row * self.width_px, self.width_px)
        return row, left, right, value[which] / 255

    def layer_view(self, index: int, bounds=None, pixels: int = 1100) -> np.ndarray:
        """
        Small picture of a layer from above, brightness 0 to 1, in true proportions (screen
        pixels are not square). `bounds` in mm zooms in: [[x min, y min], [x max, y max]].

        Drawn straight from the runs: at full size a 12K layer has 59 million pixels.
        """
        plate = np.array([self.width_mm, self.depth_mm])
        low, high = -plate / 2, plate / 2
        if bounds is not None:
            low, high = np.maximum(low, bounds[0]), np.minimum(high, bounds[1])
        per_mm = np.array([self.width_px, self.height_px]) / plate
        scale = min(pixels / (high - low).max(), per_mm.min())  # never finer than the screen
        width, height = np.maximum(1, np.ceil((high - low) * scale).astype(int))

        def lines(rows):
            return np.floor((high[1] - plate[1] / 2 + (rows + 0.5) / per_mm[1]) * scale).astype(int)

        row, left, right, value = self.layer_spans(index)
        if self.mirror_x:
            left, right = self.width_px - right, self.width_px - left
        line = lines(row)
        inside = (line >= 0) & (line < height)
        line, value = line[inside], value[inside]
        total = np.zeros(height * (width + 2))
        for edge, sign in ((left, 1), (right, -1)):
            x = np.clip((edge[inside] / per_mm[0] - plate[0] / 2 - low[0]) * scale, 0, width)
            column = np.floor(x).astype(int)
            part = x - column  # an edge inside a pixel lights only part of it
            at = line * (width + 2) + column
            total += np.bincount(at, sign * value * (1 - part), len(total))
            total += np.bincount(at + 1, sign * value * part, len(total))
        every = lines(np.arange(self.height_px))
        rows_per_line = np.bincount(every[(every >= 0) & (every < height)], minlength=height)
        picture = np.cumsum(total.reshape(height, -1), axis=1)[:, :width]
        return np.clip(picture / np.maximum(rows_per_line, 1)[:, None], 0, 1)

    def layer_image(self, index: int) -> np.ndarray:
        """Full-resolution image of a layer, exactly as the LCD shows it."""
        lengths, values = decode_runs(self.layer_data(index))
        if lengths.sum() != self.width_px * self.height_px:
            raise GooError(f"Layer {index} does not cover the screen")
        return np.repeat(values, lengths).reshape(self.height_px, self.width_px)

    def __iter__(self) -> Iterator[np.ndarray]:
        return (self.layer_image(i) for i in range(self.layers))
