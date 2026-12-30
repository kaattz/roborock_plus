import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

let Editor;
const sandbox = {
  HTMLElement: class { attachShadow() { this.shadowRoot = { innerHTML: '', getElementById: () => null }; } },
  customElements: { get: () => undefined, define: (_name, type) => { Editor = type; } },
  console,
};
vm.runInNewContext(
  fs.readFileSync(
    process.env.DOOR_SWEEP_COMPONENT || new URL('../custom_components/roborock_plus/frontend/roborock-plus-safe-zone-editor-v2.js', import.meta.url),
    'utf8',
  ),
  sandbox,
);

const snapshotUrl = 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAMgAAABk';
const close = (actual, expected) => {
  assert.ok(actual, 'projection must be available');
  assert.ok(Math.abs(actual.x - expected.x) < 1e-8, `${actual.x} != ${expected.x}`);
  assert.ok(Math.abs(actual.y - expected.y) < 1e-8, `${actual.y} != ${expected.y}`);
};

function editor() {
  const e = new Editor();
  e._vacuumEntityId = 'vacuum.test';
  e._imageEntityId = 'image.test';
  e._hass = {
    states: {
      'image.test': { attributes: { entity_picture: '/map.png' } },
      'image.other': { attributes: { entity_picture: '/other.png' } },
    },
  };
  e._context = {
    vacuum_entity_id: 'vacuum.test', image_entity_id: 'image.test', image_url: '/map.png',
    current_map: { flag: 1 }, image_meta: { width: 200, height: 100, scale: 1 },
    calibration: [
      { vacuum: { x: 0, y: 0 }, map: { x: 10, y: 20 } },
      { vacuum: { x: 100, y: 0 }, map: { x: 10, y: 120 } },
      { vacuum: { x: 0, y: 100 }, map: { x: 110, y: 20 } },
    ],
    safe_zone: { min_x: 0, max_x: 20, min_y: 0, max_y: 10 },
    door_sweep: {
      available: true, can_confirm: true, status: 'draft', preview_revision: 'revision-a',
      image_entity_id: 'image.test', position_verifiable: false,
      source_available: true, image_data_url: snapshotUrl,
      placement: { heading_deg: 90, lateral_offset_mm: 0 },
      parameters: { robot_diameter_mm: 16, safety_margin_mm: 2 },
      dock_position: { x: 0, y: 0 },
      parked_candidate: { id: 'candidate-a', x: 15, y: 30, source: 'robot_position' },
      geometry: {
        footprint_polygons: [[{ x: 0, y: 0 }, { x: 10, y: 0 }, { x: 0, y: 10 }]],
        danger_polygons: [[{ x: -5, y: -5 }, { x: 15, y: -5 }, { x: -5, y: 15 }]],
        door_line: [{ x: -10, y: 0 }, { x: 10, y: 0 }], center: { x: 0, y: 0 },
        direction_line: [{ x: 0, y: 0 }, { x: 0, y: 20 }], radius_mm: 10,
        parameters: { robot_diameter_mm: 16 },
      },
    },
  };
  e._contextImageUrl = snapshotUrl;
  e._loadedImageUrl = snapshotUrl;
  e._imageNaturalSize = { width: 200, height: 100 };
  e._placement = { heading_deg: 90, lateral_offset_mm: 0 };
  e._alignmentChecked = true;
  return e;
}

const snapshotEditor = editor();
assert.equal(snapshotEditor._currentImageUrl(), snapshotUrl, 'calibration must use candidate data URL, never cached proxy');

function zoneEditor() {
  const e = editor();
  const zone = e._context.zone_editor_snapshot = {
    image_entity_id: e._imageEntityId, vacuum_entity_id: e._vacuumEntityId,
    width: 200, height: 100, data_url: snapshotUrl, image_meta: e._context.image_meta,
    calibration: e._context.calibration,
  };
  delete e._context.door_sweep.parked_candidate;
  e._legacyZoneExpanded = true;
  e._render = () => {};
  const img = { getAttribute: () => zone.data_url, naturalWidth: 200, naturalHeight: 100, complete: true };
  e.shadowRoot.getElementById = (id) => (id === 'map-image' ? img : null);
  e._handleImageLoad({ currentTarget: img });
  const calls = [];
  e._hass.callService = async (...args) => calls.push(args);
  e._loadContext = async () => {};
  e._pointerToViewBox = (event) => ({ x: event.clientX, y: event.clientY });
  const drag = () => {
    const pointer = { pointerId: 1, preventDefault() {}, currentTarget: {}, clientX: 20, clientY: 30 };
    e._onPointerDown(pointer);
    e._onPointerMove({ ...pointer, clientX: 50, clientY: 80 });
    e._onPointerUp(pointer);
  };
  return { e, zone, calls, drag };
}

for (const invalidate of ['image', 'vacuum', 'image-failed', 'different-node']) {
  const { e, calls, drag } = zoneEditor();
  drag();
  if (invalidate === 'image') e._imageEntityId = 'image.other';
  if (invalidate === 'vacuum') e._vacuumEntityId = 'vacuum.other';
  if (invalidate === 'image-failed') e._loadedImageUrl = null;
  if (invalidate === 'different-node') e.shadowRoot.getElementById = () => ({ complete: false });
  await e._saveDraft();
  await e._clearZone();
  assert.equal(calls.length, 0, 'a stale or foreign image cannot write a rectangle: ' + invalidate);
}

