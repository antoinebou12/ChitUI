"""The slicer checked against shapes whose exact cross-sections are known."""
import struct
import subprocess
import sys

import numpy as np
import pytest
import trimesh
from PIL import Image
from typer.testing import CliRunner

from app.slicer import goo_format
from app.studio import mesh as meshes
from app.studio.goo import (HEADER_SIZE, GooError, GooReader, PrintSettings, decode_runs,
                            encode_runs)
from app.studio.slicing import PROFILES, PrinterProfile, SliceError, arrange, slice_to_goo

SMALL = PrinterProfile("test", "Test", 1000, 500, 100, 50, 100, mirror_x=True)
PIXEL = 0.1 * 0.1  # mm² per pixel on SMALL


def box(size, at=(0, 0, 0)):
    solid = trimesh.creation.box(size)
    solid.apply_translation([at[0], at[1], at[2] + size[2] / 2])
    return solid


def slice_layers(mesh, tmp_path, profile=SMALL, **settings):
    path = tmp_path / "out.goo"
    info = slice_to_goo(mesh, path, profile, PrintSettings(**settings))
    return info, GooReader(path)


def test_header_matches_the_published_layout():
    # Layer data starts at 0x2FB95; the printer reads this offset from the file.
    assert HEADER_SIZE == 0x2FB95


def test_header_fields_are_where_the_printer_looks(tmp_path):
    _, goo = slice_layers(box((10, 10, 1)), tmp_path, exposure=2.25)
    raw = goo.path.read_bytes()
    assert raw[:12] == b"V3.0\x07\x00\x00\x00DLP\x00"
    fields = 194 + 2 * 116**2 + 2 + 2 * 290**2 + 2
    assert struct.unpack_from(">IHH?", raw, fields) == (20, 1000, 500, True)
    assert struct.unpack_from(">f", raw, fields + 26)[0] == pytest.approx(2.25)


@pytest.mark.parametrize("length", [1, 15, 16, 4095, 4096, 0xFFFFF, 0x100000, 94_000_000])
def test_run_lengths_survive_every_chunk_size(length):
    data = encode_runs(np.array([7]), np.array([7 + length]), length + 20)
    lengths, values = decode_runs(data)
    assert lengths.tolist() == [7, length, 13]
    assert values.tolist() == [0, 255, 0]


def test_box_has_exact_area_on_every_layer(tmp_path):
    info, goo = slice_layers(box((20, 10, 2)), tmp_path)
    assert info["layers"] == 40
    for image in goo:
        assert (image > 0).sum() * PIXEL == pytest.approx(200, rel=0.01)
    assert info["resin_ml"] == pytest.approx(0.4, rel=0.01)


def test_cavities_stay_hollow(tmp_path):
    inner = box((10, 10, 10), at=(0, 0, 5))
    inner.invert()
    hollow = trimesh.util.concatenate([box((20, 20, 20)), inner])
    _, goo = slice_layers(hollow, tmp_path, layer_height=1.0)
    assert (goo.layer_image(2) > 0).sum() * PIXEL == pytest.approx(400, rel=0.01)
    assert (goo.layer_image(10) > 0).sum() * PIXEL == pytest.approx(300, rel=0.01)
    assert goo.layer_image(10)[250, 500] == 0


def test_overlapping_shells_merge(tmp_path):
    both = trimesh.util.concatenate([box((20, 10, 2)), box((20, 10, 2), at=(10, 0, 0))])
    _, goo = slice_layers(both, tmp_path)
    assert (goo.layer_image(5) > 0).sum() * PIXEL == pytest.approx(300, rel=0.01)


def test_part_stays_where_it_was_placed_and_is_mirrored(tmp_path):
    # Right of centre and towards the back on the plate...
    _, goo = slice_layers(box((10, 10, 2), at=(30, 15, 0)), tmp_path)
    rows, cols = np.nonzero(goo.layer_image(0))
    # ...appears on the left of a mirrored LCD, near the top.
    assert cols.mean() == pytest.approx(200, abs=1)
    assert rows.mean() == pytest.approx(100, abs=1)


def test_position_does_not_drift_between_layers(tmp_path):
    cone = trimesh.creation.cone(radius=10, height=20)
    cone.apply_translation([25, 0, 0])
    _, goo = slice_layers(cone, tmp_path, layer_height=1.0)
    centres = [np.nonzero(image)[1].mean() for image in goo]
    assert np.ptp(centres) < 1.5


