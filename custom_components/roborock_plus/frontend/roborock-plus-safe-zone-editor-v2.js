class RoborockPlusSafeZoneEditor extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._hass = null;
    this._vacuumEntities = [];
    this._imageEntities = [];
    this._vacuumEntityId = "";
    this._imageEntityId = "";
    this._context = null;
    this._draftRect = null;
    this._dragStart = null;
    this._activePointerId = null;
    this._loadedSources = false;
    this._error = "";
    this._notice = "";
    this._imageNaturalSize = null;
    this._contextImageUrl = null;
    this._loadedImageUrl = null;
    this._writingZone = false;
    this._contextGeneration = 0;
    this._loadingContext = false;
    this._confirmationRequest = null;
    this._physicalChecked = false;
    this._confirming = false;
    this._placement = { heading_deg: null, lateral_offset_mm: 0 };
    this._placementSource = "initial";
    this._alignmentChecked = false;
    this._selectingDoorDirection = false;
    this._focusDoorMap = false;
    this._previewRequest = null;
    this._previewing = false;
    this._legacyZoneExpanded = false;
  }

  set hass(hass) {
    this._hass = hass;
    if (!this._loadedSources) {
      this._loadedSources = true;
      this._loadEntitySources();
    }
    this._render();
  }

  _imageSelectionStorageKey(vacuumEntityId) {
    return `roborock_plus:image_entity:${vacuumEntityId}`;
  }

  _loadPersistedImageEntity(vacuumEntityId) {
    if (!vacuumEntityId) return "";
    try {
      return (
        window.localStorage.getItem(
          this._imageSelectionStorageKey(vacuumEntityId)
        ) || ""
      );
    } catch (_err) {
      return "";
    }
  }

  _persistImageEntity(vacuumEntityId, imageEntityId) {
    if (!vacuumEntityId || !imageEntityId) return;
    try {
      window.localStorage.setItem(
        this._imageSelectionStorageKey(vacuumEntityId),
        imageEntityId
      );
    } catch (_err) {
      // Ignore storage failures.
    }
  }

  _sortedImageEntitiesForVacuum(vacuumEntityId) {
    const vacuumObjectId = vacuumEntityId?.split(".", 2)[1] || "";
    return [...this._imageEntities].sort((left, right) => {
      const leftScore = left.includes(vacuumObjectId) ? 0 : 1;
      const rightScore = right.includes(vacuumObjectId) ? 0 : 1;
      if (leftScore !== rightScore) return leftScore - rightScore;
      return left.localeCompare(right);
    });
  }

  async _callService(domain, service, target = {}, serviceData = {}) {
    return this._hass.callWS({
      type: "call_service",
      domain,
      service,
      target,
      service_data: serviceData,
      return_response: true,
    });
  }

  _unwrapEntityServiceResponse(response) {
    if (!response || typeof response !== "object") return response;
    if (
      this._vacuumEntityId &&
      Object.prototype.hasOwnProperty.call(response, this._vacuumEntityId)
    ) {
      return response[this._vacuumEntityId];
    }
    const keys = Object.keys(response);
    if (keys.length === 1) {
      return response[keys[0]];
    }
    return response;
  }

  async _loadEntitySources() {
    if (!this._hass) return;
    const sources = await this._hass.callWS({ type: "entity/source" });
    this._vacuumEntities = Object.entries(sources)
      .filter(
        ([entityId, source]) =>
          entityId.startsWith("vacuum.") && source.domain === "roborock_plus"
      )
      .map(([entityId]) => entityId)
      .sort();
    this._imageEntities = Object.keys(this._hass.states)
      .filter((entityId) => entityId.startsWith("image."))
      .sort();

    if (!this._vacuumEntityId && this._vacuumEntities.length > 0) {
      this._vacuumEntityId = this._vacuumEntities[0];
    }
    if (!this._imageEntityId && this._vacuumEntityId) {
      const persisted = this._loadPersistedImageEntity(this._vacuumEntityId);
      if (persisted && this._imageEntities.includes(persisted)) {
        this._imageEntityId = persisted;
      }
    }
    if (this._vacuumEntityId) {
      await this._loadContext();
      return;
    }
    this._render();
  }

  _currentImageUrl() {
    if (!this._hass || !this._context) return null;
    if (this._legacyZoneExpanded) {
      const zone = this._zoneSnapshot();
      if (zone) return zone.data_url;
    }
    const snapshot = this._imageSnapshot();
    if (snapshot) return snapshot.data_url;
    const selectedEntityId = this._imageEntityId || this._context.image_entity_id;
    if (!selectedEntityId) return null;
    const state = this._hass.states[selectedEntityId];
    return state?.attributes?.entity_picture ||
      (selectedEntityId === this._context.image_entity_id ? this._context.image_url : null);
  }

  _zoneSnapshot() {
    const ctx = this._context, zone = ctx?.zone_editor_snapshot;
    if (!zone || ctx.vacuum_entity_id !== this._vacuumEntityId || zone.vacuum_entity_id !== this._vacuumEntityId ||
        ctx.image_entity_id !== this._imageEntityId || zone.image_entity_id !== this._imageEntityId ||
        !zone.image_meta || !Array.isArray(zone.calibration) || zone.calibration.length < 3 ||
        typeof zone.data_url !== "string" || !zone.data_url.startsWith("data:image/png;base64,")) return null;
    return zone;
  }

  _loadedZoneSnapshot() {
    const zone = this._zoneSnapshot();
    return zone && this._loadedImageUrl === zone.data_url &&
      this._currentImageUrl() === zone.data_url &&
      this._imageNaturalSize?.width > 0 && this._imageNaturalSize?.height > 0 ? zone : null;
  }

  _displayedZoneSnapshot() {
    const zone = this._loadedZoneSnapshot(), img = this.shadowRoot.getElementById("map-image");
    return zone && img?.complete && img.getAttribute("src") === zone.data_url &&
      img.naturalWidth > 0 && img.naturalHeight > 0 ? zone : null;
  }

  _imageSnapshot() {
    const sweep = this._context?.door_sweep;
    const candidate = this._parkedCandidate();
    const dataUrl = sweep?.image_data_url;
    if (!candidate || typeof dataUrl !== "string" || !dataUrl.startsWith("data:image/png;base64,") ||
      sweep.image_entity_id !== this._imageEntityId ||
      this._context.vacuum_entity_id !== this._vacuumEntityId) return null;
    return { data_url: dataUrl };
  }

  _hasLoadedSnapshot() {
    const snapshot = this._imageSnapshot();
    return !!(snapshot &&
      this._contextImageUrl === snapshot.data_url && this._loadedImageUrl === snapshot.data_url &&
      this._imageNaturalSize?.width > 0 && this._imageNaturalSize?.height > 0);
  }

  _backendCanvasWidth(meta = this._context?.image_meta) {
    if (!meta) return 1;
    const angle = (meta.rotation || 0) * Math.PI / 180;
    return (Math.abs((meta.width || 1) * Math.cos(angle)) + Math.abs((meta.height || 1) * Math.sin(angle))) * (meta.scale || 1);
  }

  _backendCanvasHeight(meta = this._context?.image_meta) {
    if (!meta) return 1;
    const angle = (meta.rotation || 0) * Math.PI / 180;
    return (Math.abs((meta.height || 1) * Math.cos(angle)) + Math.abs((meta.width || 1) * Math.sin(angle))) * (meta.scale || 1);
  }

  _canvasWidth() {
    return this._imageNaturalSize?.width || this._backendCanvasWidth();
  }

  _canvasHeight() {
    return this._imageNaturalSize?.height || this._backendCanvasHeight();
  }

  _backendToDisplay(point, meta) {
    return {
      x: point.x * (this._canvasWidth() / this._backendCanvasWidth(meta)),
      y: point.y * (this._canvasHeight() / this._backendCanvasHeight(meta)),
    };
  }

  _scaledCalibration(source = this._context) {
    const calibration = source?.calibration;
    if (!calibration || calibration.length < 3) return null;
    return calibration.map((item) => ({
      vacuum: item.vacuum,
      map: this._backendToDisplay(item.map, source.image_meta),
    }));
  }

  _project(point, from, to, source) {
    const calibration = this._scaledCalibration(source);
    if (!point || !calibration || calibration.length < 3) return null;
    const [a, b, c] = calibration;
    const points = [point, a[from], b[from], c[from], a[to], b[to], c[to]];
    if (points.some((p) => !p || !Number.isFinite(p.x) || !Number.isFinite(p.y))) return null;
    const ux = b[from].x - a[from].x, uy = b[from].y - a[from].y;
    const vx = c[from].x - a[from].x, vy = c[from].y - a[from].y;
    const tx = b[to].x - a[to].x, ty = b[to].y - a[to].y;
    const sx = c[to].x - a[to].x, sy = c[to].y - a[to].y;
    const determinant = ux * vy - uy * vx;
    if (Math.abs(determinant) < 1e-12 || Math.abs(tx * sy - ty * sx) < 1e-12) return null;
    const dx = point.x - a[from].x, dy = point.y - a[from].y;
    const u = (dx * vy - dy * vx) / determinant;
    const v = (ux * dy - uy * dx) / determinant;
    return { x: a[to].x + u * tx + v * sx, y: a[to].y + u * ty + v * sy };
  }

  _mapToImage(vacuumPoint) {
    return this._project(vacuumPoint, "vacuum", "map");
  }

  _imageToMap(imagePoint) {
    return this._project(imagePoint, "map", "vacuum");
  }

  _escape(value) {
    return String(value ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }

  _doorReason(reason) {
    return ({
      geometry_unconfirmed: "门几何尚未配置完整或尚未现场确认。",
      dock_position_unavailable: "真实基站参考点不可用，不使用默认坐标代替。",
      map_calibration_unverified: "地图坐标校准无法核实。",
      map_source_unverified: "底图与当前机器人、楼层或地图来源无法匹配。",
      zone_does_not_cover_sweep: "原危险区未覆盖完整的紫色禁入范围，请核对两区；系统不会自动修改原区。",
      geometry_confirmation_changed: "参数或地图参考点已变化，需要重新核对。",
      door_reference_review_required: "旧版确认需要更新一次。机器人停靠后点「重新读取」，核对机身圆圈、柜门方向和预览，再点「保存防撞设置」。",
      dock_reference_drift: "基站参考点的偏移已超过安全余量。请现场核对基站是否移动及地图定位。",
      map_coordinates_changed: "当前地图坐标与保存的基准不一致，返航开门保持暂停。",
      physical_check_required: "请先完成现场核对。",
      preview_changed: "预览已过期，请重新加载并核对。",
      invalid_parked_position: "停靠机身中心无效，请核对坐标，不能用基站标记代替。",
      dock_inside_sweep: "停靠机身与门运动范围重叠，请核对测量值和实际布局。",
      geometry_calibration_requires_docked: "机器人须确实停靠基站，才能确认停靠机身位置。",
      position_unverifiable: "未取得本次暂停后的有效位置，保持暂停。",
      position_timeout: "读取位置超时，请重新读取。",
      parked_candidate_expired: "停靠位置候选已过期，请重新读取并核对。",
      parked_candidate_changed: "停靠位置候选或配置已变化，请重新读取并核对。",
      parked_candidate_too_far: "石头原始地图坐标停留在上次清扫位置（离基站过远），暂不可重新标定；不影响已保存的防撞保护。如需重标定，请在下次清扫回站后点「重新读取」。",
      door_sweep_draft_changed: "预览草稿已过期或变化，请重新生成并核对。",
      alignment_confirmation_required: "请确认出库箭头及门中心居中或实际偏移。",
      invalid_door_placement: "出库方向或门中心偏移无效，请重新选择和核对。",
      geometry_calibration_update_required: "旧几何须重新测量停靠机身间隙并在地图确认。",
      image_snapshot_unavailable: "本次地图未生成有效底图快照，请重新读取；旧底图不能用于确认。",
      image_snapshot_required: "原确认缺少底图快照，请重新读取停靠位置并核对确认。",
      image_snapshot_changed: "底图快照与候选或草稿不一致，请重新读取并核对。",
      map_reference_required: "本次读取缺少墙格基准。请重新读取并核对后保存。",
      parked_candidate_required: "请先读取有效的原始停靠机器人坐标。",
      invalid_door_geometry: "门型或尺寸无效，请核对集成设置里的实际测量值。",
    })[reason] || reason;
  }

  _parkedCandidate() {
    const candidate = this._context?.door_sweep?.parked_candidate;
    return candidate && typeof candidate.id === "string" && candidate.id &&
      candidate.source === "robot_position" && Number.isFinite(candidate.x) && Number.isFinite(candidate.y)
      ? candidate : null;
  }

  _invalidateContext() {
    this._invalidateDoorDraft();
    this._alignmentChecked = false;
    this._selectingDoorDirection = false;
    this._focusDoorMap = false;
    this._contextGeneration += 1;
    this._physicalChecked = false;
    this._confirmationRequest = null;
    this._confirming = false;
    this._loadingContext = false;
    this._contextImageUrl = null;
    this._loadedImageUrl = null;
    this._writingZone = false;
    this._draftRect = null;
    this._dragStart = null;
    this._activePointerId = null;
    if (this._context?.door_sweep) {
      this._context.door_sweep.parked_candidate = null;
    }
    if (this._context) this._context.zone_editor_snapshot = null;
  }

  _canConfirmDoorSweep() {
    const sweep = this._context?.door_sweep;
    const imageId = this._imageEntityId || this._context?.image_entity_id;
    return !!(!this._loadingContext && this._parkedCandidate() &&
      this._hasLoadedSnapshot() &&
      !this._previewing && this._alignmentChecked &&
      sweep.placement?.heading_deg === this._placement.heading_deg &&
      sweep.placement?.lateral_offset_mm === this._placement.lateral_offset_mm &&
      sweep?.available === true && sweep.can_confirm === true && sweep.preview_revision &&
      sweep.image_entity_id && imageId === sweep.image_entity_id &&
      this._context.vacuum_entity_id === this._vacuumEntityId &&
      this._contextImageUrl && this._contextImageUrl === this._currentImageUrl() &&
      this._loadedImageUrl === this._contextImageUrl && this._imageNaturalSize?.width > 0 && this._imageNaturalSize?.height > 0 &&
      this._mapToImage(sweep.dock_position));
  }

  _invalidateDoorDraft() {
    this._previewRequest = null;
    this._previewing = false;
    this._physicalChecked = false;
    this._confirmationRequest = null;
    this._confirming = false;
    if (this._context?.door_sweep) {
      Object.assign(this._context.door_sweep, { preview_revision: null, can_confirm: false, geometry: null });
    }
  }

  _canPlaceDoor() {
    const sweep = this._context?.door_sweep;
    return !!(!this._loadingContext && this._parkedCandidate() && sweep?.source_available === true &&
      this._hasLoadedSnapshot() &&
      this._context.vacuum_entity_id === this._vacuumEntityId && sweep.image_entity_id === this._imageEntityId &&
      this._contextImageUrl && this._contextImageUrl === this._currentImageUrl() &&
      this._loadedImageUrl === this._contextImageUrl && this._imageNaturalSize?.width > 0 && this._imageNaturalSize?.height > 0 &&
      this._mapToImage(this._parkedCandidate()));
  }

  _setDoorHeadingAt(imagePoint) {
    if (!this._canPlaceDoor() || this._confirming) return;
    const point = this._imageToMap(imagePoint), origin = this._parkedCandidate();
    if (!point || Math.hypot(point.x - origin.x, point.y - origin.y) < 1) return;
    this._invalidateDoorDraft();
    this._placement.heading_deg = (Math.atan2(point.y - origin.y, point.x - origin.x) * 180 / Math.PI + 360) % 360;
    this._placementSource = "manual";
    this._alignmentChecked = false;
    this._selectingDoorDirection = false;
    this._render();
  }

  async _previewDoorSweep() {
    if (this._confirming || !this._canPlaceDoor() || !this._alignmentChecked || !Number.isFinite(this._placement.heading_deg) || !Number.isFinite(this._placement.lateral_offset_mm)) return;
    this._invalidateDoorDraft();
    const request = {}, generation = this._contextGeneration, candidateId = this._parkedCandidate().id;
    const placement = { ...this._placement };
    this._previewRequest = request;
    this._previewing = true;
    this._error = "";
    this._render();
    try {
      const result = await this._callService("roborock_plus", "preview_door_sweep", { entity_id: this._vacuumEntityId }, {
        candidate_id: candidateId, ...placement, alignment_confirmed: true,
      });
      if (request !== this._previewRequest || generation !== this._contextGeneration || !this._canPlaceDoor()) return;
      const preview = this._unwrapEntityServiceResponse(result.response)?.door_sweep;
      if (!preview || preview.parked_candidate?.id !== candidateId) throw new Error("preview_changed");
      this._context.door_sweep = { ...this._context.door_sweep, ...preview };
    } catch (err) {
      if (request === this._previewRequest) this._error = this._doorReason(err?.message || String(err));
    } finally {
      if (request === this._previewRequest) {
        this._previewRequest = null;
        this._previewing = false;
        this._render();
      }
    }
  }

  _doorPolygon(points, layer, color, opacity = 0.16, fill = color, source) {
    if (!Array.isArray(points) || points.length < 3) return "";
    const projected = points.map((point) => this._project(point, "vacuum", "map", source));
    if (projected.some((point) => !point)) return "";
    return `<polygon data-layer="${layer}" points="${projected.map((p) => `${p.x},${p.y}`).join(" ")}" fill="${fill}" fill-opacity="${opacity}" stroke="${color}" stroke-width="2" pointer-events="none"></polygon>`;
  }

  _doorSweepSvg() {
    const sweep = this._context?.door_sweep;
    const imageId = this._imageEntityId || this._context?.image_entity_id;
    const hasSnapshot = !!this._imageSnapshot();
    const showSavedGeometry = !!(sweep?.confirmed === true && sweep.geometry);
    if (!sweep || (!hasSnapshot && !showSavedGeometry) || imageId !== sweep.image_entity_id ||
        this._context.vacuum_entity_id !== this._vacuumEntityId) return "";
    const geometry = sweep.geometry || {};
    const polygons = (geometry.danger_polygons || []).map((p) => this._doorPolygon(p, "door-danger", "#a855f7"));
    polygons.push(...(geometry.footprint_polygons || []).map((p) => this._doorPolygon(p, "door-footprint", "#ff55b9", 0.9, "url(#door-sweep-hatch)")));
    for (const [line, color, arrow] of [[geometry.door_line, "#22d3ee", false], [geometry.direction_line, "#22d3ee", true]]) {
      if (!Array.isArray(line) || line.length !== 2) continue;
      const [a, b] = line.map((p) => this._mapToImage(p));
      if (a && b) polygons.push(`<line x1="${a.x}" y1="${a.y}" x2="${b.x}" y2="${b.y}" stroke="${color}" stroke-width="3" ${arrow ? 'marker-end="url(#door-arrow)"' : ""} pointer-events="none"></line>`);
    }
    const dock = this._mapToImage(sweep.dock_position);
    if (dock) polygons.push(`<circle data-layer="dock-reference" cx="${dock.x}" cy="${dock.y}" r="5" fill="#22d3ee" pointer-events="none"></circle>`);
    const candidate = hasSnapshot ? this._parkedCandidate() : null;
    if (candidate) {
      const circle = (radius) => Array.from({ length: 65 }, (_, i) => ({
        x: candidate.x + radius * Math.cos(i * Math.PI / 32), y: candidate.y + radius * Math.sin(i * Math.PI / 32),
      }));
      if (Number.isFinite(geometry.radius_mm) && geometry.radius_mm > 0) {
        polygons.push(this._doorPolygon(circle(geometry.radius_mm), "parked-clearance", "#94a3b8", 0.02));
      }
      const bodyRadius = (sweep.parameters?.robot_diameter_mm ?? geometry.parameters?.robot_diameter_mm) / 2;
      if (Number.isFinite(bodyRadius) && bodyRadius > 0) {
        polygons.push(this._doorPolygon(circle(bodyRadius), "parked-robot", "#f8fafc", 0.1));
      }
      if (Number.isFinite(this._placement.heading_deg)) {
        const angle = this._placement.heading_deg * Math.PI / 180;
        const length = Math.max(bodyRadius * 2 || 0, 200);
        const a = this._mapToImage(candidate), b = this._mapToImage({ x: candidate.x + length * Math.cos(angle), y: candidate.y + length * Math.sin(angle) });
        if (a && b) polygons.push(`<line data-layer="placement-arrow" x1="${a.x}" y1="${a.y}" x2="${b.x}" y2="${b.y}" stroke="#22d3ee" stroke-width="3" marker-end="url(#door-arrow)" pointer-events="none"></line>`);
      }
    }
    return `<defs>
      <marker id="door-arrow" markerWidth="6" markerHeight="6" refX="5" refY="3" orient="auto"><path d="M0,0 L6,3 L0,6" fill="#22d3ee"></path></marker>
      <pattern id="door-sweep-hatch" width="10" height="10" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">
        <rect width="10" height="10" fill="#4a1338" fill-opacity="0.45"></rect>
        <path d="M0,0 V10" stroke="#ffd5ef" stroke-width="4"></path>
      </pattern>
    </defs>${polygons.join("")}`;
  }

  _doorMapView() {
    const sweep = this._context?.door_sweep;
    let anchorPoint = null;
    if (this._hasLoadedSnapshot()) {
      anchorPoint = this._parkedCandidate();
    } else if (sweep?.confirmed === true && sweep.geometry?.center &&
        this._loadedImageUrl && this._loadedImageUrl === this._currentImageUrl() &&
        this._imageNaturalSize?.width > 0 && this._imageNaturalSize?.height > 0) {
      anchorPoint = sweep.geometry.center;
    }
    if (!anchorPoint) return null;
    const anchor = this._mapToImage(anchorPoint);
    const width = this._canvasWidth(), height = this._canvasHeight();
    if (!anchor || anchor.x < 0 || anchor.y < 0 || anchor.x > width || anchor.y > height) return null;
    if (!this._focusDoorMap) return { transform: "none" };

    // Leave room around the anchor for the returned preview, including its
    // expanded collision boundary. The map and SVG share this one transform.
    const geometry = this._context.door_sweep.geometry || {};
    const shapes = [...(geometry.footprint_polygons || []), ...(geometry.danger_polygons || [])];
    let zoom = 4;
    for (const point of shapes.flat()) {
      const projected = this._mapToImage(point);
      if (!projected) continue;
      zoom = Math.min(zoom, width / (2.4 * Math.abs(projected.x - anchor.x)),
        height / (2.4 * Math.abs(projected.y - anchor.y)));
    }
    zoom = Math.max(1, zoom);
    const shift = (coordinate, size) => Math.min(0, Math.max(1 - zoom, 0.5 - zoom * coordinate / size)) * 100;
    return { transform: `translate(${shift(anchor.x, width)}%, ${shift(anchor.y, height)}%) scale(${zoom})` };
  }

  _doorMissingFields() {
    // A display checklist only; the server still validates the full geometry.
    const p = this._context?.door_sweep?.parameters || {}, missing = [];
    const number = (key, label, zero = false) => {
      if (!Number.isFinite(p[key]) || p[key] > 65535 || (zero ? p[key] < 0 : p[key] <= 0)) missing.push(label);
    };
    if (!["swing_single", "swing_double", "lift_up"].includes(p.door_type)) missing.push("门型");
    if (!["inside", "outside", "both"].includes(p.door_sweep_side)) missing.push("开门方向");
    number("parked_body_to_door_gap_mm", "机身到柜门的间隙", true);
    number("door_width_mm", "门宽");
    number("robot_diameter_mm", "机器人直径");
    number("safety_margin_mm", "安全余量");
    if (p.door_type === "swing_single") {
      number("door_leaf_width_mm", "单扇长度");
      if (!["left", "right"].includes(p.door_hinge_side)) missing.push("铰链侧");
    } else if (p.door_type === "swing_double") {
      number("door_left_leaf_width_mm", "左扇长度");
      number("door_right_leaf_width_mm", "右扇长度");
    } else if (p.door_type === "lift_up") number("door_panel_height_mm", "上翻门板长度");
    return missing;
  }

  _doorLegend() {
    if (!this._context?.door_sweep) return "";
    return `<div class="map-legend" aria-label="地图图例">
      <span><i style="background:#fff"></i>机身</span><span><i style="background:#94a3b8"></i>安全余量</span>
      <span><i class="direction-key" aria-hidden="true">➜</i>出柜方向</span>
      <span><i class="sweep-key"></i>门扇活动范围（斜线）</span>
      <span><i style="background:#a855f7"></i>机器人中心禁入区</span>
      ${this._legacyZoneExpanded ? '<span><i style="background:#ef4444"></i>原危险区</span>' : ''}</div>`;
  }

  _doorSweepPanel() {
    const sweep = this._context?.door_sweep;
    if (!sweep) return "";
    const candidate = this._parkedCandidate();
    const invalidStatus = sweep.configuration_confirmed ? "配置已保存，地图坐标待核实" : "需重新核对";
    const status = ({ unconfigured: "待设置", draft: "待核对", ready: "已保存", invalid: invalidStatus })[sweep.status] || "暂不可用";
    const parameters = sweep.parameters || {};
    const model = ({ swing_single: "单扇平开门", swing_double: "双扇平开门", lift_up: "固定顶铰链上翻门" })[parameters.door_type] || "门型未填写";
    const dimensions = Object.entries({ door_width_mm: "门宽", door_leaf_width_mm: "单扇长度", door_left_leaf_width_mm: "左扇长度", door_right_leaf_width_mm: "右扇长度", door_panel_height_mm: "顶铰链到最远边长度" })
      .filter(([key]) => Number.isFinite(parameters[key]))
      .map(([key, label]) => `${label} ${this._escape(parameters[key])} mm`).join("；");
    const side = ({ outside: "向门外", inside: "向柜内", both: "两侧" })[parameters.door_sweep_side] || "未填写";
    const hinge = ({ left: "左铰链", right: "右铰链" })[parameters.door_hinge_side] || "";
    const placementSource = ({ saved_confirmation: "上次已保存方向／偏移", legacy_configuration: "旧配置方向／偏移", manual: "本次选择的方向／偏移", initial: "首次居中建议 0 mm" })[this._placementSource] || "已保存方向／偏移";
    const missing = this._doorMissingFields(), needsSizes = missing.length > 0;
    const canPlace = !needsSizes && this._canPlaceDoor(), canReview = !needsSizes && this._canConfirmDoorSweep();
    const needsNewReference = sweep.reason === 'door_reference_review_required';
    const issue = sweep.parked_candidate_reason || (!needsNewReference && !['geometry_unconfirmed', 'parked_candidate_required'].includes(sweep.reason) ? sweep.reason : null);
    const issueText = issue && (this._doorReason(issue) === issue ? "暂时无法完成核对，请重新读取；技术详情中可查看原因。" : this._doorReason(issue));
    const values = `机身到门 ${this._escape(parameters.parked_body_to_door_gap_mm ?? '未填写')} mm · 直径 ${this._escape(parameters.robot_diameter_mm ?? '未填写')} mm · 余量 ${this._escape(parameters.safety_margin_mm ?? '未填写')} mm`;
    const doorCondition = parameters.door_type === 'lift_up' ? '上翻门为固定顶铰链' : '平开门开角不超过 90°';
    let wallReferenceStatus = '';
    if (sweep.map_reference_reason) {
      wallReferenceStatus = '本次墙格基准不可用。';
    } else if (sweep.map_reference) {
      wallReferenceStatus = sweep.confirmed ? '墙格基准已随确认保存。' : '保存时将记录墙格基准。';
    }
    const recalibrationBody = `
      <section class="setup-step"><h3>② 在地图上标出柜门方向</h3>
        ${needsSizes ? '<div class="helper">先完成第 1 步，再在右侧地图核对位置和方向。</div>' : ''}
        <div class="step-content" ${needsSizes ? 'hidden' : ''}>
          ${issueText ? `<div class="setup-notice" role="status">${this._escape(issueText)}</div>` : ''}
          <div class="helper">${this._loadingContext ? '正在读取停靠位置…' : canPlace ? '已读到停靠位置。先核对圆圈与实物是否一致，再朝柜门外点一下。' : '请让机器人停靠基站，再重新读取位置和地图。'}</div>
          <button id="select-door-direction" ${!canPlace || this._confirming ? 'disabled' : ''}>${this._selectingDoorDirection ? '取消选点' : Number.isFinite(this._placement.heading_deg) ? '重新选择出柜方向' : '选择出柜方向'}</button>
          <details id="door-offset-details"><summary>柜门不居中？调整左右位置</summary><label>面对门外，门中心向右为正、向左为负（mm）<input id="door-lateral-offset" type="number" value="${this._escape(this._placement.lateral_offset_mm)}" ${this._confirming ? 'disabled' : ''}></label><div class="helper">0 表示柜门与机器人居中；请按实物核对。</div></details>
          <label class="review-check"><input id="alignment-checked" type="checkbox" ${this._alignmentChecked ? 'checked' : ''} ${!canPlace || !Number.isFinite(this._placement.heading_deg) || this._confirming ? 'disabled' : ''}>箭头朝向柜门外，柜门左右位置也已核对。</label>
          <button id="preview-door-sweep" ${!canPlace || !this._alignmentChecked || this._previewing || this._confirming ? 'disabled' : ''}>${this._previewing ? '正在生成预览…' : '预览防撞范围'}</button>
        </div>
      </section>
      <section class="setup-step"><h3>③ 核对并保存</h3>
        ${!canReview ? `<div class="helper">${needsSizes ? '完成尺寸和地图核对后，这里会显示保存选项。' : '完成第 2 步并生成有效预览后，再核对保存。'}</div>` : ''}
        <div class="step-content" ${!canReview ? 'hidden' : ''}>
          <div class="helper">${model} · ${side}${hinge ? ` · ${hinge}` : ''}<br>${dimensions}<br>${values}</div>
          <div class="setup-notice">位置可能滞后。白色圆圈的中心或大小与实物不符时，不要确认。</div>
          <label class="review-check"><input id="physical-checked" type="checkbox" ${this._physicalChecked ? 'checked' : ''} ${!canReview || this._confirming ? 'disabled' : ''}>我已现场核对尺寸、余量和方向；${doorCondition}；机身可按圆形计算，白色圆圈的中心和大小与停靠机身一致。</label>
          <button id="confirm-door-sweep" class="btn-primary" ${!canReview || !this._physicalChecked || this._confirming ? 'disabled' : ''}>保存防撞设置</button>
        </div>
      </section>
      <div class="actions"><button id="reload-parked-position" ${this._loadingContext || this._confirming ? 'disabled' : ''}>重新读取</button></div>`;
    const isConfirmedReady = sweep.confirmed === true && !needsSizes;
    return `<div class="panel door-setup"><strong>柜门防撞设置 · ${status}</strong>
      <div class="helper">${isConfirmedReady ? '当前防撞设置已生效，地图已叠加显示保存的防撞范围，无需重新标定。' : '填写尺寸 → 标出方向 → 核对保存。设置过程不会让机器人或门动作。'}</div>
      ${needsNewReference ? `<div class="setup-notice" role="status">${this._doorReason(sweep.reason)}</div>` : ''}
      <details id="door-size-details" class="setup-step" ${needsSizes ? 'open' : ''}>
        <summary>① 填写门和机器人尺寸${needsSizes ? '' : ' · 已填写'}</summary>
        ${needsSizes ? `<div class="setup-notice"><strong>先补齐安装尺寸</strong><p>请填写或修正：${missing.join('、')}。</p></div>` : ''}
        <div class="helper">${model} · ${side}${hinge ? ` · ${hinge}` : ''}<br>${dimensions}<br>${values}</div>
        <a class="settings-link" href="/config/integrations" target="_blank" rel="noopener noreferrer">${needsSizes ? '去填写尺寸' : '修改尺寸'}</a>
        <div class="helper">打开 Roborock Plus 的配置 → 车库控制。设置后回来点击「重新读取」。</div>
        <details id="door-measurement-help" class="measurement-help"><summary>怎么选择门型、测量间隙？</summary>
          <div class="door-types"><span>↶ 单扇平开</span><span>↶ ↷ 双扇平开</span><span>↑ 上翻门</span></div>
          <div class="measurement-diagram" role="img" aria-label="俯视示意：从停靠机器人靠门侧的外缘，测到关闭柜门的内侧面">
            <span class="measure-robot">机身</span><span class="measure-gap">← 间隙 →</span><span class="measure-door">关闭的柜门</span>
          </div>
          <p class="helper">机器人停靠时，从机身靠门侧的外缘，量到关闭柜门的内侧面。机器人直径量实际机身，不含安全余量。单位均为 mm。</p>
          <p class="helper">平开门开角须不超过 90°；上翻门须为固定顶铰链。机身须能按圆形计算。100 mm 是首次建议值，不是安全保证；安全余量需现场核对。</p>
        </details>
      </details>
      ${isConfirmedReady
        ? `<details id="door-recalibrate-details" class="setup-step"><summary>重新标定防撞位置（可选）</summary>${recalibrationBody}</details>`
        : recalibrationBody}
      <details id="door-technical-details" class="technical-details"><summary>技术详情</summary>
        <div class="helper" id="parked-position">${candidate ? `原始停靠坐标（mm）：X ${this._escape(candidate.x)}，Y ${this._escape(candidate.y)}` : '尚未取得有效的原始停靠位置。'}</div>
        ${wallReferenceStatus ? `<p class="helper">${wallReferenceStatus}</p>` : ''}
        <p class="helper">要求原始机器人坐标对应实际圆心；不会用基站点替代。位置有效期为 5 分钟。重新读取后须重新核对。</p>
        <p class="helper">方向与偏移来源：${placementSource}。状态：${this._escape(sweep.reason || '无')}；位置：${this._escape(sweep.parked_candidate_reason || '无')}。</p>
        <p class="helper">回程开门前确认暂停，再主动读图。读图失败（position_unverifiable）或处于危险区时保持暂停。保存设置不会触发设备动作。</p>
      </details>
      </div>`;
  }

  async _confirmDoorSweep() {
    if (this._confirming) return;
    if (!this._canConfirmDoorSweep() || !this._physicalChecked) {
      this._error = "请先读取停靠位置并核对同一地图和机身圆圈；不会移动门或机器人。";
      this._render();
      return;
    }
    const sweep = this._context.door_sweep;
    const candidate = this._parkedCandidate();
    const vacuumId = this._vacuumEntityId;
    const imageId = this._imageEntityId;
    const generation = this._contextGeneration;
    const request = {};
    this._confirmationRequest = request;
    this._confirming = true;
    this._render();
    try {
      await this._hass.callService("roborock_plus", "confirm_door_sweep", {
        entity_id: vacuumId, preview_revision: sweep.preview_revision,
        image_entity_id: sweep.image_entity_id, candidate_id: candidate.id,
        physical_checked: true,
      });
      if (request !== this._confirmationRequest || generation !== this._contextGeneration) return;
      this._physicalChecked = false;
      await this._loadContext();
      if (vacuumId === this._vacuumEntityId && imageId === this._imageEntityId && generation + 1 === this._contextGeneration) {
        this._notice = "几何配置已确认；未操作门或机器人。";
        this._render();
      }
    } catch (err) {
      if (request !== this._confirmationRequest || generation !== this._contextGeneration) return;
      this._physicalChecked = false;
      if (this._context?.door_sweep) this._context.door_sweep.parked_candidate = null;
      this._error = this._doorReason(err?.message || String(err));
    } finally {
      if (request === this._confirmationRequest) {
        this._confirmationRequest = null;
        this._confirming = false;
        this._render();
      }
    }
  }

  async _loadContext() {
    if (!this._vacuumEntityId) return;
    const vacuumId = this._vacuumEntityId;
    const imageId = this._imageEntityId;
    this._invalidateContext();
    const generation = this._contextGeneration;
    this._loadingContext = true;
    if (this._context?.door_sweep) this._context.door_sweep.parked_candidate_reason = null;
    this._error = "";
    this._notice = "";
    this._render();
    try {
      const result = await this._callService(
        "roborock_plus",
        "get_safe_zone_editor_context",
        { entity_id: this._vacuumEntityId }
      );
      if (generation !== this._contextGeneration || vacuumId !== this._vacuumEntityId || imageId !== this._imageEntityId) return;
      this._context = this._unwrapEntityServiceResponse(result.response);
      const sweep = this._context?.door_sweep;
      const suggestion = sweep?.placement || sweep?.placement_suggestion;
      this._placement = {
        heading_deg: Number.isFinite(suggestion?.heading_deg) ? suggestion.heading_deg : null,
        lateral_offset_mm: Number.isFinite(suggestion?.lateral_offset_mm) ? suggestion.lateral_offset_mm : 0,
      };
      this._placementSource = sweep?.placement ? "saved_confirmation" : sweep?.placement_suggestion_source || "initial";
      this._alignmentChecked = false;
      this._draftRect = null;
      if (!this._imageEntityId) {
        const persisted = this._loadPersistedImageEntity(this._vacuumEntityId);
        if (persisted && this._imageEntities.includes(persisted)) {
          this._imageEntityId = persisted;
        } else {
          this._imageEntityId =
            this._context?.image_entity_id || this._sortedImageEntitiesForVacuum(this._vacuumEntityId)[0] || "";
        }
      }
      if (this._vacuumEntityId && this._imageEntityId) {
        this._persistImageEntity(this._vacuumEntityId, this._imageEntityId);
      }
      this._error = this._currentImageUrl()
        ? ""
        : `已加载上下文，但没有找到地图图像。请手动选择 image 实体。候选实体：${
            (this._context?.image_entity_ids || []).join(", ") || "无"
          }`;
      this._notice = this._currentImageUrl() ? "地图已加载。" : "";
      this._contextImageUrl = this._currentImageUrl();
    } catch (err) {
      if (generation !== this._contextGeneration) return;
      this._error = err?.message || String(err);
      this._notice = "";
    } finally {
      if (generation === this._contextGeneration) {
        this._loadingContext = false;
        this._render();
      }
    }
  }

  async _saveDraft() {
    if (!this._vacuumEntityId || !this._canEditLegacyZone()) return;
    const rect = this._draftRect;
    const snapshot = this._displayedZoneSnapshot();
    if (!snapshot || !rect || !(rect.width > 0 && rect.height > 0)) return;
    const corners = [
      { x: rect.x, y: rect.y }, { x: rect.x + rect.width, y: rect.y },
      { x: rect.x + rect.width, y: rect.y + rect.height }, { x: rect.x, y: rect.y + rect.height },
    ].map((p) => this._project(p, "map", "vacuum", snapshot));
    if (corners.some((p) => !p)) return;
    await this._writeZone("set_safe_zone", {
      min_x: Math.floor(Math.min(...corners.map((p) => p.x))),
      max_x: Math.ceil(Math.max(...corners.map((p) => p.x))),
      min_y: Math.floor(Math.min(...corners.map((p) => p.y))),
      max_y: Math.ceil(Math.max(...corners.map((p) => p.y))),
    });
  }

  async _clearZone() {
    if (!this._vacuumEntityId || !this._canEditLegacyZone()) return;
    await this._writeZone("clear_safe_zone", {});
  }

  async _writeZone(service, bounds) {
    const snapshot = this._displayedZoneSnapshot(), generation = this._contextGeneration;
    if (!snapshot) return;
    this._writingZone = true;
    this._render();
    try {
      await this._hass.callService("roborock_plus", service, {
        entity_id: snapshot.vacuum_entity_id, ...bounds,
      });
    } catch (err) {
      if (generation === this._contextGeneration) {
        this._invalidateContext();
        this._error = `原危险区操作失败，请重新加载地图并核对。 ${err?.message || err}`;
        this._render();
      }
      return;
    }
    if (generation === this._contextGeneration) {
      this._writingZone = false;
      await this._loadContext();
    }
  }

  _pointerToViewBox(event) {
    const svg = this.shadowRoot.getElementById("editor-svg");
    const rect = svg.getBoundingClientRect();
    const width = this._canvasWidth() || rect.width || 1;
    const height = this._canvasHeight() || rect.height || 1;
    return {
      x: ((event.clientX - rect.left) / rect.width) * width,
      y: ((event.clientY - rect.top) / rect.height) * height,
    };
  }

  _setLegacyZoneMode(open) {
    if (open === this._legacyZoneExpanded) return;
    const previousUrl = this._currentImageUrl();
    this._legacyZoneExpanded = open;
    this._dragStart = null;
    this._activePointerId = null;
    if (open) this._selectingDoorDirection = false;
    const url = this._currentImageUrl();
    if (previousUrl !== url) {
      this._contextImageUrl = url;
      this._loadedImageUrl = null;
      this._imageNaturalSize = null;
      this._draftRect = null;
    }
  }

  _canEditLegacyZone() {
    return this._legacyZoneExpanded && !!this._loadedZoneSnapshot() && !this._writingZone &&
      !this._loadingContext && !this._confirming;
  }

  _onPointerDown(event) {
    if (!this._selectingDoorDirection && !this._canEditLegacyZone()) return;
    event.preventDefault();
    if (this._selectingDoorDirection) {
      this._setDoorHeadingAt(this._pointerToViewBox(event));
      return;
    }
    const snapshot = this._displayedZoneSnapshot();
    if (!snapshot) return;
    event.currentTarget.setPointerCapture?.(event.pointerId);
    this._activePointerId = event.pointerId;
    this._dragStart = this._pointerToViewBox(event);
    this._draftRect = {
      x: this._dragStart.x,
      y: this._dragStart.y,
      width: 0,
      height: 0,
    };
    this._render();
  }

  _onPointerMove(event) {
    if (!this._dragStart || !this._canEditLegacyZone()) return;
    if (
      this._activePointerId !== null &&
      event.pointerId !== this._activePointerId
    ) {
      return;
    }
    const point = this._pointerToViewBox(event);
    this._draftRect = {
      x: Math.min(this._dragStart.x, point.x),
      y: Math.min(this._dragStart.y, point.y),
      width: Math.abs(point.x - this._dragStart.x),
      height: Math.abs(point.y - this._dragStart.y),
    };
    this._render();
  }

  _onPointerUp(event) {
    if (
      this._activePointerId !== null &&
      event?.pointerId !== undefined &&
      event.pointerId !== this._activePointerId
    ) {
      return;
    }
    event?.currentTarget?.releasePointerCapture?.(event.pointerId);
    this._dragStart = null;
    this._activePointerId = null;
  }

  _handleImageLoad(event, generation = this._contextGeneration) {
    const img = event.currentTarget;
    if (generation !== this._contextGeneration || img !== this.shadowRoot.getElementById("map-image")) return;
    if (img.getAttribute("src") !== this._currentImageUrl() || !img.naturalWidth || !img.naturalHeight) return;
    const firstLoad = this._loadedImageUrl !== this._currentImageUrl();
    this._loadedImageUrl = this._currentImageUrl();
    const nextSize = {
      width: img.naturalWidth,
      height: img.naturalHeight,
    };
    if (
      firstLoad || !this._imageNaturalSize ||
      this._imageNaturalSize.width !== nextSize.width ||
      this._imageNaturalSize.height !== nextSize.height
    ) {
      this._imageNaturalSize = nextSize;
      this._render();
    }
  }

  _render() {
    // HA state pushes and image loads rebuild the DOM. Read its current state
    // synchronously so even a click whose toggle event is pending is preserved.
    const disclosureState = ["door-size-details", "door-measurement-help", "door-recalibrate-details", "door-offset-details", "door-technical-details"]
      .map((id) => [id, this.shadowRoot.getElementById(id)?.open])
      .filter(([, open]) => typeof open === "boolean");
    const previousLegacyTools = this.shadowRoot.getElementById("legacy-zone-tools");
    if (previousLegacyTools) this._setLegacyZoneMode(previousLegacyTools.open);
    const activeId = this.shadowRoot.activeElement?.id;
    const imageUrl = this._currentImageUrl();
    const zoneSnapshot = this._loadedZoneSnapshot();
    const savedRect = this._legacyZoneExpanded && zoneSnapshot && this._context?.safe_zone;
    // During calibration show only the raw candidate; the generic position may
    // have been replaced with the charger marker by the integration.
    const currentPos = this._context?.image_entity_id === this._imageEntityId && !this._parkedCandidate() && this._context?.current_position
      ? this._mapToImage(this._context.current_position)
      : null;
    const statusChips = [
      this._notice
        ? `<span class="chip chip-success">${this._escape(this._notice)}</span>`
        : "",
      currentPos
        ? `<span class="chip">当前位置：x=${this._context.current_position.x}, y=${this._context.current_position.y}</span>`
        : "",
      this._legacyZoneExpanded && zoneSnapshot && this._context?.safe_zone
        ? `<span class="chip chip-info">危险区：x=${this._context.safe_zone.min_x}..${this._context.safe_zone.max_x}, y=${this._context.safe_zone.min_y}..${this._context.safe_zone.max_y}</span>`
        : "",
      this._error
        ? `<span class="chip chip-danger">${this._escape(this._error)}</span>`
        : "",
    ]
      .filter(Boolean)
      .join("");

    const doorMap = this._doorMapView();
    let mapHint = "底图颜色区分房间。";
    if (this._selectingDoorDirection) {
      mapHint = "从白圈中心沿垂直于关闭柜门的方向，点击柜门外的一点。这里只标出方向。";
    } else if (this._context?.door_sweep?.geometry?.footprint_polygons?.length) {
      mapHint = "核对基站旁的青色箭头和斜线范围。";
    } else if (this._placementSource === 'manual' && Number.isFinite(this._placement.heading_deg)) {
      mapHint = "方向已标出。核对青色箭头后，再预览防撞范围。";
    }

    this.shadowRoot.innerHTML = `
      <style>
        :host {
          display: block;
          container-type: inline-size;
          padding: 12px;
          color: #e7edf6;
        }
        .wrap {
          display: grid;
          gap: 12px;
        }
        .workspace {
          display: grid;
          grid-template-columns: minmax(320px, 420px) minmax(0, 1fr);
          gap: 12px;
          align-items: start;
        }
        .configuration, .panel, .field {
          min-width: 0;
        }
        [hidden] { display: none !important; }
        .door-setup { gap: 16px; }
        .setup-step { border-top: 1px solid rgba(148, 163, 184, 0.2); padding-top: 14px; }
        .setup-step h3, .setup-step summary { font-size: 15px; margin: 0 0 10px; font-weight: 600; }
        summary { cursor: pointer; }
        .step-content { display: grid; gap: 12px; }
        .setup-notice { padding: 10px 12px; border-left: 3px solid #f59e0b; background: rgba(245, 158, 11, 0.08); font-size: 13px; line-height: 1.5; }
        .setup-notice p { margin: 5px 0 0; }
        .settings-link { display: inline-block; padding: 10px 14px; margin: 12px 0; border-radius: 10px; background: #2563eb; color: #fff; text-decoration: none; font-weight: 600; }
        .measurement-help { margin-top: 12px; }
        .door-types { display: flex; flex-wrap: wrap; gap: 12px; margin: 12px 0; font-size: 13px; }
        .measurement-diagram { display: flex; align-items: center; justify-content: center; gap: 8px; padding: 14px 4px; background: rgba(15, 23, 42, 0.4); font-size: 12px; }
        .measure-robot { border: 2px solid #fff; border-radius: 50%; width: 52px; height: 52px; display: grid; place-items: center; flex-shrink: 0; }
        .measure-gap { color: #22d3ee; }
        .measure-door { border-left: 4px solid #f59e0b; padding: 20px 0 20px 8px; }
        .review-check { display: flex; align-items: start; gap: 8px; font-size: 14px; line-height: 1.5; }
        .review-check input { height: 18px; width: 18px; padding: 0; margin: 2px 0 0; flex-shrink: 0; }
        .technical-details { font-size: 13px; color: #93a0ad; }
        .technical-details[open] summary { margin-bottom: 10px; }
        .map-legend { display: flex; flex-wrap: wrap; align-self: stretch; gap: 8px 14px; color: #cdd6e1; font-size: 12px; margin-bottom: 10px; }
        .map-legend span { display: inline-flex; align-items: center; gap: 5px; }
        .map-legend i { width: 10px; height: 10px; border-radius: 3px; flex-shrink: 0; }
        .map-legend .direction-key { color: #22d3ee; width: auto; height: auto; font-style: normal; }
        .map-legend .sweep-key { border: 1px solid #ff55b9; background: repeating-linear-gradient(135deg, #4a1338 0 3px, #ffd5ef 3px 5px); }
        .map-controls { display: flex; align-self: stretch; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 8px; margin-bottom: 10px; }
        .map-controls[data-selecting] .helper { color: #a5f3fc; }
        .legacy-zone-tools > .helper { margin: 8px 0; }
        [data-layer="door-footprint"] { stroke-width: 3px; vector-effect: non-scaling-stroke; }
        [data-layer="placement-arrow"] { filter: drop-shadow(0 0 1px #111827); }
        .panel {
          display: grid;
          gap: 10px;
          padding: 12px;
          border: 1px solid rgba(148, 163, 184, 0.18);
          border-radius: 14px;
          background:
            linear-gradient(180deg, rgba(39, 47, 58, 0.92), rgba(27, 33, 42, 0.96));
          box-shadow: 0 12px 30px rgba(0, 0, 0, 0.14);
        }
        .toolbar {
          display: grid;
          grid-template-columns: minmax(260px, 380px) minmax(260px, 380px) auto;
          gap: 10px 12px;
          align-items: end;
        }
        .field {
          display: grid;
          gap: 6px;
        }
        .field label {
          font-size: 12px;
          line-height: 1;
          color: #9aa6b2;
          letter-spacing: 0.02em;
          text-transform: uppercase;
        }
        select, input {
          height: 38px;
          padding: 0 12px;
          color: #eef3f8;
          background: rgba(17, 24, 32, 0.72);
          border: 1px solid rgba(148, 163, 184, 0.22);
          border-radius: 10px;
          outline: none;
          box-sizing: border-box;
        }
        select {
          appearance: none;
          -webkit-appearance: none;
          -moz-appearance: none;
          padding-right: 42px;
          background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='12' height='8' viewBox='0 0 12 8'%3E%3Cpath d='M1 1.5L6 6.5L11 1.5' fill='none' stroke='%23b6c2cf' stroke-width='1.8' stroke-linecap='round' stroke-linejoin='round'/%3E%3C/svg%3E");
          background-repeat: no-repeat;
          background-position: right 14px center;
          background-size: 12px 8px;
        }
        select:focus, input:focus {
          border-color: rgba(96, 165, 250, 0.8);
          box-shadow: 0 0 0 3px rgba(59, 130, 246, 0.16);
        }
        .actions {
          display: flex;
          gap: 8px;
          flex-wrap: wrap;
          align-items: stretch;
        }
        button {
          display: inline-flex;
          align-items: center;
          justify-content: center;
          height: 38px;
          padding: 0 14px;
          border: 1px solid rgba(148, 163, 184, 0.22);
          border-radius: 10px;
          background: rgba(17, 24, 32, 0.74);
          color: #eef3f8;
          font-weight: 600;
          line-height: 1;
          box-sizing: border-box;
          white-space: nowrap;
          cursor: pointer;
        }
        button:hover {
          border-color: rgba(148, 163, 184, 0.35);
          background: rgba(30, 41, 59, 0.9);
        }
        .btn-primary {
          background: linear-gradient(180deg, #2b7fff, #1764d8);
          border-color: rgba(96, 165, 250, 0.7);
        }
        .btn-primary:hover {
          background: linear-gradient(180deg, #3a8cff, #1f6fe8);
        }
        .btn-danger {
          color: #fca5a5;
        }
        .helper {
          color: #93a0ad;
          font-size: 13px;
          line-height: 1.4;
        }
        .status-row {
          display: flex;
          gap: 8px;
          flex-wrap: wrap;
        }
        .chip {
          display: inline-flex;
          align-items: center;
          min-height: 28px;
          padding: 0 10px;
          border-radius: 999px;
          border: 1px solid rgba(148, 163, 184, 0.18);
          background: rgba(17, 24, 32, 0.62);
          color: #cdd6e1;
          font-size: 13px;
          line-height: 1;
          white-space: nowrap;
        }
        .chip-success {
          color: #7ee787;
          border-color: rgba(34, 197, 94, 0.28);
          background: rgba(20, 83, 45, 0.22);
        }
        .chip-danger {
          color: #fda4af;
          border-color: rgba(244, 63, 94, 0.26);
          background: rgba(127, 29, 29, 0.26);
          white-space: normal;
        }
        .chip-info {
          color: #9ed0ff;
          border-color: rgba(59, 130, 246, 0.26);
          background: rgba(30, 64, 175, 0.18);
          white-space: normal;
        }
        .editor-card {
          position: sticky;
          top: 12px;
          display: flex;
          flex-direction: column;
          align-items: center;
          justify-content: center;
          min-width: 0;
          padding: 10px;
          border: 1px solid rgba(148, 163, 184, 0.18);
          border-radius: 14px;
          background: rgba(15, 23, 42, 0.42);
        }
        .editor {
          position: relative;
          display: inline-block;
          width: min(100%, calc((100dvh - 160px) * ${this._canvasWidth() / this._canvasHeight()}));
          overflow: hidden;
          border-radius: 10px;
          border: 1px solid rgba(148, 163, 184, 0.12);
          background: #1f2630;
        }
        .map-content { position: relative; transform-origin: top left; }
        img {
          display: block;
          width: 100%;
          max-width: 100%;
          height: auto;
        }
        svg {
          position: absolute;
          inset: 0;
          width: 100%;
          height: 100%;
        }
        .editor[data-map-editing] svg { cursor: crosshair; touch-action: none; }
        @container (max-width: 1100px) {
          .toolbar {
            grid-template-columns: 1fr;
          }
        }
        @container (max-width: 900px) {
          .workspace { grid-template-columns: minmax(0, 1fr); }
          .editor-card { position: static; }
          .editor { width: 100%; }
        }
      </style>
      <div class="wrap">
        <div class="panel">
          <div class="toolbar">
            <div class="field">
              <label>Vacuum</label>
              <select id="vacuum-select">
              <option value="">请选择</option>
              ${this._vacuumEntities
                .map(
                  (entityId) =>
                    `<option value="${entityId}" ${
                      entityId === this._vacuumEntityId ? "selected" : ""
                    }>${entityId}</option>`
                )
                .join("")}
              </select>
            </div>
            <div class="field">
              <label>Image</label>
              <select id="image-select">
              <option value="">请选择</option>
              ${this._sortedImageEntitiesForVacuum(this._vacuumEntityId)
                .map(
                  (entityId) =>
                    `<option value="${entityId}" ${
                      entityId === this._imageEntityId ? "selected" : ""
                    }>${entityId}</option>`
                )
                .join("")}
              </select>
            </div>
            <div class="actions">
              <button id="load-context">加载地图</button>
            </div>
          </div>
          <details id="legacy-zone-tools" class="legacy-zone-tools" ${this._legacyZoneExpanded ? 'open' : ''}>
            <summary>高级设置 · 原危险区</summary>
            <div class="helper">${!zoneSnapshot ?
              '请选择当前机器人的地图并点击“加载地图”，底图核对后才能编辑原危险区。' :
              '在地图上拖动可框选。红框用于出柜和关门判断，橙框是手画草稿。'}</div>
            <div class="actions">
              <button id="save-zone" class="btn-primary" ${!this._canEditLegacyZone() ||
                !(this._draftRect?.width > 0 && this._draftRect?.height > 0) ? 'disabled' : ''}>保存框选</button>
              <button id="clear-zone" class="btn-danger" ${!this._canEditLegacyZone() ? 'disabled' : ''}>清空</button>
            </div>
          </details>
          ${statusChips ? `<div class="status-row">${statusChips}</div>` : ""}
        </div>
        <div class="workspace">
        <div class="configuration">${this._doorSweepPanel()}</div>
        ${
          imageUrl
            ? `<div class="editor-card">
                ${this._doorLegend()}
                ${doorMap ? `<div class="map-controls" id="door-map-controls" ${this._selectingDoorDirection ? 'data-selecting' : ''}>
                  <div id="door-map-hint" class="helper" role="status">${mapHint}</div>
                  <button id="toggle-door-map-focus">${this._focusDoorMap ? '查看全屋' : '放大基站附近'}</button>
                </div>` : ""}
                <div class="editor" ${this._selectingDoorDirection || this._canEditLegacyZone() ? 'data-map-editing' : ''}>
                  <div class="map-content" style="transform: ${doorMap?.transform || 'none'}">
                  <img id="map-image" src="${imageUrl}">
                  <svg id="editor-svg" viewBox="0 0 ${this._canvasWidth()} ${this._canvasHeight()}">
                  ${
                    savedRect
                      ? this._doorPolygon([
                          { x: this._context.safe_zone.min_x, y: this._context.safe_zone.min_y },
                          { x: this._context.safe_zone.max_x, y: this._context.safe_zone.min_y },
                          { x: this._context.safe_zone.max_x, y: this._context.safe_zone.max_y },
                          { x: this._context.safe_zone.min_x, y: this._context.safe_zone.max_y },
                        ], "saved-zone", "#ef4444", 0.16, "#ef4444", zoneSnapshot)
                      : ""
                  }
                  ${this._doorSweepSvg()}
                  ${
                    this._legacyZoneExpanded && zoneSnapshot && this._draftRect
                      ? `<rect x="${this._draftRect.x}" y="${this._draftRect.y}" width="${this._draftRect.width}" height="${this._draftRect.height}" fill="rgba(255,165,0,0.15)" stroke="#ff9900" stroke-width="2"></rect>`
                      : ""
                  }
                  ${
                    currentPos
                      ? `<circle cx="${currentPos.x}" cy="${currentPos.y}" r="8" fill="#ffffff" stroke="#111111" stroke-width="2"></circle>`
                      : ""
                  }
                  </svg>
                  </div>
                </div>
              </div>`
            : `<div class="editor-card"><div class="helper">请选择 vacuum 和 image 实体后再加载地图。</div></div>`
        }
        </div>
      </div>
    `;

    for (const [id, open] of disclosureState) {
      const details = this.shadowRoot.getElementById(id);
      if (details) details.open = open;
    }

    const legacyTools = this.shadowRoot.getElementById("legacy-zone-tools");
    legacyTools?.addEventListener("toggle", () => {
      if (legacyTools !== this.shadowRoot.getElementById("legacy-zone-tools") || legacyTools.open === this._legacyZoneExpanded) return;
      this._setLegacyZoneMode(legacyTools.open);
      this._render();
    });

    this.shadowRoot
      .getElementById("vacuum-select")
      ?.addEventListener("change", (ev) => {
        this._invalidateContext();
        this._vacuumEntityId = ev.target.value;
        const persisted = this._loadPersistedImageEntity(this._vacuumEntityId);
        this._imageEntityId =
          persisted && this._imageEntities.includes(persisted)
            ? persisted
            : this._sortedImageEntitiesForVacuum(this._vacuumEntityId)[0] || "";
        this._context = null;
        this._contextImageUrl = null;
        this._loadedImageUrl = null;
        this._physicalChecked = false;
        this._imageNaturalSize = null;
        this._draftRect = null;
        this._error = "";
        this._notice = "";
        this._render();
      });
    this.shadowRoot
      .getElementById("image-select")
      ?.addEventListener("change", (ev) => {
        this._invalidateContext();
        this._imageEntityId = ev.target.value;
        this._contextImageUrl = null;
        this._loadedImageUrl = null;
        this._physicalChecked = false;
        this._imageNaturalSize = null;
        if (this._vacuumEntityId && this._imageEntityId) {
          this._persistImageEntity(this._vacuumEntityId, this._imageEntityId);
        }
        this._error = "";
        this._notice = this._currentImageUrl() ? "已切换地图实体。" : "";
        this._render();
      });
    this.shadowRoot
      .getElementById("load-context")
      ?.addEventListener("click", () => this._loadContext());
    this.shadowRoot
      .getElementById("save-zone")
      ?.addEventListener("click", () => this._saveDraft());
    this.shadowRoot
      .getElementById("clear-zone")
      ?.addEventListener("click", () => this._clearZone());
    this.shadowRoot.getElementById("reload-parked-position")?.addEventListener("click", () => this._loadContext());
    this.shadowRoot.getElementById("select-door-direction")?.addEventListener("click", () => {
      if (!this._canPlaceDoor() || this._confirming) return;
      this._selectingDoorDirection = !this._selectingDoorDirection;
      if (this._selectingDoorDirection) {
        this._focusDoorMap = true;
        if (legacyTools?.open) legacyTools.open = false;
      }
      this._render();
      if (this._selectingDoorDirection) {
        this.shadowRoot.getElementById("door-map-controls")?.scrollIntoView({ block: "nearest" });
      }
    });
    this.shadowRoot.getElementById("toggle-door-map-focus")?.addEventListener("click", () => {
      this._focusDoorMap = !this._focusDoorMap;
      this._render();
    });
    this.shadowRoot.getElementById("door-lateral-offset")?.addEventListener("change", (ev) => {
      if (this._confirming) return;
      this._invalidateDoorDraft();
      this._placement.lateral_offset_mm = ev.target.value.trim() === "" ? null : Number(ev.target.value);
      this._placementSource = "manual";
      this._alignmentChecked = false;
      this._render();
    });
    this.shadowRoot.getElementById("alignment-checked")?.addEventListener("change", (ev) => {
      if (this._confirming) return;
      this._invalidateDoorDraft();
      this._alignmentChecked = this._canPlaceDoor() && Number.isFinite(this._placement.heading_deg) && ev.target.checked;
      this._render();
    });
    this.shadowRoot.getElementById("preview-door-sweep")?.addEventListener("click", () => this._previewDoorSweep());
    this.shadowRoot.getElementById("physical-checked")?.addEventListener("change", (ev) => {
      this._physicalChecked = this._canConfirmDoorSweep() && ev.target.checked;
      this._render();
    });
    this.shadowRoot.getElementById("confirm-door-sweep")?.addEventListener("click", () => this._confirmDoorSweep());

    const img = this.shadowRoot.getElementById("map-image");
    if (img) {
      const generation = this._contextGeneration;
      img.addEventListener("load", (ev) => this._handleImageLoad(ev, generation));
      img.addEventListener("error", () => {
        if (generation !== this._contextGeneration || img !== this.shadowRoot.getElementById("map-image")) return;
        this._loadedImageUrl = null;
        this._draftRect = null;
        this._dragStart = null;
        this._physicalChecked = false;
        for (const id of ["save-zone", "clear-zone"]) {
          const edit = this.shadowRoot.getElementById(id);
          if (edit) edit.disabled = true;
        }
        const button = this.shadowRoot.getElementById("confirm-door-sweep");
        if (button) button.disabled = true;
      });
    }
    const svg = this.shadowRoot.getElementById("editor-svg");
    if (svg) {
      svg.addEventListener("pointerdown", (ev) => this._onPointerDown(ev));
      svg.addEventListener("pointermove", (ev) => this._onPointerMove(ev));
      svg.addEventListener("pointerup", (ev) => this._onPointerUp(ev));
      svg.addEventListener("pointerleave", (ev) => this._onPointerUp(ev));
    }
    if (activeId === "physical-checked") {
      this.shadowRoot.getElementById(activeId)?.focus({ preventScroll: true });
    }
  }
}

if (!customElements.get("roborock-plus-safe-zone-editor")) {
  customElements.define(
    "roborock-plus-safe-zone-editor",
    RoborockPlusSafeZoneEditor
  );
}
