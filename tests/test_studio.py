"""Studio in a real browser: from a picture, a file or a website to a sliced model."""
import base64
import io
import re
from datetime import datetime, timedelta

import pytest
from PIL import Image
from playwright.sync_api import expect


def upload(studio, path):
    studio.get_by_role("button", name="File", exact=True).click()
    studio.locator("#fileInput").set_input_files(path)
    expect(studio.locator("[data-panel=prepare]")).to_be_visible()


def slice_model(studio, layer_height="0.05"):
    studio.get_by_role("button", name="3 Slice").click()
    studio.get_by_label("Printer").select_option("saturn4ultra")
    studio.get_by_label("Layer height (mm)").fill(layer_height)
    studio.locator("#btnSlice").click()
    expect(studio.get_by_role("heading", name="Ready to print")).to_be_visible()


def viewer_is_drawing(studio):
    """True when the model is really on screen: reading the canvas would also work while it is hidden."""
    studio.wait_for_selector("#viewer[data-shows]")
    studio.locator("#btnFrame").click()
    studio.wait_for_timeout(300)
    picture = Image.open(io.BytesIO(studio.locator("#viewer").screenshot())).convert("RGB")
    middle = picture.crop([round(n * f) for n, f in zip(picture.size * 2, (0.3, 0.3, 0.7, 0.7))])
    return len(middle.getcolors(middle.width * middle.height)) > 200


# ── Getting a model ─────────────────────────────────────────

def test_picture_becomes_a_relief(studio, files, shot):
    studio.locator("#imageInput").set_input_files(files / "coin.png")
    studio.get_by_text("A relief").click()
    studio.get_by_label("Width (mm)").fill("40")
    shot(studio, "1-from-a-picture")
    studio.get_by_role("button", name="Make 3D model").click()
    expect(studio.locator("#modelName")).to_have_text("coin")
    expect(studio.locator("#modelFacts")).to_contain_text("40.0 × 40.0")
    expect(studio.locator("#modelIssues")).to_contain_text("No problems found")
    expect(studio.get_by_alt_text("The picture this model was made from")).to_be_visible()
    assert viewer_is_drawing(studio)


def test_picture_becomes_a_3d_object(studio, files, shot, unfinished):
    studio.locator("#imageInput").set_input_files(files / "coin.png")
    studio.locator("#figureHeight").fill("45")
    studio.get_by_role("button", name="Make 3D model").click()
    expect(studio.get_by_text("Sculpting the shape")).to_be_visible()
    shot(studio, "2-generating")
    unfinished.unlink()
    expect(studio.locator("#modelOrigin")).to_have_text("Made from a picture by AI")
    expect(studio.locator("#modelFacts")).to_contain_text("45.0 mm")


def test_generating_can_be_cancelled(studio, files, unfinished):
    before = studio.locator("#library button").count()
    studio.locator("#imageInput").set_input_files(files / "coin.png")
    studio.get_by_role("button", name="Make 3D model").click()
    expect(studio.get_by_text("Sculpting the shape")).to_be_visible()
    studio.get_by_role("button", name="Cancel").click()
    expect(studio.locator("#busy")).to_be_hidden()
    expect(studio.locator("[data-panel=get]")).to_be_visible()
    assert studio.locator("#library button").count() == before


def test_missing_generator_explains_how_to_install_it(page, server):
    flag = server[1] / "no-generator"
    flag.touch()
    try:
        page.goto("/studio")
        expect(page.locator("#makerNote")).to_contain_text("python scripts/setup_generator.py")
        expect(page.get_by_role("button", name="Make 3D model")).to_be_disabled()
    finally:
        flag.unlink()


@pytest.mark.parametrize("name, way, message", [
    ("broken.stl", "file", "It may be"),
    ("broken.png", "image", "not an image ChitUI can read"),
])
def test_unreadable_files_are_explained(studio, files, name, way, message):
    if way == "file":
        studio.get_by_role("button", name="File", exact=True).click()
        studio.locator("#fileInput").set_input_files(files / name)
    else:
        studio.locator("#imageInput").set_input_files(files / name)
        studio.get_by_role("button", name="Make 3D model").click()
    expect(studio.locator(".toast-error")).to_contain_text(message)
    expect(studio.locator("[data-panel=get]")).to_be_visible()


