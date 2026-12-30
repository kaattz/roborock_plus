"""Run with system Python, Playwright and Chrome. All network traffic is intercepted."""
from pathlib import Path

from playwright.sync_api import Page, sync_playwright

COMPONENT = (
    Path(__file__).resolve().parents[1]
    / "custom_components/roborock_plus/frontend/roborock-plus-safe-zone-editor-v2.js"
)
MOCK = "http://127.0.0.1:8765/mock"

FIXTURE = """
() => {
  const image = (width, color) => {
    const canvas = document.createElement('canvas');
    canvas.width = width;
    canvas.height = 600;
    const ctx = canvas.getContext('2d');
    ctx.fillStyle = color;
    ctx.fillRect(0, 0, width, canvas.height);
    return canvas.toDataURL();
  };
  const url = image(1000, '#354651'), proxy = image(800, '#8a3434');
  const vacuum = 'vacuum.' + 'long_robot_id_'.repeat(4);
  const map = 'image.' + 'long_map_id_'.repeat(5);
  window.calls = [];
  window.mount = async (mode, x = 500) => {
    const confirmed = mode === 'saved';
    const y = -300;
    const center = {x,y};
    const point = (dx,dy) => ({x:x+dx,y:y+dy});
    const params = {door_type:'swing_single',door_sweep_side:'outside',door_hinge_side:'left',
      parked_body_to_door_gap_mm:0,door_width_mm:80,door_leaf_width_mm:80,
      robot_diameter_mm:50,safety_margin_mm:10};
    const valid = !confirmed && mode !== 'unavailable';
    const sweep = {
      available:true, source_available:true, image_entity_id:map,
      status:confirmed ? 'ready' : 'draft', confirmed, configuration_confirmed:confirmed,
      parameters:mode === 'missing' ? {} : params, dock_position:center,
      placement:{heading_deg:270,lateral_offset_mm:0},
      geometry:{
        center, radius_mm:35, direction_line:[center,point(0,-45)],
        door_line:[point(-40,-25),point(40,-25)],
        footprint_polygons:[[point(-40,-25),point(40,-25),point(40,-105)]],
        danger_polygons:[[point(-75,10),point(75,10),point(75,-140),point(-75,-140)]]
      }
    };
    if (valid) Object.assign(sweep,{
      image_data_url:mode === 'broken' ? 'data:image/png;base64,AA==' : url,
      parked_candidate:{...center,id:'candidate',source:'robot_position'},
      preview_revision:'revision',can_confirm:true
    });
    if (mode === 'unavailable') Object.assign(sweep,{
      geometry:null,status:'invalid',parked_candidate_reason:'parked_candidate_too_far'
    });
    const calibration = [[0,0],[100,0],[0,100]].map(([x,y]) => ({vacuum:{x,y},map:{x,y:-y}}));
    const meta = {width:1000,height:600,scale:1};
    const context = {
      vacuum_entity_id:vacuum,image_entity_id:map,calibration,image_meta:meta,
      current_map:{flag:0},door_sweep:sweep,
      safe_zone:{min_x:460,max_x:540,min_y:-350,max_y:-250},
      zone_editor_snapshot:{id:'z',data_url:url,calibration,image_meta:meta,
        vacuum_entity_id:vacuum,image_entity_id:map}
    };
    const editor = document.createElement('roborock-plus-safe-zone-editor');
    window.editor = editor;
    window.find = selector => editor.shadowRoot.querySelector(selector);
    editor._vacuumEntities = [vacuum];
    editor._imageEntities = [map,'image.other'];
    editor._vacuumEntityId = vacuum;
    editor._imageEntityId = map;
    editor._loadedSources = true;
    editor._hass = {
      states:{[vacuum]:{state:"docked",attributes:{}},[map]:{attributes:{entity_picture:confirmed ? url : proxy}},
              'image.other':{attributes:{entity_picture:proxy}}},
      callWS:async request => {
        calls.push(request.service);
        if(request.service !== 'get_safe_zone_editor_context') throw Error('unexpected request');
        return {response:{[vacuum]:structuredClone(context)}};
      }
    };
    document.body.replaceChildren(editor);
    await editor._loadContext();
  };
}
"""


def mount(page: Page, mode: str, x: int = 500) -> None:
    page.evaluate("([mode,x]) => mount(mode,x)", [mode, x])
    if mode != "broken":
        page.wait_for_function("editor._loadedImageUrl && find('#map-image').naturalWidth > 0")


