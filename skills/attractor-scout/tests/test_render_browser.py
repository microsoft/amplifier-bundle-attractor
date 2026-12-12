"""Synthetic report regression tests, including execution in a real browser.

Browser checks use an installed Chrome and optional websockets package directly
through CDP: no browser download, real sessions, HTTP server, or external fetches.
Without those optional tools only the browser checks skip; the HTML/JSON checks
still run. Run with ``pytest -rs`` to see any missing browser evidence explicitly.
"""

from __future__ import annotations

import base64
import json
import shutil
import subprocess
import time
import urllib.request
from html.parser import HTMLParser

import pytest
from attractor_scout import render

PINNED = "2020-01-01T00:00:00+00:00"
PAYLOADS = (
    '<img src="data:,invalid" onerror="window.__scoutSentinel=1">',
    "</script><script>window.__scoutSentinel=2</script>",
    '</ScRiPt><svg onload="window.__scoutSentinel=3"></svg>',
    "<!--<script></script><script>window.__scoutSentinel=4</script>",
    """'");window.__scoutSentinel=5;//" data-extra="&quot;\\ < > & café \u2028\u2029""",
)


def _unit(uid="plain-unit", **overrides):
    unit = {
        "unit_id": uid,
        "name": "Synthetic cycle",
        "gist": "Review, check, and retry",
        "verdict": "OPPORTUNITY(unproven)",
        "failed_subtest": None,
        "remediation": None,
        "n_sessions": 3,
        "n_members": 3,
        "leverage": 2.5,
        "score": 7.5,
        "author": "human",
        "fit_detail": {"cycle": True, "gate": False},
        "recovery": "UNKNOWN",
        "confidence": "unproven",
        "trajectory": "escalating",
        "rung": "B",
        "provisional": True,
    }
    return unit | overrides


def _ranked(unit, *, honest_no=None):
    return {
        "opportunities": [unit],
        "honest_no": honest_no or [],
        "summary": {"n_opportunities": 1, "n_honest_no": len(honest_no or []), "n_waste": 0},
    }


class _ReportParser(HTMLParser):
    def __init__(self, document):
        super().__init__(convert_charrefs=True)
        self.tags = []
        self.script = ""
        self.in_script = False
        self.feed(document)

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))
        if tag == "script":
            self.in_script = True

    def handle_endtag(self, tag):
        if tag == "script":
            self.in_script = False

    def handle_data(self, data):
        if self.in_script:
            self.script += data


@pytest.mark.parametrize("payload", PAYLOADS)
def test_report_embeds_script_safe_json_and_attribute_only_ids(payload):
    unit = _unit(payload, name=payload, gist=payload, remediation=payload)
    document = render.render_html(_ranked(unit), generated_at=PINNED)
    parsed = _ReportParser(document)
    assert document == render.render_html(_ranked(unit), generated_at=PINNED)
    assert sum(tag == "script" for tag, _ in parsed.tags) == 1
    assert not any(key.startswith("on") for _, attrs in parsed.tags for key in attrs)
    assert not any(tag in {"img", "svg"} for tag, _ in parsed.tags)
    ids = [attrs["data-unit-id"] for _, attrs in parsed.tags if "data-unit-id" in attrs]
    assert ids == [payload, payload], "card and ranked row must round-trip the same opaque ID"
    data = parsed.script.split("var DATA = ", 1)[1].split(";\n", 1)[0]
    assert "<" not in data
    assert json.loads(data)["units"][payload]["gist"] == payload


class _CDP:
    def __init__(self, socket):
        self.socket = socket
        self.counter = 0
        self.events = []

    def call(self, method, **params):
        self.counter += 1
        self.socket.send(json.dumps({"id": self.counter, "method": method, "params": params}))
        while True:
            reply = json.loads(self.socket.recv(timeout=10))
            if reply.get("id") == self.counter:
                assert "error" not in reply, reply
                return reply.get("result", {})
            self.events.append(reply)

    def evaluate(self, expression):
        result = self.call("Runtime.evaluate", expression=expression, returnByValue=True, awaitPromise=True)
        assert "exceptionDetails" not in result, result
        return result["result"].get("value")

    def navigate(self, path):
        self.events.clear()
        self.call("Page.navigate", url=path.as_uri())
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if self.evaluate(
                f"location.href === {json.dumps(path.as_uri())} && "
                "document.readyState === 'complete' && !!document.getElementById('modal')"
            ):
                return
            time.sleep(0.02)
        pytest.fail("report did not finish loading")

    def click(self, selector):
        selector = json.dumps(selector)
        point = self.evaluate(
            f"(() => {{ const el = document.querySelector({selector});"
            "el.scrollIntoView({block:'center'}); const r = el.getBoundingClientRect();"
            "return {x:r.x+r.width/2, y:r.y+r.height/2}; })()"
        )
        self.call("Input.dispatchMouseEvent", type="mousePressed", button="left", clickCount=1, **point)
        self.call("Input.dispatchMouseEvent", type="mouseReleased", button="left", clickCount=1, **point)

    def screenshot(self, path):
        image = self.call("Page.captureScreenshot", format="png")
        path.write_bytes(base64.b64decode(image["data"]))

    def assert_inert(self):
        # Give asynchronous SVG/image handlers a chance to fire on a broken renderer.
        self.evaluate("new Promise(resolve => setTimeout(resolve, 100))")
        assert self.evaluate("typeof window.__scoutSentinel") == "undefined"
        assert self.evaluate("document.querySelectorAll('img, svg, iframe, object, embed').length") == 0
        assert self.evaluate("document.scripts.length") == 1
        assert not [event for event in self.events if event.get("method") == "Runtime.exceptionThrown"]
        requests = [
            event["params"]["request"]["url"]
            for event in self.events
            if event.get("method") == "Network.requestWillBeSent"
        ]
        assert all(url.startswith(("file:", "data:")) for url in requests), requests


