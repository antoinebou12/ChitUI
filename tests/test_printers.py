"""The printer side: finding one, sending it a model, and following the print."""
import re
import shutil

import pytest
import requests
from playwright.sync_api import expect
from test_studio import slice_model, upload

from app.camera import CameraError, check_address
from mock_printer import BOARD


@pytest.fixture
def connected(page, printer):
    """The printers page with the mock printer added and online."""
    printer.reset()
    page.goto("/")
    expect(page.locator("#serverStatus")).to_have_text("Live")
    if not page.locator(".printer-item").count():
        page.get_by_role("button", name="Add by address").click()
        page.get_by_label("IP address").fill("127.0.0.1")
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
    expect(health).not_to_contain_text("Replace the film")
    printer.film_used = 57000
    printer.broadcast_status()
    expect(health).to_contain_text("Replace the film soon")


def test_past_prints(connected, printer):
    done = {"TaskName": "/local/dragon.goo", "BeginTime": 1790000000, "EndTime": 1790007200, "TaskStatus": 1,
            "AlreadyPrintLayer": 900, "CurrentLayerTalVolume": 31.44, "ErrorStatusReason": 0,
            "TimeLapseVideoStatus": 1, "TimeLapseVideoUrl": "http://127.0.0.1:3030/video/dragon.mp4"}
    failed = {**done, "TaskName": "/local/castle.goo", "BeginTime": 1790100000, "EndTime": 1790101800, "TaskStatus": 2,
              "AlreadyPrintLayer": 120, "ErrorStatusReason": 3, "TimeLapseVideoUrl": "https://elsewhere.example/x.mp4"}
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
def test_camera_in_use_elsewhere_is_explained(connected, printer):
    printer.camera_answer = 1
    connected.get_by_role("button", name="Show the camera").click()
    expect(connected.locator("#camera")).to_contain_text("Another app is already watching this camera.")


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
    page.get_by_role("button", name="Continue to printing").click()
    page.get_by_role("button", name="Send file").click()
    expect(page.locator("#sentText")).to_have_text(re.compile(r"^pawn_\w{6}\.goo is on Test Saturn\.$"))

    # What arrived is byte for byte what was sliced, and nothing has started yet.
    [(name, body)] = [(n, b) for n, b in printer.files.items() if n.startswith("pawn_")]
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
    assert commands(printer, 128) == [{"Filename": f"/local/{name}", "StartLayer": 0}]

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
    sliced.write_bytes(bytes(range(256)) * 9000)  # 2.2 MB: three packets
    connected.locator("#uploadFile").set_input_files(sliced)
    expect(connected.locator("#filesList")).to_contain_text("from_disk.goo")
    assert printer.files["from_disk.goo"] == sliced.read_bytes()


def test_refusals_are_explained(connected, printer, files):
    page = connected
    page.goto("/studio")
    page.wait_for_selector("body[data-ready]")
    upload(page, files / "pawn.stl")
    slice_model(page, "0.1")
    page.get_by_role("button", name="Continue to printing").click()

    printer.fail_uploads = True
    page.get_by_role("button", name="Send file").click()
    expect(page.locator(".toast-error")).to_contain_text("did not accept the file")
    expect(page.get_by_role("button", name="Start printing")).to_be_hidden()

    printer.fail_uploads, printer.refuse_print = False, 5
    page.get_by_role("button", name="Send file").click()
    page.get_by_role("button", name="Start printing").click()
    page.get_by_role("dialog").get_by_role("button", name="Start printing").click()
    expect(page.locator(".toast-error").last).to_contain_text("Resolution Mismatch")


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