def check_layers(page: Page) -> None:
    """Use painted bounds, not the component's own projection helpers."""
    image = page.locator("#map-image").bounding_box()
    svg = page.locator("#editor-svg").bounding_box()
    viewport = page.locator(".editor").bounding_box()
    assert image and svg and viewport
    assert all(abs(image[key] - svg[key]) < 1 for key in image), (image, svg)
    for layer in ("door-danger", "door-footprint"):
        box = page.locator(f'#editor-svg [data-layer="{layer}"]').bounding_box()
        assert box and box["width"] > 0
        for pos, length in (("x", "width"), ("y", "height")):
            assert box[pos] >= viewport[pos] - 1, (layer, box, viewport)
            assert box[pos] + box[length] <= viewport[pos] + viewport[length] + 1, (
                layer, box, viewport
            )


def check_layout(page: Page, desktop: bool) -> None:
    config = page.locator(".configuration").bounding_box()
    card = page.locator(".editor-card").bounding_box()
    assert config and card
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert page.locator("#zone-overview").is_visible() == desktop
    if desktop:
        assert config["x"] + config["width"] <= card["x"] + 1
        assert page.locator(".editor-card").evaluate("el => getComputedStyle(el).position") == "sticky"
    else:
        assert card["y"] + card["height"] <= config["y"] + 1
    check_layers(page)


def overview_stability(page: Page) -> None:
    mount(page, "saved")
    # Read before a replacement image's asynchronous load can hide an empty frame.
    pixels = page.evaluate("""() => {
        const sample = () => Array.from(find('#overview-pixels').getContext('2d')
            .getImageData(0, 0, 1, 1).data);
        const result = [];
        for (let i = 0; i < 6; i++) {
            if (i === 3) find('#zone-overview').click();
            editor.hass = {...editor._hass};
            result.push(sample());
        }
        return result;
    }""")
    gaps = {}
    for width, height in ((1440, 900), (1392, 810), (901, 768), (1920, 1080)):
        page.set_viewport_size({"width": width, "height": height})
        gaps[width] = page.evaluate("""() => {
            const bottom = selector => find(selector).getBoundingClientRect().bottom;
            return bottom('#zone-overview') - bottom('.editor-card');
        }""")
    page.set_viewport_size({"width": 1440, "height": 900})
    assert pixels == [[53, 70, 81, 255]] * 6, (pixels, gaps)
    assert all(abs(gap) <= 1 for gap in gaps.values()), gaps
    # Reload the same entity with a new bitmap of identical dimensions.
    page.evaluate("""async () => {
        const next = document.createElement('canvas');
        next.width = 1000;
        next.height = 600;
        const ctx = next.getContext('2d');
        ctx.fillStyle = '#ad4020';
        ctx.fillRect(0, 0, next.width, next.height);
        editor._hass.states[editor._imageEntityId].attributes.entity_picture = next.toDataURL();
        await editor._loadContext();
    }""")
    page.wait_for_function("editor._loadedImageUrl && find('#overview-pixels')")
    assert page.evaluate("""Array.from(find('#overview-pixels').getContext('2d')
        .getImageData(0, 0, 1, 1).data)""") == [173, 64, 32, 255]


def saved_view(page: Page) -> None:
    mount(page, "saved")
    assert page.locator("#door-map-controls").get_attribute("data-view") == "near", (
        "saved geometry should open in close view"
    )
    assert page.locator('[data-layer="parked-robot"], [data-layer="parked-clearance"]').count() == 0
    assert not page.locator("#door-recalibrate-details").evaluate("el => el.open")
    check_layout(page, True)
    zoomed = page.locator("#map-image").bounding_box()["width"]
    page.locator("#zone-overview").click()
    assert page.locator("#door-map-controls").get_attribute("data-view") == "whole"
    assert page.locator("#map-image").bounding_box()["width"] < zoomed
    page.locator("#door-size-details summary").first.click()
    page.evaluate("editor.hass = {...editor._hass}")
    assert page.locator("#door-size-details").evaluate("el => el.open")
    assert page.locator("#door-map-controls").get_attribute("data-view") == "whole"
    toggle = page.locator("#toggle-door-map-focus")
    toggle.focus()
    page.keyboard.press("Enter")
    assert page.locator("#door-map-controls").get_attribute("data-view") == "near"
    assert page.evaluate("calls") == ["get_safe_zone_editor_context"]
    page.locator("#door-recalibrate-details > summary").click()
    page.evaluate("window.scrollTo(0, 220)")
    assert page.evaluate("window.scrollY > 120")
    card = page.locator(".editor-card").bounding_box()
    assert card and 0 <= card["y"] <= 16 and card["y"] + card["height"] <= 900
    page.evaluate("window.scrollTo(0, 0)")
    page.locator("#image-select").select_option("image.other")
    page.wait_for_function("find('#map-image').naturalWidth === 800")
    assert not page.locator("#zone-overview").count()
    assert not page.locator('[data-layer="door-danger"]').count()
    assert "重新加载" in page.locator(".intro").inner_text()
    assert not page.locator(".state.ready").count()

    # Container queries use content width, independent of the HA page padding.
    mount(page, "saved", 80)
    for width in (900, 901):
        page.evaluate("""width => {
            const parent = find('.workspace').parentElement;
            let box = parent;
            while (box && getComputedStyle(box).containerType === 'normal') box = box.parentElement;
            (box || editor).style.cssText = 'box-sizing:content-box;width:' + width + 'px';
        }""", width)
        check_layout(page, width > 900)
    page.set_viewport_size({"width": 390, "height": 844})
    mount(page, "saved", 920)
    check_layout(page, False)