{
  const { e, zone } = zoneEditor();
  e._legacyZoneExpanded = false;
  assert.equal(e._currentImageUrl(), '/map.png', 'browsing without a parked candidate uses the corrected image entity');
  e._context.door_sweep.parked_candidate = editor()._parkedCandidate();
  zone.data_url = 'data:image/png;base64,iVBORw0KGgA=';
  assert.equal(e._currentImageUrl(), snapshotUrl, 'parked review uses the candidate image');
  e._setLegacyZoneMode(true);
  assert.equal(e._currentImageUrl(), zone.data_url, 'red-box editing selects its own paired image');
  assert.equal(e._canEditLegacyZone(), false, 'new pixels must load before editing');
  assert.equal(e._canConfirmDoorSweep(), false, 'a different red-box image cannot confirm the parked circle');
}

{
  const { e, calls, drag } = zoneEditor();
  drag();
  e._context.calibration = []; // Uses calibration packaged with the zone snapshot.
  await e._saveDraft();
  const p = calls[0]?.[2];
  assert.equal(calls.length, 1, 'a verified draft can be saved without a parked candidate');
  assert.equal(p.entity_id, 'vacuum.test');
  assert.deepEqual([p.min_x, p.max_x, p.min_y, p.max_y], [10, 60, 10, 40]);
}

const withWalls = editor();
withWalls._context.door_sweep.map_reference = { map_flag: 1 };
assert.match(withWalls._doorSweepPanel(), /保存时将记录墙格基准/);
withWalls._context.door_sweep.confirmed = true;
assert.match(withWalls._doorSweepPanel(), /墙格基准已随确认保存/);
const withoutWalls = editor();
withoutWalls._context.door_sweep.map_reference_reason = 'map_reference_coverage_unverified';
assert.match(withoutWalls._doorSweepPanel(), /本次墙格基准不可用/);

for (const change of ['missing_url', 'proxy_url', 'entity']) {
  const bad = editor();
  if (change === 'missing_url') delete bad._context.door_sweep.image_data_url;
  if (change === 'proxy_url') bad._context.door_sweep.image_data_url = '/map.png';
  if (change === 'entity') bad._context.door_sweep.image_entity_id = 'image.other';
  assert.equal(bad._canPlaceDoor(), false, 'invalid candidate image must not authorize placement: ' + change);
  assert.equal(bad._canConfirmDoorSweep(), false, 'invalid candidate image must not authorize confirmation: ' + change);
}

const oldPixels = editor();
oldPixels._loadedImageUrl = null;
oldPixels._imageNaturalSize = null;
oldPixels._render = () => {};
const proxyImage = { getAttribute: () => '/map.png', naturalWidth: 200, naturalHeight: 100 };
oldPixels.shadowRoot.getElementById = () => proxyImage;
oldPixels._handleImageLoad({ currentTarget: proxyImage });
assert.equal(oldPixels._canPlaceDoor(), false, 'cached proxy image must never authorize snapshot placement');

const noRevision = editor();
noRevision._context.door_sweep.preview_revision = null;
assert.equal(noRevision._canConfirmDoorSweep(), false, 'a candidate without a server preview revision must not confirm');

const beforeGeometry = editor();
beforeGeometry._context.door_sweep.geometry = null;
assert.match(beforeGeometry._doorSweepSvg(), /data-layer="parked-robot"/, 'raw body remains visible before geometry exists');
beforeGeometry._physicalChecked = true;
beforeGeometry._setDoorHeadingAt(beforeGeometry._mapToImage({ x: 115, y: 130 }));
assert.ok(Math.abs(beforeGeometry._placement.heading_deg - 45) < 1e-8, 'map arrow uses inverse affine coordinates');
assert.equal(beforeGeometry._physicalChecked, false);
assert.equal(beforeGeometry._alignmentChecked, false);
assert.equal(beforeGeometry._context.door_sweep.preview_revision, null);

const e = editor();
close(e._mapToImage({ x: 30, y: 40 }), { x: 50, y: 50 });
close(e._imageToMap({ x: 50, y: 50 }), { x: 30, y: 40 });
e._imageNaturalSize = { width: 400, height: 200 };
close(e._mapToImage({ x: 30, y: 40 }), { x: 100, y: 100 });
close(e._imageToMap({ x: 100, y: 100 }), { x: 30, y: 40 });
e._context.calibration[2] = e._context.calibration[1];
assert.equal(e._mapToImage({ x: 30, y: 40 }), null, 'singular calibration must be refused');
assert.equal(e._imageToMap({ x: 50, y: 50 }), null);

const rotated = editor();
rotated._context.image_meta = { width: 200, height: 100, scale: 1, rotation: 90 };
rotated._imageNaturalSize = { width: 100, height: 200 };
rotated._context.calibration = [
  { vacuum: { x: 0, y: 0 }, map: { x: 0, y: 200 } },
  { vacuum: { x: 100, y: 0 }, map: { x: 0, y: 100 } },
  { vacuum: { x: 0, y: 100 }, map: { x: 100, y: 200 } },
];
close(rotated._mapToImage({ x: 30, y: 40 }), { x: 40, y: 170 });
close(rotated._imageToMap({ x: 40, y: 170 }), { x: 30, y: 40 });

