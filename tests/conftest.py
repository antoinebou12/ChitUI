"""
Browser tests drive a real ChitUI server in Chromium.

    pip install -r requirements-dev.txt
    playwright install chromium
    pytest -n 3                 # everything, three tests at a time
    pytest --headed --slowmo 300 tests/test_studio.py    # watch it work

Screenshots of the main screens are saved to test-results/.
"""
from __future__ import annotations

import logging
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
import requests
import trimesh
from PIL import Image, ImageDraw, ImageFilter

try:
    import pytest_playwright  # noqa: F401
    from playwright.sync_api import expect
except ImportError:
    pytest.exit("The tests need Playwright. Run these first:\n"
                "    pip install -r requirements-dev.txt\n    playwright install chromium", returncode=4)

# ChitUI writes a debug log to the current folder unless logging is already set up.
logging.getLogger().addHandler(logging.NullHandler())

HERE = Path(__file__).parent
SHOTS = HERE.parent / "test-results"
expect.set_options(timeout=20_000)  # slicing and 3D in software take a while on a busy computer


@contextmanager
def running_chitui(folder):
    """The address of a ChitUI that keeps everything in this folder and shares nothing with the real one."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    log = open(folder / "server.log", "ab")
    process = subprocess.Popen([sys.executable, str(HERE / "server.py"), str(port), str(folder)],
                               cwd=folder, stdin=subprocess.PIPE, stdout=log, stderr=log)
    address = f"http://127.0.0.1:{port}"
    deadline = time.time() + 120
    while True:
        try:
            requests.get(f"{address}/api/health", timeout=2)
            break
        except requests.RequestException:
            if process.poll() is not None or time.time() > deadline:
                pytest.fail("ChitUI did not start:\n" + (folder / "server.log").read_text("utf-8", "replace")[-3000:])
            time.sleep(0.3)
    try:
        yield address
    finally:
        process.stdin.close()  # the server stops by itself when this closes
        try:
            process.wait(10)
        except subprocess.TimeoutExpired:
            process.kill()
        log.close()


@pytest.fixture(scope="session")
def start_chitui():
    """For tests that stop ChitUI and start it again: `with start_chitui(folder) as address:`"""
    return running_chitui


@pytest.fixture(scope="session")
def server(tmp_path_factory):
    """(address, folder) of the ChitUI that most tests use."""
    folder = tmp_path_factory.mktemp("chitui")
    with running_chitui(folder) as address:
        yield address, folder


@pytest.fixture(scope="session")
def base_url(server):
    return server[0]


@pytest.fixture(scope="session")
def browser_type_launch_args(browser_type_launch_args):
    # Draw WebGL in software, so the 3D view also works on machines without a graphics card.
    return {**browser_type_launch_args, "args": ["--use-angle=swiftshader", "--enable-unsafe-swiftshader"]}


@pytest.fixture(scope="session")
def browser_context_args(browser_context_args):
    return {**browser_context_args, "viewport": {"width": 1360, "height": 820}, "color_scheme": "light"}


@pytest.fixture(scope="session")
def signed_in(server):
    """The session cookie of the administrator."""
    session = requests.Session()
    session.post(f"{server[0]}/auth/login", data={"username": "admin", "password": "test-password"})
    return [{"name": c.name, "value": c.value, "url": server[0]} for c in session.cookies]


# Remembers every text that only a mistake in a script can put on a page, even if it is gone a moment later.
WATCH = """
const wrong = /^(null|undefined|NaN|Invalid Date)$|\\[object |\\b(undefined|NaN)\\b/;
const look = (node) => {
  if (node.nodeType === Node.TEXT_NODE) {
    if (wrong.test(node.data.trim()) && !node.parentElement?.closest('script, style, pre')) reportProblem(`shows "${node.data.trim()}"`);
  } else node.childNodes.forEach(look);
};
new MutationObserver((changes) => changes.forEach((c) => { look(c.target); c.addedNodes.forEach(look); }))
  .observe(document, { childList: true, subtree: true, characterData: true });
"""
# Buttons, links and fields that a screen reader could not name.
NAMELESS = """() => [...document.querySelectorAll('button, a[href], input:not([type=hidden]), select, textarea')]
  .filter((e) => e.checkVisibility() && !(e.ariaLabel || e.title || e.textContent.trim() || e.labels?.length || e.getAttribute('aria-labelledby')
    || e.querySelector('img[alt]:not([alt=""])')))
  .map((e) => `no name: ${e.outerHTML.slice(0, 120)}`)"""


@pytest.fixture
def page(page, signed_in):
    """A signed-in page. Script errors, failed requests to ChitUI, stray texts and nameless buttons fail the test."""
    page.context.add_cookies(signed_in)
    problems = []
    page.expose_function("reportProblem", problems.append)
    page.add_init_script(WATCH)
    page.on("pageerror", lambda error: problems.append(str(error)))
    page.on("response", lambda r: problems.append(f"{r.status} {r.url}") if r.status >= 500 else None)
    page.set_default_timeout(20_000)
    yield page
    if page.url.startswith("http"):
        problems += page.evaluate(NAMELESS)
    assert not problems, problems


@pytest.fixture
def studio(page):
    page.goto("/studio")
    page.wait_for_selector("body[data-ready]")
    return page


@pytest.fixture(scope="session")
def printer():
    from mock_printer import MockPrinter
    mock = MockPrinter().start()
    yield mock
    mock.stop()


@pytest.fixture
def unfinished(server):
    """While this file exists, the pretend generators keep working. So a test can look on, however slow the computer is."""
    file = server[1] / "unfinished"
    file.touch()
    yield file
    file.unlink(missing_ok=True)


@pytest.fixture
def shot():
    SHOTS.mkdir(exist_ok=True)

    def save(page, name):
        page.screenshot(path=SHOTS / f"{name}.png")
    return save


# ── Things to upload ────────────────────────────────────────

@pytest.fixture(scope="session")
def files(tmp_path_factory):
    folder = tmp_path_factory.mktemp("files")
    # A pawn: stands on its own but has an overhanging collar and head.
    parts = [trimesh.creation.cylinder(12, 5), trimesh.creation.cone(9, 30), trimesh.creation.cylinder(8, 3),
             trimesh.creation.icosphere(3, 7.5)]
    for part, z in zip(parts, (2.5, 4.9, 24, 31)):
        part.apply_translation([0, 0, z])
    trimesh.util.concatenate(parts).export(folder / "pawn.stl")

    coin = Image.new("L", (300, 300), 0)
    draw = ImageDraw.Draw(coin)
    draw.ellipse((10, 10, 290, 290), fill=90)
    draw.regular_polygon((150, 150, 110), 5, rotation=0, fill=230)
    coin.filter(ImageFilter.GaussianBlur(4)).save(folder / "coin.png")
    (folder / "broken.stl").write_bytes(b"this is not a model")
    (folder / "broken.png").write_bytes(b"this is not a picture")
    return folder