@pytest.mark.parametrize("name, seen", [("pawn.stl", "#modelName"), ("coin.png", "#imagePreview")])
def test_files_can_be_dropped_anywhere(studio, files, name, seen):
    data = base64.b64encode((files / name).read_bytes()).decode()
    kind = "image/png" if name.endswith("png") else ""
    studio.evaluate("""([data, name, type]) => {
        const files = new DataTransfer();
        files.items.add(new File([Uint8Array.from(atob(data), (c) => c.charCodeAt(0))], name, { type }));
        const send = (event) => document.body.dispatchEvent(new DragEvent(event, { dataTransfer: files, bubbles: true, cancelable: true }));
        send('dragenter'); send('drop');
    }""", [data, name, kind])
    expect(studio.locator(seen)).to_be_visible()
    expect(studio.locator("#dropAnywhere")).to_be_hidden()


# ── Model sites ─────────────────────────────────────────────

def test_find_and_import_from_a_website(studio, shot):
    studio.get_by_role("button", name="Find online").click()
    studio.get_by_label("Search for").fill("mammoth")
    studio.get_by_role("button", name="Search", exact=True).click()
    # Titles from outside are shown as text, never run as HTML.
    expect(studio.locator(".result .title")).to_have_text("Woolly mammoth <b>skull</b>")
    shot(studio, "3-find-online")
    studio.get_by_role("button", name=re.compile("^Import Woolly")).click()
    expect(studio.locator("#modelOrigin")).to_contain_text("From Smithsonian 3D by Smithsonian Institution. Licence: CC0")
    expect(studio.locator("#modelFacts")).to_contain_text("60.0 mm")


def test_search_without_results(studio):
    studio.get_by_role("button", name="Find online").click()
    studio.get_by_label("Search for").fill("zzzz")
    studio.get_by_role("button", name="Search", exact=True).click()
    expect(studio.locator("#results")).to_contain_text("Nothing found")


@pytest.mark.parametrize("site, address", [
    ("Printables", "https://www.printables.com/search/models?q=chess+knight"),
    ("MakerWorld", "https://makerworld.com/en/search/models?keyword=chess+knight"),
    ("Thangs", "https://thangs.com/search/chess%20knight?scope=all"),
    ("Nexprint", "https://www.nexprint.com/en/search?q=chess+knight"),
    ("Creality Cloud", "https://www.crealitycloud.com/search?q=chess+knight"),
])
def test_sites_without_an_api_open_their_own_search(studio, site, address):
    studio.context.route("https://**", lambda route: route.fulfill(body="site", content_type="text/html"))
    studio.get_by_role("button", name="Find online").click()
    studio.locator("#sites").get_by_text(site, exact=True).click()
    studio.get_by_label("Search for").fill("chess knight")
    with studio.expect_popup() as popup:
        studio.get_by_role("button", name=f"Open {site}").click()
    popup.value.wait_for_url(address)


def test_site_key_is_checked_and_never_shown_again(studio):
    studio.get_by_role("button", name="Find online").click()
    studio.locator("#sites").get_by_text("Thingiverse", exact=True).click()
    expect(studio.locator("#btnFind")).to_be_disabled()
    studio.get_by_label("API key").fill("wrong-key")
    studio.get_by_role("button", name="Save key").click()
    studio.get_by_label("Search for").fill("cube")
    studio.get_by_role("button", name="Search", exact=True).click()
    expect(studio.locator(".toast-error")).to_contain_text("Check the API key")

    studio.get_by_role("button", name="Forget the Thingiverse key").click()
    studio.get_by_label("API key").fill("good-key")
    studio.get_by_role("button", name="Save key").click()
    studio.get_by_role("button", name="Search", exact=True).click()
    expect(studio.locator(".result .title")).to_have_text("Calibration cube")
    assert "good-key" not in studio.request.get("/api/studio/status").text()
    studio.get_by_role("button", name="Forget the Thingiverse key").click()


# ── Preparing ───────────────────────────────────────────────

def test_resize_turn_and_support(studio, files, shot):
    upload(studio, files / "pawn.stl")
    facts = studio.locator("#modelFacts")
    expect(facts).to_contain_text("38.5 mm")
    expect(studio.locator("#modelIssues")).to_contain_text("overhang")

    studio.locator("#shapeHeight").fill("77")
    studio.get_by_role("button", name="Resize").click()
    expect(facts).to_contain_text("48.0 × 48.0 × 77.0 mm")
    # Turning must keep the size that was just set.
    studio.get_by_role("button", name="Tip forward").click()
    expect(facts).to_contain_text("48.0 × 77.0 × 48.0 mm")
    for _ in range(3):
        studio.get_by_role("button", name="Tip forward").click()
        expect(studio.locator("#busy")).to_be_hidden()
    expect(facts).to_contain_text("48.0 × 48.0 × 77.0 mm")

    studio.get_by_role("button", name="Overhangs").click()
    shot(studio, "4-prepare-overhangs")
    studio.get_by_role("button", name="Overhangs").click()
    studio.get_by_label("Add supports").check()
    expect(studio.locator("#busy")).to_be_hidden()
    expect(studio.locator("#modelIssues")).not_to_contain_text("overhang")
    expect(studio.get_by_label("Add supports")).to_be_checked()
    shot(studio, "5-supports")