def screen_point(page: Page, x: int, y: int) -> tuple[float, float]:
    """Aim at the actual bitmap, so a stale SVG transform causes a test failure."""
    rect = page.locator("#map-image").bounding_box()
    assert rect
    return rect["x"] + rect["width"] * x / 1000, rect["y"] + rect["height"] * y / 600


def calibration(page: Page) -> None:
    mount(page, "missing")
    assert page.locator("#door-size-details").evaluate("el => el.open")
    assert page.locator(".settings-link").first.get_attribute("href") == "/config/integrations/integration/roborock_plus"
    assert not page.locator("#select-door-direction").is_visible()
    mount(page, "draft")
    assert page.locator("#door-map-controls").get_attribute("data-view") == "whole"
    assert page.evaluate("find('#map-image').naturalWidth") == 1000  # not the 800 px proxy
    assert page.locator('#editor-svg [data-layer="parked-robot"]').is_visible()
    assert page.locator('#editor-svg [data-layer="parked-clearance"]').is_visible()
    assert page.locator("#confirm-door-sweep").is_disabled()
    assert not page.locator("#physical-checked").is_checked()
    for view in ("near", "whole"):
        page.locator("#select-door-direction").click()
        assert page.locator("#door-map-controls").get_attribute("data-view") == "near"
        if view == "whole":
            page.locator("#toggle-door-map-focus").click()
        page.locator(".editor").scroll_into_view_if_needed()
        page.touchscreen.tap(*screen_point(page, 500, 365))
        assert page.evaluate("!editor._selectingDoorDirection && editor._placementSource === 'manual'")
        assert abs(page.evaluate("editor._placement.heading_deg") - 270) < 3
        assert page.locator("#preview-door-sweep").is_disabled()
        assert not page.locator("#confirm-door-sweep").is_visible()

    page.set_viewport_size({"width": 1440, "height": 900})
    mount(page, "draft")
    tools = page.locator("#legacy-zone-tools summary").first
    assert not page.locator('[data-layer="saved-zone"]').count()
    page.locator("#select-door-direction").click()
    tools.click()
    page.wait_for_function("editor._canEditLegacyZone() && !editor._selectingDoorDirection")
    assert page.locator('#editor-svg [data-layer="saved-zone"]').is_visible()
    page.locator("#select-door-direction").click()
    assert page.evaluate("editor._selectingDoorDirection && !find('#legacy-zone-tools').open")
    tools.click()
    page.wait_for_function("editor._canEditLegacyZone() && !editor._selectingDoorDirection")
    for view in ("near", "whole"):
        if page.locator("#door-map-controls").get_attribute("data-view") != view:
            page.locator("#toggle-door-map-focus").click()
        page.locator(".editor").scroll_into_view_if_needed()
        page.mouse.move(*screen_point(page, 460, 270))
        page.evaluate("""() => {
            window.dragSvg = find('#editor-svg');
            dragSvg.addEventListener('pointerdown', e => window.dragId = e.pointerId, {once:true});
        }""")
        page.mouse.down()
        page.mouse.move(*screen_point(page, 540, 330), steps=12)
        assert page.evaluate("""() => {
            editor.hass = {...editor._hass, states:{...editor._hass.states, 'sensor.temp':{state:'25'}}};
            return dragSvg === find('#editor-svg') && dragSvg.hasPointerCapture(dragId);
        }""")
        page.mouse.up()
        rect = page.evaluate("editor._draftRect")
        for key, value in {"x": 460, "y": 270, "width": 80, "height": 60}.items():
            assert abs(rect[key] - value) < 2, (view, rect)
        assert page.evaluate("!editor._dragStart")


