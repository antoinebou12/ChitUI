"""The printer side: finding one, sending it a model, and following the print."""
import io
import json
import re
import shutil
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
import requests
from PIL import Image
from playwright.sync_api import expect
from test_studio import held_back, let_go, slice_model, upload

from app import camera
from app.camera import CameraError, check_address
from app.studio.goo import GooHeader, pack_header
from app.transfer import TransferError, web_address
from mock_printer import BOARD, HOST, OTHER_HOST, MockPrinter


@pytest.fixture
def connected(page, printer):
    """The printers page with the mock printer added and online."""
    printer.reset()
    page.goto("/")
    expect(page.locator("#serverStatus")).to_have_text("Live")
    if not page.locator(".printer-item").count():
        page.get_by_role("button", name="Add by address").click()
        page.get_by_label("IP address").fill(HOST)
        page.get_by_label("Name").fill("Mine")
        page.get_by_role("button", name="Add printer").click()
    item = page.locator(f"[data-printer-id='{BOARD}']")
    printer.broadcast_status()
    expect(item).to_contain_text("Ready")
    item.click()
    return page


def commands(printer, code):
    return [data for cmd, data in printer.commands if cmd == code]


def test_sign_in(browser, base_url, shot):
    page = browser.new_page(base_url=base_url)
    page.goto("/studio")
    shot(page, "0-sign-in")
    page.get_by_label("Username").fill("admin")
    page.get_by_label("Password").fill("nope")
    page.get_by_role("button", name="Sign in").click()
    expect(page.get_by_role("alert")).to_have_text("Invalid username or password")
    page.get_by_label("Username").fill("admin")
    page.get_by_label("Password").fill("test-password")
    page.get_by_role("button", name="Sign in").click()
    expect(page).to_have_url(re.compile("/studio|/$"))
    page.close()


@pytest.mark.parametrize("path", ["/api/studio/status", "/api/studio/models", "/api/studio/search?source=smithsonian&q=cat"])
def test_api_needs_a_login(base_url, path):
    assert requests.get(base_url + path).status_code == 401


def test_adding_a_printer_uses_its_own_identity(connected, printer):
    # Requests addressed to anything but the mainboard ID would have been ignored.
    expect(connected.locator("#printerName")).to_have_text("Test Saturn")
    expect(connected.locator("#about")).to_contain_text("11520 × 5120 px")


def test_find_printers(connected):
    connected.get_by_role("button", name="Find printers").click()
    expect(connected.locator(".toast-success")).to_contain_text("Found 1 printer")
    expect(connected.locator(".printer-item")).to_have_count(1)
    # Being found again must not forget that it is already connected.
    expect(connected.locator(".printer-item")).to_contain_text("Ready")


@pytest.mark.parametrize("path", ["/", "/studio", "/admin", "/auth/account"])
def test_pages_fit_a_phone(connected, printer, path):
    printer.printing = "/local/a_rather_long_file_name_for_a_small_screen_v12.goo"
    printer.print_layer(40)
    connected.set_viewport_size({"width": 360, "height": 740})
    connected.goto(path)
    if path == "/":
        expect(connected.locator("#job")).to_contain_text("40%")
        expect(connected.locator("#health")).to_contain_text("hours")
    if path == "/admin":
        expect(connected.locator("#logContent")).not_to_have_text("Loading")  # its lines are long
    assert connected.evaluate("document.documentElement.scrollWidth") == 360


def test_rename(connected, printer):
    connected.get_by_role("button", name="Printer options").click()
    connected.get_by_role("button", name="Rename").click()
    connected.get_by_role("dialog").get_by_role("textbox").fill("Workshop")
    connected.get_by_role("dialog").get_by_role("button", name="Rename").click()
    expect(connected.locator("#printerName")).to_have_text("Workshop")
    expect(connected.locator(".toast-success")).to_contain_text("Printer renamed")
    assert commands(printer, 192)[-1] == {"Name": "Workshop"}
    connected.evaluate(f"fetch('/api/printer/{BOARD}/rename', {{method: 'POST', headers: {{'Content-Type': 'application/json'}}, body: JSON.stringify({{name: 'Test Saturn'}})}})")
    printer.name = "Test Saturn"


