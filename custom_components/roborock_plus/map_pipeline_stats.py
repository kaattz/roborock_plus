"""Bounded timings for V1 position requests. Keep no images or locations."""

from collections import Counter, deque
from dataclasses import dataclass
from math import ceil


@dataclass(slots=True)
class _Timing:
    sequence: int
    result: str
    rpc_ms: float | None
    coordinates_ms: float | None
    render_ms: float | None = None


def _summary(values):
    samples = [round(value, 3) for value in values if value is not None]
    if not samples:
        return {"count": 0, "last": None, "p95": None, "max": None}
    return {"count": len(samples), "last": samples[-1], "max": max(samples),
            "p95": sorted(samples)[ceil(.95 * len(samples)) - 1]}


class MapPipelineStats:
    """Compute nearest-rank percentiles only on diagnostic export."""

    def __init__(self):
        self._frames: deque[_Timing] = deque(maxlen=60)

    def record(self, sequence, result, rpc_ms, coordinates_ms):
        self._frames.append(_Timing(sequence, result, rpc_ms, coordinates_ms))

    def rendered(self, sequence, elapsed):
        for frame in reversed(self._frames):
            if frame.sequence == sequence:
                frame.render_ms = elapsed
                break

    def snapshot(self):
        counts = Counter(accepted=0, duplicate=0, rpc_failed=0, invalid_frame=0, superseded=0)
        counts.update(frame.result for frame in self._frames)
        return {
            "last_result": self._frames[-1].result if self._frames else None,
            "counts": dict(counts),
            "rpc_ms": _summary(frame.rpc_ms for frame in self._frames),
            "coordinates_ms": _summary(frame.coordinates_ms for frame in self._frames),
            "render_ms": _summary(frame.render_ms for frame in self._frames),
        }
