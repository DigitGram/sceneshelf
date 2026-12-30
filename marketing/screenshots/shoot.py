"""Photograph the demo setup (run_demo.sh) in a headless Firefox, light and dark.

    python3 marketing/screenshots/shoot.py [page ...]        writes docs/screenshots/<page>-<theme>.webp

Needs geckodriver, Firefox and Pillow; nothing opens on the desktop.
"""

import base64
import io
import json
import subprocess
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PIL import Image

SITE = "http://127.0.0.1:7986"
PORTS = {"light": 4456, "dark": 4457}
OUT = Path(__file__).resolve().parents[2] / "docs" / "screenshots"
ELEMENT = "element-6066-11e4-a52e-4f735466cecf"
DAMAGED = "SELECT-DAMAGED"
PAGES = {  # name: (address, width, height)
    "library": ("/library?view=covers", 1360, 850),
    "release": (DAMAGED, 1360, 850),
    "missing": ("/missing/1", 1360, 850),
    "sorting": ("/sorting", 1360, 850),
    "predb": ("/predb", 1360, 850),
}


def call(port: int, method: str, path: str, body: dict | None = None):
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method, headers={"Content-Type": "application/json"},
                                     data=json.dumps(body or {}).encode() if method == "POST" else None)
    with urllib.request.urlopen(request, timeout=90) as answer:
        return json.load(answer)["value"]


class Browser:
    def __init__(self, theme: str):
        prefs = {"layout.css.devPixelsPerPx": "1.5", "ui.systemUsesDarkTheme": int(theme == "dark"),
                 "layout.css.prefers-color-scheme.content-override": 0 if theme == "dark" else 1,
                 "ui.useOverlayScrollbars": 1, "intl.accept_languages": "en"}
        self.port = PORTS[theme]
        self.id = call(self.port, "POST", "/session", {"capabilities": {"alwaysMatch": {"moz:firefoxOptions": {
            "args": ["-headless"], "prefs": prefs}}}})["sessionId"]

    def __call__(self, method: str, path: str, body: dict | None = None):
        return call(self.port, method, f"/session/{self.id}{path}", body)

    def go(self, address: str) -> None:
        self("POST", "/url", {"url": SITE + address})

    def js(self, script: str):
        return self("POST", "/execute/sync", {"script": script, "args": []})

    def login(self) -> None:
        self.go("/login")
        for name, text in (("username", "demo"), ("password", "demo-password-123\ue007")):
            found = self("POST", "/element", {"using": "css selector", "value": f"input[name={name}]"})
            self("POST", f"/element/{found[ELEMENT]}/value", {"text": text})
        time.sleep(1.5)

    def shoot(self, name: str, theme: str) -> None:
        address, width, height = PAGES[name]
        if address == DAMAGED:
            self.go("/library?status=attention")
            address = self.js("return [...document.querySelectorAll('a[href*=\"/release/\"]')].map(a => a.getAttribute('href'))[0]")
        # The window is larger than the page by Firefox's own frame: ask for the page size.
        self("POST", "/window/rect", {"width": width, "height": height})
        self.go(address)
        inner = self.js("return [innerWidth, innerHeight]")
        self("POST", "/window/rect", {"width": 2 * width - inner[0], "height": 2 * height - inner[1]})
        time.sleep(1.2)
        self.js("document.querySelectorAll('.flash').forEach(e => e.remove())")
        image = Image.open(io.BytesIO(base64.b64decode(self("GET", "/screenshot")))).convert("RGB")
        OUT.mkdir(parents=True, exist_ok=True)
        path = OUT / f"{name}-{theme}.webp"
        image.save(path, quality=86, method=6)
        print(path.name, image.size, f"{path.stat().st_size // 1024} KB")


def stop(driver: subprocess.Popen) -> None:
    try:
        driver.terminate()
    except PermissionError:  # Ubuntu's snap: only systemd may end it, by the scope it runs in
        scope = Path(f"/proc/{driver.pid}/cgroup").read_text().strip().rsplit("/", 1)[-1]
        if "geckodriver" in scope:
            subprocess.run(["systemctl", "--user", "stop", scope], check=True)
    driver.wait(10)


def shoot_all(theme: str) -> None:
    quiet = subprocess.DEVNULL
    driver = subprocess.Popen(["geckodriver", "--port", str(PORTS[theme])], stdout=quiet, stderr=quiet)
    try:
        time.sleep(4)
        browser = Browser(theme)
        try:
            browser.login()
            for name in sys.argv[1:] or PAGES:
                browser.shoot(name, theme)
        finally:
            browser("DELETE", "")
    finally:
        stop(driver)


with ThreadPoolExecutor() as pool:
    list(pool.map(shoot_all, PORTS))