def test_condition_warns_before_the_film_wears_out(connected, printer):
    health = connected.locator("#health")
    expect(health).to_contain_text("21,400 of 60,000 layers")
    expect(health).to_contain_text("312 hours")
    expect(health).to_contain_text("38 °C")
    expect(health).to_contain_text("5.2 GB")
    expect(health).to_contain_text("All parts fine")
    expect(health).not_to_contain_text("Replace the film")
    printer.film_used = 57000
    printer.broadcast_status()
    expect(health).to_contain_text("Replace the film soon")
    printer.devices = {**printer.devices, "SgStatus": 2}
    printer.broadcast_attributes()
    expect(health).to_contain_text("Strain gauge: could not be calibrated.")
    about = connected.locator("#about")
    for fact in ("Wi-Fi", "V1.2.3", ".goo, .ctb"):
        expect(about).to_contain_text(fact)


def test_past_prints(connected, printer):
    done = {"TaskName": "/local/dragon.goo", "BeginTime": 1790000000, "EndTime": 1790007200, "TaskStatus": 1,
            "AlreadyPrintLayer": 900, "CurrentLayerTalVolume": 31.44, "ErrorStatusReason": 0,
            "TimeLapseVideoStatus": 1, "TimeLapseVideoUrl": f"http://{HOST}:3030/video/dragon.mp4",
            "Thumbnail": f"http://{HOST}:3030/thumbnail/dragon.bmp"}
    failed = {**done, "TaskName": "/local/castle.goo", "BeginTime": 1790100000, "EndTime": 1790101800, "TaskStatus": 2,
              "AlreadyPrintLayer": 120, "ErrorStatusReason": 3, "TimeLapseVideoUrl": "https://elsewhere.example/x.mp4",
              "Thumbnail": "http://elsewhere.example/castle.bmp"}
    printer.history = {"a": done, "b": failed}
    connected.reload()
    rows = connected.locator("#history li")
    expect(rows).to_have_count(2)
    expect(rows.nth(0)).to_contain_text("castle.goo")  # newest first
    expect(rows.nth(0)).to_contain_text("Stopped at layer 120: the resin ran low.")
    expect(rows.nth(0).get_by_role("link")).to_have_count(0)  # only files on the printer are linked
    expect(rows.nth(1)).to_contain_text("2 h 0 min, 31.4 ml")
    expect(rows.nth(1).get_by_role("link", name="Time-lapse")).to_have_attribute("href", done["TimeLapseVideoUrl"])
    expect(connected.locator("#history")).to_contain_text("1 of the last 2 finished")
    expect(rows.nth(1).locator("img.preview")).to_have_js_property("naturalWidth", 400)
    expect(rows.nth(0).locator("img.preview")).to_have_count(0)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="the camera needs ffmpeg")
def test_camera_is_shared_and_switched_off_again(connected, printer, browser, base_url, signed_in):
    def is_live(page):
        page.wait_for_function("document.querySelector('.camera img')?.naturalWidth === 640")

    before = len(commands(printer, 386))
    connected.get_by_role("button", name="Show the camera").click()
    is_live(connected)
    # A second screen joins the same stream: printers only allow one.
    context = browser.new_context(base_url=base_url)
    context.add_cookies(signed_in)
    phone = context.new_page()
    phone.goto("/")
    phone.locator(f"[data-printer-id='{BOARD}']").click()
    phone.get_by_role("button", name="Show the camera").click()
    is_live(phone)
    assert commands(printer, 386)[before:] == [{"Enable": 1}]
    context.close()
    connected.wait_for_timeout(500)
    is_live(connected)
    connected.get_by_role("button", name="Turn off").click()
    for _ in range(50):
        if commands(printer, 386)[before:] == [{"Enable": 1}, {"Enable": 0}]:
            break
        connected.wait_for_timeout(100)
    assert commands(printer, 386)[before:] == [{"Enable": 1}, {"Enable": 0}]


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="the camera needs ffmpeg")
def test_camera_in_use_elsewhere(connected, printer, server):
    """A printer that says its camera is taken often still sends pictures, so that is tried first."""
    printer.camera_answer = 1
    (server[1] / "no-camera").touch()
    connected.get_by_role("button", name="Show the camera").click()
    expect(connected.locator("#camera")).to_contain_text("Another app is already watching this camera.")
    (server[1] / "no-camera").unlink()
    connected.get_by_role("button", name="Try again").click()
    connected.wait_for_function("document.querySelector('.camera img')?.naturalWidth === 640")
    connected.get_by_role("button", name="Turn off").click()


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="the camera needs ffmpeg")
def test_camera_is_ended_politely(monkeypatch):
    """A killed ffmpeg does not tell the printer, which then keeps the stream reserved for good."""
    monkeypatch.setattr(camera, "ffmpeg_command", lambda _: [
        "ffmpeg", "-loglevel", "error", "-re", "-f", "lavfi", "-i", "testsrc=size=64x64:rate=8", "-f", "mjpeg", "pipe:1"])
    film = camera.Camera("nobody", "")
    deadline = time.time() + 20
    while not film.count and time.time() < deadline:
        time.sleep(0.05)
    assert film.count
    film.close()
    assert film.process.wait(10) == 0  # killed programs return something else