const preview = editor();
assert.equal(preview._canConfirmDoorSweep(), true);
preview._loadedImageUrl = null;
assert.equal(preview._canConfirmDoorSweep(), false, 'an image that has not loaded cannot be reviewed');
preview._loadedImageUrl = snapshotUrl;
preview._imageEntityId = 'image.other';
assert.equal(preview._canConfirmDoorSweep(), false, 'other image must never confirm');
preview._imageEntityId = 'image.test';
preview._context.vacuum_entity_id = 'vacuum.other';
assert.equal(preview._canConfirmDoorSweep(), false, 'other vacuum must never confirm');
preview._context.vacuum_entity_id = 'vacuum.test';
preview._context.door_sweep.can_confirm = false;
assert.equal(preview._canConfirmDoorSweep(), false, 'backend rejected source cannot be overridden');
preview._context.door_sweep.can_confirm = true;
preview._contextImageUrl = '/old.png';
assert.equal(preview._canConfirmDoorSweep(), false, 'changed source needs a new context');

const rendered = editor();
rendered._context.current_position = { x: 0, y: 0 };
rendered._render();
assert.match(rendered.shadowRoot.innerHTML, /data-layer="door-danger"/);
assert.match(rendered.shadowRoot.innerHTML, /data-layer="door-footprint"/);
assert.doesNotMatch(rendered.shadowRoot.innerHTML, /data-layer="saved-zone"/);
rendered._legacyZoneExpanded = true;
rendered._context.zone_editor_snapshot = zoneEditor().zone;
rendered._render();
assert.match(rendered.shadowRoot.innerHTML, /data-layer="saved-zone"/);
assert.match(rendered.shadowRoot.innerHTML, /position_unverifiable/);
assert.match(rendered.shadowRoot.innerHTML, /data-layer="parked-robot" points="40,43 /, 'body circle uses raw position and actual body radius');
assert.match(rendered.shadowRoot.innerHTML, /data-layer="parked-clearance" points="40,45 /, 'margin is a separately labelled circle');
assert.match(rendered.shadowRoot.innerHTML, /X.*15.*Y.*30/);
assert.match(rendered.shadowRoot.innerHTML, /重新读取/);
assert.doesNotMatch(rendered.shadowRoot.innerHTML, /当前位置：|r="8"/, 'raw candidate must not compete with substituted current-position marker');

const missing = editor();
missing._context.door_sweep.parked_candidate = null;
missing._context.door_sweep.parked_position = { x: 15, y: 30 };
missing._context.current_position = { x: 15, y: 30 };
assert.equal(missing._canConfirmDoorSweep(), false);
assert.doesNotMatch(missing._doorSweepSvg(), /data-layer="parked-robot"/, 'do not substitute saved/current/dock position');

for (const bad of [null, { id: '', x: 15, y: 30, source: 'robot_position' },
  { id: 'c', x: '15', y: 30, source: 'robot_position' },
  { id: 'c', x: NaN, y: 30, source: 'robot_position' },
  { id: 'c', x: 15, y: Infinity, source: 'robot_position' },
  { id: 'c', x: 15, y: 30, source: 'charger' }]) {
  const invalid = editor();
  invalid._context.door_sweep.parked_candidate = bad;
  assert.equal(invalid._canConfirmDoorSweep(), false, 'only a finite raw candidate can confirm');
}

const submitted = editor();
const calls = [];
submitted._hass.callService = async (...args) => calls.push(args);
submitted._loadContext = async () => {};
await submitted._confirmDoorSweep();
assert.equal(calls.length, 0, 'physical review is required');
submitted._physicalChecked = true;
await submitted._confirmDoorSweep();
assert.equal(calls.length, 1);
assert.equal(calls[0][0], 'roborock_plus');
assert.equal(calls[0][1], 'confirm_door_sweep');
assert.equal(calls[0][2].candidate_id, 'candidate-a');
assert.equal(calls[0][2].physical_checked, true);
assert.equal(calls[0][2].preview_revision, 'revision-a');
assert.equal('parked_x' in calls[0][2], false);
submitted._imageEntityId = 'image.other';
await submitted._confirmDoorSweep();
assert.equal(calls.length, 1, 'wrong image cannot call even when handler invoked directly');

const deferred = () => { let resolve, reject; const promise = new Promise((a, b) => { resolve = a; reject = b; }); return { promise, resolve, reject }; };
const response = (id) => { const context = editor()._context; context.door_sweep.parked_candidate.id = id; return { response: { 'vacuum.test': context } }; };

const loading = editor();
loading._physicalChecked = true;
const first = deferred(), second = deferred();
let reads = 0;
loading._callService = async () => (++reads === 1 ? first.promise : second.promise);
const load1 = loading._loadContext();
assert.equal(loading._physicalChecked, false, 'reread clears the review immediately');
assert.equal(loading._canConfirmDoorSweep(), false);
const load2 = loading._loadContext();
second.resolve(response('newer')); await load2;
assert.equal(loading._context.door_sweep.parked_candidate.id, 'newer');
first.resolve(response('older')); await load1;
assert.equal(loading._context.door_sweep.parked_candidate.id, 'newer', 'late response cannot replace current candidate');

function listen(target) {
  const handlers = {};
  target.shadowRoot.getElementById = (id) => ({ addEventListener: (event, fn) => { handlers[`${id}:${event}`] = fn; }, focus() {}, setAttribute() {} });
  target._render();
  return handlers;
}

const switched = editor();
const handlers = listen(switched);
const pending = deferred();
switched._callService = () => pending.promise;
const oldLoad = switched._loadContext();
handlers['image-select:change']({ target: { value: 'image.other' } });
handlers['image-select:change']({ target: { value: 'image.test' } });
pending.resolve(response('old-image')); await oldLoad;
assert.equal(switched._canConfirmDoorSweep(), false, 'switch away and back cannot adopt old pending response');

const imageRace = editor();
imageRace._loadedImageUrl = null;
imageRace._imageNaturalSize = null;
const imageNode = () => ({ getAttribute: () => snapshotUrl, naturalWidth: 200, naturalHeight: 100 });
const oldImageNode = imageNode(), currentImageNode = imageNode();
imageRace.shadowRoot.getElementById = (id) => (id === 'map-image' ? currentImageNode : null);
imageRace._render = () => {};
imageRace._handleImageLoad({ currentTarget: oldImageNode }, imageRace._contextGeneration);
assert.equal(imageRace._loadedImageUrl, null, 'removed image with same URL cannot authorize a new preview');
imageRace._handleImageLoad({ currentTarget: currentImageNode }, imageRace._contextGeneration - 1);
assert.equal(imageRace._loadedImageUrl, null, 'a load handler from an older context cannot authorize the image');
imageRace._handleImageLoad({ currentTarget: currentImageNode }, imageRace._contextGeneration);
assert.equal(imageRace._loadedImageUrl, snapshotUrl);
assert.equal(imageRace._canConfirmDoorSweep(), true, 'only current image and generation complete loading');

const previewed = editor(), previewCalls = [];
previewed._alignmentChecked = false;
previewed._callService = async (...args) => { previewCalls.push(args); return { response: { 'vacuum.test': { door_sweep: editor()._context.door_sweep } } }; };
await previewed._previewDoorSweep();
assert.equal(previewCalls.length, 0, 'alignment must be reviewed before any preview');
previewed._alignmentChecked = true;
previewed._physicalChecked = true;
await previewed._previewDoorSweep();
assert.equal(previewCalls.length, 1);
assert.equal(previewCalls[0][1], 'preview_door_sweep');
assert.equal(previewCalls[0][3].candidate_id, 'candidate-a');
assert.equal(previewCalls[0][3].heading_deg, 90);
assert.equal(previewCalls[0][3].lateral_offset_mm, 0);
assert.equal(previewCalls[0][3].alignment_confirmed, true);
assert.equal(previewed._physicalChecked, false, 'every preview requires a new final physical review');

const raced = editor(), olderPreview = deferred(), newerPreview = deferred();
let previewReads = 0;
raced._callService = () => (++previewReads === 1 ? olderPreview.promise : newerPreview.promise);
const p1 = raced._previewDoorSweep(), p2 = raced._previewDoorSweep();
const previewResponse = (rev) => { const sweep = editor()._context.door_sweep; sweep.preview_revision = rev; return { response: { 'vacuum.test': { door_sweep: sweep } } }; };
newerPreview.resolve(previewResponse('rev-new')); await p2;
olderPreview.resolve(previewResponse('rev-old')); await p1;
assert.equal(raced._context.door_sweep.preview_revision, 'rev-new', 'late preview cannot replace a newer preview');

const moved = editor(), pendingPlacement = deferred();
moved._callService = () => pendingPlacement.promise;
const pendingDraft = moved._previewDoorSweep();
moved._setDoorHeadingAt(moved._mapToImage({ x: 115, y: 130 }));
pendingPlacement.resolve(previewResponse('rev-late')); await pendingDraft;
assert.equal(moved._context.door_sweep.preview_revision, null, 'direction change invalidates an in-flight preview');
assert.equal(moved._canConfirmDoorSweep(), false);

// Guided UI checks without door_dimensions form.
const guided = editor();
guided._context.door_sweep.parameters = {};
const guidedHtml = guided._doorSweepPanel();
assert.match(guidedHtml, /填写门和机器人尺寸/);
assert.match(guidedHtml, /去填写尺寸/);
assert.match(guidedHtml, /id="select-door-direction"[^>]*disabled/);
assert.match(guidedHtml, /id="confirm-door-sweep"[^>]*disabled/);
assert.doesNotMatch(guidedHtml, /door-dim-save/);

const completeParameters = {
  geometry_schema: 2, door_type: 'swing_single', door_sweep_side: 'outside', door_hinge_side: 'left',
  door_width_mm: 600, door_leaf_width_mm: 600, parked_body_to_door_gap_mm: 0,
  robot_diameter_mm: 350, safety_margin_mm: 100,
};
guided._context.door_sweep.parameters = completeParameters;
assert.equal(guided._doorMissingFields().length, 0, 'zero gap is valid');
assert.doesNotMatch(guided._doorSweepPanel(), /id="select-door-direction"[^>]*disabled/);

// Confirmed sweep renders saved danger/footprint layers, zoom button, and collapses recalibration even without parked_candidate.
const confirmedSaved = editor();
confirmedSaved._context.door_sweep.confirmed = true;
confirmedSaved._context.door_sweep.status = 'ready';
confirmedSaved._context.door_sweep.parameters = completeParameters;
confirmedSaved._context.door_sweep.parked_candidate = null;
confirmedSaved._context.door_sweep.parked_candidate_reason = 'parked_candidate_too_far';
confirmedSaved._contextImageUrl = '/map.png';
confirmedSaved._loadedImageUrl = '/map.png';
const savedSvg = confirmedSaved._doorSweepSvg();
assert.match(savedSvg, /data-layer="door-danger"/, 'saved confirmed danger zone must display without parked candidate');
assert.match(savedSvg, /data-layer="door-footprint"/, 'saved confirmed door footprint must display without parked candidate');
assert.doesNotMatch(savedSvg, /data-layer="parked-robot"/, 'saved display must not invent a parked candidate circle');
assert.ok(confirmedSaved._doorMapView(), 'saved confirmed geometry must allow zoom to dock area');
const savedPanel = confirmedSaved._doorSweepPanel();
assert.match(savedPanel, /当前防撞设置已生效/);
assert.match(savedPanel, /<details id="door-recalibrate-details" class="setup-step">/);
assert.doesNotMatch(savedPanel, /<details id="door-recalibrate-details"[^>]*open/);
assert.match(confirmedSaved._doorReason('parked_candidate_too_far'), /不影响已保存的防撞保护/);

// The default is a view preference only. It cannot manufacture a new candidate.
assert.notEqual(confirmedSaved._doorMapView().transform, 'none', 'saved geometry starts in close view');
assert.equal(confirmedSaved._canConfirmDoorSweep(), false);
assert.equal(guided._doorMapView().transform, 'none', 'start a new calibration on the whole map');
const viewActions = listen(confirmedSaved);
viewActions['toggle-door-map-focus:click']();
confirmedSaved._render();
assert.equal(confirmedSaved._doorMapView().transform, 'none', 'HA redraw must respect manual whole view');
viewActions['zone-overview:click']();
assert.notEqual(confirmedSaved._doorMapView().transform, 'none', 'overview returns to the saved close view');
confirmedSaved._contextImageUrl = '/old.png';
assert.equal(confirmedSaved._doorMapView(), null, 'do not focus a mismatched saved image');
assert.equal(confirmedSaved._doorSweepSvg(), '', 'suppress geometry on a different image');
assert.doesNotMatch(confirmedSaved._doorSweepPanel(), /当前防撞设置已生效/);
assert.match(confirmedSaved._doorSweepPanel(), /重新加载/);
confirmedSaved._contextImageUrl = '/map.png';
confirmedSaved._context.door_sweep.image_entity_id = 'image.other';
assert.equal(confirmedSaved._doorMapView(), null, 'saved location belongs to a specific map');
confirmedSaved._context.door_sweep.image_entity_id = 'image.test';
confirmedSaved._context.door_sweep.status = 'invalid';
assert.equal(confirmedSaved._doorMapView(), null, 'invalid coordinates cannot anchor a saved close view');
assert.doesNotMatch(confirmedSaved._doorSweepPanel(), /当前防撞设置已生效/);

const anchored = editor();
const sweep = anchored._context.door_sweep;
Object.assign(sweep, { confirmed: true, status: 'ready' });
// This fixture maps (30, 90) to the middle of the 200 x 100 photo.
sweep.geometry = { center: { x: 30, y: 90 }, radius_mm: 10,
  direction_line: [{ x: 30, y: 90 }, { x: 35, y: 90 }] };
Object.assign(sweep.parked_candidate, { x: 30, y: 65 });
const { left, size } = anchored._doorMapView().viewport;
assert.ok(Math.abs(left + size / 2 - 50) < 0.001, 'center on the saved door, not a new parked sample');
assert.ok(left <= 32.5, 'keep the complete parked clearance ring in frame');
assert.doesNotMatch(anchored._doorSweepSvg(), /data-layer="placement-arrow"/, 'only one arrow per preview');
anchored._selectingDoorDirection = true;
const selecting = anchored._doorMapView().viewport;
assert.ok(Math.abs(selecting.left + selecting.size / 2 - 37.5) < 0.001, 'select around the current candidate');

function clearanceEditor(mode = 'legacy') {
  const e = editor();
  e._loadedSources = true;
  e._context.door_sweep.parameters = completeParameters;
  e._context.exit_clearance = {
    mode, revision: 'preview-1', review_revision: 'candidate-1',
    target: { x: 55, y: 60 }, legacy_target: { x: 52, y: 56 },
    reason: 'exit_bounds_unverified', permitted: false, geometry_valid: true,
    buffer_mm: 215, supervision: 'none',
  };
  return e;
}

{
  const e = clearanceEditor();
  const panel = e._doorSweepPanel();
  assert.match(panel, /候选仅供比较/, 'never confuse a candidate with an active target');
  assert.match(panel, /相差 5 mm/);
  assert.match(panel, /preview-1/);
  assert.match(panel, /candidate-1/);
  assert.match(panel, /核对出库目标和模式/);
  assert.match(panel, /原标定/);
  assert.match(panel, /误差/);
  assert.match(panel, /legacy-zone-tools/);
  assert.match(e._doorSweepSvg(), /data-layer="exit-target" cx="70" cy="75"/, 'project the backend target on the selected map');
  assert.match(e._doorLegend(), /候选停车点/);
  e._context.exit_clearance.target = null;
  assert.doesNotMatch(e._doorSweepSvg(), /exit-target/, 'never infer a target from the old distance');
  e._context.exit_clearance.reason = '<script>';
  assert.doesNotMatch(e._doorSweepPanel(), /<script>/);
}
{
  const e = clearanceEditor();
  Object.assign(e._context.exit_clearance, {cabinet_configured: true, revision: null});
  assert.match(e._exitPanel(), /按防撞范围计算/);
  assert.doesNotMatch(e._exitPanel(), /红框模式|原停车点/);
  assert.match(e._doorSweepSvg(), /data-layer="exit-target" cx="66" cy="72"/);
  assert.match(e._doorLegend(), /出柜停车点/);
  Object.assign(e._context.exit_clearance, {legacy_target: null, revision: 'other'});
  assert.doesNotMatch(e._doorSweepSvg(), /exit-target/);
}
{
  const e = clearanceEditor();
  e.hass = {...e._hass, states:{...e._hass.states,
    'vacuum.test':{attributes:{exit_clearance:{...e._context.exit_clearance,legacy_target:null}}}}};
  assert.doesNotMatch(e._doorSweepPanel(), /相差 5 mm/, 'a changed legacy target invalidates the displayed comparison');
}
{
  const {e, calls, drag} = zoneEditor();
  drag();
  e._context.exit_clearance = clearanceEditor('sweep')._context.exit_clearance;
  assert.doesNotMatch(e._doorSweepPanel(), /legacy-zone-tools|preview-door-sweep|preview-fixed-sweep/);
  assert.match(e._doorSweepPanel(), /无框模式/);
  await e._clearZone();
  await e._saveDraft();
  assert.equal(calls.length, 0, 'sweep mode refuses latent manual zone handlers');
}
{
  const e = clearanceEditor();
  e._physicalChecked = true;
  e.hass = {...e._hass, states:{...e._hass.states,
    'vacuum.test':{attributes:{exit_clearance:{...e._context.exit_clearance,revision:'preview-2'}}}}};
  assert.equal(e._canConfirmDoorSweep(), false, 'a replaced exit revision invalidates the pending physical review');
  assert.doesNotMatch(e._doorSweepSvg(), /exit-target/);
  assert.match(e._doorSweepPanel(), /已过期/);
}
{
  const e = clearanceEditor(), previews = [], saves = [];
  delete e._context.safe_zone;
  assert.match(e._doorSweepPanel(), /preview-fixed-sweep/);
  e._callService = async (...args) => {
    previews.push(args);
    const result = previewResponse('fixed-preview');
    result.response['vacuum.test'].door_sweep.strategy = 'parked_20_v1';
    return result;
  };
  e._hass.callService = async (...args) => saves.push(args);
  e._loadContext = async () => {};
  await e._previewDoorSweep(true);
  assert.equal(previews[0][3].strategy, 'parked_20_v1');
  assert.match(e._doorSweepPanel(), /保存无框候选/);
  assert.doesNotMatch(e._doorSweepSvg(), /exit-target/, 'a new placement must not inherit an older target');
  await e._confirmDoorSweep();
  assert.equal(saves.length, 0);
  e._physicalChecked = true;
  await e._confirmDoorSweep();
  assert.equal(saves[0][1], 'confirm_door_sweep');
  assert.equal(saves[0][2].strategy, 'parked_20_v1', 'save the fixed review separately from legacy geometry');
  assert.equal(saves[0][2].preview_revision, 'fixed-preview');
  assert.equal(saves[0][2].candidate_id, 'candidate-a');
  assert.equal('exit_clearance_mode' in saves[0][2], false);
}
{
  const e = clearanceEditor();
  e._callService = async () => previewResponse('legacy-preview');
  await e._previewDoorSweep(true);
  assert.equal(e._context.door_sweep.preview_revision, null, 'a fixed request must reject a legacy reply');
  assert.equal(e._canConfirmDoorSweep(), false);
}
for (const mode of ['sweep', 'armed', 'locked']) {
  const e = clearanceEditor(mode === 'sweep' ? 'sweep' : 'legacy');
  if (mode !== 'sweep') e._context.exit_clearance.supervision = mode;
  assert.doesNotMatch(e._doorSweepPanel(), /id="preview-fixed-sweep"|id="confirm-door-sweep"/);
  e._context.door_sweep.strategy = 'parked_20_v1';
  assert.equal(e._canConfirmDoorSweep(), false, 'active modes lock the fixed candidate');
  assert.equal(e._canPlaceDoor(), false);
  if (mode === 'armed') assert.match(e._doorSweepPanel(), /5 分钟/);
  if (mode === 'sweep') assert.match(e._doorSweepPanel(), /自动关门未授权/);
  if (mode !== 'sweep') assert.doesNotMatch(e._doorSweepPanel(), /候选仅供比较/);
}
{
  const e = clearanceEditor('sweep');
  e._context.exit_clearance.auto_close = true;
  e._context.exit_clearance.permitted = true;
  e._context.exit_clearance.reason = null;
  assert.match(e._doorSweepPanel(), /自动关门已单独授权/);
  e.hass = {...e._hass, states:{...e._hass.states,
    'vacuum.test':{attributes:{exit_clearance:{...e._context.exit_clearance,target:null}}}}};
  assert.doesNotMatch(e._doorSweepSvg(), /exit-target/, 'live removal of a target revokes its marker');
  assert.match(e._doorSweepPanel(), /已过期/);
}
{
  const e = clearanceEditor();
  e._callService = async () => {
    const result = previewResponse('fixed-preview');
    result.response['vacuum.test'].door_sweep.strategy = 'parked_20_v1';
    return result;
  };
  await e._previewDoorSweep(true);
  e._physicalChecked = true;
  e._hass.callService = async () => {
    e.hass = {...e._hass, states:{...e._hass.states,
      'vacuum.test':{attributes:{exit_clearance:{...e._context.exit_clearance,revision:'fresh'}}}}};
  };
  let read = false;
  e._loadContext = async () => { read = true; };
  await e._confirmDoorSweep();
  assert.equal(read, true, 'an HA update during save must not cancel the subsequent reload');
}

// Replacing innerHTML detaches every old control and drops its focus and capture.
// Record those effects using only the nodes emitted by the component.
function mountedEditor(e = clearanceEditor()) {
  const nodes = new Map();
  let html = '', capture = null;
  const get = id => nodes.get(id);
  e.shadowRoot = {
    getElementById: get,
    get innerHTML() { return html; },
    set innerHTML(markup) {
      html = markup;
      nodes.clear();
      this.activeElement = capture = null;
      for (const [tag, id] of markup.matchAll(/<[^<>]+?\sid="([^"]+)"[^<>]*>/g)) {
        const handlers = {}, attributes = new Map();
        nodes.set(id, {
          id, disabled: /\sdisabled\b/.test(tag), open: /\sopen\b/.test(tag),
          complete: true, naturalWidth: 200, naturalHeight: 100,
          setAttribute(key, value) { attributes.set(key, String(value)); },
          getAttribute(key) { return key === 'src' ? tag.match(/src="([^"]+)"/)?.[1] : attributes.get(key); },
          setPointerCapture(pointerId) { capture = { node: this, pointerId }; },
          hasPointerCapture(pointerId) { return capture?.node === this && capture.pointerId === pointerId; },
          releasePointerCapture() { capture = null; },
          addEventListener(type, fn) { handlers[type] = fn; },
          focus() { e.shadowRoot.activeElement = this; },
          fire(type, event = {}) { return handlers[type]({ type, target: this, currentTarget: this, preventDefault() {}, ...event }); },
        });
      }
    },
  };
  e._loadedSources = true;
  e._vacuumEntities = [e._vacuumEntityId];
  e.narrow = true;
  e.hass = { ...e._hass, states: { ...e._hass.states,
    'vacuum.test': { state: 'docked', attributes: { exit_clearance: e._context.exit_clearance } },
  }};
  const push = updates => { e.hass = { ...e._hass, states: { ...e._hass.states, ...updates } }; };
  return { e, get, push };
}

{
  const { e, get, push } = mountedEditor();
  const menu = get('menu-button'), select = get('vacuum-select');
  assert.match(e.shadowRoot.innerHTML, /<ha-menu-button\b[^>]*id="menu-button"/, 'HA toolbar needs a menu');
  assert.equal(menu.narrow, true, 'menu gets narrow before first render');
  e.narrow = false;
  assert.equal(menu.narrow, false, 'menu tracks layout changes');
  assert.match(e.shadowRoot.innerHTML, /href="\/config\/integrations\/integration\/roborock_plus"/, 'settings link opens this integration');
  for (const variable of ['primary-background-color', 'card-background-color', 'primary-text-color', 'divider-color']) {
    assert.ok(e.shadowRoot.innerHTML.includes('var(--' + variable + ','), 'theme fallback for ' + variable);
  }
  const initial = structuredClone(e._hass.states);
  push({ ...initial, 'sensor.other': { state: '1' }, 'image.other': { state: 'new' },
    'vacuum.test': { ...initial['vacuum.test'], attributes: { ...initial['vacuum.test'].attributes, battery: 50 } } });
  assert.equal(get('vacuum-select'), select, 'unrelated HA changes must preserve controls');
  assert.equal(menu.hass, e._hass, 'menu gets fresh hass even without rendering');
  for (const [id, key] of [['vacuum.test', 'state'], ['image.test', 'state'],
    ['image.test', 'entity_picture'], ['image.test', 'entity_picture_local']]) {
    const before = get('vacuum-select'), current = e._hass.states[id];
    const delta = key === 'state' ? { state: 'idle' } : { attributes: { ...current.attributes, [key]: '/changed.png' } };
    push({ [id]: { ...current, ...delta } });
    assert.notEqual(get('vacuum-select'), before, 'selected change must refresh ' + id + '.' + key);
  }
  push({ 'image.new': { attributes: {} } });
  assert.match(e.shadowRoot.innerHTML, /value="image.new"/, 'new image joins picker');
  e._hass.callWS = async () => ({ 'vacuum.new': { domain: 'roborock_plus' }, 'vacuum.test': { domain: 'roborock_plus' } });
  push({ 'vacuum.new': { attributes: {} } });
  await new Promise(setImmediate);
  assert.match(e.shadowRoot.innerHTML, /value="vacuum.new"/, 'new vacuum refreshes sources');
}

for (const id of ['door-lateral-offset', 'vacuum-select', 'image-select']) {
  const { e, get, push } = mountedEditor();
  const field = get(id);
  assert.ok(field, 'missing control ' + id);
  field.focus();
  field.value = '-12';
  push({ 'image.test': { state: 'fresh', attributes: {} } });
  assert.equal(e.shadowRoot.activeElement, field, 'preserve focus on ' + id);
  assert.equal(get(id).value, '-12', 'pending edits survive a push');
  e.shadowRoot.activeElement = null;
  field.fire('blur');
  await Promise.resolve();
  assert.notEqual(get(id), field, 'apply deferred changes after blur');
}

{
  const { e, get } = mountedEditor();
  const pending = deferred(), field = get('door-lateral-offset');
  field.focus();
  e._hass.callWS = () => pending.promise;
  const earlier = e._loadEntitySources();
  e._hass.callWS = async () => ({ 'vacuum.test': { domain: 'roborock_plus' } });
  await e._loadEntitySources();
  pending.reject(new Error('old source failure'));
  await earlier;
  assert.equal(e.shadowRoot.activeElement, field, 'background discovery preserves focus');
  e.shadowRoot.activeElement = null;
  field.fire('blur');
  assert.doesNotMatch(e.shadowRoot.innerHTML, /old source failure/, 'stale discovery failure cannot hide current sources');
}

for (const change of ['exit', 'image.test', 'vacuum.test']) {
  const { e, get, push } = mountedEditor();
  e._physicalChecked = true;
  get('image-select').focus();
  if (change === 'exit') {
    const exit = { ...e._context.exit_clearance, permitted: true };
    push({ 'vacuum.test': { state: 'docked', attributes: { exit_clearance: exit } } });
  } else {
    const states = { ...e._hass.states };
    delete states[change];
    e.hass = { states, callWS: () => deferred().promise };
  }
  assert.equal(e._physicalChecked, false, 'immediate revocation while focused: ' + change);
  assert.equal(e._canConfirmDoorSweep(), false, 'no stale confirmation');
}

{
  const { e: zone } = zoneEditor();
  delete zone._render;
  const { e, get, push } = mountedEditor(zone);
  const svg = get('editor-svg'), rect = get('draft-rect'), save = get('save-zone');
  assert.ok(rect && save.disabled, 'empty draft and disabled save must exist before drag');
  const point = { pointerId: 3, clientX: 50, clientY: 80 };
  svg.fire('pointerdown', point);
  assert.ok(svg.hasPointerCapture(3), 'keep pointer capture after press');
  push({ 'image.test': { state: 'new', attributes: {} } });
  svg.fire('pointermove', { ...point, clientX: 20, clientY: 30 });
  svg.fire('pointermove', { ...point, pointerId: 7 });
  assert.equal(get('editor-svg'), svg, 'drag must not replace the SVG');
  assert.deepEqual(['x', 'y', 'width', 'height'].map(key => rect.getAttribute(key)),
    ['20', '30', '30', '50'], 'move updates only the captured rectangle');
  assert.ok(save.disabled, 'save waits for pointer release');
  svg.fire('pointerup', point);
  assert.ok(!svg.hasPointerCapture(3) && !get('save-zone').disabled, 'release enables saving a valid draft');
  get('image-select').value = 'image.other';
  get('image-select').fire('change');
  assert.equal(e._draftRect, null, 'changing maps discards the drawn zone');
}

{
  const { e: zone, calls } = zoneEditor();
  delete zone._render;
  zone._context.safe_zone = { min_x: '<unsafe>', max_x: 10, min_y: 20, max_y: 30 };
  const { e, get } = mountedEditor(zone);
  assert.match(e.shadowRoot.innerHTML, /&lt;unsafe&gt;/, 'escape zone coordinates');
  const svg = get('editor-svg'), save = get('save-zone');
  const press = { pointerId: 1, clientX: 10, clientY: 20 };
  for (const end of ['pointercancel', 'lostpointercapture', 'pointerup']) {
    svg.fire('pointerdown', press);
    svg.fire('pointermove', { ...press, clientX: 50, clientY: 60 });
    svg.fire(end, press);
    assert.equal(get('editor-svg'), svg, 'no pending push means no redraw on release');
    assert.equal(save.disabled, end !== 'pointerup', 'only a completed drag enables save: ' + end);
    assert.equal(e._draftRect === null, end !== 'pointerup', 'discard interrupted drag: ' + end);
  }
  svg.fire('pointerdown', press);
  svg.fire('pointermove', { ...press, clientX: 50, clientY: 60 });
  assert.ok(save.disabled, 'new drag disables previous save');
  await e._saveDraft();
  await e._clearZone();
  assert.equal(calls.length, 0, 'no writes during drag');
}

{
  const e = new Editor();
  e._hass = { states: {}, callWS: async () => { throw new Error('offline <failed>'); } };
  await e._loadEntitySources();
  assert.match(e.shadowRoot.innerHTML, /offline &lt;failed&gt;/, 'source failure is visible and escaped');
  e._imageEntities = ['image.<unsafe>'];
  e._vacuumEntities = ['vacuum.<unsafe>'];
  e._canvasHeight = () => 0;
  e._render();
  assert.doesNotMatch(e.shadowRoot.innerHTML, /<unsafe>/, 'escape entity option values and text');
  assert.doesNotMatch(e.shadowRoot.innerHTML, /--ratio:\s*(Infinity|NaN)/, 'zero image height has a safe ratio');
}

console.log('door sweep frontend tests passed');
