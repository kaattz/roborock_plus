"""Editor status refreshes must reach the same safety observer as device pushes."""
from types import SimpleNamespace as NS
import asyncio
from unittest.mock import AsyncMock

import garage_pkg_loader  # noqa: F401
from _garage_pkg.door_sweep_candidate import async_read_entity_status


def test_editor_status_refresh_reaches_coordinator_safety_observer():
    observed = []
    status = NS(state=NS(name='returning_home'), current_map=2, refresh=AsyncMock())
    coordinator = NS(observe_live_status=lambda: observed.append((status.state.name, status.current_map)))
    entity = NS(coordinator=coordinator, _status_trait=status)
    assert asyncio.run(async_read_entity_status(entity)) == ('returning_home', 2)
    assert observed == [('returning_home', 2)]
