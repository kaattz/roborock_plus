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
    this._sourceRequest = null;
    this._sourceError = "";
    this._vacuumIds = null;
    this._selectedState = null;
    this._renderPending = false;
    this._narrow = false;
    this._error = "";
    this._notice = "";
    this._imageNaturalSize = null;
    this._contextImageUrl = null;
    this._loadedImageUrl = null;
    this._overview = null;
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
    this._focusDoorMap = null;
    this._failedImageUrl = null;
    this._previewRequest = null;
    this._previewing = false;
    this._legacyZoneExpanded = false;
    this._exitStale = false;
    this._editingPlacement = false;
  }

  set narrow(value) {
    this._narrow = !!value;
    this._syncMenu();
  }

  get narrow() {
    return this._narrow;
  }

  _syncMenu() {
    const menu = this.shadowRoot.getElementById("menu-button");
    if (menu) {
      menu.hass = this._hass;
      menu.narrow = this._narrow;
    }
  }

  _selectionState() {
    const states = this._hass?.states;
    const vacuum = states?.[this._vacuumEntityId];
    const image = states?.[this._imageEntityId];
    return JSON.stringify([
      this._vacuumEntityId, vacuum?.state, vacuum?.attributes?.exit_clearance,
      this._imageEntityId, image?.state, image?.attributes?.entity_picture,
      image?.attributes?.entity_picture_local,
    ]);
  }

  set hass(hass) {
    this._hass = hass;
    this._syncMenu();
    const keys = Object.keys(hass.states);
    const vacuums = keys.filter(id => id.startsWith("vacuum.")).sort();
    const images = keys.filter(id => id.startsWith("image.")).sort();
    const first = this._vacuumIds === null;
    const vacuumListChanged = first || vacuums.join() !== this._vacuumIds.join();
    const selected = this._selectionState();
    if (!vacuumListChanged && images.join() === this._imageEntities.join() && selected === this._selectedState) return;
    const refreshSources = first ? !this._loadedSources : vacuumListChanged;
    const lostVacuum = this._vacuumIds?.includes(this._vacuumEntityId) && !vacuums.includes(this._vacuumEntityId);
    const lostImage = this._imageEntities.includes(this._imageEntityId) && !images.includes(this._imageEntityId);
    this._vacuumIds = vacuums;
    this._imageEntities = images;
    if (vacuumListChanged) {
      this._vacuumEntities = this._vacuumEntities.filter(id => hass.states[id]);
    }

    // Removal must revoke the draft synchronously, before discovery completes.
    if (lostVacuum || lostImage) {
      this._invalidateContext();
      this._context = null;
      if (lostVacuum) this._vacuumEntityId = "";
      this._imageEntityId = "";
      this._notice = "已选实体不再可用，请重新选择并加载地图。";
    }
    // A successful save can refresh HA attributes before the service replies.
    // Its own completion path reloads, or invalidates on error.
    if (!this._loadingContext && !this._confirming && !this._exitStale && this._exitChanged()) this._invalidateContext();
    this._selectedState = selected;
    if (refreshSources) this._loadEntitySources();
    this._renderWhenIdle();
  }

  _renderWhenIdle() {
    const active = this.shadowRoot.activeElement;
    if (this._dragStart || ["door-lateral-offset", "vacuum-select", "image-select"].includes(active?.id)) {
      this._renderPending = true;
      return;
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
    const request = this._sourceRequest = {};
    try {
      const sources = await this._hass.callWS({ type: "entity/source" });
      if (request !== this._sourceRequest) return;
      this._vacuumEntities = Object.entries(sources)
        .filter(([id, source]) =>
          id.startsWith("vacuum.") && source.domain === "roborock_plus" && this._hass.states[id])
        .map(([id]) => id)
        .sort();
    } catch (err) {
      if (request !== this._sourceRequest) return;
      this._sourceError = `读取实体列表失败，请点击加载地图重试。 ${err?.message || err}`;
      this._renderWhenIdle();
      return;
    }
    this._sourceError = "";
    if (!this._loadedSources && this._vacuumEntities.length) {
      this._loadedSources = true;
      if (!this._vacuumEntityId) {
        this._vacuumEntityId = this._vacuumEntities[0];
        const persisted = this._loadPersistedImageEntity(this._vacuumEntityId);
        if (persisted && this._imageEntities.includes(persisted)) this._imageEntityId = persisted;
        await this._loadContext();
        return;
      }
    }
    this._renderWhenIdle();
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
    return state?.attributes?.entity_picture || state?.attributes?.entity_picture_local ||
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
      runtime_unavailable: "车库控制暂不可用，请检查集成设置。",
      fixed_review_invalid: "无框候选未保存或已失效，请重新标定。",
      fixed_review_required: "请在标定位置时选择「预览无框候选」，现场核对后保存。",
      exit_review_busy: "请等任务结束并在集成选项中退出验证或回退旧模式，再重新标定。",
      exit_review_required: "运行许可需要重新核对，请前往集成选项。",
      exit_evidence_unavailable: "现场资料不完整，无法核实出柜条件。",
      exit_external_conflict: "尚未排除外部自动化直调柜门或自动解锁的冲突。",
      exit_preview_expired: "出柜预览已过期，请重新加载地图并核对。",
      exit_authorization_expired: "单次授权已过期，请前往集成选项核实。",
      exit_verification_locked: "监督验证尚未解除，请核实机器人和柜门状态。",
      exit_reload_required: "集成重载后需要重新核对，暂时无法出柜。",
      exit_observation_only: "当前只比较无框候选，仍按原模式运行。",
      missing_safety_configuration: "请先在集成选项中配置柜门和反馈来源。",
      fixed_reference_invalid: "无法核实基站周围的墙体，请重新标定。",
      map_reference_generation_changed: "地图版本已变化，请重新加载。",
      map_reference_walls_changed: "基站周围的墙体与核对时不一致，请重新标定。",
      baseline_dock_changed: "基站坐标已发生变化，请重新标定。",
      exit_bounds_unverified: "停靠、行进和停车误差尚未核实。",
      exit_buffer_insufficient: "缓冲距离不足，无法覆盖定位和停车误差。",
      exit_corridor_unverified: "出柜通道尚未完成现场核对。",
      exit_corridor_too_narrow: "出柜通道过窄。",
      exit_stop_outside_corridor: "停车位置超出已核对的通道。",
      exit_target_out_of_range: "停车点超出已核对的范围。",
      exit_route_unverified: "地图未能确认整段出柜路线畅通。",
    })[reason] || reason;
  }

  _parkedCandidate() {
    const candidate = this._context?.door_sweep?.parked_candidate;
    return candidate && typeof candidate.id === "string" && candidate.id &&
      candidate.source === "robot_position" && Number.isFinite(candidate.x) && Number.isFinite(candidate.y)
      ? candidate : null;
  }

  _invalidateContext() {
    this._exitStale = !!this._context?.exit_clearance;
    this._invalidateDoorDraft();
    this._alignmentChecked = false;
    this._selectingDoorDirection = false;
    this._focusDoorMap = null;
    this._failedImageUrl = null;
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
    // A focused input may postpone repainting, never the loss of permission.
    for (const id of ["alignment-checked", "physical-checked", "confirm-door-sweep", "save-zone", "clear-zone"]) {
      const control = this.shadowRoot.getElementById(id);
      if (control) {
        control.disabled = true;
        if (control.type === "checkbox") control.checked = false;
      }
    }
  }

  _canConfirmDoorSweep() {
    const sweep = this._context?.door_sweep;
    const imageId = this._imageEntityId || this._context?.image_entity_id;
    return !!(!this._loadingContext && !this._exitStale && this._parkedCandidate() &&
      this._legacyAvailable() &&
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
    this._editingPlacement = true;
    this._previewRequest = null;
    this._previewing = false;
    this._physicalChecked = false;
    this._confirmationRequest = null;
    this._confirming = false;
    if (this._context?.door_sweep) {
      Object.assign(this._context.door_sweep, { preview_revision: null, can_confirm: false, geometry: null, strategy: null });
    }
  }

  _canPlaceDoor() {
    const sweep = this._context?.door_sweep;
    return !!(!this._loadingContext && this._legacyAvailable() && this._parkedCandidate() && sweep?.source_available === true &&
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

  async _previewDoorSweep(fixed = false) {
    if (fixed && !this._context?.exit_clearance) return;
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
        ...(fixed ? { strategy: "parked_20_v1" } : {}),
      });
      if (request !== this._previewRequest || generation !== this._contextGeneration || !this._canPlaceDoor()) return;
      const preview = this._unwrapEntityServiceResponse(result.response)?.door_sweep;
      if (!preview || preview.parked_candidate?.id !== candidateId ||
          (fixed ? preview.strategy !== "parked_20_v1" : !!preview.strategy)) throw new Error("preview_changed");
      this._context.door_sweep = { ...this._context.door_sweep, ...preview };
    } catch (err) {
      if (request === this._previewRequest) this._error = this._doorReason(err?.message || String(err));
    } finally {
      if (request === this._previewRequest) {
        this._previewRequest = null;
        this._previewing = false;
        this._renderWhenIdle();
      }
    }
  }

  _doorPolygon(points, layer, color, opacity = 0.16, fill = color, source) {
    if (!Array.isArray(points) || points.length < 3) return "";
    const projected = points.map((point) => this._project(point, "vacuum", "map", source));
    if (projected.some((point) => !point)) return "";
    return `<polygon data-layer="${layer}" points="${projected.map((p) => `${p.x},${p.y}`).join(" ")}" fill="${fill}" fill-opacity="${opacity}" stroke="${color}" stroke-width="2" pointer-events="none"></polygon>`;
  }

  _savedMapReady() {
    const sweep = this._context?.door_sweep;
    return !!(sweep?.confirmed === true && sweep.status === "ready" && sweep.geometry?.center &&
      sweep.image_entity_id === this._imageEntityId && this._context.image_entity_id === this._imageEntityId &&
      this._context.vacuum_entity_id === this._vacuumEntityId &&
      this._contextImageUrl && this._loadedImageUrl === this._contextImageUrl &&
      this._loadedImageUrl === this._currentImageUrl() && this._imageNaturalSize?.width > 0 &&
      this._imageNaturalSize.height > 0 && !this._loadingContext);
  }

  _doorSweepSvg(view = this._doorMapView()) {
    if (!view) return "";
    const sweep = this._context?.door_sweep;
    const { zoom, candidate, body, clearance } = view;
    const geometry = sweep.geometry || {};
    const polygons = (geometry.danger_polygons || []).map((p) => this._doorPolygon(p, "door-danger", "#a855f7"));
    polygons.push(...(geometry.footprint_polygons || []).map((p) => this._doorPolygon(p, "door-footprint", "#ff55b9", 0.9, "url(#door-sweep-hatch)")));
    for (const [line, color, arrow] of [[geometry.door_line, "#22d3ee", false], [geometry.direction_line, "#22d3ee", true]]) {
      if (!Array.isArray(line) || line.length !== 2) continue;
      const [a, b] = line.map((p) => this._mapToImage(p));
      if (a && b) polygons.push(`<line x1="${a.x}" y1="${a.y}" x2="${b.x}" y2="${b.y}" data-layer="${arrow ? 'door-direction' : 'door-line'}" stroke="${color}" stroke-width="3" ${arrow ? 'marker-end="url(#door-arrow)"' : ""} pointer-events="none"></line>`);
    }
    const dock = this._mapToImage(sweep.dock_position);
    if (dock) polygons.push(`<circle data-layer="dock-reference" cx="${dock.x}" cy="${dock.y}" r="${5 / zoom}" fill="#22d3ee" pointer-events="none"></circle>`);
    if (view.target) {
      const { x, y } = view.target;
      polygons.push(`<circle data-layer="exit-target" cx="${x}" cy="${y}" r="${9 / zoom}" fill="#ffd76d" stroke="#392708" pointer-events="none"></circle>`);
    }
    if (candidate) {
      if (clearance.length) polygons.push(this._doorPolygon(clearance, "parked-clearance", "#94a3b8", 0.02));
      if (body.length) polygons.push(this._doorPolygon(body, "parked-robot", "#f8fafc", 0.1));
      if (!geometry.direction_line && Number.isFinite(this._placement.heading_deg)) {
        const angle = this._placement.heading_deg * Math.PI / 180;
        const length = Math.max(view.diameter || 0, 200);
        const a = this._mapToImage(candidate), b = this._mapToImage({ x: candidate.x + length * Math.cos(angle), y: candidate.y + length * Math.sin(angle) });
        if (a && b) polygons.push(`<line data-layer="placement-arrow" x1="${a.x}" y1="${a.y}" x2="${b.x}" y2="${b.y}" stroke="#22d3ee" stroke-width="3" marker-end="url(#door-arrow)" pointer-events="none"></line>`);
      }
    }
    return `<defs>
      <marker id="door-arrow" markerWidth="6" markerHeight="6" refX="5" refY="3" orient="auto"><path d="M0,0 L6,3 L0,6" fill="#22d3ee"></path></marker>
      <pattern id="door-sweep-hatch" width="10" height="10" patternUnits="userSpaceOnUse" patternTransform="rotate(45) scale(${1 / zoom})">
        <rect width="10" height="10" fill="#4a1338" fill-opacity="0.45"></rect>
        <path d="M0,0 V10" stroke="#ffd5ef" stroke-width="4"></path>
      </pattern>
    </defs>${polygons.join("")}`;
  }

  _doorMapView() {
    const sweep = this._context?.door_sweep;
    const saved = this._savedMapReady();
    const candidate = this._hasLoadedSnapshot() ? this._parkedCandidate() : null;
    const anchorPoint = saved && !this._selectingDoorDirection ? sweep.geometry.center : candidate;
    if (!anchorPoint) return null;
    const anchor = this._mapToImage(anchorPoint);
    const width = this._canvasWidth(), height = this._canvasHeight();
    if (!anchor || anchor.x < 0 || anchor.y < 0 || anchor.x > width || anchor.y > height) return null;
    const near = this._focusDoorMap ?? saved;
    const exit = this._context.exit_clearance;
    const waypoint = this._usesCabinetBoundary() ? exit.legacy_target : exit?.revision && exit.target;
    const projectedTarget = !this._editingPlacement && !this._legacyZoneExpanded && !this._selectingDoorDirection &&
      !this._exitStale && waypoint && this._mapToImage(waypoint);
    const target = projectedTarget && projectedTarget.x >= 0 && projectedTarget.x <= width &&
      projectedTarget.y >= 0 && projectedTarget.y <= height ? projectedTarget : null;

    // Leave room around the anchor for the returned preview, including its
    // expanded collision boundary. The map and SVG share this one transform.
    const geometry = sweep.geometry || {};
    const diameter = sweep.parameters?.robot_diameter_mm ?? geometry.parameters?.robot_diameter_mm;
    const circle = radius => !candidate || !Number.isFinite(radius) || radius <= 0 ? [] :
      Array.from({ length: 65 }, (_, i) => ({
        x: candidate.x + radius * Math.cos(i * Math.PI / 32), y: candidate.y + radius * Math.sin(i * Math.PI / 32),
      }));
    const body = circle(diameter / 2), clearance = circle(geometry.radius_mm);
    const shapes = [...(geometry.footprint_polygons || []), ...(geometry.danger_polygons || []),
      geometry.door_line || [], geometry.direction_line || [], body, clearance, target ? [waypoint] : []];
    let zoom = geometry.footprint_polygons?.length ? 10 : 4;
    for (const point of shapes.flat()) {
      const projected = this._mapToImage(point);
      if (!projected) continue;
      zoom = Math.min(zoom, width / (2.4 * Math.abs(projected.x - anchor.x)),
        height / (2.4 * Math.abs(projected.y - anchor.y)));
    }
    zoom = Math.max(1, zoom);
    const shift = (coordinate, size) => Math.min(0, Math.max(1 - zoom, 0.5 - zoom * coordinate / size)) * 100;
    const x = shift(anchor.x, width), y = shift(anchor.y, height);
    return {
      near, zoom: near ? zoom : 1, candidate, body, clearance, diameter, target,
      transform: near ? `translate(${x}%, ${y}%) scale(${zoom})` : "none",
      viewport: { left: -x / zoom, top: -y / zoom, size: 100 / zoom },
    };
  }

  _mapOverview(view) {
    if (!view) return "";
    const { left, top, size } = view.viewport;
    const scale = Math.min(1, 700 / Math.max(this._canvasWidth(), this._canvasHeight()));
    return `<button id="zone-overview" aria-label="${view.near ? '查看全屋地图' : '返回基站附近'}">
      <span class="section-head">基站位置<span>${view.near ? '查看全屋 ↗' : '返回近景 ↗'}</span></span>
      <span class="overview-image">
        <canvas id="overview-pixels" width="${Math.round(this._canvasWidth() * scale)}" height="${Math.round(this._canvasHeight() * scale)}"></canvas>
        <span class="overview-box" style="left:${left}%;top:${top}%;width:${size}%;height:${size}%"></span>
      </span>
    </button>`;
  }

  _mapGuides(view) {
    if (!view?.near || this._legacyZoneExpanded || this._selectingDoorDirection) return "";
    const sweep = this._context.door_sweep, geometry = sweep.geometry;
    if (!geometry) return "";
    const { left, top, size } = view.viewport;
    const labels = [];
    // Labels attach to real projected points. Crowded labels stay in the legend.
    const add = (points, name, color, side) => {
      const projected = points.map(p => this._mapToImage(p)).filter(Boolean);
      const point = projected.sort((a, b) => side === "left" ? a.x - b.x : b.x - a.x)[0];
      if (!point) return;
      const x = (point.x / this._canvasWidth() * 100 - left) * 100 / size;
      const y = (point.y / this._canvasHeight() * 100 - top) * 100 / size;
      const room = side === "left" ? x : 100 - x;
      if (room < 27 || room > 90 || y < 6 || y > 94 || labels.some(l => l.side === side && Math.abs(l.y - y) < 10)) return;
      labels.push({ side, y, html: `<span class="guide ${side}" style="color:${color};top:${y}%;${side}:0;width:${room}%"><span>${name}</span></span>` });
    };
    add((geometry.danger_polygons || []).flat(), "机器人中心禁入区", "#d2baff", "left");
    add((geometry.footprint_polygons || []).flat(), "门扇活动范围", "#ffb1d6", "right");
    add((geometry.direction_line || []).slice(-1), "出柜方向", "#74eeff", "left");
    add(view.body, "停靠机身", "#eef3fa", "left");
    add(view.clearance, "安全余量", "#c4d4e6", "right");
    return labels.map(l => l.html).join("");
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

  _icon(name) {
    const paths = {
      zones: "M3 8V5Q3 3 5 3H8M16 3H19Q21 3 21 5V8M21 16V19Q21 21 19 21H16M8 21H5Q3 21 3 19V16M6 12a6 6 0 1 0 12 0a6 6 0 1 0-12 0M11 10h2",
      robot: "M2.5 12a9.5 9.5 0 1 0 19 0a9.5 9.5 0 1 0-19 0M10 9a2 2 0 1 0 4 0a2 2 0 1 0-4 0M10 17h4",
      map: "m3 5 6-2 6 2 6-2v16l-6 2-6-2-6 2ZM9 3v16m6 2V5",
      reload: "M20.5 10a8.5 8.5 0 1 0-1.8 7.3M20.5 4v6h-6",
      size: "m3 14 11-11q1-1 2 0l5 5q1 1 0 2L10 21q-1 1-2 0l-5-5q-1-1 0-2Zm3-3 3 3m0-6 2 2m1-5 3 3",
      target: "M4.5 12a7.5 7.5 0 1 0 15 0a7.5 7.5 0 1 0-15 0M10 12a2 2 0 1 0 4 0a2 2 0 1 0-4 0M12 1v4m0 14v4M1 12h4m14 0h4",
      code: "m7 7-5 5 5 5m10-10 5 5-5 5M14 4l-4 16",
      tune: "M3 7h3m5 0h10M3 17h10m5 0h3M6 7a2.5 2.5 0 1 0 5 0a2.5 2.5 0 1 0-5 0M13 17a2.5 2.5 0 1 0 5 0a2.5 2.5 0 1 0-5 0",
    };
    return `<svg class="icon" aria-hidden="true" viewBox="0 0 24 24"><path d="${paths[name]}"/></svg>`;
  }

  _doorLegend(view = this._doorMapView()) {
    if (!this._context?.door_sweep) return "";
    return `<div class="map-legend" aria-label="地图图例">
      <span><i class="robot-key"></i>机身</span><span><i class="margin-key"></i>安全余量</span>
      <span><i class="direction-key" aria-hidden="true">➜</i>出柜方向</span>
      <span><i class="sweep-key"></i>门扇活动范围</span>
      <span><i style="background:#a855f7"></i>机器人中心禁入区</span>
      ${view?.target ? `<span><i class="exit-key"></i>${this._legacyAvailable() && !this._usesCabinetBoundary() ? "候选停车点" : "出柜停车点"}</span>` : ""}
      ${this._legacyZoneExpanded ? '<span><i style="background:#ef4444"></i>原危险区</span>' : ''}</div>`;
  }

  _exitChanged() {
    const exit = this._context?.exit_clearance;
    const vacuum = this._hass?.states?.[this._vacuumEntityId];
    const live = vacuum?.attributes?.exit_clearance;
    if (!exit || !vacuum) return false;
    return !live || vacuum.state === "unavailable" || live.mode !== exit.mode || live.revision !== exit.revision ||
      live.review_revision !== exit.review_revision || live.permitted !== exit.permitted ||
      live.supervision !== exit.supervision || live.auto_close !== exit.auto_close ||
      live.reason !== exit.reason || live.geometry_valid !== exit.geometry_valid ||
      live.cabinet_configured !== exit.cabinet_configured ||
      live.legacy_target?.x !== exit.legacy_target?.x || live.legacy_target?.y !== exit.legacy_target?.y ||
      live.target?.x !== exit.target?.x || live.target?.y !== exit.target?.y;
  }

  _legacyAvailable() {
    const exit = this._context?.exit_clearance;
    return !exit || (!this._exitStale && exit.mode === "legacy" && exit.supervision === "none");
  }

  _usesCabinetBoundary() {
    return this._legacyAvailable() && this._context?.exit_clearance?.cabinet_configured === true;
  }

  _exitPanel() {
    const exit = this._context?.exit_clearance;
    if (!exit || this._loadingContext) return "";
    if (this._exitStale) return '<div class="setup-notice" role="status">出柜预览已过期，请重新加载地图并核对。</div>';
    const legacy = this._legacyAvailable();
    const valid = p => Number.isFinite(p?.x) && Number.isFinite(p?.y);
    const point = p => valid(p) ? `X ${p.x} · Y ${p.y} mm` : "暂不可用";
    const target = exit.target, old = exit.legacy_target;
    const cabinet = this._usesCabinetBoundary();
    const delta = valid(old) && valid(target) ? ` · 相差 ${Math.round(Math.hypot(old.x-target.x,old.y-target.y))} mm` : "";
    const supervision = ({
      armed: "下一次受控出柜已获单次授权，授权后 5 分钟内有效。自动关门已禁用。",
      locked: "监督验证已锁定，请在集成选项中核实。自动关门已禁用。",
    })[exit.supervision];
    const reason = exit.reason ? this._doorReason(exit.reason) : "";
    const permitted = exit.permitted === true;
    const version = value => `<span class="exit-version" title="${this._escape(value)}">${this._escape(value || "暂无")}</span>`;
    return `<details id="exit-clearance">
      <summary>${this._icon("zones")}出柜停车点<small>${cabinet ? "按防撞范围计算" : legacy ? "红框模式" : "无框模式"} · ${supervision ? "监督验证" : permitted ? "已授权" : "未授权"}</small></summary>
      ${cabinet ? `<div>出柜停车点 · ${point(old)}</div><div class="helper">沿标定方向越过防撞范围后，再前进设定的出柜距离。停车点仅供核对。</div>` : ""}
      <div class="helper">无框标定${exit.geometry_valid === true ? "已核对" : "待核对"} · 无框运行许可${permitted ? "有效" : "未取得"}</div>
      ${exit.mode === "sweep" ? `<div class="helper">${exit.auto_close === true ? "自动关门已单独授权，仍需实时核验。" : "自动关门未授权"}</div>` : ""}
      ${supervision ? `<p class="setup-notice">${supervision}</p>` : ""}
      ${reason ? `<p class="setup-notice">${this._escape(reason)}</p>` : ""}
      ${legacy && !cabinet ? `<div>原停车点 · ${point(old)}</div>` : ""}
      <div>${legacy ? "无框候选仅供比较" : "无框停车点"} · ${point(target)}</div>
      <div class="helper">缓冲 ${Number.isFinite(exit.buffer_mm) ? `${exit.buffer_mm} mm` : "待核对"}${legacy ? delta : ""}</div>
      ${legacy && !cabinet && valid(target) ? '<div class="helper">黄点来自已保存的无框候选，可能与原标定的方向和范围不同。</div>' : ""}
      <p class="helper">预览版本 ${version(exit.revision)}<br>核对版本 ${version(exit.review_revision)}</p>
      <a class="settings-link" href="/config/integrations/integration/roborock_plus" target="_blank" rel="noopener noreferrer">去集成选项核对和切换模式</a>
      <p class="helper">打开 Roborock Plus 配置 → 车库门控制，有可用候选时选择「核对出库目标和模式」。请先核对现场通道和外部联动，返回后重新加载地图。</p>
    </details>`;
  }

  _legacyTools() {
    if (!this._legacyAvailable()) return "";
    const zoneSnapshot = this._loadedZoneSnapshot();
    return `<details id="legacy-zone-tools" class="legacy-zone-tools" ${this._legacyZoneExpanded ? 'open' : ''}>
            <summary>${this._icon("tune")}高级设置<small>原危险区</small></summary>
            <div class="helper">${!zoneSnapshot ?
              '请选择当前机器人的地图并点击“加载地图”，底图核对后才能编辑原危险区。' :
              this._usesCabinetBoundary() ? '红框保留给旧实体和外部自动化。出柜和关门按防撞范围判断。' :
              '在地图上拖动可框选。红框用于出柜和关门判断，橙框是手画草稿。'}</div>
            <div class="actions">
              <button id="save-zone" class="btn-primary" ${!this._canEditLegacyZone() ||
                !(this._draftRect?.width > 0 && this._draftRect?.height > 0) ? 'disabled' : ''}>保存框选</button>
              <button id="clear-zone" class="btn-danger" ${!this._canEditLegacyZone() ? 'disabled' : ''}>清空</button>
            </div>
          </details>`;
  }

  _doorSweepPanel(view = this._doorMapView()) {
    const sweep = this._context?.door_sweep;
    if (!sweep) return `<div class="panel door-setup">${this._exitPanel()}${this._legacyTools()}</div>`;
    const fixed = sweep.strategy === "parked_20_v1";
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
    const previewDisabled = !canPlace || !this._alignmentChecked || this._previewing || this._confirming;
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
    const isConfirmedReady = sweep.confirmed === true && sweep.status === 'ready' && !needsSizes;
    const showingSaved = isConfirmedReady && view && this._savedMapReady();
    const intro = this._loadingContext ? '正在重新读取地图和防撞范围…' :
      this._exitStale ? '地图或运行条件已变化。' :
      !this._legacyAvailable() ? '标定已锁定。请在集成选项中结束监督验证或回到普通模式，再重新标定。' :
      !isConfirmedReady ? '填写尺寸 → 标出方向 → 核对保存。设置过程不会让机器人或门动作。' :
      showingSaved ? (this._context.exit_clearance ? '已保存防撞范围。请核对出柜方向和运行许可。' : '当前防撞设置已生效。请核对出柜方向和门扇活动范围。') :
      canPlace && !sweep.geometry ? '请核对新方向和偏移，再预览防撞范围。' :
      '当前地图无法显示已保存的范围，请核对地图实体并重新加载。';
    const recalibrationBody = `
      <section class="setup-step"><h3>② 在地图上标出柜门方向</h3>
        ${needsSizes ? '<div class="helper">先完成第 1 步，再在地图核对位置和方向。</div>' : ''}
        <div class="step-content" ${needsSizes ? 'hidden' : ''}>

          <div class="helper">${this._loadingContext ? '正在读取停靠位置…' : canPlace ? '已读到停靠位置。先核对圆圈与实物是否一致，再朝柜门外点一下。' : '请让机器人停靠基站，再重新读取位置和地图。'}</div>
          <button id="select-door-direction" ${!canPlace || this._confirming ? 'disabled' : ''}>${this._selectingDoorDirection ? '取消选点' : Number.isFinite(this._placement.heading_deg) ? '重新选择出柜方向' : '选择出柜方向'}</button>
          <details id="door-offset-details"><summary>柜门不居中？调整左右位置</summary><label>面对门外，门中心向右为正、向左为负（mm）<input id="door-lateral-offset" type="number" value="${this._escape(this._placement.lateral_offset_mm)}" ${this._confirming ? 'disabled' : ''}></label><div class="helper">0 表示柜门与机器人居中；请按实物核对。</div></details>
          <label class="review-check"><input id="alignment-checked" type="checkbox" ${this._alignmentChecked ? 'checked' : ''} ${!canPlace || !Number.isFinite(this._placement.heading_deg) || this._confirming ? 'disabled' : ''}>箭头朝向柜门外，柜门左右位置也已核对。</label>
          <button id="preview-door-sweep" ${previewDisabled ? 'disabled' : ''}>${this._context.exit_clearance ? '预览原防撞范围' : '预览防撞范围'}</button>
          ${this._context.exit_clearance ? `<button id="preview-fixed-sweep" ${previewDisabled ? 'disabled' : ''}>预览无框候选</button>
            <div class="helper">无框候选独立保存，不会替换当前设置或授予运行许可。</div>` : ''}
        </div>
      </section>
      <section class="setup-step"><h3>③ 核对并保存</h3>
        ${!canReview ? `<div class="helper">${needsSizes ? '完成尺寸和地图核对后，这里会显示保存选项。' : '完成第 2 步并生成有效预览后，再核对保存。'}</div>` : ''}
        <div class="step-content" ${!canReview ? 'hidden' : ''}>
          <div class="helper">${model} · ${side}${hinge ? ` · ${hinge}` : ''}<br>${dimensions}<br>${values}</div>
          <div class="setup-notice">位置可能滞后。白色圆圈的中心或大小与实物不符时，不要确认。</div>
          <label class="review-check"><input id="physical-checked" type="checkbox" ${this._physicalChecked ? 'checked' : ''} ${!canReview || this._confirming ? 'disabled' : ''}>我已现场核对尺寸、余量和方向；${doorCondition}；机身可按圆形计算，白色圆圈的中心和大小与停靠机身一致。</label>
          <button id="confirm-door-sweep" class="btn-primary" ${!canReview || !this._physicalChecked || this._confirming ? 'disabled' : ''}>${fixed ? '保存无框候选' : '保存防撞设置'}</button>
        </div>
      </section>`;
    const reload = `<div class="actions"><button id="reload-parked-position" ${this._loadingContext || this._confirming ? 'disabled' : ''}>重新读取</button></div>`;
    const showWarning = issueText || needsNewReference;
    return `<div class="panel door-setup">
      <div class="section-head"><strong>柜门防撞设置</strong><span class="state ${showingSaved ? 'ready' : ''}">${showingSaved ? '✓ ' : ''}${status}</span></div>
      <div class="helper intro">${intro}</div>
      ${needsNewReference ? `<div class="setup-notice" role="status">${this._escape(this._doorReason(sweep.reason))}</div>` : ''}
      ${issueText ? `<div class="setup-notice" role="status">${this._escape(issueText)}</div>` : ''}
      ${showWarning ? reload : ''}
      <details id="door-size-details" class="setup-step" ${needsSizes ? 'open' : ''}>
        <summary>${this._icon("size")}${isConfirmedReady ? '门和机器人尺寸' : '① 填写门和机器人尺寸'}${needsSizes ? '' : '<small>已填写</small>'}</summary>
        ${needsSizes ? `<div class="setup-notice"><strong>先补齐安装尺寸</strong><p>请填写或修正：${missing.join('、')}。</p></div>` : ''}
        <div class="helper">${model} · ${side}${hinge ? ` · ${hinge}` : ''}<br>${dimensions}<br>${values}</div>
        <a class="settings-link" href="/config/integrations/integration/roborock_plus" target="_blank" rel="noopener noreferrer">${needsSizes ? '去填写尺寸' : '修改尺寸'}</a>
        <div class="helper">打开 Roborock Plus 的配置 → 车库门控制。设置后返回，点击顶部刷新按钮重新加载地图。</div>
        <details id="door-measurement-help" class="measurement-help"><summary>怎么选择门型、测量间隙？</summary>
          <div class="door-types"><span>↶ 单扇平开</span><span>↶ ↷ 双扇平开</span><span>↑ 上翻门</span></div>
          <div class="measurement-diagram" role="img" aria-label="俯视示意：从停靠机器人靠门侧的外缘，测到关闭柜门的内侧面">
            <span class="measure-robot">机身</span><span class="measure-gap">← 间隙 →</span><span class="measure-door">关闭的柜门</span>
          </div>
          <p class="helper">机器人停靠时，从机身靠门侧的外缘，量到关闭柜门的内侧面。机器人直径量实际机身，不含安全余量。单位均为 mm。</p>
          <p class="helper">平开门开角须不超过 90°；上翻门须为固定顶铰链。机身须能按圆形计算。100 mm 是首次建议值，不是安全保证；安全余量需现场核对。</p>
        </details>
      </details>
      ${!this._legacyAvailable() ? (showWarning ? '' : reload) : isConfirmedReady
        ? `<details id="door-recalibrate-details" class="setup-step"><summary>${this._icon("target")}重新标定位置</summary>${recalibrationBody}${showWarning ? '' : reload}</details>`
        : recalibrationBody + (showWarning ? '' : reload)}
      ${this._exitPanel()}
      ${this._legacyTools()}
      <details id="door-technical-details" class="technical-details"><summary>${this._icon("code")}技术详情</summary>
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
    const fixed = sweep.strategy === "parked_20_v1";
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
        ...(fixed ? { strategy: "parked_20_v1" } : {}),
      });
      if (request !== this._confirmationRequest || generation !== this._contextGeneration) return;
      this._physicalChecked = false;
      await this._loadContext();
      if (vacuumId === this._vacuumEntityId && imageId === this._imageEntityId && generation + 1 === this._contextGeneration) {
        this._notice = fixed ? "已单独保存无框候选，请到集成选项核对。未切换模式。" : "几何配置已确认；未操作门或机器人。";
        this._render();
      }
    } catch (err) {
      if (request !== this._confirmationRequest || generation !== this._contextGeneration) return;
      this._physicalChecked = false;
      if (this._exitChanged()) {
        this._invalidateContext();
        this._error = this._doorReason(err?.message || String(err));
        this._render();
      } else if (fixed && err?.message === "position_unverifiable") {
        this._error = "尚未取得独立的停靠地图，请等待下一帧后再次核对。";
      } else {
        if (this._context?.door_sweep) this._context.door_sweep.parked_candidate = null;
        this._error = this._doorReason(err?.message || String(err));
      }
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
      this._editingPlacement = false;
      this._exitStale = this._exitChanged();
      if (!this._legacyAvailable()) this._legacyZoneExpanded = false;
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
      this._notice = "";
      this._contextImageUrl = this._currentImageUrl();
    } catch (err) {
      if (generation !== this._contextGeneration) return;
      this._error = err?.message || String(err);
      this._notice = "";
    } finally {
      if (generation === this._contextGeneration) {
        this._loadingContext = false;
        this._renderWhenIdle();
      }
    }
  }

  async _saveDraft() {
    if (this._dragStart || !this._vacuumEntityId || !this._canEditLegacyZone()) return;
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
    if (this._dragStart || !this._vacuumEntityId || !this._canEditLegacyZone()) return;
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
    if (!this._legacyAvailable()) open = false;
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
    return this._legacyAvailable() && this._legacyZoneExpanded && !!this._loadedZoneSnapshot() && !this._writingZone &&
      !this._loadingContext && !this._confirming;
  }

  _paintDraft() {
    const rect = this.shadowRoot.getElementById("draft-rect");
    if (!rect) return;
    for (const key of ["x", "y", "width", "height"]) {
      rect.setAttribute(key, String(this._draftRect?.[key] ?? 0));
    }
  }

  _onPointerDown(event) {
    if (this._dragStart || event.isPrimary === false) return;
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
    const save = this.shadowRoot.getElementById("save-zone");
    if (save) save.disabled = true;
    this._dragStart = this._pointerToViewBox(event);
    this._draftRect = {
      x: this._dragStart.x,
      y: this._dragStart.y,
      width: 0,
      height: 0,
    };
    this._paintDraft();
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
    this._paintDraft();
  }

  _onPointerUp(event) {
    if (!this._dragStart) return;
    if (
      this._activePointerId !== null &&
      event?.pointerId !== undefined &&
      event.pointerId !== this._activePointerId
    ) {
      return;
    }
    this._dragStart = null;
    this._activePointerId = null;
    if (event?.type === "pointercancel" || event?.type === "lostpointercapture") {
      this._draftRect = null;
      this._paintDraft();
    }
    if (event?.currentTarget?.hasPointerCapture?.(event.pointerId)) {
      event.currentTarget.releasePointerCapture(event.pointerId);
    }
    const save = this.shadowRoot.getElementById("save-zone");
    if (save) save.disabled = !this._canEditLegacyZone() ||
      !(this._draftRect?.width > 0 && this._draftRect?.height > 0);
    if (this._renderPending) this._renderWhenIdle();
  }

  _handleImageLoad(event, generation = this._contextGeneration) {
    const img = event.currentTarget;
    if (generation !== this._contextGeneration || img !== this.shadowRoot.getElementById("map-image")) return;
    if (img.getAttribute("src") !== this._currentImageUrl() || !img.naturalWidth || !img.naturalHeight) return;
    this._failedImageUrl = null;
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
      this._renderWhenIdle();
    }
    // The first load creates the overview in _render. Paint that canvas immediately.
    const canvas = this.shadowRoot.getElementById("overview-pixels");
    if (canvas && canvas !== this._overview?.canvas) {
      canvas.getContext("2d").drawImage(img, 0, 0, canvas.width, canvas.height);
      this._overview = { canvas, generation, imageUrl: this._loadedImageUrl };
    }
  }

  _render() {
    this._renderPending = false;
    this._selectedState = this._selectionState();
    // HA state pushes and image loads rebuild the DOM. Read its current state
    // synchronously so even a click whose toggle event is pending is preserved.
    const disclosureState = ["door-size-details", "door-measurement-help", "door-recalibrate-details", "door-offset-details", "door-technical-details", "exit-clearance"]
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
    const failed = imageUrl && this._failedImageUrl === imageUrl;
    const statusChips = [
      failed ? '<span role="alert" class="chip chip-danger">地图加载失败，请重新加载。</span>' : "",
      this._loadingContext ? '<span role="status" class="chip">正在读取地图…</span>' : "",
      this._notice
        ? `<span class="chip chip-success">${this._escape(this._notice)}</span>`
        : "",
      currentPos
        ? `<span class="chip">当前位置：x=${this._escape(this._context.current_position.x)}, y=${this._escape(this._context.current_position.y)}</span>`
        : "",
      this._legacyZoneExpanded && zoneSnapshot && this._context?.safe_zone
        ? `<span class="chip chip-info">危险区：x=${this._escape(this._context.safe_zone.min_x)}..${this._escape(this._context.safe_zone.max_x)}, y=${this._escape(this._context.safe_zone.min_y)}..${this._escape(this._context.safe_zone.max_y)}</span>`
        : "",
      this._sourceError
        ? `<span role="alert" class="chip chip-danger">${this._escape(this._sourceError)}</span>`
        : "",
      this._error
        ? `<span class="chip chip-danger">${this._escape(this._error)}</span>`
        : "",
    ]
      .filter(Boolean)
      .join("");

    const doorMap = this._doorMapView();
    let mapHint = "";
    if (this._selectingDoorDirection) {
      mapHint = "从白圈中心沿垂直于关闭柜门的方向，点击柜门外的一点。这里只标出方向。";
    } else if (this._context?.door_sweep?.geometry?.footprint_polygons?.length) {
      if (!this._savedMapReady()) mapHint = "请核对青色出柜箭头和门扇斜线范围。";
    } else if (this._placementSource === 'manual' && Number.isFinite(this._placement.heading_deg)) {
      mapHint = "方向已标出。核对青色箭头后，再预览防撞范围。";
    }

    const ratio = this._canvasWidth() / (this._canvasHeight() || 1);
    this.shadowRoot.innerHTML = `
      <style>
        :host {
          display: block;
          container: zones / inline-size;
          min-height: 100%;
          color-scheme: var(--ha-color-scheme, dark);
          color: var(--primary-text-color, #eef3f9);
          background: var(--primary-background-color, #101319);
          font: 15px/1.5 var(--primary-font-family, "Segoe UI", "Microsoft YaHei", sans-serif);
          --surface: var(--card-background-color, #1a1f27);
          --line: var(--divider-color, #303843);
          --muted: var(--secondary-text-color, #a6b3c3);
          --accent: var(--primary-color, #90d5ff);
        }
        *, *::before, *::after { box-sizing: border-box; }
        [hidden] { display: none !important; }
        :focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
        .wrap { --pad: clamp(16px, 2cqw, 30px); --ratio: ${Number.isFinite(ratio) && ratio > 0 ? ratio : 1}; }
        .icon { width: 19px; height: 19px; flex: none; stroke: currentColor; stroke-width: 1.7; stroke-linecap: round; stroke-linejoin: round; fill: none; }
        button, input, select, .settings-link {
          border: 1px solid var(--divider-color, #394454);
          border-radius: 9px;
          background: var(--secondary-background-color, #202731);
          color: inherit;
          font: inherit;
          font-size: 14px;
          min-width: 0;
          min-height: 40px;
          padding: 7px 13px;
        }
        button, .settings-link, .brand, summary, .section-head, .actions, .status-row, .map-controls, .map-legend, .map-legend span {
          display: flex; align-items: center; gap: 9px;
        }
        button, .settings-link { cursor: pointer; justify-content: center; text-decoration: none; font-weight: 500; }
        button:hover:not(:disabled), .settings-link:hover, select:hover { color: var(--primary-text-color, #eef3f9); background-color: var(--primary-background-color, #2a3846); border-color: var(--primary-color, #50627a); }
        button:disabled { cursor: default; opacity: .48; }
        .btn-primary, .settings-link, #load-context { background: var(--primary-color, #223a4d); color: var(--text-primary-color, #a4ddff); border-color: var(--primary-color, #355771); }
        .btn-danger { color: var(--error-color, #ffabb3); }
        .topbar { background: var(--card-background-color, #161a21); border-bottom: 1px solid var(--line); padding: 18px var(--pad); }
        .toolbar {
          display: grid; align-items: center; gap: 12px;
          grid-template-columns: minmax(max-content,1fr) minmax(0,230px) minmax(0,324px) auto;
        }
        .brand { font-size: 21px; letter-spacing: -.45px; font-weight: 600; gap: 12px; white-space: nowrap; }
        .brand .icon { width: 31px; height: 31px; color: var(--primary-color, #74ccff); }
        .field { min-width: 0; position: relative; }
        .field .icon { position: absolute; left: 12px; top: 50%; transform: translateY(-50%); color: var(--muted); pointer-events: none; }
        select { width: 100%; padding-left: 39px; cursor: pointer; text-overflow: ellipsis; }
        .actions, .status-row { flex-wrap: wrap; margin: 12px 0; }
        .status-row { margin-bottom: 0; }
        .chip { padding: 4px 10px; border-radius: 7px; background: #232d39; font-size: 13px; color: #c6d9ea; overflow-wrap: anywhere; }
        .chip-success { color: #84e9bf; background: #18362f; }
        .chip-danger { color: #ffb7c1; background: #462731; }
        .workspace {
          display: grid; grid-template-columns: clamp(310px, 25cqw, 370px) minmax(0, 1fr);
          margin: auto; max-width: 1780px; padding: var(--pad); gap: 20px; align-items: start;
        }
        .configuration { min-width: 0; display: grid; gap: 20px; grid-template-columns: minmax(0, 1fr); }
        .panel, .editor-card, #zone-overview {
          border-radius: 16px; border: 1px solid var(--line); background: var(--surface); min-width: 0;
        }
        .panel { padding: 20px 21px 6px; overflow-wrap: anywhere; }
        .section-head { font-size: 18px; justify-content: space-between; flex-wrap: wrap; }
        .section-head strong { font-weight: 600; }
        .state { color: #ffd394; background: #423422; font-size: 13px; padding: 3px 10px; border-radius: 15px; }
        .state.ready { color: #64e0b0; background: #18362f; }
        .helper { font-size: 14px; line-height: 1.7; color: var(--muted); }
        .intro { margin: 12px 0 18px; }
        .door-setup > details, section.setup-step { border-top: 1px solid var(--line); }
        summary { color: var(--primary-text-color, #e4ebf4); font-size: 15px; font-weight: 500; cursor: pointer; min-height: 62px; list-style: none; gap: 12px; }
        summary::-webkit-details-marker { display: none; }
        summary:hover, details[open] > summary { color: var(--accent); }
        summary::after { content: ""; flex: none; width: 8px; height: 8px; margin: 0 4px 0 auto; border-right: 1.5px solid #9daec1; border-bottom: 1.5px solid #9daec1; transform: rotate(-45deg); }
        details[open] > summary::after { transform: rotate(45deg); }
        summary .icon, summary small { color: var(--muted); }
        #door-size-details small { margin-left: auto; }
        #door-size-details > summary:has(small)::after { margin-left: 0; }
        #door-recalibrate-details .setup-step { border-top: 0; }
        section.setup-step { padding: 14px 0; }
        .setup-step h3 { font-size: 15px; margin: 0 0 12px; }
        .step-content { display: grid; gap: 12px; font-size: 14px; }
        .step-content summary, .measurement-help summary { min-height: 42px; font-size: 14px; }
        .step-content input[type="number"] { width: 100%; margin: 8px 0; }
        .setup-notice { padding: 10px 12px; border-left: 3px solid #f59e0b; background: #f59e0b12; font-size: 13px; line-height: 1.65; margin-bottom: 12px; }
        .setup-notice p { margin: 5px 0 0; }
        .settings-link { margin: 12px 0; }
        .door-types { display: flex; flex-wrap: wrap; gap: 12px; margin: 12px 0; font-size: 13px; }
        .measurement-diagram { display: flex; align-items: center; justify-content: center; gap: 8px; padding: 14px 4px; background: var(--primary-background-color, #10161e); font-size: 12px; }
        .measure-robot { border: 2px solid currentColor; border-radius: 50%; width: 52px; height: 52px; display: grid; place-items: center; flex-shrink: 0; }
        .measure-gap { color: var(--primary-color, #22d3ee); }
        .measure-door { border-left: 4px solid #f59e0b; padding: 20px 0 20px 8px; }
        .review-check { display: flex; align-items: start; gap: 8px; font-size: 14px; line-height: 1.6; }
        .review-check input { min-height: 0; height: 18px; width: 18px; padding: 0; margin: 2px 0 0; flex-shrink: 0; accent-color: var(--accent); }
        #zone-overview { padding: 0; overflow: hidden; display: block; background: #202630; }
        #zone-overview:hover { border-color: #57728e; }
        #zone-overview .section-head { font-size: 16px; padding: 15px 20px; background: var(--surface); border-bottom: 1px solid var(--line); }
        #zone-overview .section-head span { font-size: 13px; color: var(--accent); }
        .overview-image { display: block; position: relative; width: min(94%, calc(clamp(150px, 100dvh - 622px, 320px) * var(--ratio))); margin: 10px auto; }
        .overview-image canvas { display: block; width: 100%; }
        .overview-box { position: absolute; border: 2px solid #69e8ff; border-radius: 5px; background: #15558030; box-shadow: 0 0 0 2px #122731; }
        .editor-card { position: sticky; top: 12px; overflow: hidden; }
        .map-title { padding: 15px 21px; }
        .map-controls { gap: 3px; padding: 4px; border-radius: 10px; background: var(--primary-background-color, #10151c); }
        .map-controls button { min-height: 34px; border: 1px solid transparent; border-radius: 7px; padding: 6px 14px; color: var(--muted); background: transparent; }
        .map-controls [aria-pressed="true"] { color: #a4dfff; background: #253e54; border-color: #345773; opacity: 1; }
        #door-map-hint { padding: 0 20px 12px; color: var(--primary-text-color, #a5e6fa); }
        .map-stage { display: grid; place-items: center; border-block: 1px solid var(--line); background: #202630; }
        .editor { position: relative; width: min(100%, calc(max(300px, 100dvh - 290px) * var(--ratio))); overflow: hidden; container-type: inline-size; }
        .map-content { position: relative; transform-origin: top left; }
        #map-image { display: block; width: 100%; height: auto; }
        #editor-svg { position: absolute; inset: 0; width: 100%; height: 100%; }
        .editor[data-map-editing] #editor-svg { cursor: crosshair; touch-action: none; }
        /* vector-effect accounts for the SVG viewBox, but not the outer CSS zoom. */
        #editor-svg :is(polygon, line, circle, rect) {
          vector-effect: non-scaling-stroke; stroke-linejoin: round; stroke-width: calc(2px / var(--zoom));
        }
        #editor-svg :is([data-layer="door-footprint"], line) { stroke-width: calc(3px / var(--zoom)); }
        [data-layer="parked-clearance"] { stroke-dasharray: calc(6px / var(--zoom)) calc(5px / var(--zoom)); stroke: #c0d0e2; }
        [data-layer="placement-arrow"], [data-layer="door-direction"] { filter: drop-shadow(0 0 1px #111827); }
        .guide { display: none; pointer-events: none; position: absolute; transform: translateY(-50%); align-items: center; font-size: 13px; white-space: nowrap; }
        .guide span { padding: 4px 7px; background: #10151deb; border-radius: 6px; }
        .guide::after { content: ""; height: 1.5px; flex: 1; background: currentColor; box-shadow: 0 1px 2px #17202d; }
        .guide.right { flex-direction: row-reverse; }
        .map-legend { display: flex; flex-wrap: wrap; justify-content: center; gap: 10px clamp(15px, 2cqw, 32px); color: var(--primary-text-color, #c6d0dd); font-size: 14px; padding: 19px 12px; }
        .map-legend span { gap: 7px; }
        .map-legend i { width: 14px; height: 14px; border-radius: 3px; flex: none; }
        .map-legend .robot-key, .map-legend .margin-key { border-radius: 50%; border: 2px solid white; }
        .map-legend .margin-key { border: 1.5px dashed #bdd0df; background: #94a3b824; }
        .map-legend .exit-key { border-radius: 50%; background: #ffd76d; border: 1px solid #392708; }
        #exit-clearance { font-size: 14px; font-variant-numeric: tabular-nums; }
        .exit-version { display: inline-block; vertical-align: bottom; max-width: 18ch; overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }
        .map-legend .direction-key { color: #22d3ee; width: auto; height: auto; font-size: 17px; font-style: normal; }
        .map-legend .sweep-key { border: 1px solid #ff78bd; background: repeating-linear-gradient(135deg, #68294e 0 3px, #ffaad9 3px 5px); }
        .editor-card > .helper:only-child { padding: 24px; }
        @container (min-width: 540px) { .guide { display: flex; } }
        @container zones (width > 900px) {
          /* Let a tall, expanded form scroll past the sticky map. */
          .workspace:has(#zone-overview):not(:has(.door-setup > details[open])) {
            align-items: stretch;
            .configuration { grid-template-rows: auto 1fr; }
            #zone-overview { display: flex; flex-direction: column; align-items: stretch; justify-content: start; padding-bottom: 10px; }
            .overview-image { margin-block: auto; }
            .editor-card { display: flex; flex-direction: column; }
            .map-stage { flex: 1 0 auto; }
          }
        }
        @container zones (max-width: 900px) {
          .brand { grid-column: 1/-1; }
          .toolbar { grid-template-columns: minmax(0, 1fr) minmax(0, 1.3fr) auto; gap: 9px; }
          .workspace { grid-template-columns: minmax(0, 1fr); gap: 14px; }
          .editor-card { position: static; grid-row: 1; }
          #zone-overview, .guide { display: none; }
          .editor { width: min(100%, calc(56dvh * var(--ratio))); }
          summary { min-height: 52px; }
        }
        @container zones (max-width: 640px) {
          .wrap { --pad: 12px; }
          .topbar { padding: 13px var(--pad); }
          .brand { font-size: 18px; gap: 9px; }
          .brand .icon { width: 25px; height: 25px; }
          .toolbar { grid-template-columns: minmax(0, 1fr) 43px; }
          #load-context { grid-area: 2 / 2 / 4 / 3; height: 100%; padding: 0; }
          #load-context span, .map-controls .icon { display: none; }
          .panel, .editor-card { border-radius: 13px; }
          .panel { padding: 14px 15px 4px; }
          .map-title { padding: 10px 12px; }
          .section-head { font-size: 16px; }
          .map-controls button { font-size: 12px; padding: 5px 8px; }
          .map-legend { padding: 12px 8px; gap: 8px 15px; font-size: 12px; }
          .map-legend i { width: 12px; height: 12px; }
          .helper, select { font-size: 13px; }
          select { min-height: 35px; }
          .intro { margin: 8px 0 12px; }
        }
      </style>
      <div class="wrap">
        <div class="topbar">
          <div class="toolbar">
            <strong class="brand"><ha-menu-button id="menu-button"></ha-menu-button>${this._icon("zones")}Roborock Plus Zones</strong>
            <div class="field">
              ${this._icon("robot")}
              <select id="vacuum-select" aria-label="机器人">
              <option value="">请选择</option>
              ${this._vacuumEntities
                .map(
                  (entityId) =>
                    `<option value="${this._escape(entityId)}" ${
                      entityId === this._vacuumEntityId ? "selected" : ""
                    }>${this._escape(entityId)}</option>`
                )
                .join("")}
              </select>
            </div>
            <div class="field">
              ${this._icon("map")}
              <select id="image-select" aria-label="地图实体">
              <option value="">请选择</option>
              ${this._sortedImageEntitiesForVacuum(this._vacuumEntityId)
                .map(
                  (entityId) =>
                    `<option value="${this._escape(entityId)}" ${
                      entityId === this._imageEntityId ? "selected" : ""
                    }>${this._escape(entityId)}</option>`
                )
                .join("")}
              </select>
            </div>
            <button id="load-context" aria-label="加载地图" title="加载地图">${this._icon("reload")}<span>${imageUrl ? '重新加载' : '加载地图'}</span></button>
          </div>
          ${statusChips ? `<div class="status-row">${statusChips}</div>` : ""}
        </div>
        <div class="workspace">
        <div class="configuration">${this._doorSweepPanel(doorMap)}${this._mapOverview(doorMap)}</div>
        ${
          imageUrl
            ? `<div class="editor-card">
                <div class="section-head map-title">
                  <strong>${this._legacyZoneExpanded ? "原危险区" : "防撞范围"}</strong>
                  ${doorMap ? `<div class="map-controls" id="door-map-controls" role="group" aria-label="地图视图" data-view="${doorMap.near ? 'near' : 'whole'}">
                    ${[true, false].map(near => `<button aria-pressed="${near === doorMap.near}" ${near === doorMap.near ? 'disabled' : 'id="toggle-door-map-focus"'}>
                      ${this._icon(near ? 'target' : 'map')}${near ? '基站附近' : '全屋地图'}
                    </button>`).join("")}
                  </div>` : ""}
                </div>
                ${doorMap && mapHint ? `<div id="door-map-hint" class="helper" role="status">${mapHint}</div>` : ""}
                <div class="map-stage">
                <div class="editor" ${this._selectingDoorDirection || this._canEditLegacyZone() ? 'data-map-editing' : ''}>
                  <div class="map-content" style="--zoom: ${doorMap?.zoom || 1}; transform: ${doorMap?.transform || 'none'}">
                  <img id="map-image" alt="机器人地图" draggable="false" src="${this._escape(imageUrl)}">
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
                  ${this._doorSweepSvg(doorMap)}
                  ${
                    this._legacyZoneExpanded && zoneSnapshot
                      ? `<rect id="draft-rect" width="0" height="0" fill="rgba(255,165,0,0.15)" stroke="#ff9900" stroke-width="2" pointer-events="none"></rect>`
                      : ""
                  }
                  ${
                    currentPos
                      ? `<circle cx="${currentPos.x}" cy="${currentPos.y}" r="${8 / (doorMap?.zoom || 1)}" fill="#ffffff" stroke="#111111" stroke-width="2"></circle>`
                      : ""
                  }
                  </svg>
                  </div>
                  ${this._mapGuides(doorMap)}
                </div>
                </div>
                ${this._doorLegend(doorMap)}
              </div>`
            : `<div class="editor-card"><div class="helper">${this._loadingContext ? "正在读取地图…" : "请选择机器人和地图实体，再加载地图。"}</div></div>`
        }
        </div>
      </div>
    `;

    this._syncMenu();
    if (this._draftRect) this._paintDraft();
    for (const id of ["vacuum-select", "image-select", "door-lateral-offset"]) {
      this.shadowRoot.getElementById(id)?.addEventListener("blur", () => {
        if (this._renderPending) this._renderWhenIdle();
      });
    }
    // Keep painted pixels across HA pushes instead of waiting for another img load.
    const slot = this.shadowRoot.getElementById("overview-pixels");
    const cached = this._overview;
    if (slot && cached && cached.generation === this._contextGeneration &&
        cached.imageUrl === imageUrl && cached.canvas.width === slot.width && cached.canvas.height === slot.height) {
      slot.replaceWith(cached.canvas);
    } else {
      this._overview = null;
    }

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
      ?.addEventListener("click", () => this._sourceError ? this._loadEntitySources() : this._loadContext());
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
    const switchView = () => {
      this._focusDoorMap = !doorMap.near;
      this._render();
    };
    this.shadowRoot.getElementById("toggle-door-map-focus")?.addEventListener("click", switchView);
    this.shadowRoot.getElementById("zone-overview")?.addEventListener("click", switchView);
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
    this.shadowRoot.getElementById("preview-fixed-sweep")?.addEventListener("click", () => this._previewDoorSweep(true));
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
        if (this._failedImageUrl !== imageUrl) {
          this._failedImageUrl = imageUrl;
          this._renderWhenIdle();
        }
      });
    }
    const svg = this.shadowRoot.getElementById("editor-svg");
    if (svg) {
      svg.addEventListener("pointerdown", (ev) => this._onPointerDown(ev));
      svg.addEventListener("pointermove", (ev) => this._onPointerMove(ev));
      svg.addEventListener("pointerup", (ev) => this._onPointerUp(ev));
      svg.addEventListener("pointercancel", (ev) => this._onPointerUp(ev));
      svg.addEventListener("lostpointercapture", (ev) => this._onPointerUp(ev));
    }
    if (["physical-checked", "toggle-door-map-focus", "zone-overview", "load-context"].includes(activeId)) {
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