def test_camera_only_opens_streams_on_the_printer():
    good = "rtsp://192.168.1.9:554/video"
    assert check_address(good, "192.168.1.9") == good
    for bad in (None, "", "file:///etc/passwd", "rtsp://10.0.0.1/video", "http://192.168.1.9/x", "rtsp://[bad"):
        with pytest.raises(CameraError):
            check_address(bad, "192.168.1.9")


def test_timelapse_switch(connected, printer):
    connected.get_by_label("Record a time-lapse").check()
    expect(connected.locator(".toast-success")).to_contain_text("Time-lapse setting saved")
    expect(connected.get_by_label("Record a time-lapse")).to_be_checked()
    assert printer.filming == 1


def test_from_model_to_print(connected, printer, files, shot):
    page = connected
    page.get_by_role("link", name="Studio").click()
    page.wait_for_selector("body[data-ready]")
    # With nothing chosen before, the slicer picks the printer that is connected.
    expect(page.locator("#profile")).to_have_value("saturn4ultra")
    upload(page, files / "pawn.stl")
    slice_model(page, "0.1")
    expect(page.locator("#profileMatch")).to_have_text("Matches Test Saturn, which is connected.")
    waiting = held_back(page, "**/api/printer/list")
    page.get_by_role("button", name="Continue to printing").click()
    expect(page.locator("[data-panel=print]")).to_be_visible()
    expect(page.get_by_role("button", name="Send file")).to_be_hidden()  # until there is a printer to choose
    let_go(page, "**/api/printer/list", waiting)
    printer.connections.clear()
    printer.busy_after = 2  # printers refuse to start right after an upload; ChitUI asks again
    page.get_by_role("button", name="Send file").click()
    expect(page.locator("#sentText")).to_have_text(re.compile(r"^pawn_\w{6}\.goo is on Test Saturn\.$"))

    # What arrived is byte for byte what was sliced, and nothing has started yet.
    # It came over one connection: real printers take seconds for each new one.
    [(name, body)] = [(n, b) for n, b in printer.files.items() if n.startswith("pawn_")]
    assert len(printer.connections) == 1
    model = page.url.split("#")[1]
    assert page.request.get(f"/api/studio/models/{model}/file/print.goo").body() == body
    assert not commands(printer, 128)

    page.get_by_role("button", name="Start printing").click()
    dialog = page.get_by_role("dialog")
    expect(dialog).to_contain_text("build plate is clean and empty")
    shot(page, "7-start-print")
    dialog.get_by_role("button", name="Cancel").click()
    assert not commands(printer, 128)
    page.get_by_role("button", name="Start printing").click()
    dialog.get_by_role("button", name="Start printing").click()
    expect(page.locator("#sentText")).to_contain_text("Test Saturn is printing")
    assert commands(printer, 128)[-1] == {"Filename": f"/local/{name}", "StartLayer": 0}
    assert printer.started == [f"/local/{name}"]  # once, however often it was asked

    # The printers page knows what the file looks like, although printers only report names.
    page.get_by_role("link", name="Follow the print").click()
    row = page.locator("#filesList li", has_text=name)
    expect(row).to_contain_text("385 layers")
    printer.print_layer(163, 385)
    expect(page.locator("#job")).to_contain_text("42%")
    for picture in (row.locator("img.preview"), page.locator("#job img.preview")):
        expect(picture).to_have_js_property("naturalWidth", 290)
    shot(page, "9-printing")


