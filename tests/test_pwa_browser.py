"""Drive the real PWA in Chromium. Every bug in this file was found here first.

The API-level tests all passed while three genuine defects sat in the browser path, and
none of them were visible from Python:

1. **A resolution never reached the devices.** It was held in a server-side table, so
   every tablet kept showing "needs a human" forever. Fixed by making a resolution an
   *op*.
2. **The resolver never received its own resolution.** `since()` excludes the caller's
   own ops — sound for edits, wrong for an op the *server* authors on their behalf. The
   reviewer's tablet was the one device that never cleared.
3. **The app rendered nothing on a genuine offline reload.** The shell was cached but
   `/schema` was not, and `app.js` cannot build a single control without the field list.
   The app's own "go offline" toggle does not catch this, because the schema is already
   in memory by then — only a real browser reload with the network down does.

That is why these run against a real server in a real browser rather than being asserted
in Python. Marked `browser` and skipped without the `browser` extra, so the default suite
needs no Chromium — but CI installs it, and a *skip* is visible where a vacuous pass is
not.
"""

from __future__ import annotations

import re
import socket
import threading
import time
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api", reason="needs the `browser` extra")

from playwright.sync_api import sync_playwright  # noqa: E402

pytestmark = pytest.mark.browser


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture(scope="module")
def live_server(tmp_path_factory):
    """A real uvicorn server on a background thread, serving the PWA."""
    import uvicorn

    from fieldsync.server import create_app

    tmp = tmp_path_factory.mktemp("pwa")
    port = _free_port()
    app = create_app(tmp / "server.db", tmp / "media")
    cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", access_log=False)
    server = uvicorn.Server(cfg)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and not server.started:
        time.sleep(0.02)
    assert server.started, "the server did not start"
    yield f"http://127.0.0.1:{port}", tmp
    server.should_exit = True
    thread.join(timeout=15)


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except Exception as e:  # pragma: no cover - missing browser binary
            pytest.skip(f"chromium is not installed: {e}")
        yield b
        b.close()


# Console noise that a test *causes* by cutting the network. Filtered by exact cause, not
# by ignoring console errors wholesale — a real app exception must still fail the test, and
# "we stopped looking at the console" is how a JS error hides behind an offline test.
_EXPECTED_OFFLINE_NOISE = (
    "ERR_INTERNET_DISCONNECTED",
    "ERR_FAILED",
    "ERR_NETWORK_CHANGED",
    "Failed to fetch",
)


def _open(browser, url: str, errors: list[str], label: str):
    ctx = browser.new_context()
    pg = ctx.new_page()
    pg.on("pageerror", lambda e: errors.append(f"{label} pageerror: {e}"))

    def on_console(m) -> None:
        if m.type != "error":
            return
        if any(n in m.text for n in _EXPECTED_OFFLINE_NOISE):
            return  # the test pulled the plug; the browser is entitled to say so
        errors.append(f"{label} console.error: {m.text}")

    pg.on("console", on_console)
    pg.goto(url, wait_until="networkidle")
    pg.wait_for_timeout(1500)
    return ctx, pg


def _record_url(base: str, record_id: str) -> str:
    """One record per test. The app reads `?record=` from the URL.

    The server is module-scoped for speed, so without separate records every test's ops
    land in one record and each test's projection contains the previous tests' notes. That
    does not break the app — it broke my assertions, which is worse, because a test that
    fails only when run alongside others reads as a product bug.
    """
    return f"{base}/?record={record_id}"


def _add_note(pg, text: str) -> None:
    pg.fill("#form textarea", text)
    pg.locator("#form button.ghost", has_text="add note").first.click()
    pg.wait_for_timeout(300)


def _pill(pg, pid: str) -> int:
    return int(re.search(r"(\d+)", pg.inner_text(f"#{pid}")).group(1))