def test_hole_in_the_surface_does_not_smear_across_the_plate(tmp_path):
    broken = box((20, 20, 2))
    broken.update_faces(np.arange(len(broken.faces)) != 4)
    _, goo = slice_layers(broken, tmp_path)
    for image in goo:
        rows, cols = np.nonzero(image)
        if len(rows):
            assert cols.min() >= 399 and cols.max() <= 600
            assert rows.min() >= 149 and rows.max() <= 350


def test_models_that_do_not_fit_are_refused(tmp_path):
    with pytest.raises(SliceError, match="does not fit"):
        slice_layers(box((120, 10, 2)), tmp_path)


def test_quick_view_agrees_with_the_real_pixels(tmp_path):
    # Off-centre and reaching the edge of the plate, so runs also touch the end of a row.
    part = trimesh.util.concatenate([box((20, 10, 2), at=(-30, 12, 0)), box((12, 50, 2), at=(44, 0, 0))])
    _, goo = slice_layers(part, tmp_path)
    exact = goo.layer_image(3)[:, ::-1] / 255  # 0.1 mm pixels, unmirrored
    whole = goo.layer_view(3, pixels=250)      # 0.4 mm pixels
    assert whole.shape == (125, 250)
    assert np.allclose(whole, exact.reshape(125, 4, 250, 4).mean(axis=(1, 3)), atol=1e-6)
    zoomed = goo.layer_view(3, bounds=[[-42, 5], [-18, 19]])  # 24 × 14 mm around the first box
    assert zoomed.shape == (140, 240)
    assert np.allclose(zoomed, exact[60:200, 80:320], atol=1e-6)


def test_layer_view_has_true_proportions(tmp_path):
    # Screen pixels of 0.05 × 0.1 mm: a square part must still look square.
    screen = PrinterProfile("oblong", "Oblong", 2000, 500, 100, 50, 100, mirror_x=True)
    _, goo = slice_layers(box((20, 20, 2)), tmp_path, profile=screen)
    seen = np.argwhere(goo.layer_view(2) > 0.5)
    height, width = np.ptp(seen, axis=0) + 1
    assert height == pytest.approx(width, abs=1)


def test_copies_fill_the_plate_without_touching():
    places = np.array(arrange((20, 10), 12, SMALL))
    assert len(np.unique(places, axis=0)) == 12
    assert np.abs(places[:, 0]).max() + 10 <= 50 and np.abs(places[:, 1]).max() + 5 <= 25
    apart = np.abs(places[:, None] - places[None])
    assert ((apart[..., 0] >= 23) | (apart[..., 1] >= 13) | (apart.sum(-1) == 0)).all()
    with pytest.raises(SliceError, match="room for 16"):
        arrange((20, 10), 17, SMALL)


def test_preview_survives_in_the_file(tmp_path):
    picture = Image.new("RGB", (290, 290), (200, 100, 40))
    slice_to_goo(box((5, 5, 1)), tmp_path / "p.goo", SMALL, PrintSettings(), preview=picture)
    goo = GooReader(tmp_path / "p.goo")
    assert np.allclose(np.asarray(goo.preview())[100, 100], (200, 100, 40), atol=8)
    assert goo.print_time == PrintSettings().print_time(20)
    assert goo.volume_mm3 == pytest.approx(25, rel=0.02)


def test_damaged_files_are_rejected(tmp_path):
    _, goo = slice_layers(box((10, 10, 1)), tmp_path)
    raw = bytearray(goo.path.read_bytes())
    offset, _ = goo._offsets[3]
    raw[offset] ^= 0x04
    goo.path.write_bytes(raw)
    with pytest.raises(GooError, match="checksum"):
        GooReader(goo.path).layer_data(3)


def test_exposure_fades_from_bottom_to_normal():
    s = PrintSettings(exposure=2, bottom_exposure=30, bottom_layers=3, transition_layers=3)
    assert [s.exposure_for(i) for i in range(8)] == [30, 30, 30, 23, 16, 9, 2, 2]