def test_delete_asks_first(studio, files):
    upload(studio, files / "pawn.stl")
    count = studio.locator("#library button").count()
    studio.get_by_role("button", name="Delete", exact=True).click()
    studio.get_by_role("dialog").get_by_role("button", name="Cancel").click()
    assert studio.locator("#library button").count() == count
    studio.get_by_role("button", name="Delete", exact=True).click()
    studio.get_by_role("dialog").get_by_role("button", name="Delete").click()
    expect(studio.locator("#library button")).to_have_count(count - 1)
    expect(studio.locator("[data-panel=get]")).to_be_visible()


# ── Slicing ─────────────────────────────────────────────────

def lit_pixels(studio, layer):
    """Move to a layer and count what is lit in its picture."""
    studio.get_by_role("slider").fill(str(layer))
    studio.wait_for_function(f"document.querySelector('#layerImage').src.includes('/layer/{layer - 1}.png')")
    return studio.evaluate("""() => {
        const image = document.querySelector('#layerImage');
        const copy = new OffscreenCanvas(image.naturalWidth, image.naturalHeight).getContext('2d');
        copy.drawImage(image, 0, 0);
        const { data } = copy.getImageData(0, 0, image.naturalWidth, image.naturalHeight);
        let count = 0;
        for (let i = 0; i < data.length; i += 4) count += data[i + 2] > 127;
        return count;
    }""")


def lit_area(studio):
    return int(re.search(r"on ([\d,]+) mm²", studio.locator("#layerLight").inner_text())[1].replace(",", ""))


def test_slice_and_look_through_the_layers(studio, files, shot):
    upload(studio, files / "pawn.stl")
    slice_model(studio)
    facts = studio.locator("#sliceFacts")
    expect(facts).to_contain_text("Saturn 4 Ultra")
    expect(facts).to_contain_text("770 at 0.05 mm")  # 38.5 mm

    base = lit_pixels(studio, 20)
    expect(studio.locator("#layerLabel")).to_have_text("Layer 20 of 770, 1.00 mm")
    # A disc of 24 mm.
    assert lit_area(studio) == pytest.approx(452, rel=0.02)
    head = lit_pixels(studio, 620)
    shot(studio, "6-slice-layers")
    # The base lights up far more than the head, a 15 mm ball cut at its middle.
    assert base / head == pytest.approx((24 / 15) ** 2, rel=0.03)
    assert viewer_is_drawing(studio)

    # The first layers get much more light, to stick to the plate.
    lit_pixels(studio, 1)
    expect(studio.locator("#layerLight")).to_contain_text("30 s of light")


def test_play_the_print_from_the_plate_up(studio, files):
    upload(studio, files / "pawn.stl")
    slice_model(studio, "0.1")
    slider = studio.get_by_role("slider")
    slider.fill("1")
    studio.clock.install()  # from here on time only passes when told, however slow the computer is
    studio.clock.pause_at(datetime.now() + timedelta(seconds=30))
    studio.get_by_role("button", name="Play").click()
    studio.clock.run_for(2000)
    stopped = int(slider.input_value())
    assert 60 < stopped < 200
    studio.get_by_role("button", name="Pause").click()
    studio.clock.run_for(2000)
    assert int(slider.input_value()) == stopped
    studio.get_by_role("button", name="Play").click()
    studio.clock.run_for(10_000)
    assert slider.input_value() == slider.get_attribute("max")
    expect(studio.get_by_role("button", name="Play")).to_be_visible()  # it stops at the top
    # Clicking the outline beside the slider jumps there.
    studio.locator("#layerProfile").click(position={"x": 10, "y": 5})
    assert int(studio.get_by_role("slider").input_value()) > 370