def _until(fn, what: str, timeout_ms: int = 15_000, step_ms: int = 150):
    """Poll until ``fn()`` is truthy. Returns its value; raises with ``what`` on timeout.

    Browser tests must wait on *conditions*, never on fixed sleeps. Sync here is async all
    the way down — fetch, then a chain of IndexedDB transactions, then a re-render — so a
    `wait_for_timeout(700)` that passes on an idle laptop fails under a loaded CI runner,
    and the failure looks exactly like a sync bug. Every wait below is a condition.
    """
    deadline = time.monotonic() + timeout_ms / 1000
    last = None
    while time.monotonic() < deadline:
        last = fn()
        if last:
            return last
        time.sleep(step_ms / 1000)
    raise AssertionError(f"timed out after {timeout_ms} ms waiting for {what} (last: {last!r})")


def _sync_until(pg, cond, what: str, rounds: int = 8):
    """Click sync until ``cond(pg)`` holds. Convergence can need more than one round.

    A device pulls what others pushed, so with N devices exchanging, one round is not
    enough for the last one to see the second-to-last one's ops. Looping on the condition
    rather than a fixed count keeps the test honest about *what* it is waiting for.
    """
    for _ in range(rounds):
        if cond(pg):
            return
        pg.click("#sync-now")
        try:
            _until(lambda: cond(pg), what, timeout_ms=4000)
            return
        except AssertionError:
            continue
    raise AssertionError(f"never reached: {what}")


def test_the_app_renders_the_whole_form_with_policy_labels(browser, live_server) -> None:
    url, _ = live_server
    errors: list[str] = []
    ctx, pg = _open(browser, _record_url(url, "REC-form"), errors, "A")
    try:
        from fieldsync.schema import FIELDS_V3

        assert pg.locator("#form label").count() == len(FIELDS_V3)
        # Each field shows its merge policy, and hovering gives the rationale — the
        # decision is visible in the UI, not buried in a doc.
        assert pg.locator("#form .policy").count() == len(FIELDS_V3)
        assert not errors, errors
    finally:
        ctx.close()


def test_edits_queue_offline_and_survive_a_reload(browser, live_server) -> None:
    """Offline edits are on disk, and a reload does not lose them.

    Two reloads, because they check different things. The **offline** reload (browser
    network down) proves the edits are in IndexedDB and still queued — the strong claim.
    Then bringing the network back proves they were the *same* edits, not re-typed ones:
    the outbox drains and the server holds them.

    The app's own `linkUp` switch deliberately does **not** persist across a reload — a
    fresh page load should try the network — so the browser's offline mode is what
    isolates "survived the reload" from "was quietly resent".
    """
    url, _ = live_server
    errors: list[str] = []
    ctx, pg = _open(browser, _record_url(url, "REC-queue"), errors, "A")
    try:
        _until(lambda: pg.evaluate("navigator.serviceWorker.controller !== null"),
               "the service worker to take control")
        pg.click("#toggle-net")
        _add_note(pg, "offline observation one")
        _add_note(pg, "offline observation two")
        _until(lambda: _pill(pg, "p-pending") == 2, "two edits to queue")

        # Reload with the network genuinely down: the edits must still be queued.
        ctx.set_offline(True)
        pg.reload(wait_until="domcontentloaded")
        _until(lambda: "offline observation two" in pg.inner_text("#state"),
               "both offline edits to be restored from IndexedDB")
        assert "offline observation one" in pg.inner_text("#state")
        assert _pill(pg, "p-pending") == 2, "a reload emptied the outbox"

        # Now let them go out. They are the same ops, so nothing duplicates.
        ctx.set_offline(False)
        _sync_until(pg, lambda p: _pill(p, "p-pending") == 0, "the outbox to drain")
        after = pg.inner_text("#state")
        assert after.count("offline observation one") == 1
        assert after.count("offline observation two") == 1
        assert not errors, errors
    finally:
        ctx.close()