def invalidation(page: Page) -> None:
    mount(page, "draft")
    page.locator("#select-door-direction").click()
    assert page.locator("#door-map-controls").get_attribute("data-view") == "near"
    page.evaluate("() => {editor._invalidateContext(); editor._render()}")
    assert page.evaluate("!editor._selectingDoorDirection && !editor._canPlaceDoor()")
    assert not page.locator('#door-map-controls[data-view="near"]').count()
    assert not page.locator('#editor-svg [data-layer="parked-robot"]').count()
    mount(page, "draft")
    page.evaluate("editor._alignmentChecked = true; editor._render()")
    page.locator("#physical-checked").click()
    assert page.locator("#confirm-door-sweep").is_enabled()
    page.evaluate("""() => {
        editor._context.door_sweep.parked_candidate = null;
        editor._context.door_sweep.parked_candidate_reason = 'parked_candidate_expired';
        editor._render();  // Direct fixture update, no HA state changed.
    }""")
    assert page.locator("#confirm-door-sweep").is_disabled()
    assert not page.locator('[data-layer="parked-robot"]').count()
    assert page.get_by_text("停靠位置候选已过期", exact=False).is_visible()
    assert page.locator("#reload-parked-position").is_visible()
    mount(page, "draft")
    page.evaluate("editor._alignmentChecked = true; editor._render()")
    page.locator("#physical-checked").click()
    assert page.locator("#confirm-door-sweep").is_enabled()
    page.evaluate("window.old = find('#map-image'); window.generation = editor._contextGeneration")
    page.locator("#image-select").select_option("image.other")
    page.wait_for_function("find('#map-image').naturalWidth === 800")
    page.evaluate("editor._handleImageLoad({currentTarget:old},generation)")
    assert page.evaluate("!editor._physicalChecked && !editor._canConfirmDoorSweep()")
    assert not page.locator('#editor-svg [data-layer="door-danger"]').count()
    assert not page.locator('#door-map-controls[data-view="near"]').count()
    mount(page, "unavailable")
    assert page.locator("#select-door-direction").is_disabled()
    assert page.locator("#reload-parked-position").is_visible()
    assert not page.evaluate("editor._canConfirmDoorSweep()")
    mount(page, "broken")
    page.wait_for_function("find('#map-image')?.complete && !find('#map-image').naturalWidth")
    assert page.get_by_role("alert").is_visible()
    assert page.evaluate("!editor._canPlaceDoor() && !editor._canConfirmDoorSweep()")
    assert not page.locator('#door-map-controls[data-view="near"]').count()
    assert set(page.evaluate("calls")) == {"get_safe_zone_editor_context"}


def exit_preview(page: Page) -> None:
    """A saved sweep and an adjacent comparison point share the actual bitmap."""
    page.set_viewport_size({"width": 1440, "height": 900})
    mount(page, "saved")
    page.evaluate("""() => {
        editor._context.exit_clearance = {
            mode:'legacy', revision:'1'.repeat(64), review_revision:'2'.repeat(64),
            geometry_valid:true, permitted:false, reason:'exit_bounds_unverified',
            target:{x:500,y:-488}, legacy_target:{x:500,y:-500},
            buffer_mm:205, supervision:'none'
        };
        editor._hass.states[editor._vacuumEntityId].attributes.exit_clearance = structuredClone(editor._context.exit_clearance);
        editor.hass = {...editor._hass};
    }""")
    marker = page.locator('#editor-svg [data-layer="exit-target"]')
    for width, height in ((1440, 900), (901, 768), (390, 844)):
        page.set_viewport_size({"width": width, "height": height})
        check_layout(page, width > 900)
        if width > 900:
            assert page.evaluate("""() => Math.abs(
                find('#zone-overview').getBoundingClientRect().bottom -
                find('.editor-card').getBoundingClientRect().bottom) <= 1""")
        for _ in range(2):
            box = marker.bounding_box()
            assert box
            x, y = screen_point(page, 500, 488)
            assert abs(box["x"] + box["width"] / 2 - x) < 1
            assert abs(box["y"] + box["height"] / 2 - y) < 1
            assert page.locator(".editor").evaluate(
                "(el, y) => el.getBoundingClientRect().bottom > y", y
            )
            page.locator("#toggle-door-map-focus").click()

    page.locator("#exit-clearance > summary").press("Enter")
    page.evaluate("editor.hass = {...editor._hass}")
    assert page.get_by_text("无框候选仅供比较", exact=False).is_visible()
    assert "相差 12 mm" in page.locator("#exit-clearance").inner_text()
    assert page.locator("#exit-clearance a").get_attribute("href") == "/config/integrations/integration/roborock_plus"
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.evaluate("""() => {
        editor._context.exit_clearance.mode = 'sweep';
        editor._context.exit_clearance.supervision = 'locked';
        editor._hass.states[editor._vacuumEntityId].attributes.exit_clearance = structuredClone(editor._context.exit_clearance);
        editor.hass = {...editor._hass};
    }""")
    assert not page.locator("#legacy-zone-tools, #preview-door-sweep").count()
    assert page.get_by_text("监督验证已锁定", exact=False).is_visible()
    page.evaluate("""() => {
        editor._hass.states[editor._vacuumEntityId] = {attributes: {
            exit_clearance:{...editor._context.exit_clearance,revision:'changed'}
        }};
        editor.hass = {...editor._hass};
    }""")
    assert not marker.count()
    assert page.get_by_text("出柜预览已过期", exact=False).is_visible()


