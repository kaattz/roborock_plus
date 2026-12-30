"""Offline Chromium regression for cached proxies, pinned pixels and stale replies.

Run with system Python and Playwright. The HTTP control needs the real browser
cache, which Playwright's route interception would disable.
"""
from __future__ import annotations

import base64
import http.server
from io import BytesIO
import os
import threading

from PIL import Image
from playwright.sync_api import Page, sync_playwright

from browser_zones_preview import (
    COMPONENT, FIXTURE, calibration, check_layers, mount, screen_point,
)


def png(width: int, color: str) -> bytes:
    output = BytesIO()
    Image.new("RGB", (width, 600), color).save(output, format="PNG")
    return output.getvalue()


def cached_proxy(page: Page, fresh: bytes) -> None:
    # Prime Chromium's image cache, then change server bytes at the same URL.
    assert page.evaluate("""async () => {
        async function load() {
            const img = new Image();
            img.src = '/mock/image.png';
            document.body.append(img);
            await img.decode();
            return img;
        }
        const first = await load();
        await fetch('/mock/advance');
        window.cached = await load();
        return [first.naturalWidth, cached.naturalWidth];
    }""") == [800, 800]
    mount(page, "draft")
    url = "data:image/png;base64," + base64.b64encode(fresh).decode("ascii")
    page.evaluate("""async url => {
        editor._hass.states[editor._imageEntityId].attributes.entity_picture = '/mock/image.png';
        const next = structuredClone(editor._context);
        next.door_sweep.image_data_url = url;
        next.door_sweep.parked_candidate.id = 'fresh';
        next.door_sweep.preview_revision = 'fresh-review';
        editor._hass.callWS = async () => ({response:{[editor._vacuumEntityId]:next}});
        window.previous = find('#map-image');
        window.oldGeneration = editor._contextGeneration;
        await editor._loadContext();
        editor._alignmentChecked = true;
    }""", url)
    page.wait_for_function("editor._hasLoadedSnapshot() && find('#map-image').naturalWidth === 1000")
    assert page.locator("#map-image").get_attribute("src") == url
    assert page.evaluate("""() => {
        const img = find('#map-image');
        const ctx = document.createElement('canvas').getContext('2d');
        ctx.drawImage(img, 0, 0);
        return Array.from(ctx.getImageData(0,0,1,1).data);
    }""") == [0, 0, 255, 255]
    # Even identical pixels from an earlier read cannot authorize a new review.
    assert page.evaluate("""() => {
        const current = find('#map-image');
        const results = [editor._canConfirmDoorSweep()];
        editor._loadedImageUrl = null;
        for (const [node, generation] of [
            [cached, editor._contextGeneration], [previous, oldGeneration],
            [current, oldGeneration], [current, editor._contextGeneration]
        ]) {
            editor._handleImageLoad({currentTarget:node}, generation);
            results.push(editor._canConfirmDoorSweep());
        }
        return results;
    }""") == [True, False, False, False, True]


