"""Exercise panel registration without starting HA."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from custom_components.roborock_plus import panel


def test_panel_only_versions_the_module_url(monkeypatch):
    base = Path(panel.__file__).parent
    manifest = json.loads((base / "manifest.json").read_text(encoding="utf-8"))
    hass = SimpleNamespace(data={}, http=SimpleNamespace(async_register_static_paths=AsyncMock()))
    register = AsyncMock()
    monkeypatch.setattr(panel, "async_get_integration", AsyncMock(
        return_value=SimpleNamespace(manifest=manifest)), raising=False)
    monkeypatch.setattr(panel, "async_setup_component", AsyncMock())
    monkeypatch.setattr(panel.panel_custom, "async_register_panel", register)
    asyncio.run(panel.async_setup_panel(hass))
    asyncio.run(panel.async_setup_panel(hass))
    register.assert_awaited_once()
    static, = hass.http.async_register_static_paths.await_args.args[0]
    assert Path(static.path).is_file() and static.url_path == panel.PANEL_STATIC_URL
    assert static.url_path.endswith("-v2.js") and not static.cache_headers
    assert register.await_args.kwargs["module_url"] == f"{static.url_path}?v={manifest['version']}"
    assert register.await_args.kwargs["require_admin"]