@pytest.fixture(scope="module")
def browser(tmp_path_factory):
    chrome = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chromium-browser")
    if not chrome:
        pytest.skip("browser execution requires an installed Chrome/Chromium")
    websocket = pytest.importorskip("websockets.sync.client", reason="direct CDP requires optional websockets")
    profile = tmp_path_factory.mktemp("chrome")
    # A fresh profile, loopback-only CDP, and no online services. Report resources
    # are additionally blocked at the page network boundary before navigation.
    with (profile / "chrome.log").open("w") as log:
        process = subprocess.Popen(
            [
                chrome,
                "--headless=new",
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-background-networking",
                "--disable-component-update",
                "--disable-default-apps",
                "--disable-sync",
                "--no-first-run",
                "--no-proxy-server",
                "--metrics-recording-only",
                "--safebrowsing-disable-auto-update",
                "--host-resolver-rules=MAP * ~NOTFOUND",
                "--remote-debugging-address=127.0.0.1",
                "--remote-debugging-port=0",
                f"--user-data-dir={profile}",
                "about:blank",
            ],
            stdout=log,
            stderr=log,
        )
        try:
            port_file = profile / "DevToolsActivePort"
            deadline = time.monotonic() + 15
            while not port_file.exists():
                assert process.poll() is None, (profile / "chrome.log").read_text()
                assert time.monotonic() < deadline, "Chrome did not expose its CDP port"
                time.sleep(0.05)
            port = int(port_file.read_text().splitlines()[0])
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(f"http://127.0.0.1:{port}/json/list", timeout=5) as response:
                targets = json.load(response)
            target = next(target for target in targets if target["type"] == "page")
            with websocket.connect(target["webSocketDebuggerUrl"], max_size=10_000_000) as socket:
                client = _CDP(socket)
                client.call("Page.enable")
                client.call("Runtime.enable")
                client.call("Network.enable")
                client.call("Network.setBlockedURLs", urls=["http:*", "https:*", "ws:*", "wss:*", "ftp:*"])
                client.call(
                    "Emulation.setDeviceMetricsOverride", width=1280, height=960, deviceScaleFactor=1, mobile=False
                )
                yield client
        finally:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)


def _modal(browser):
    return browser.evaluate(
        "(() => { const b = document.getElementById('modal-body'); const kv = b.querySelector('.kv');"
        "return {open:document.getElementById('modal').classList.contains('open'),"
        "title:b.querySelector('h3')?.textContent, text:b.textContent,"
        "values:kv ? Array.from(kv.children, e => e.textContent) : [],"
        "verdict:b.querySelector('.badge')?.textContent, badge:b.querySelector('.badge')?.className,"
        "gist:b.querySelector('p.note')?.textContent, remediation:b.querySelector('.rem')?.textContent ?? null}; })()"
    )