def test_following_a_print(connected, printer, shot):
    printer.printing = "/local/pawn.goo"
    printer.print_layer(42)
    job = connected.locator("#job")
    expect(job).to_contain_text("42%")
    expect(job).to_contain_text("Layer 42 of 100")
    expect(job).to_contain_text("Exposing")
    expect(job).to_contain_text("8 min left")  # 58 layers of 8 s
    expect(job).to_contain_text("Done around")
    expect(connected).to_have_title("42% Test Saturn - ChitUI")

    connected.get_by_role("button", name="Pause").click()
    expect(connected.locator(".printer-item")).to_contain_text("Paused at 42%")
    connected.get_by_role("button", name="Resume").click()
    expect(connected.locator(".printer-item")).to_contain_text("Printing 42%")
    connected.get_by_role("button", name="Stop print").click()
    connected.get_by_role("dialog").get_by_role("button", name="Stop print").click()
    expect(connected.locator(".printer-item")).to_contain_text("Ready")
    expect(job).to_be_empty()


def sliced_by_another_program(layers=1234):
    """The start of a .goo file, which holds its preview and settings."""
    return pack_header(GooHeader(layers=layers, width_px=11520, height_px=5120, width_mm=218.88, depth_mm=122.88,
                                 height_mm=61.7, print_time=7500, volume_mm3=20500), Image.linear_gradient("L")) + bytes(500)


def test_files_on_the_printer(connected, printer, tmp_path):
    name = "<img src=x onerror=alert(1)>.goo"
    printer.files = {name: b"x" * 2048, "keep.goo": b"y"}
    connected.reload()
    row = connected.locator("#filesList li", has_text="onerror")
    expect(row).to_contain_text(name)  # shown as text, not run
    connected.get_by_role("button", name=f"Delete {name}").click()
    connected.get_by_role("dialog").get_by_role("button", name="Delete").click()
    expect(connected.locator("#filesList li")).to_have_count(1)
    assert list(printer.files) == ["keep.goo"]

    connected.get_by_role("button", name="USB drive").click()
    expect(connected.locator("#filesList")).to_contain_text("from_stick.goo")
    connected.get_by_role("button", name="Printer", exact=True).click()
    expect(connected.locator("#filesList")).to_contain_text("keep.goo")

    sliced = tmp_path / "from_disk.goo"
    sliced.write_bytes(bytes(range(256)) * 8192)  # exactly two packets, with nothing left for a third
    printer.keeps_checking = True
    connected.locator("#uploadFile").set_input_files(sliced)
    expect(connected.locator(".sending")).to_contain_text("The printer is checking from_disk.goo")
    connected.get_by_role("button", name="Printer", exact=True).click()  # lists the files again
    printer.keeps_checking = False
    expect(connected.locator("#filesList li", has_text="from_disk.goo")).to_have_count(1)
    assert printer.files["from_disk.goo"] == sliced.read_bytes()  # so the unfinished copy was not listed


def test_refusals_are_explained(connected, printer, files):
    page = connected
    page.goto("/studio")
    page.wait_for_selector("body[data-ready]")
    upload(page, files / "pawn.stl")
    slice_model(page, "0.1")
    page.get_by_role("button", name="Continue to printing").click()

    printer.full = True
    page.get_by_role("button", name="Send file").click()
    expect(page.locator(".toast-error")).to_contain_text("Its storage may be full")
    expect(page.get_by_role("button", name="Start printing")).to_be_hidden()

    # A damaged file is only reported after the last part was accepted.
    printer.full, printer.damages = False, 1
    page.get_by_role("button", name="Send file").click()
    expect(page.locator(".toast-error").last).to_contain_text("The file arrived damaged")
    expect(page.get_by_role("button", name="Start printing")).to_be_hidden()

    printer.damages, printer.refuse_print = None, 5
    page.get_by_role("button", name="Send file").click()
    page.get_by_role("button", name="Start printing").click()
    page.get_by_role("dialog").get_by_role("button", name="Start printing").click()
    expect(page.locator(".toast-error").last).to_contain_text("the file was sliced for a different screen")