def test_real_printer_resolution(tmp_path):
    ball = meshes.seat(trimesh.creation.icosphere(subdivisions=4, radius=5))
    info, goo = slice_layers(ball, tmp_path, profile=PROFILES["saturn4ultra"])
    middle = goo.layer_image(info["layers"] // 2)
    assert middle.shape == (5120, 11520)
    area = (middle > 0).sum() * (218.88 / 11520) * (122.88 / 5120)
    assert area == pytest.approx(np.pi * 25, rel=0.01)


# ── Mesh preparation ────────────────────────────────────────────────────────

def test_relief_is_printable_and_bright_areas_rise():
    image = Image.new("L", (40, 20), 0)
    image.paste(255, (20, 0, 40, 20))
    solid = meshes.relief(image, width_mm=40, depth_mm=3, base_mm=1)
    assert solid.is_watertight and solid.is_winding_consistent and solid.volume > 0
    assert solid.extents[0] == pytest.approx(40) and solid.extents[2] == pytest.approx(4)
    top = solid.vertices[solid.vertices[:, 2] > 0.5]
    assert top[top[:, 0] > 5][:, 2].mean() > top[top[:, 0] < -5][:, 2].mean() + 2


def test_lithophane_makes_dark_areas_thicker():
    image = Image.new("L", (40, 20), 255)
    image.paste(0, (0, 0, 20, 20))
    solid = meshes.relief(image, lithophane=True)
    top = solid.vertices[solid.vertices[:, 2] > 0.5]
    assert top[top[:, 0] < -5][:, 2].mean() > top[top[:, 0] > 5][:, 2].mean() + 1


def test_supports_reach_an_overhang(tmp_path):
    table = trimesh.util.concatenate([box((4, 4, 10)), box((20, 20, 2), at=(0, 0, 10))])
    assert any(i["code"] == "overhang" for i in meshes.analyse(table)["issues"])
    supports = meshes.build_supports(table, spacing=3)
    assert supports.is_winding_consistent and supports.volume > 0
    _, goo = slice_layers(trimesh.util.concatenate([table, supports]), tmp_path, layer_height=0.5)
    # Just below the slab there must be pillars spread under it, not only the leg.
    rows, cols = np.nonzero(goo.layer_image(19))
    assert np.ptp(cols) * 0.1 > 14 and np.ptp(rows) * 0.1 > 14


def test_flat_box_needs_no_supports():
    assert meshes.build_supports(box((20, 20, 5))) is None


def test_analysis_flags_open_surfaces():
    broken = box((20, 20, 2))
    broken.update_faces(np.arange(len(broken.faces)) > 1)
    report = meshes.analyse(broken)
    assert not report["closed"] and report["volume_ml"] is None


def test_thumbnail_draws_the_model():
    picture = np.asarray(meshes.thumbnail(box((10, 10, 10)), size=120))
    assert (picture != (29, 36, 48)).any(axis=2).mean() > 0.2


def test_converter_starts_as_a_file(tmp_path):
    box((20, 10, 2), at=(70, 40, 25)).export(tmp_path / "part.stl")  # neither centred nor on the plate
    done = subprocess.run([sys.executable, goo_format.__file__, "part.stl", "-o", "part.goo", "--exp", "2.2"],
                          cwd=tmp_path, capture_output=True, text=True, encoding="utf-8", errors="replace")
    assert done.returncode == 0, done.stderr
    goo = GooReader(tmp_path / "part.goo")
    assert (goo.layers, goo.width_px, goo.height_px, goo.mirror_x) == (40, 11520, 5120, True)
    assert goo.exposure == pytest.approx(2.2) and np.asarray(goo.preview()).any()
    for layer in (0, 39):
        _, left, right, _ = goo.layer_spans(layer)
        assert (right - left).sum() * (218.88 / 11520) * (122.88 / 5120) == pytest.approx(200, rel=0.01)
    assert sorted(f.name for f in tmp_path.iterdir()) == ["part.goo", "part.stl"]  # no log file


def test_converter_options(tmp_path):
    model, output = tmp_path / "deep.stl", tmp_path / "deep.goo"
    box((10, 130, 2)).export(model)

    def convert(*options):
        return CliRunner().invoke(goo_format.app, [str(model), "-o", str(output), *options])

    refused = convert()
    assert refused.exit_code == 1 and "does not fit" in refused.stdout and not output.exists()
    assert convert("--turn", "90", "--printer", "saturn4ultra16k").exit_code == 0
    assert GooReader(output).width_px == 15120
    assert convert("--turn", "90", "--x-res", "2000", "--y-res", "1000", "--x-mm", "200", "--y-mm", "100").exit_code == 0
    goo = GooReader(output)
    assert (goo.width_px, goo.height_px, goo.width_mm, goo.depth_mm) == (2000, 1000, 200, 100)