@pytest.mark.parametrize("payload", PAYLOADS)
def test_browser_treats_all_modal_fields_and_ids_as_literal_text(browser, tmp_path, payload):
    fields = (
        "name",
        "gist",
        "verdict",
        "failed_subtest",
        "remediation",
        "n_sessions",
        "n_members",
        "leverage",
        "score",
        "author",
        "recovery",
        "confidence",
        "trajectory",
        "rung",
    )
    unit = _unit(payload, **dict.fromkeys(fields, payload), fit_detail={"cycle": payload, "gate": payload})
    path = render.write_report(_ranked(unit), tmp_path / "report.html", generated_at=PINNED)
    browser.navigate(path)
    browser.assert_inert()
    assert browser.evaluate("document.querySelector('.card').dataset.unitId") == payload
    assert browser.evaluate("document.querySelector('.row').dataset.unitId") == payload
    # Click nested content, not just the card's outer box.
    for selector in (".card h3", ".row td"):
        browser.click(selector)
        modal = _modal(browser)
        assert modal["open"]
        assert modal["title"] == modal["gist"] == modal["verdict"] == modal["remediation"] == payload
        pairs = dict(zip(modal["values"][::2], modal["values"][1::2]))
        for label in (
            "verdict",
            "failed sub-test",
            "distinct sessions",
            "leverage",
            "score",
            "author",
            "4a cycle",
            "4b gate",
            "trajectory",
            "rung",
        ):
            assert pairs[label] == payload
        assert pairs["4c recovery"] == f"{payload} (confidence: {payload})"
        assert f"{payload} member session(s), keyed on full session ids." in modal["text"]
        browser.assert_inert()
        browser.screenshot(tmp_path / ("card-modal.png" if selector.startswith(".card") else "row-modal.png"))
        browser.click(".close")
        assert not _modal(browser)["open"]


def test_browser_preserves_normal_report_interactions_and_styles(browser, tmp_path):
    high = _unit("high-score", name="High score", score=90, leverage=9)
    low = _unit("quoted \"unit\" & 'id'", name="Low score", score=10, leverage=1)
    no = _unit(
        "honest-no",
        name="Synthetic honest NO",
        verdict="HONEST-NO",
        failed_subtest="4b",
        remediation="Add a machine-checkable gate",
        provisional=False,
        recovery="PASS",
        confidence="observed",
    )
    ranked = _ranked(high, honest_no=[no])
    ranked["opportunities"].append(low)
    ranked["summary"]["n_opportunities"] = 2
    browser.navigate(render.write_report(ranked, tmp_path / "report.html", generated_at=PINNED))
    assert browser.evaluate("Array.from(document.querySelectorAll('.card h3'), e=>e.textContent)") == [
        "Low score",
        "High score",
    ]
    assert browser.evaluate("Array.from(document.querySelectorAll('.row td:first-child'), e=>e.textContent)") == [
        "High score",
        "Low score",
        "Synthetic honest NO",
    ]
    assert browser.evaluate("getComputedStyle(document.querySelector('.card')).cursor") == "pointer"
    assert browser.evaluate("getComputedStyle(document.getElementById('modal')).display") == "none"
    browser.click(".card h3")
    modal = _modal(browser)
    assert modal["open"] and modal["title"] == "Low score"
    assert modal["verdict"] == "OPPORTUNITY(unproven)"
    assert modal["badge"] == "badge verdict-unproven"
    pairs = dict(zip(modal["values"][::2], modal["values"][1::2]))
    assert pairs == {
        "verdict": "OPPORTUNITY(unproven)",
        "distinct sessions": "3",
        "leverage": "1",
        "score": "10",
        "author": "human",
        "4a cycle": "true",
        "4b gate": "false",
        "4c recovery": "UNKNOWN (confidence: unproven)",
        "trajectory": "escalating",
        "rung": "B",
        "frequency": "provisional (n in {2,3})",
    }
    assert modal["remediation"] is None
    assert browser.evaluate("getComputedStyle(document.getElementById('modal')).display") == "flex"
    browser.screenshot(tmp_path / "normal-modal.png")
    browser.click("#modal-body h3")
    assert _modal(browser)["open"], "clicking modal contents must not close it"
    browser.call("Input.dispatchKeyEvent", type="keyDown", key="Escape", code="Escape", windowsVirtualKeyCode=27)
    browser.call("Input.dispatchKeyEvent", type="keyUp", key="Escape", code="Escape", windowsVirtualKeyCode=27)
    assert not _modal(browser)["open"]
    browser.click(".row td")
    assert _modal(browser)["title"] == "High score"
    browser.call("Input.dispatchMouseEvent", type="mousePressed", x=5, y=5, button="left", clickCount=1)
    browser.call("Input.dispatchMouseEvent", type="mouseReleased", x=5, y=5, button="left", clickCount=1)
    assert not _modal(browser)["open"], "backdrop click must close"
    browser.click("tr[data-unit-id='honest-no'] td")
    modal = _modal(browser)
    assert modal["open"] and modal["title"] == "Synthetic honest NO"
    assert modal["badge"] == "badge verdict-no"
    assert modal["remediation"] == "Add a machine-checkable gate"
    assert "confirmed" in modal["values"]
    browser.screenshot(tmp_path / "honest-no-modal.png")
    browser.click(".close")
    assert not _modal(browser)["open"]
    browser.assert_inert()
