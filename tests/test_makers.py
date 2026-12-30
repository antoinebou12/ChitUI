"""Online generators: Meshy, Tripo and Hunyuan3D, with the model on this computer as backup."""
import json
import time

import pytest
import requests
from PIL import Image
from playwright.sync_api import expect

from app.studio.providers import Hunyuan

MAKERS = {"meshy": "Meshy", "tripo": "Tripo", "hunyuan": "Hunyuan3D"}


@pytest.fixture
def workshop(server, signed_in):
    """Studio's API as the administrator, with the keys and orders of the stand-in generators."""
    address, folder = server

    class Workshop:
        api = requests.Session()

        def connect(self, maker, key):
            secrets = {"secret_id": key, "secret_key": "good-secret"} if maker == "hunyuan" else {"key": key}
            (folder / "data").mkdir(exist_ok=True)
            (folder / "data" / "keys.json").write_text(json.dumps({maker: secrets}))

        def orders(self, what="order"):
            log = folder / "makers.jsonl"
            lines = [json.loads(line) for line in log.read_text("utf-8").splitlines()] if log.exists() else []
            return [entry for entry in lines if entry["what"] == what]

        def start(self, picture=None, **options):
            files = {"image": (picture.name, picture.read_bytes())} if picture else None
            data = {"engine": "figure", **options}
            return self.api.post(f"{address}/api/studio/generate", data=data, files=files).json()

        def make(self, picture=None, **options):
            """The finished model, or the error as text."""
            answer = self.start(picture, **options)
            if not answer["success"]:
                return answer["error"]["message"]
            job = answer["data"]
            for _ in range(300):
                job = self.api.get(f"{address}/api/studio/jobs/{job['id']}").json()["data"]
                if job["state"] not in ("queued", "running"):
                    return job["result"] or job["error"]
                time.sleep(0.1)
            raise AssertionError(f"still {job}")

    shop = Workshop()
    shop.api.cookies.update({c["name"]: c["value"] for c in signed_in})
    yield shop
    (folder / "data" / "keys.json").unlink(missing_ok=True)


def test_requests_to_tencent_are_signed_as_documented():
    """The example from https://www.tencentcloud.com/document/product/213/33224, whose keys are made up."""
    body = b'{"Limit": 1, "Filters": [{"Values": ["\\u672a\\u547d\\u540d"], "Name": "instance-name"}]}'
    signed = Hunyuan.sign("any-id", "Gu5t9xGARNpq86cd98joQYCN3EXAMPLE",
                          "cvm.tencentcloudapi.com", "cvm", body, 1551113065)
    assert signed.endswith("Signature=72e494ea809ad7a8c8f7a4507b9bddcbaa8e581f516e8da2f66e2c5a96525168")


# ── In the browser ──────────────────────────────────────────

@pytest.mark.parametrize("maker", MAKERS)
def test_add_a_key_and_make_a_model(studio, files, workshop, shot, maker, unfinished):
    name = MAKERS[maker]
    studio.locator("#imageInput").set_input_files(files / "coin.png")
    studio.get_by_label("Made by").select_option(name)
    expect(studio.get_by_role("button", name="Make 3D model")).to_be_disabled()

    def fill(key):
        if maker == "hunyuan":
            studio.get_by_label("SecretId").fill(key)
            studio.get_by_label("SecretKey").fill("good-secret")
        else:
            studio.get_by_label("API key").fill(key)
        studio.get_by_role("button", name="Save key").click()

    studio.get_by_role("button", name=f"Add {name} key").click()
    fill("wrong-key")
    expect(studio.locator("#keyDialog").get_by_role("alert")).to_have_text(f"{name} did not accept the API key.")
    if maker == "meshy":
        shot(studio, "12-connect-a-generator")
    fill("good-key")
    expect(studio.locator("#keyDialog")).to_be_hidden()

    note = {"meshy": "This uses 20 of your 1,240 credits.", "tripo": "This uses 30 of your 900 credits.", "hunyuan": "This uses 15 credits."}
    expect(studio.locator("#makerNote")).to_contain_text(f"Your picture is sent to {name}. {note[maker]}")
    if maker == "meshy":
        shot(studio, "13-online-generators")
    studio.get_by_role("button", name="Make 3D model").click()
    expect(studio.get_by_text(f"{name} is sculpting the shape")).to_be_visible()
    unfinished.unlink()
    expect(studio.locator("#modelOrigin")).to_have_text(f"Made from a picture by {name}")
    # The model arrives lying in GLB's own axes: here it stands, as high as was asked.
    expect(studio.locator("#modelFacts")).to_contain_text("30.0 × 30.0 × 60.0 mm")
    status = studio.request.get("/api/studio/status").text()
    assert "good-key" not in status and "good-secret" not in status