def settings_reload(page: Page) -> None:
    """Dimensions are edited in integration options, then explicitly reread here."""
    mount(page, "missing")
    assert page.locator("#door-size-details").evaluate("el => el.open")
    assert not page.locator("#select-door-direction").is_visible()
    assert not page.locator("#confirm-door-sweep").is_visible()
    assert not page.locator("#door-technical-details").evaluate("el => el.open")
    assert page.locator(".settings-link").first.get_attribute("href") == (
        "/config/integrations/integration/roborock_plus"
    )
    # A real selected-state push before toggle delivery must retain each disclosure.
    assert page.evaluate("""() => {
        const ids = ['door-size-details','door-measurement-help','door-technical-details','door-offset-details'];
        const section = i => find('#' + ids[i]);
        let sequence = 0;
        const update = () => {
            const image = editor._hass.states[editor._imageEntityId];
            image.state = String(++sequence);
            editor.hass = {...editor._hass};
        };
        section(1).querySelector('summary').click();
        update();
        if (!section(1).open || section(2).open) return false;
        for (const open of [true, false]) {
            ids.forEach((_, i) => section(i).open = open);
            for (let i=0; i<3; i++) update();
            if (!ids.every((_, i) => section(i).open === open)) return false;
        }
        return true;
    }""")
    mount(page, "draft")
    page.locator("#door-size-details > summary").click()
    assert "单扇长度 80 mm" in page.locator("#door-size-details").inner_text()
    page.evaluate("""() => {
        const updated = structuredClone(editor._context);
        const params = updated.door_sweep.parameters;
        delete params.door_leaf_width_mm;
        Object.assign(params, {door_type:'lift_up',door_panel_height_mm:120,safety_margin_mm:50});
        editor._hass.callWS = req => new Promise(resolve => {
            window.request = req;
            window.finish = () => resolve({response:{[editor._vacuumEntityId]:updated}});
        });
    }""")
    page.locator("#load-context").click()
    assert page.evaluate("""request.service === 'get_safe_zone_editor_context' &&
        request.target.entity_id === editor._vacuumEntityId &&
        !editor._canPlaceDoor() && !editor._canConfirmDoorSweep()""")
    assert page.locator("#save-zone").is_disabled() and page.locator("#clear-zone").is_disabled()
    page.evaluate("finish()")
    page.wait_for_function("editor._canPlaceDoor()")
    sizes = page.locator("#door-size-details").inner_text()
    assert "顶铰链到最远边长度 120 mm" in sizes and "单扇长度" not in sizes
    assert "余量 50 mm" in sizes
    assert not page.evaluate("editor._physicalChecked || editor._canConfirmDoorSweep()")


def guided_preview(page: Page) -> None:
    mount(page, "draft")
    page.evaluate("""() => {
        const sample = structuredClone(editor._context.door_sweep);
        const read = editor._hass.callWS;
        editor._hass.callWS = async msg => {
            if (msg.service !== 'preview_door_sweep') return read(msg);
            const {heading_deg, lateral_offset_mm} = window.preview = msg.service_data;
            sample.placement = {heading_deg, lateral_offset_mm};
            sample.preview_revision = 'review-b';
            return {response:{[editor._vacuumEntityId]:{door_sweep:sample}}};
        };
        window.writes = [];
        editor._hass.callService = async (...args) => writes.push(args);
    }""")
    original = page.locator("#editor-svg").bounding_box()["width"]
    page.locator("#select-door-direction").click()
    assert "点击柜门外" in page.locator("#door-map-hint").inner_text()
    page.locator(".editor").scroll_into_view_if_needed()
    page.mouse.click(*screen_point(page, 500, 365))
    assert "方向已标出" in page.locator("#door-map-hint").inner_text()
    assert page.locator("#editor-svg").bounding_box()["width"] > original * 2
    assert float(page.locator('[data-layer="placement-arrow"]').get_attribute("y2")) > 300
    assert page.locator("#preview-door-sweep").is_disabled()
    assert not page.locator("#confirm-door-sweep").is_visible()
    page.locator("#alignment-checked").check()
    page.locator("#preview-door-sweep").click()
    page.locator("#physical-checked").wait_for()
    assert page.evaluate("preview.alignment_confirmed && Math.abs(preview.heading_deg - 270) < 3")
    assert page.get_by_text("位置可能滞后", exact=False).is_visible()
    assert "不超过 90°" in page.locator("#physical-checked").locator("..").inner_text()
    assert page.locator("#confirm-door-sweep").is_disabled()
    check_layers(page)
    assert page.locator("#door-sweep-hatch").count() == 1
    assert page.locator('[data-layer="door-footprint"]').evaluate("""el =>
        el.getAttribute('fill') === 'url(#door-sweep-hatch)' &&
        Math.abs(parseFloat(getComputedStyle(el).strokeWidth) * editor._doorMapView().zoom - 3) < .01""")
    page.locator("#toggle-door-map-focus").click()
    assert abs(page.locator("#editor-svg").bounding_box()["width"] - original) < 1
    page.locator("#physical-checked").check()
    page.locator("#confirm-door-sweep").click()
    page.wait_for_function("writes.length === 1 && !editor._loadingContext")
    domain, service, data = page.evaluate("writes[0]")
    assert (domain, service) == ("roborock_plus", "confirm_door_sweep")
    assert data["candidate_id"] == "candidate" and data["preview_revision"] == "review-b"
    assert data["physical_checked"] is True and not page.evaluate("editor._physicalChecked")