def fixed_review(page: Page) -> None:
    """No saved rectangle. Exercise the actual preview button and confirmation."""
    mount(page, "draft")
    page.evaluate("""() => {
        const c = editor._context;
        delete c.safe_zone;
        c.exit_clearance = {mode:'legacy',revision:null,supervision:'none',
            reason:'fixed_review_invalid',geometry_valid:false,permitted:false};
        const sample = structuredClone(c.door_sweep);
        const read = editor._hass.callWS;
        editor._hass.callWS = async msg => {
            if (msg.service !== 'preview_door_sweep') return read(msg);
            window.preview = msg.service_data;
            return {response:{[editor._vacuumEntityId]:{door_sweep:{
                ...sample, strategy:'parked_20_v1', preview_revision:'fixed-3'
            }}}};
        };
        window.writes = [];
        editor._hass.callService = async (...args) => writes.push(args);
        editor._render();
    }""")
    page.locator("#alignment-checked").check()
    page.locator("#preview-fixed-sweep").click()
    assert page.evaluate("window.preview.strategy") == "parked_20_v1"
    save = page.get_by_role("button", name="保存无框候选")
    assert save.is_disabled()
    page.locator("#physical-checked").check()
    save.click()
    page.wait_for_function("writes.length === 1")
    domain, service, payload = page.evaluate("writes[0]")
    assert (domain, service) == ("roborock_plus", "confirm_door_sweep")
    assert payload["strategy"] == "parked_20_v1"
    assert payload["preview_revision"] == "fixed-3"
    assert payload["candidate_id"] == "candidate"
    assert "exit_clearance_mode" not in payload


def live_updates(page: Page) -> None:
    page.set_viewport_size({"width": 390, "height": 844})
    mount(page, "draft")
    page.evaluate("""() => {
        editor.narrow = true;
        editor.hass = {...editor._hass};
        window.pushUpdates = () => {
            for (let i = 0; i < 100; i++) {
                editor.hass = {...editor._hass, states: {
                    ...editor._hass.states, 'sensor.temp': {state:String(i)}
                }};
            }
        };
    }""")
    assert page.evaluate("""() => {
        const menu = find('.toolbar ha-menu-button');
        return menu && menu.hass === editor._hass && menu.narrow === true;
    }""")
    for selector in ("#vacuum-select", "#image-select", "#door-lateral-offset"):
        if selector == "#door-lateral-offset":
            page.locator("#door-offset-details summary").click()
            page.locator(selector).fill("137")
        page.locator(selector).focus()
        assert page.evaluate("""selector => {
            const el = find(selector), svg = find('#editor-svg'), value = el.value;
            pushUpdates();
            editor.hass = {...editor._hass, states: {...editor._hass.states,
                [editor._vacuumEntityId]: {state:selector, attributes:{}}}};
            return find(selector) === el && el === editor.shadowRoot.activeElement &&
                value === el.value && svg === find('#editor-svg');
        }""", selector)
        page.locator(selector).blur()
    page.evaluate("editor.narrow = false")
    assert page.evaluate("find('ha-menu-button').narrow === false")
    page.set_viewport_size({"width": 1440, "height": 900})


def main() -> None:
    errors = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome")
        page = browser.new_page(viewport={"width": 1440, "height": 900}, has_touch=True)
        page.set_default_timeout(4000)
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.route("**/*", lambda route: route.abort())
        page.route(MOCK, lambda route: route.fulfill(
            content_type="text/html", body='<!doctype html><body style="margin:0">'
        ))
        page.goto(MOCK)
        page.add_script_tag(path=COMPONENT)
        page.evaluate(FIXTURE)
        saved_view(page)
        calibration(page)
        invalidation(page)
        overview_stability(page)
        exit_preview(page)
        fixed_review(page)
        live_updates(page)
        assert not errors, errors
        browser.close()
    print("PASS: Zones preview")


if __name__ == "__main__":
    main()