def test_file_for_another_screen_is_not_sent(connected, printer, files):
    page = connected
    page.goto("/studio")
    page.wait_for_selector("body[data-ready]")
    upload(page, files / "pawn.stl")
    page.get_by_role("button", name="3 Slice").click()
    page.get_by_label("Printer").select_option("mars4ultra")
    page.get_by_label("Layer height (mm)").fill("0.1")
    page.locator("#btnSlice").click()
    page.get_by_role("button", name="Continue to printing").click()
    before = set(printer.files)
    page.get_by_role("button", name="Send file").click()
    expect(page.locator(".toast-error")).to_contain_text("Pick the matching printer and slice again")
    assert set(printer.files) == before


def test_people(page, browser, base_url):
    """An added person can sign in, but sees neither the admin page nor the keys."""
    page.goto("/admin")
    page.get_by_role("button", name="Add a person").click()
    page.get_by_label("Username").fill("guest")
    page.locator("#password").fill("guest-password")
    page.get_by_role("button", name="Add person").click()
    expect(page.locator(".rows")).to_contain_text("guest")
    page.get_by_role("button", name="Reset password").last.click()
    page.get_by_label("New password for guest").fill("other-password")
    page.get_by_role("dialog").get_by_role("button", name="Reset password").click()
    expect(page.locator(".notice")).to_contain_text("Password updated")

    guest = browser.new_page(base_url=base_url)
    guest.goto("/auth/login")
    guest.get_by_label("Username").fill("guest")
    guest.get_by_label("Password").fill("other-password")
    guest.get_by_role("button", name="Sign in").click()
    expect(guest.get_by_role("link", name="Studio", exact=True)).to_be_visible()
    guest.goto("/admin")
    expect(guest).to_have_url(re.compile("/$"))
    reply = guest.request.put("/api/studio/keys/thingiverse", data={"token": "x"})
    assert reply.status == 403
    guest.close()


# ── Habits of real printers ─────────────────────────────────

def test_files_from_other_programs(connected, printer, shot):
    """Their previews are read from the printer, and nothing else is."""
    printer.files = {"minis/knight.goo": sliced_by_another_program(), "dragon.goo": sliced_by_another_program(900), "vase.ctb": b"ctb"}
    printer.fetched.clear()
    connected.reload()
    files = connected.locator("#files")
    dragon = files.locator("li", has_text="dragon.goo")
    expect(dragon).to_contain_text("2 h 5 min, 20.5 ml, 900 layers")
    expect(dragon.locator("img.preview")).to_have_js_property("naturalWidth", 290)
    shot(connected, "10-files")
    files.get_by_role("button", name="minis", exact=True).click()
    expect(files.locator("li")).to_have_count(1)
    expect(files.locator("li")).to_contain_text("1234 layers")
    link = files.get_by_role("link", name="Download knight.goo")
    with connected.expect_download() as download:
        link.click()
    assert download.value.path().read_bytes() == printer.files["minis/knight.goo"]
    files.get_by_role("button", name="minis").click()  # back up
    expect(dragon).to_be_visible()
    files.get_by_role("button", name="Delete folder minis").click()
    dialog = connected.get_by_role("dialog")
    expect(dialog).to_contain_text("The folder and everything in it")
    dialog.get_by_role("button", name="Delete").click()
    expect(files.get_by_role("button", name="minis", exact=True)).to_have_count(0)
    assert set(printer.files) == {"dragon.goo", "vase.ctb"}
    assert set(printer.fetched) == {"/media/mmcblk0p3/dragon.goo", "/media/mmcblk0p3/minis/knight.goo"}


def test_files_printed_before_keep_their_details(connected, printer):
    """The history brings a picture of them. That must neither replace what the file says nor stop ChitUI reading it."""
    def printed(name):
        return {"TaskName": f"/local/{name}", "BeginTime": 1790000000, "EndTime": 1790007200, "TaskStatus": 1,
                "Thumbnail": f"http://{HOST}:3030/thumbnail/{name}.bmp"}
    printer.history = {"task-1": printed("early.goo")}
    connected.reload()
    expect(connected.locator("#history img.preview")).to_have_count(1)
    printer.files = {"early.goo": sliced_by_another_program(640), "both.goo": sliced_by_another_program(641), "odd.goo": b"not readable"}
    printer.history |= {"task-2": printed("both.goo"), "task-3": printed("odd.goo")}
    connected.reload()
    for _ in range(2):
        expect(connected.locator("#files li", has_text="early.goo")).to_contain_text("640 layers")
        expect(connected.locator("#files li", has_text="both.goo")).to_contain_text("641 layers")
        expect(connected.locator("#files li", has_text="odd.goo").locator("img.preview")).to_have_count(1)
        connected.reload()