def test_words_become_a_model(studio, workshop, shot):
    workshop.connect("tripo", "good-key")
    studio.reload()
    studio.get_by_role("button", name="Words").click()
    expect(studio.get_by_label("Made by")).to_have_value("tripo")  # this computer only understands pictures
    expect(studio.locator("#imageDrop")).to_be_hidden()
    make = studio.get_by_role("button", name="Make 3D model")
    expect(make).to_be_disabled()
    studio.get_by_label("Describe the model").fill("A sleeping dragon with thick legs")
    studio.get_by_label("Detail").select_option("fine")
    expect(studio.locator("#makerNote")).to_contain_text("Your description is sent to Tripo. This uses 45 of your 900 credits.")
    shot(studio, "14-from-words")
    make.click()
    expect(studio.locator("#modelOrigin")).to_have_text("Made from “A sleeping dragon with thick legs” by Tripo")
    expect(studio.locator("#modelName")).to_have_text("A sleeping dragon with thick legs")
    assert workshop.orders()[-1] == {"maker": "tripo", "what": "order", "prompt": "A sleeping dragon with thick legs", "quality": "detailed"}


def test_this_computer_steps_in(studio, files, workshop):
    workshop.connect("meshy", "empty-key")
    studio.reload()
    studio.locator("#imageInput").set_input_files(files / "coin.png")
    studio.get_by_label("Made by").select_option("Meshy")
    expect(studio.get_by_label("If that fails, make it on this computer")).to_be_checked()
    studio.get_by_role("button", name="Make 3D model").click()
    expect(studio.locator("#modelOrigin")).to_contain_text("has no credits left")
    expect(studio.locator("#modelOrigin")).to_contain_text("It was made on this computer instead.")


def test_forgetting_a_key(studio, workshop):
    workshop.connect("meshy", "good-key")
    studio.reload()
    studio.get_by_label("Made by").select_option("Meshy")
    studio.get_by_role("button", name="Change key").click()
    studio.get_by_role("button", name="Forget key").click()
    expect(studio.get_by_role("button", name="Add Meshy key")).to_be_visible()


# ── What can go wrong ───────────────────────────────────────

@pytest.mark.parametrize("maker", MAKERS)
def test_no_credits(workshop, files, maker):
    workshop.connect(maker, "empty-key")
    assert "no credits left" in workshop.make(files / "coin.png", maker=maker, backup=False)
    made = workshop.make(files / "coin.png", maker=maker)
    assert "no credits left" in made["origin"]["note"] and "maker" not in made["origin"]
    # Words cannot fall back, because the model on this computer only understands pictures.
    assert "no credits left" in workshop.make(maker=maker, prompt="A small owl")


@pytest.mark.parametrize("maker", MAKERS)
def test_a_declined_picture_is_not_tried_elsewhere(workshop, files, maker):
    workshop.connect(maker, "prude-key")
    assert "declined this under its content rules" in workshop.make(files / "coin.png", maker=maker)


@pytest.mark.parametrize("maker", MAKERS)
def test_a_hiccup_does_not_order_twice(workshop, files, maker):
    workshop.connect(maker, "unsure-key")
    before = len(workshop.orders())
    assert workshop.make(files / "coin.png", maker=maker)["origin"]["maker"] == MAKERS[maker]
    assert len(workshop.orders()) == before + 1


def test_cancelling_withdraws_the_order(workshop, files, server, unfinished):
    workshop.connect("meshy", "good-key")
    before = len(workshop.orders("withdraw"))
    job = workshop.start(files / "coin.png", maker="meshy")["data"]

    def wait_until(what, true):
        for _ in range(600):
            now = workshop.api.get(f"{server[0]}/api/studio/jobs/{job['id']}").json()["data"]
            if true(now[what]):
                return now[what]
            time.sleep(0.05)
        raise AssertionError(f"still {now}")

    wait_until("message", lambda message: message.endswith("sculpting the shape"))
    workshop.api.post(f"{server[0]}/api/studio/jobs/{job['id']}/cancel")
    assert wait_until("state", lambda state: state != "running") == "cancelled"
    assert len(workshop.orders("withdraw")) == before + 1


def test_nothing_is_sent_out_unless_asked(workshop, files):
    workshop.connect("meshy", "good-key")
    before = len(workshop.orders())
    assert "maker" not in workshop.make(files / "coin.png")["origin"]
    assert "Only an online generator" in workshop.make(prompt="A small owl")
    assert "Add your Tripo API key first" in workshop.make(files / "coin.png", maker="tripo")
    assert len(workshop.orders()) == before


def test_photos_do_not_tell_where_they_were_taken(workshop, tmp_path):
    photo = Image.new("RGB", (5000, 3000), "gray")
    about = photo.getexif()
    about[0x010F], about[0x0112] = "CameraMaker", 6  # taken with the camera on its side
    about.get_ifd(0x8825)[2] = (45.0, 30.0, 0.0)     # latitude
    photo.save(tmp_path / "photo.jpg", exif=about)
    workshop.connect("meshy", "good-key")
    workshop.make(tmp_path / "photo.jpg", maker="meshy")
    sent = workshop.orders()[-1]
    assert sent["exif"] == 0 and sent["size"] == [1229, 2048]