def test_the_app_works_on_a_genuine_offline_reload(browser, live_server) -> None:
    """The bug the app's own offline toggle cannot catch.

    With the *browser* offline and the page reloaded from scratch, `/schema` must resolve
    from the service worker's cache. Without it the shell loads and then renders zero
    controls — an inspector opening the app in a canyon gets a blank page, which is the
    single worst outcome for an offline-first app.
    """
    url, _ = live_server
    errors: list[str] = []
    ctx, pg = _open(browser, _record_url(url, "REC-offline"), errors, "A")
    try:
        _until(lambda: pg.evaluate("navigator.serviceWorker.controller !== null"),
               "the service worker to take control and precache")
        _add_note(pg, "captured while online")
        _sync_until(pg, lambda p: _pill(p, "p-pending") == 0, "the note to reach the server")

        ctx.set_offline(True)
        pg.reload(wait_until="domcontentloaded")
        _until(lambda: pg.inner_text("#schema-v") != "" or pg.locator("#form label").count() > 0,
               "the app to finish booting offline")

        assert pg.inner_text("#schema-v") == "schema v3", "the schema was not cached"
        from fieldsync.schema import FIELDS_V3

        assert pg.locator("#form label").count() == len(FIELDS_V3), (
            "the app rendered no form controls with the browser offline"
        )
        assert "captured while online" in pg.inner_text("#state")

        # And capture still works from a cold offline start.
        _add_note(pg, "written while genuinely offline")
        _until(lambda: _pill(pg, "p-pending") == 1, "the offline edit to queue")

        ctx.set_offline(False)
        _sync_until(pg, lambda p: _pill(p, "p-pending") == 0, "the outbox to drain")
        assert "written while genuinely offline" in pg.inner_text("#state")
    finally:
        ctx.close()


def test_a_second_sync_duplicates_nothing(browser, live_server) -> None:
    """Content addressing, end to end through the browser's own hashing."""
    url, _ = live_server
    errors: list[str] = []
    ctx, pg = _open(browser, _record_url(url, "REC-dedupe"), errors, "A")
    try:
        _add_note(pg, "exactly once please")
        _sync_until(pg, lambda p: _pill(p, "p-pending") == 0, "the note to sync")
        for _ in range(3):
            pg.click("#sync-now")
            pg.wait_for_timeout(400)
        occurrences = pg.inner_text("#state").count("exactly once please")
        assert occurrences == 1, f"the note appears {occurrences} times after repeated syncs"
        assert not errors, errors
    finally:
        ctx.close()


def test_two_devices_converge_and_a_resolution_reaches_both(browser, live_server) -> None:
    """The whole conflict lifecycle, in two real browser profiles.

    Two separate contexts are two separate devices — separate IndexedDB, separate device
    ids, separate clocks. Both halves of the resolution bug are pinned here: the *other*
    device must clear, and so must the *resolving* device.
    """
    url, _ = live_server
    errors: list[str] = []
    ctx_a, a = _open(browser, _record_url(url, "REC-conflict"), errors, "A")
    ctx_b, b = _open(browser, _record_url(url, "REC-conflict"), errors, "B")
    try:
        for pg, note, status in ((a, "A saw spalling", "fail"), (b, "B saw sealed joints", "pass")):
            pg.click("#toggle-net")
            _add_note(pg, note)
            pg.select_option("#form select", status)
            _until(lambda p=pg: _pill(p, "p-pending") == 2, "both offline edits to queue")

        for pg in (a, b):
            pg.click("#toggle-net")
        # Converge: each device must end up holding BOTH devices' notes, which takes more
        # than one round because a device only pulls what was already pushed.
        for pg in (a, b):
            _sync_until(pg, lambda p: _pill(p, "p-pending") == 0, "the outbox to drain")
        for pg in (a, b):
            _sync_until(
                pg,
                lambda p: "A saw spalling" in p.inner_text("#state")
                and "B saw sealed joints" in p.inner_text("#state"),
                "both notes to be present on this device",
            )

        # Both notes survived on both devices — append kept them.
        for pg in (a, b):
            st = pg.inner_text("#state")
            assert "A saw spalling" in st and "B saw sealed joints" in st

        # The disagreement reached a human on both devices, rather than being settled.
        assert _pill(a, "p-conf") == 1, "the conflict was not surfaced on A"
        assert _pill(b, "p-conf") == 1, "the conflict was not surfaced on B"
        assert a.locator("#conflicts-panel").is_visible()

        # A resolves it in the UI.
        a.locator("#conflicts button", has_text="keep").first.click()
        _until(lambda: _pill(a, "p-conf") == 0,
               "the RESOLVING device to clear its own conflict — if this times out it did "
               "not receive its own resolution, because the pull filter hid it")
        _sync_until(b, lambda p: _pill(p, "p-conf") == 0,
                    "the other device to learn about the resolution")

        a_status = re.search(r'"status": "(\w+)"', a.inner_text("#state")).group(1)
        b_status = re.search(r'"status": "(\w+)"', b.inner_text("#state")).group(1)
        assert a_status == b_status, f"devices disagree after resolution: {a_status} vs {b_status}"
        assert not errors, errors
    finally:
        ctx_a.close()
        ctx_b.close()