def test_a_folder_full_of_files_is_read_to_the_end(connected, printer):
    printer.files = {f"part{n}.goo": sliced_by_another_program(700 + n) for n in range(30)}  # more than are read at once
    connected.reload()
    expect(connected.locator("#files li", has_text=re.compile(r"7\d\d layers"))).to_have_count(30)


def test_only_sliced_files_are_fetched():
    """The printer's web server would also hand out its Wi-Fi password."""
    saturn = {"ip": "192.168.1.9"}
    assert web_address(saturn, "/local/my model.goo") == "http://192.168.1.9:3030/media/mmcblk0p3/my%20model.goo"
    assert web_address(saturn, "/usb/a/b.ctb") == "http://192.168.1.9:3030/media/sda1/a/b.ctb"
    for bad in ("", "/local", "/local/../mmcblk0p1/wlan_entry", "/local/../../x.goo", "/etc/x.goo", "/localx/a.goo",
                "/local//a.goo", "/local/wlan_entry", "http://elsewhere/x.goo"):
        with pytest.raises(TransferError):
            web_address(saturn, bad)


def test_a_missing_file_says_nothing_about_the_others(monkeypatch, tmp_path):
    """It may have been deleted on the printer's own screen since ChitUI got the list."""
    from app import printers, transfer
    from app.previews import Previews
    on_printer, asked = {"knight.goo": sliced_by_another_program()}, []
    printer = {"name": "Saturn", "status": "connected", "files": {"/local": [{"name": "/local/gone.goo"}, {"name": "/local/knight.goo"}]}}

    def fetch(_http, _printer, path, size):
        asked.append(name := path.rsplit("/", 1)[-1])
        if name not in on_printer:
            raise transfer.TransferError("error 404")
        return on_printer[name][:size]

    def list_again(_pid, folder):
        printer["files"][folder] = [{"name": f"{folder}/{name}"} for name in on_printer]
        return True

    monkeypatch.setitem(printers, "saturn", printer)
    monkeypatch.setattr(transfer, "_fetch", fetch)
    monkeypatch.setattr(transfer, "get_printer_files", list_again)
    monkeypatch.setattr(transfer, "answer_to", lambda *_, **__: {"at": 0})
    assert transfer.learn("saturn", "/local", Previews(tmp_path, "saturn"))["knight.goo"]["layers"] == 1234
    assert printer.pop("shares_files") and asked == ["gone.goo", "knight.goo"]

    # A printer that really hands out nothing is asked only once.
    on_printer = {"a.goo": b"", "b.goo": b""}
    list_again("saturn", "/local")
    monkeypatch.setattr(transfer, "_fetch", lambda *_: asked.append("?") or (_ for _ in ()).throw(transfer.TransferError("error 404")))
    for _ in range(2):
        transfer.learn("saturn", "/local", Previews(tmp_path, "saturn"))
    assert asked.count("?") == 1 and printer["shares_files"] is False


def test_a_file_that_stays_is_not_called_deleted(connected, printer):
    """Printers say "done" to every request to delete something."""
    printer.files, printer.locked = {"stuck.goo": b"x"}, {"stuck.goo"}
    connected.reload()
    connected.get_by_role("button", name="Delete stuck.goo").click()
    connected.get_by_role("dialog").get_by_role("button", name="Delete").click()
    expect(connected.locator(".toast-error")).to_contain_text("did not delete it. It may be in use.")
    expect(connected.locator("#filesList")).to_contain_text("stuck.goo")


def test_cancel_sending(connected, printer, tmp_path):
    printer.files, printer.slow = {}, 0.5
    big = tmp_path / "big.goo"
    big.write_bytes(bytes(12 * 1024**2))
    connected.locator("#uploadFile").set_input_files(big)
    connected.get_by_role("button", name="Cancel sending big.goo").click()
    expect(connected.locator(".toast-line")).to_contain_text("big.goo was not sent")
    expect(connected.locator("[data-upload]")).to_have_count(0)
    [told] = commands(printer, 255)[-1:]
    assert told["FileName"] == "big.goo" and len(told["Uuid"]) == 36
    assert not printer.files


