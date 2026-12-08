"""Shared offline V1 map-polling harness using the real library MapContentTrait."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

from roborock.devices.traits.v1.map_content import MapContent, MapContentTrait

import garage_pkg_loader  # noqa: F401
from _garage_pkg import coordinator as integration


class Harness:
    def __init__(self, monkeypatch):
        self.start = datetime(2026, 11, 18, 16, 0, tzinfo=UTC)
        self.now = self.start
        monkeypatch.setattr(integration.dt_util, "utcnow", lambda: self.now)
        self.trait = MapContentTrait()
        self.trait.raw_api_response = b"previous"
        self.trait.map_data = NS(vacuum_position=NS(x=100, y=200))
        self.trait._rpc_channel = NS(send_command=self.send)
        self.trait.converter = NS(async_parse_map_content=self.parse)
        self.status = NS(current_map=0, state="idle")
        cls = integration.RoborockDataUpdateCoordinator
        self.coordinator = object.__new__(cls)
        self.coordinator.properties_api = NS(map_content=self.trait, status=self.status)
        self.coordinator.last_map_position_update = self.start - timedelta(seconds=1)
        self.coordinator._observe_stuck_detection = self.observe_stuck
        self.result = b"current"
        self.parsed = NS(vacuum_position=NS(x=150, y=250))
        self.calls = []
        self.on_request = None

    async def send(self, _command):
        self.calls.append("refresh")
        if self.on_request:
            await self.on_request()
        self.now += timedelta(seconds=1)
        return self.result

    async def parse(self, response):
        self.calls.append("parse")
        self.now += timedelta(seconds=1)
        return MapContent(map_data=self.parsed, raw_api_response=response)

    def observe_stuck(self):
        self.calls.append(("stuck", self.coordinator.last_map_position_update))

    async def poll(self):
        await self.coordinator._async_update_map_position()
