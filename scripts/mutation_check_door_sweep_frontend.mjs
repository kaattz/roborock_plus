/** Run actual component regressions against isolated safety mutations. No HA. */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { spawnSync } from 'node:child_process';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const test = path.join(root, 'tests/frontend_door_sweep.mjs');
const source = fs.readFileSync(
  path.join(root, 'custom_components/roborock_plus/frontend/roborock-plus-safe-zone-editor-v2.js'),
  'utf8',
).replace(/\r\n/g, '\n');
const out = path.join(root, '.analysis/door-sweep-frontend-mutations');
fs.mkdirSync(out, { recursive: true });

const run = (component) => {
  const env = { ...process.env };
  delete env.DOOR_SWEEP_PREVIEW_DIR;
  delete env.DOOR_SWEEP_COMPONENT;
  if (component) env.DOOR_SWEEP_COMPONENT = component;
  return spawnSync(process.execPath, [test], { cwd: root, env, encoding: 'utf8' });
};

const baseline = run();
assert.equal(baseline.status, 0, `baseline failed:\n${baseline.stdout}\n${baseline.stderr}`);
console.log('Baseline: PASS');

const mutations = [
  ['redraw_every_update', '&& selected === this._selectedState) return;', '&& false) return;', 'unrelated HA changes must preserve controls'],
  ['stale_menu_hass', 'this._hass = hass;\n    this._syncMenu();', 'this._hass = hass;', 'menu gets fresh hass even without rendering'],
  ['menu_ignores_narrow', 'menu.narrow = this._narrow;', 'menu.narrow = false;', 'menu gets narrow before first render'],
  ['miss_vacuum_state', 'vacuum?.state, vacuum?.attributes?.exit_clearance,', 'vacuum?.attributes?.exit_clearance,', 'selected change must refresh vacuum.test.state'],
  ['miss_exit_clearance', 'vacuum?.state, vacuum?.attributes?.exit_clearance,', 'vacuum?.state,', 'immediate revocation while focused: exit'],
  ['miss_image_state', 'image?.state, image?.attributes?.entity_picture,', 'image?.attributes?.entity_picture,', 'selected change must refresh image.test.state'],
  ['miss_picture', 'image?.state, image?.attributes?.entity_picture,', 'image?.state,', 'selected change must refresh image.test.entity_picture'],
  ['miss_local_picture', 'image?.attributes?.entity_picture_local,', '', 'selected change must refresh image.test.entity_picture_local'],
  ['miss_new_image', '&& images.join() === this._imageEntities.join() &&', '&&', 'new image joins picker'],
  ['miss_new_vacuum', 'if (refreshSources) this._loadEntitySources();', 'if (false) this._loadEntitySources();', 'new vacuum refreshes sources'],
  ['allow_deleted_selection', 'if (lostVacuum || lostImage) {', 'if (false) {', 'immediate revocation while focused: image.test'],
  ...['door-lateral-offset', 'vacuum-select', 'image-select'].map(id => {
    const fields = '["door-lateral-offset", "vacuum-select", "image-select"].includes(active?.id)';
    return ['detach_' + id, fields, fields.replace(id, 'unused'), 'preserve focus on ' + id];
  }),
  ['drop_pointer_capture', 'event.currentTarget.setPointerCapture?.(event.pointerId);', '', 'keep pointer capture after press'],
  ['rebuild_while_dragging', 'if (this._dragStart || ["door-lateral-offset",', 'if (["door-lateral-offset",', 'drag must not replace the SVG'],
  ['skip_draft_updates', 'rect.setAttribute(key, String(this._draftRect?.[key] ?? 0));', '', 'move updates only the captured rectangle'],
  ['unsafe_ratio', 'Number.isFinite(ratio) && ratio > 0 ? ratio : 1', 'this._canvasWidth() / this._canvasHeight()', 'zero image height has a safe ratio'],
  ['hidden_source_failure', 'this._escape(this._sourceError)', '""', 'source failure is visible and escaped'],
  ['stale_source_error', 'if (request !== this._sourceRequest) return;\n      this._sourceError', 'this._sourceError', 'stale discovery failure cannot hide current sources'],
  ['raw_zone_values', 'this._escape(this._context.safe_zone.min_x)', 'this._context.safe_zone.min_x', 'escape zone coordinates'],
  ['replace_svg_on_move', 'this._paintDraft();\n  }\n\n  _onPointerUp(event)', 'this._render();\n  }\n\n  _onPointerUp(event)', 'drag must not replace the SVG'],
  ['allow_interrupted_drag', 'event?.type === "pointercancel" || ', '', 'only a completed drag enables save: pointercancel'],
  ['release_without_save', 'if (save) save.disabled = !this._canEditLegacyZone()', 'if (false) save.disabled = !this._canEditLegacyZone()', 'only a completed drag enables save: pointerup'],
  ['reuse_previous_save', 'if (save) save.disabled = true;', '', 'new drag disables previous save'],
  ['proxy_instead_of_candidate_image', 'if (snapshot) return snapshot.data_url;', 'if (false) return snapshot.data_url;', 'calibration must use candidate data URL, never cached proxy'],
  ['stale_preview', 'if (request !== this._previewRequest || generation !== this._contextGeneration || !this._canPlaceDoor()) return;', '// MUTANT: adopt stale preview', 'late preview cannot replace a newer preview'],
  ['missing_preview_revision', 'sweep?.available === true && sweep.can_confirm === true && sweep.preview_revision &&', 'sweep?.available === true && sweep.can_confirm === true &&', 'a candidate without a server preview revision must not confirm'],
  ['unreviewed_alignment', 'this._confirming || !this._canPlaceDoor() || !this._alignmentChecked || !Number.isFinite(this._placement.heading_deg)', 'this._confirming || !this._canPlaceDoor() || !Number.isFinite(this._placement.heading_deg)', 'alignment must be reviewed before any preview'],
  ['skip_physical_check', 'if (!this._canConfirmDoorSweep() || !this._physicalChecked) {', 'if (!this._canConfirmDoorSweep()) {', 'physical review is required'],
  ['stale_exit_revision', 'live.revision !== exit.revision ||', '', 'a replaced exit revision invalidates the pending physical review'],
  ['legacy_reply_for_fixed', 'fixed ? preview.strategy !== "parked_20_v1" :', 'fixed ? false :', 'a fixed request must reject a legacy reply'],
  ['edit_zone_after_switch', 'this._legacyAvailable() && this._legacyZoneExpanded &&', 'this._legacyZoneExpanded &&', 'sweep mode refuses latent manual zone handlers'],
  ['fixed_save_loses_strategy', 'physical_checked: true,\n        ...(fixed ? { strategy: "parked_20_v1" } : {}),', 'physical_checked: true,', 'save the fixed review separately from legacy geometry'],
];

for (const [name, find, replacement, expected] of mutations) {
  assert.equal(source.split(find).length, 2, `${name}: mutation must have one exact target`);
  const file = path.join(out, `${name}.js`);
  fs.writeFileSync(file, source.replace(find, replacement));
  const result = run(file), output = `${result.stdout}\n${result.stderr}`;
  assert.notEqual(result.status, 0, `${name}: mutation survived`);
  assert.match(output, /AssertionError/, `${name}: execution error is not a caught mutation`);
  assert.ok(output.includes(expected), `${name}: failed for an unrelated reason:\n${output}`);
  console.log(`${name}: CAUGHT by ${expected}`);
}
console.log(`${mutations.length}/${mutations.length} safety mutations caught by actual frontend tests`);