def test_skip_warming_up(connected, printer):
    """Some firmware ignores this command without a word."""
    printer.print_layer(0, status=1)
    skip = connected.get_by_role("button", name="Skip warming up")
    skip.click()
    expect(connected.locator(".toast-success")).to_contain_text("Warming up skipped")
    printer.silent = {133}
    skip.click()
    expect(connected.locator(".toast-error")).to_contain_text("did not answer. Its firmware may not support this.")
    printer.print_layer(1)
    expect(skip).to_have_count(0)


def test_a_printer_on_the_other_port(connected, printer):
    """Some boards listen on 3031. Without an answer on 3030, that is tried next."""
    other = MockPrinter(name="Test GK3", machine="GK3 Pro", host=OTHER_HOST, port=3031, board="000000000000gk3a").start()
    try:
        connected.request.post("/api/printer/add", data={"name": "x", "ip": OTHER_HOST})
        connected.reload()
        item = connected.locator("[data-printer-id='000000000000gk3a']")
        expect(item).to_contain_text("Test GK3")
        expect(item).to_contain_text("Ready", timeout=30_000)
    finally:
        connected.request.post("/api/printer/000000000000gk3a/remove")
        other.stop()


@pytest.fixture
def mailbox():
    """An address that collects what is sent to it."""
    received = []

    class Hook(BaseHTTPRequestHandler):
        def do_POST(self):
            received.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *_):
            pass

    hook = HTTPServer(("127.0.0.1", 0), Hook)
    threading.Thread(target=hook.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{hook.server_port}/secret-part", received
    hook.shutdown()


def test_messages_about_prints(connected, printer, mailbox, shot):
    url, received = mailbox

    def wait_for(count):
        deadline = time.time() + 15
        while len(received) < count and time.time() < deadline:
            connected.wait_for_timeout(100)
        assert len(received) == count
        return received[-1]

    connected.goto("/admin")
    connected.get_by_label("Address").fill(url)
    connected.get_by_role("button", name="Save").click()
    expect(connected.locator("#notifyTo")).to_have_text("http://127.0.0.1/…")  # not the secret part
    shot(connected, "11-messages")
    connected.get_by_role("button", name="Send a test").click()
    assert wait_for(1)["message"] == "ChitUI can reach you here."

    now = int(time.time())
    task = {"TaskName": "/local/dragon.goo", "BeginTime": now - 60, "EndTime": now, "TaskStatus": 1,
            "AlreadyPrintLayer": 100, "CurrentLayerTalVolume": 3, "ErrorStatusReason": 0}
    printer.printing, printer.history = "/local/dragon.goo", {"a": task}
    printer.print_layer(100)
    printer.finish()
    assert wait_for(2) == {"event": "finished", "printer": "Test Saturn", "file": "dragon.goo",
                           "message": "Test Saturn finished dragon.goo."}

    printer.history = {"b": {**task, "TaskStatus": 2, "ErrorStatusReason": 8}}
    printer.print_layer(40)
    printer.finish()
    assert wait_for(3)["message"] == "Test Saturn failed to print dragon.goo: the model came off the plate."

    printer.print_layer(41)
    printer.print_layer(41, status=6)
    assert wait_for(4)["message"] == "Test Saturn paused dragon.goo at 41%. Have a look."

    connected.get_by_role("button", name="Stop messages").click()
    expect(connected.locator("#notifyState")).to_be_hidden()
    printer.reset()
    printer.broadcast_status()


def test_api_description_matches_the_api(base_url):
    described = requests.get(f"{base_url}/api/swagger.json").json()
    start = described["paths"]["/api/printer/{printer_id}/print"]["post"]
    assert start["summary"].startswith("Start printing a file")
    assert start["requestBody"]["content"]["application/json"]["schema"]["required"] == ["filename"]
    maker = described["paths"]["/api/studio/generate"]["post"]["requestBody"]["content"]["multipart/form-data"]["schema"]
    assert "meshy" in maker["properties"]["maker"]["enum"]