def late_zone_save(page: Page) -> None:
    mount(page, "unavailable")
    assert page.locator("#select-door-direction").is_disabled()
    assert page.get_by_text("离基站过远", exact=False).is_visible()
    assert page.locator("#reload-parked-position").is_visible()
    assert page.locator(".editor-card .map-legend").is_visible()
    assert not page.locator("#toggle-door-map-focus, #door-map-hint").count()

    def drag():
        page.locator(".editor").scroll_into_view_if_needed()
        page.mouse.move(*screen_point(page, 460, 270))
        page.mouse.down()
        page.mouse.move(*screen_point(page, 540, 330), steps=6)
        page.mouse.up()

    drag()
    assert not page.evaluate("editor._draftRect")
    tools = page.locator("#legacy-zone-tools > summary")
    tools.click()
    page.wait_for_function("editor._canEditLegacyZone()")
    assert page.locator('[data-layer="saved-zone"]').is_visible()
    tools.click()
    page.wait_for_function("!editor._legacyZoneExpanded")
    assert page.evaluate("editor._context.safe_zone.min_x") == 460
    tools.click()
    page.wait_for_function("editor._canEditLegacyZone()")
    drag()
    assert page.locator("#save-zone").is_enabled()
    page.evaluate("""() => {
        window.writes = [];
        window.reads = [];
        editor._hass.callService = (...args) => new Promise(resolve => {
            writes.push(args);
            window.finish = resolve;
        });
        editor._hass.callWS = async msg => { reads.push(msg); throw Error('unexpected reload'); };
    }""")
    page.locator("#save-zone").click()
    domain, service, data = page.evaluate("writes[0]")
    assert (domain, service) == ("roborock_plus", "set_safe_zone")
    assert data["entity_id"] == page.evaluate("editor._vacuumEntityId")
    for key, expected in {"min_x": 460, "max_x": 540, "min_y": -330, "max_y": -270}.items():
        assert abs(data[key] - expected) <= 2, data
    page.evaluate("window.oldImage = find('#map-image'); window.oldGeneration = editor._contextGeneration")
    page.locator("#image-select").select_option("image.other")
    page.wait_for_function("find('#map-image').naturalWidth === 800")
    page.evaluate("""async () => {
        finish();
        await Promise.resolve();
        editor._handleImageLoad({currentTarget:oldImage}, oldGeneration);
    }""")
    drag()
    assert page.locator("#save-zone").is_disabled() and page.locator("#clear-zone").is_disabled()
    assert not page.locator('[data-layer="saved-zone"]').count()
    assert page.evaluate("""async () => {
        await editor._saveDraft();
        await editor._clearZone();
        return !editor._draftRect && !editor._error && !reads.length && writes.length === 1;
    }""")


def main() -> None:
    old, fresh = png(800, "red"), png(1000, "blue")
    state = {"advanced": False, "requests": 0}

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            if self.path == "/mock":
                body, mime = b'<!doctype html><body style="margin:0">', "text/html"
            elif self.path == "/mock/advance":
                state["advanced"] = True
                body, mime = b"ok", "text/plain"
            elif self.path == "/mock/image.png":
                state["requests"] += 1
                body, mime = (fresh if state["advanced"] else old), "image/png"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Security-Policy", "default-src 'none'; connect-src 'self'; "
                             "img-src 'self' data:; script-src 'unsafe-inline'; style-src 'unsafe-inline'")
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(
                    channel="chrome", executable_path=os.environ.get("CHROME_PATH") or None,
                    args=["--disable-background-networking", "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"],
                )
                page = browser.new_page(viewport={"width": 1440, "height": 900}, has_touch=True)
                page.set_default_timeout(12000)
                errors = []
                page.on("pageerror", lambda err: errors.append(str(err)))
                page.goto(f"http://127.0.0.1:{server.server_port}/mock")
                page.add_script_tag(path=COMPONENT)
                page.evaluate(FIXTURE)
                cached_proxy(page, fresh)
                assert state == {"advanced": True, "requests": 1}, state
                settings_reload(page)
                calibration(page)
                guided_preview(page)
                late_zone_save(page)
                assert not errors, errors
                browser.close()
        finally:
            server.shutdown()
    print("PASS: HTTP proxy cache, snapshot identity, guided preview, settings reload, stale zone save")


if __name__ == "__main__":
    main()