def test_several_copies_on_one_plate(studio, files, shot):
    upload(studio, files / "pawn.stl")
    slice_model(studio, "0.1")
    studio.get_by_role("slider").fill("10")
    one = lit_area(studio)
    studio.get_by_label("Copies").fill("6")
    studio.locator("#btnSlice").click()
    expect(studio.locator("#sliceFacts")).to_contain_text("Copies6")
    studio.get_by_role("button", name="Whole plate").click()
    lit_pixels(studio, 10)
    assert lit_area(studio) == pytest.approx(6 * one, abs=6)
    studio.locator("#btnFrame").click()
    shot(studio, "6b-copies")

    studio.get_by_label("Copies").fill("60")
    studio.locator("#btnSlice").click()
    expect(studio.locator(".toast-error")).to_contain_text("60 copies do not fit the plate. There is room for 32.")


def test_model_too_big_for_the_printer(studio, files):
    upload(studio, files / "pawn.stl")
    studio.locator("#shapeHeight").fill("400")
    studio.get_by_role("button", name="Resize").click()
    expect(studio.locator("#modelFacts")).to_contain_text("400.0 mm")
    studio.get_by_role("button", name="3 Slice").click()
    studio.locator("#btnSlice").click()
    expect(studio.locator(".toast-error")).to_be_visible()
    expect(studio.get_by_role("heading", name="Ready to print")).to_be_hidden()


def test_changing_the_model_discards_the_old_slice(studio, files):
    upload(studio, files / "pawn.stl")
    slice_model(studio, "0.1")
    expect(studio.get_by_role("button", name="4 Print")).to_be_enabled()
    studio.get_by_role("button", name="2 Prepare").click()
    studio.locator("#shapeHeight").fill("20")
    studio.get_by_role("button", name="Resize").click()
    expect(studio.locator("#modelFacts")).to_contain_text("20.0 mm")
    expect(studio.get_by_role("button", name="4 Print")).to_be_disabled()


def test_model_and_settings_survive_a_reload(studio, files):
    upload(studio, files / "pawn.stl")
    studio.get_by_role("button", name="3 Slice").click()
    studio.get_by_label("Exposure (s)", exact=True).fill("3.1")
    slice_model(studio, "0.1")
    studio.reload()
    studio.wait_for_selector("body[data-ready]")
    expect(studio.get_by_role("heading", name="Ready to print")).to_be_visible()
    expect(studio.get_by_label("Exposure (s)", exact=True)).to_have_value("3.1")


# ── Different screens ───────────────────────────────────────

def held_back(page, address):
    """Requests to this address wait in the returned list until the test lets them go."""
    waiting = []
    page.route(address, waiting.append)
    return waiting


def let_go(page, address, waiting):
    while not waiting:
        page.wait_for_timeout(50)
    for route in waiting:
        route.continue_()
    page.unroute(address)


def test_a_picture_chosen_before_studio_has_loaded(page, files):
    waiting = held_back(page, "**/api/studio/status")
    page.goto("/studio")
    page.locator("#imageInput").set_input_files(files / "coin.png")
    expect(page.locator("#imageHint")).to_have_text("Click to choose another")
    let_go(page, "**/api/studio/status", waiting)
    page.get_by_label("A relief").check()
    expect(page.locator("#btnGenerate")).to_be_enabled()


def test_on_a_phone(browser, base_url, signed_in, files, shot):
    context = browser.new_context(base_url=base_url, viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True)
    context.add_cookies(signed_in)
    page = context.new_page()
    page.goto("/studio")
    page.wait_for_selector("body[data-ready]")
    fits = lambda: page.evaluate("document.documentElement.scrollWidth <= innerWidth")  # noqa: E731
    for way in ("Picture", "Find online", "File", "Words"):
        page.get_by_role("button", name=way, exact=True).click()
        assert fits(), f"{way} scrolls sideways"
    shot(page, "8b-phone-words")
    page.get_by_role("button", name=re.compile("^(Add .+|Change) key$")).click()
    dialog = page.locator("#keyDialog").bounding_box()
    assert dialog["x"] >= 0 and dialog["x"] + dialog["width"] <= 390
    shot(page, "8c-phone-key")
    page.get_by_role("button", name="Cancel").click()
    upload(page, files / "pawn.stl")
    page.wait_for_selector("#viewer[data-shows]")
    assert fits(), "the page scrolls sideways"
    shot(page, "8-phone")
    context.close()


def test_without_webgl_models_show_as_pictures(page, files):
    page.add_init_script("HTMLCanvasElement.prototype.getContext = () => null")
    page.goto("/studio")
    page.wait_for_selector("body[data-ready]")
    upload(page, files / "pawn.stl")
    expect(page.locator("#flatView")).to_be_visible()
    assert page.evaluate("document.querySelector('#flatView').decode().then(() => true)")
