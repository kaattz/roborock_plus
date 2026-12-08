"""Offline real-browser regression for proxy caching versus immutable snapshots.

Run explicitly with the cached HA Python. Uses only 127.0.0.1/mock and an
installed Chromium browser; never connects to Home Assistant or devices.
"""
from __future__ import annotations

import base64
import html
import http.server
from io import BytesIO
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]


def png(width: int, color: str) -> bytes:
    output = BytesIO()
    Image.new('RGB', (width, 100), color).save(output, format='PNG')
    return output.getvalue()


def main() -> None:
    browsers = [os.environ.get('CHROME_PATH', ''),
                'C:/Program Files/Google/Chrome/Application/chrome.exe',
                'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe']
    browser = next((p for p in browsers if p and Path(p).is_file()), None)
    assert browser, 'an installed Chromium browser is required; no install or skip'
    old, new = png(100, 'red'), png(200, 'blue')
    snapshot_url = 'data:image/png;base64,' + base64.b64encode(new).decode('ascii')
    component = (ROOT / 'custom_components/roborock_plus/frontend/roborock-plus-safe-zone-editor-v2.js').read_bytes()
    page = '''<!doctype html><meta charset="utf-8"><div id="stage"></div><pre id="result">waiting</pre>
<script src="/mock/component.js"></script><script>
const report=document.querySelector('#result'), stage=document.querySelector('#stage');
const check=(value,message)=>{if(!value)throw new Error(message);};
const load=(url)=>new Promise((resolve,reject)=>{const img=new Image();img.onload=()=>resolve(img);img.onerror=reject;img.src=url;stage.append(img);});
const ready=async(e)=>{for(let n=0;n<100;n++){if(e._hasLoadedSnapshot())return;await new Promise(r=>setTimeout(r,10));}throw new Error('snapshot did not load');};
(async()=>{
 const first=await load('/mock/image.png');
 await fetch('/mock/advance');
 const cached=await load('/mock/image.png');
 check(first.naturalWidth===100&&cached.naturalWidth===100,'proxy cache control must reproduce old pixels');
 const e=document.createElement('roborock-plus-safe-zone-editor');
 e._vacuumEntityId='vacuum.test';e._imageEntityId='image.test';
 e._hass={states:{'image.test':{attributes:{entity_picture:'/mock/image.png'}}}};
 const id='a'.repeat(64),url=SNAPSHOT_URL;
 e._context={vacuum_entity_id:'vacuum.test',image_entity_id:'image.test',image_url:'/mock/image.png',
  image_meta:{width:200,height:100,scale:1},current_map:{flag:0},
  calibration:[{vacuum:{x:0,y:0},map:{x:0,y:0}},{vacuum:{x:100,y:0},map:{x:100,y:0}},{vacuum:{x:0,y:100},map:{x:0,y:-100}}],
  door_sweep:{available:true,can_confirm:true,status:'draft',source_available:true,source_revision:'source-b',
   preview_revision:'review-b',draft_id:'draft-b',image_entity_id:'image.test',image_snapshot_id:id,
   parked_candidate:{id:'candidate-b',x:50,y:-50,source:'robot_position'},dock_position:{x:50,y:-50},
   placement:{heading_deg:0,lateral_offset_mm:0},parameters:{robot_diameter_mm:20},
   image_snapshot:{id,candidate_id:'candidate-b',source_revision:'source-b',image_entity_id:'image.test',data_url:url,width:200,height:100}}};
 e._placement={heading_deg:0,lateral_offset_mm:0};e._alignmentChecked=true;e._contextImageUrl=url;
 stage.append(e);e._render();await ready(e);
 check(e.shadowRoot.getElementById('map-image').naturalWidth===200,'new calibration must display snapshot B');
 check(e._canConfirmDoorSweep(),'matching loaded snapshot should allow physical review');
 e._handleImageLoad({currentTarget:cached},e._contextGeneration,id);
 check(e._canConfirmDoorSweep(),'old proxy load cannot replace current snapshot state');
 const oldNode=e.shadowRoot.getElementById('map-image');
 e._context.door_sweep.image_snapshot.id='b'.repeat(64);
 e._context.door_sweep.image_snapshot_id='b'.repeat(64);
 check(!e._canConfirmDoorSweep(),'new snapshot identity requires a new load');
 e._handleImageLoad({currentTarget:oldNode},e._contextGeneration,id);
 check(!e._canConfirmDoorSweep(),'old snapshot handler cannot authorize same pixels with a new ID');
 e._render();await ready(e);check(e._canConfirmDoorSweep(),'new identity may authorize only after its own load');
 const verifiedSnapshotWidth=e._imageNaturalSize.width;
 const visible=id=>e.shadowRoot.getElementById(id).getClientRects().length>0;
 const render=async()=>{e._render();await ready(e);};
 const parameters={door_type:'swing_single',door_sweep_side:'outside',door_hinge_side:'left',
  parked_body_to_door_gap_mm:0,door_width_mm:600,door_leaf_width_mm:600,robot_diameter_mm:350,safety_margin_mm:100};
 check(!visible('select-door-direction')&&!visible('confirm-door-sweep'),'missing sizes hide later actions');
 check(e.shadowRoot.querySelector('.setup-step').open,'missing sizes open the first step');
 check(!e.shadowRoot.querySelector('.technical-details').open,'technical detail starts collapsed');
 check(e.shadowRoot.querySelector('.settings-link').getAttribute('href')==='/config/integrations','settings entry is available');
 // Exercise HA's real setter, including an update before the async toggle event.
 e._loadedSources=true;
 const disclosure=key=>key==='offset'
  ?e.shadowRoot.getElementById('door-lateral-offset').closest('details')
  :e.shadowRoot.querySelector(key);
 const refresh=async()=>{e.hass={...e._hass};await new Promise(r=>setTimeout(r,30));};
 const sections=['.setup-step','.measurement-help','.technical-details','offset'];
 disclosure('.measurement-help').querySelector('summary').click();
 check(disclosure('.measurement-help').open,'summary click must open measurement help');
 for(let n=0;n<3;n++)await refresh();
 check(disclosure('.measurement-help').open,'HA updates must not collapse measurement help');
 for(const key of sections)disclosure(key).open=true;
 await refresh();
 check(sections.every(key=>disclosure(key).open),'all expanded sections survive render and image load');
 for(const key of sections)disclosure(key).querySelector('summary').click();
 for(let n=0;n<3;n++)await refresh();
 check(sections.every(key=>!disclosure(key).open),'manually closed sections stay closed on HA updates');
 disclosure('.setup-step').open=true;
 disclosure('.measurement-help').open=true;
 await refresh();
 check(disclosure('.measurement-help').open&&!disclosure('.technical-details').open,'sections keep independent state');
 e._context.door_sweep.parameters=parameters;e._invalidateDoorDraft();await render();
 check(visible('select-door-direction')&&!e.shadowRoot.getElementById('select-door-direction').disabled,'complete sizes allow direction selection');
 check(!visible('confirm-door-sweep'),'no preview means no save action');
 Object.assign(e._context.door_sweep,{draft_id:'draft-c',preview_revision:'review-c',can_confirm:true});
 await render();
 check(visible('physical-checked')&&visible('confirm-door-sweep'),'valid preview shows physical review');
 check(e.shadowRoot.getElementById('confirm-door-sweep').disabled,'physical review is not preselected');
 check(e.shadowRoot.getElementById('physical-checked').parentElement.parentElement.textContent.includes('位置可能滞后'),'position warning is visible during review');
 check(e.shadowRoot.getElementById('physical-checked').parentElement.textContent.includes('不超过 90°'),'swing angle limit remains in the visible physical review');
 const physical=e.shadowRoot.getElementById('physical-checked');physical.checked=true;physical.dispatchEvent(new Event('change'));await ready(e);
 check(!e.shadowRoot.getElementById('confirm-door-sweep').disabled,'explicit physical review enables save');
 const get=id=>e.shadowRoot.getElementById(id);
 const originalWidth=get('editor-svg').getBoundingClientRect().width;
 get('select-door-direction').click();
 check(get('editor-svg').getBoundingClientRect().width>originalWidth*2,'select direction automatically zooms the map');
 check(get('door-map-hint').textContent.includes('点击柜门外'),'map prompts for a point outside the door');
 await refresh();
 const svg=get('editor-svg'), image=get('map-image'), bounds=svg.getBoundingClientRect(), photo=image.getBoundingClientRect();
 check(Math.abs(bounds.x-photo.x)<1&&Math.abs(bounds.y-photo.y)<1&&Math.abs(bounds.width-photo.width)<1&&Math.abs(bounds.height-photo.height)<1,'zoom keeps overlays aligned with the snapshot');
 const clicked=new DOMPoint(50,60).matrixTransform(svg.getScreenCTM());
 svg.dispatchEvent(new PointerEvent('pointerdown',{clientX:clicked.x,clientY:clicked.y,bubbles:true}));
 const arrow=e.shadowRoot.querySelector('[data-layer="placement-arrow"]');
 check(Math.abs(e._placement.heading_deg-270)<0.1&&Number(arrow.getAttribute('y2'))>50,'clicked point sets the direction on the zoomed map');
 check(get('door-map-hint').textContent.includes('方向已标出')&&get('editor-svg').getBoundingClientRect().width>originalWidth*2,'arrow feedback remains in the close view');
 check(get('preview-door-sweep').disabled,'changing direction requires another alignment check');
 check(!visible('confirm-door-sweep')&&!e._physicalChecked,'invalidated preview hides save and clears review');
 e._context.door_sweep.geometry={
  footprint_polygons:[[{x:50,y:-50},{x:70,y:-50},{x:50,y:-60}]],
  danger_polygons:[[{x:15,y:-65},{x:85,y:-65},{x:50,y:-82}]]
 };
 await render();
 const footprint=e.shadowRoot.querySelector('[data-layer="door-footprint"]');
 check(footprint.getAttribute('fill')==='url(#door-sweep-hatch)'&&e.shadowRoot.getElementById('door-sweep-hatch'),'door sweep uses a distinct hatch overlay');
 check(getComputedStyle(footprint).strokeWidth==='3px','door sweep boundary is emphasized');
 const viewport=e.shadowRoot.querySelector('.editor').getBoundingClientRect();
 const danger=e.shadowRoot.querySelector('[data-layer="door-danger"]').getBoundingClientRect();
 check(danger.left>=viewport.left&&danger.right<=viewport.right&&danger.top>=viewport.top&&danger.bottom<=viewport.bottom,'zoom fits the full preview');
 // Synthetic events have no active OS pointer to capture. Keep the real
 // pointer handlers and browser projection, and bypass only native capture.
 const drag=(type,x,y)=>{
  const node=get('editor-svg'), screen=new DOMPoint(x,y).matrixTransform(node.getScreenCTM());
  node.setPointerCapture=()=>{};node.releasePointerCapture=()=>{};
  node.dispatchEvent(new PointerEvent(type,{clientX:screen.x,clientY:screen.y,pointerId:1}));
 };
 drag('pointerdown',30,40);drag('pointermove',70,60);drag('pointerup',70,60);
 check(!e._draftRect&&!get('legacy-zone-tools').open,'legacy box cannot be drawn with advanced tools closed');
 e._context.safe_zone={min_x:10,max_x:100,min_y:-85,max_y:-40};
 e._context.zone_editor_snapshot={id:'c'.repeat(64), image_entity_id:'image.test',vacuum_entity_id:'vacuum.test',
  width:200,height:100,calibration:e._context.calibration,image_meta:e._context.image_meta,data_url:url};
 await render();
 check(!e.shadowRoot.querySelector('[data-layer="saved-zone"]'),'saved legacy overlay is hidden by default');
 get('legacy-zone-tools').querySelector('summary').click();await refresh();
 check(visible('save-zone')&&e.shadowRoot.querySelector('[data-layer="saved-zone"]'),'opening advanced tools reveals saved zone and editing');
 get('select-door-direction').click();
 check(!get('legacy-zone-tools').open&&e._selectingDoorDirection,'direction mode closes legacy edit mode');
 get('legacy-zone-tools').querySelector('summary').click();await refresh();
 check(!e._selectingDoorDirection,'opening legacy tools cancels direction selection');
 drag('pointerdown',30,40);drag('pointermove',70,60);drag('pointerup',70,60);
 const box=e._draftRect;
 check(Math.abs(box.x-30)<0.1&&Math.abs(box.y-40)<0.1&&Math.abs(box.width-40)<0.1&&Math.abs(box.height-20)<0.1,'manual box keeps original map coordinates while zoomed');
 get('legacy-zone-tools').querySelector('summary').click();await refresh();
 check(!get('legacy-zone-tools').open&&e._context.safe_zone.min_x===10,'collapsing advanced tools leaves existing protection intact');
 get('toggle-door-map-focus').click();
 check(Math.abs(get('editor-svg').getBoundingClientRect().width-originalWidth)<1,'whole-map button restores original scale');
 get('toggle-door-map-focus').click();
 e._context.door_sweep.dimensions_revision='dimensions-revision-a';
 await render();
 const field=name=>get('door-dimensions-form').elements.namedItem(name);
 check(field('safety_margin_mm').value==='100','same-page editor reads saved dimensions');
 field('door_type').value='lift_up';field('door_type').dispatchEvent(new Event('change',{bubbles:true}));
 check(field('door_panel_height_mm')&&!field('door_leaf_width_mm'),'editing a door type switches relevant measurements');
 get('cancel-door-dimensions').click();
 check(field('door_type').value==='swing_single','cancel restores saved form values');
 field('safety_margin_mm').value='50';field('safety_margin_mm').dispatchEvent(new Event('input',{bubbles:true}));
 await refresh();
 check(field('safety_margin_mm').value==='50'&&get('select-door-direction').disabled,'HA update preserves edited input and suspends calibration');
 get('legacy-zone-tools').querySelector('summary').click();await refresh();
 check(get('save-zone').disabled&&get('clear-zone').disabled,'legacy edits cannot discard unsaved measurements');
 get('legacy-zone-tools').querySelector('summary').click();await refresh();
 let savedDimensions=null;
 e._hass.callWS=async msg=>{savedDimensions=msg;return {updated:true};};
 get('save-door-dimensions').click();await new Promise(r=>setTimeout(r,30));
 check(savedDimensions?.type==='roborock_plus/set_door_dimensions'&&savedDimensions.revision==='dimensions-revision-a'&&savedDimensions.dimensions.safety_margin_mm===50,'same-page submission writes the selected robot dimensions with its revision');
 check(!e._canConfirmDoorSweep()&&!e._canPlaceDoor(),'after save only a newly read context can be used');
 e._invalidateContext();e._render();
 check(!get('toggle-door-map-focus')&&!get('door-map-hint'),'invalidating the snapshot clears close view and selection');
 e._context.door_sweep.parked_candidate_reason='parked_candidate_too_far';e._context.door_sweep.parked_candidate=null;e._render();
 check(e.shadowRoot.getElementById('select-door-direction').disabled,'invalid candidate blocks direction selection');
 check(e.shadowRoot.querySelector('.step-content .setup-notice').textContent.includes('离基站过远'),'candidate error is readable outside technical details');
 check(visible('reload-parked-position'),'reread remains available after invalidation');
 check(e.shadowRoot.querySelector('.editor-card .map-legend'),'legend stays with the map');
 // A late save/load from floor A must not enable edits on floor B.
 const zone={id:'d'.repeat(64),vacuum_entity_id:'vacuum.test',image_entity_id:'image.test',
   data_url:url,width:200,height:100,calibration:e._context.calibration,image_meta:e._context.image_meta};
 e._imageEntities=['image.test','image.other'];e._hass.states['image.other']={attributes:{entity_picture:'/mock/image.png'}};
 e._context.zone_editor_snapshot=zone;e._contextImageUrl=url;e._render();
 if(!get('legacy-zone-tools').open)get('legacy-zone-tools').querySelector('summary').click();
 await refresh();
 drag('pointerdown',30,40);drag('pointermove',70,60);drag('pointerup',70,60);
 check(!get('save-zone').disabled&&get('map-image').getAttribute('src')===url,'a loaded zone snapshot permits editing without a candidate');
 const writes=[];let finish;
 e._hass.callService=async(...args)=>{writes.push(args);return new Promise(resolve=>{finish=resolve;});};
 e._hass.callWS=async()=>{throw new Error('unexpected reload on the new selection');};
 get('save-zone').click();
 check(writes.length===1&&writes[0][2].zone_snapshot_id===zone.id,'save names the snapshot used for drawing');
 const oldImage=get('map-image'), oldGeneration=e._contextGeneration;
 get('image-select').value='image.other';get('image-select').dispatchEvent(new Event('change'));
 finish();await refresh();
 e._handleImageLoad({currentTarget:oldImage},oldGeneration,null,zone.id);
 drag('pointerdown',30,40);drag('pointermove',70,60);drag('pointerup',70,60);
 get('save-zone').click();get('clear-zone').click();
 check(!e._draftRect&&get('save-zone').disabled&&get('clear-zone').disabled&&writes.length===1,'foreign map cannot draw, save or clear with old calibration');
 check(!e.shadowRoot.querySelector('[data-layer="saved-zone"]')&&!e._error,'late replies and loads cannot replace the current view');
 report.textContent=JSON.stringify({proxyBefore:first.naturalWidth,proxyAfter:cached.naturalWidth,snapshotWidth:verifiedSnapshotWidth,staleLoadRejected:true,guidedSteps:true});
})().catch(error=>{report.textContent=JSON.stringify({error:String(error),stack:error.stack});});
</script>'''.replace('SNAPSHOT_URL', json.dumps(snapshot_url)).encode()
    state = {'generation': 1, 'image_requests': 0}

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            if self.path == '/mock':
                content, mime = page, 'text/html'
            elif self.path == '/mock/component.js':
                content, mime = component, 'text/javascript'
            elif self.path == '/mock/advance':
                state['generation'] = 2
                content, mime = b'ok', 'text/plain'
            elif self.path == '/mock/image.png':
                state['image_requests'] += 1
                content, mime = old if state['generation'] == 1 else new, 'image/png'
            else:
                content, mime = b'', 'text/plain'
            # Match HA ImageView: body/content type/length, no cache buster.
            self.send_response(200)
            self.send_header('Content-Type', mime)
            self.send_header('Content-Length', str(len(content)))
            self.end_headers()
            self.wfile.write(content)

    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with tempfile.TemporaryDirectory(prefix='door-snapshot-browser-', ignore_cleanup_errors=True) as profile:
            result = subprocess.run([browser, '--headless=new', '--disable-gpu', '--no-first-run',
                '--disable-background-networking', f'--user-data-dir={profile}', '--dump-dom',
                '--virtual-time-budget=5000', f'http://127.0.0.1:{server.server_port}/mock'],
                capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=30,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            assert result.returncode == 0, result.stderr
            match = re.search(r'<pre id="result">(.*?)</pre>', result.stdout, re.S)
            assert match, result.stdout
            payload = json.loads(html.unescape(match[1]))
            assert payload == {'proxyBefore': 100, 'proxyAfter': 100, 'snapshotWidth': 200,
                               'staleLoadRejected': True, 'guidedSteps': True}, payload
            assert state['image_requests'] == 1, state
            print('PASS: snapshot guards, guided steps, zoomed preview, dimension form and reload gate, legacy tools and stored-zone preservation.')
    finally:
        server.shutdown()
        server.server_close()


if __name__ == '__main__':
    main()