def test_the_service_worker_never_caches_sync_responses(browser, live_server) -> None:
    """A stale `/sync` or `/record` answer would be worse than an error.

    Checked structurally against the shipped `sw.js` rather than by trying to observe a
    cache miss, because "it happened not to be cached this time" is not the same as "it
    cannot be cached".
    """
    sw = (Path(__file__).resolve().parents[1] / "pwa" / "sw.js").read_text()
    m = re.search(r"const PRECACHE = \[(.*?)\]", sw, re.S)
    assert m, "sw.js no longer declares PRECACHE — this test is stale"
    precached = set(re.findall(r"'([^']+)'", m.group(1)))
    forbidden = {"/sync", "/pull", "/record", "/upload", "/conflicts", "/resolve", "/stats"}
    assert not (precached & forbidden), f"a sync endpoint is precached: {precached & forbidden}"
    # And the fetch handler must only ever respondWith for the shell or /schema.
    assert "'/schema'" in sw
    assert "SHELL.includes(url.pathname)" in sw


def test_a_background_sync_does_not_wipe_a_half_typed_note(browser, live_server) -> None:
    """Typing while another device's ops arrive must not lose the text.

    `render()` rebuilds the form with `replaceChildren`, which destroys the live inputs. So
    a sync landing mid-sentence — routine, since sync fires on reconnect and on a timer —
    would wipe a half-written note. Data loss in the field, caused by a UI decision rather
    than by the sync protocol, which makes it exactly the kind this project is about.

    It also surfaced as a genuinely confusing test failure first: the rebuild detached the
    button Playwright was about to click, so an edit silently did not register. A real
    inspector would have called that "the app ate my note".
    """
    url, _ = live_server
    errors: list[str] = []
    ctx_a, a = _open(browser, _record_url(url, "REC-draft"), errors, "A")
    ctx_b, b = _open(browser, _record_url(url, "REC-draft"), errors, "B")
    try:
        # B commits something, so A's next sync genuinely receives an op and re-renders.
        _add_note(b, "from the other tablet")
        _sync_until(b, lambda p: _pill(p, "p-pending") == 0, "B's note to reach the server")

        # A starts typing and does NOT commit.
        a.fill("#form textarea", "half-written observation, still typing")
        a.click("#sync-now")
        _until(lambda: "from the other tablet" in a.inner_text("#state"),
               "A to receive B's note (which triggers the re-render)")

        assert a.input_value("#form textarea") == "half-written observation, still typing", (
            "a background sync wiped the inspector's half-typed note"
        )
        # And it can still be committed afterwards.
        a.locator("#form button.ghost", has_text="add note").first.click()
        _until(lambda: "half-written observation" in a.inner_text("#state"),
               "the preserved draft to commit")
        assert not errors, errors
    finally:
        ctx_a.close()
        ctx_b.close()
