"""Limits on the machine resources a build may take

A build runs vendor tools that happily take every CPU and all the memory
of the machine. These limits keep the machine usable while a build runs.
They apply to gbs and to every process it starts, together, and are
enforced as far as the platform allows; unsupported limits are ignored.
"""

from __future__ import annotations
import atexit
import re
from dataclasses import dataclass
from typing import Any, Optional

from .. import logging
from .platform import ResourceConfinement

__all__ = ["MemorySize", "ResourceLimits", "ResourceLimitsError", "confine"]


class ResourceLimitsError(ValueError):
    """Invalid resource limit specification"""


@dataclass(frozen=True)
class MemorySize:
    """An amount of memory, absolute or relative to the physical memory"""

    amount: float
    relative: bool = False
    """When set, `amount` is a percentage of the physical memory."""

    _UNITS = {"": 1, "K": 1 << 10, "M": 1 << 20, "G": 1 << 30, "T": 1 << 40}
    _SYNTAX = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([KMGT]?|%)\s*$", re.IGNORECASE)

    @classmethod
    def parse(cls, value: Any) -> "MemorySize":
        """Parse a size: bytes, a K/M/G/T suffixed size or a percentage

        Raises:
            ResourceLimitsError: If the value does not parse
        """
        if isinstance(value, bool):
            raise ResourceLimitsError(f"invalid memory size {value!r}")
        if isinstance(value, int):
            return cls(float(value))

        m = cls._SYNTAX.match(str(value))
        if not m:
            raise ResourceLimitsError(
                f"invalid memory size {value!r}, expected bytes, "
                f"a K/M/G/T suffixed size or a percentage"
            )
        number, unit = float(m.group(1)), m.group(2).upper()
        if unit == "%":
            if not 0 < number <= 100:
                raise ResourceLimitsError(f"memory percentage {value!r} out of range")
            return cls(number, relative=True)
        return cls(number * cls._UNITS[unit])

    def resolve(self, physical: int) -> int:
        """Size in bytes, given the physical memory size in bytes"""
        if self.relative:
            return int(physical * self.amount / 100)
        return int(self.amount)

    def __str__(self) -> str:
        if self.relative:
            return f"{self.amount:g}%"
        return f"{int(self.amount)}"


@dataclass(frozen=True)
class ResourceLimits:
    """Resource limits of a build; None disables a limit"""

    nice: Optional[int] = 10
    """Scheduling niceness of the build, 0 to 19"""
    memory_high: Optional[MemorySize] = MemorySize(80, relative=True)
    """Memory use above which the build is throttled and reclaimed from"""
    memory_max: Optional[MemorySize] = MemorySize(90, relative=True)
    """Memory use above which the out-of-memory killer acts in the build"""
    cpu_weight: Optional[int] = 20
    """Share of CPU time under contention, 1 to 10000, others get 100"""
    io_weight: Optional[int] = 20
    """Share of disk bandwidth under contention, 1 to 10000, others get 100"""

    _INT_RANGES = {
        "nice": (0, 19),
        "cpu_weight": (1, 10000),
        "io_weight": (1, 10000),
    }

    @classmethod
    def from_config(cls, data: dict[str, Any]) -> "ResourceLimits":
        """Build limits from a `resources:` configuration mapping

        Keys absent from the mapping keep their default, keys set to
        null disable the limit.

        Raises:
            ResourceLimitsError: On unknown keys or invalid values
        """
        values = {}
        for key, value in data.items():
            if key in cls._INT_RANGES:
                values[key] = cls._parse_int(key, value)
            elif key in ("memory_high", "memory_max"):
                try:
                    values[key] = None if value is None else MemorySize.parse(value)
                except ResourceLimitsError as e:
                    raise ResourceLimitsError(f"{key}: {e}") from None
            else:
                raise ResourceLimitsError(f"unknown resource limit {key!r}")
        return cls(**values)

    @classmethod
    def _parse_int(cls, key: str, value: Any) -> Optional[int]:
        if value is None:
            return None
        low, high = cls._INT_RANGES[key]
        if isinstance(value, bool) or not isinstance(value, int) \
                or not low <= value <= high:
            raise ResourceLimitsError(
                f"{key} must be an integer from {low} to {high}, got {value!r}"
            )
        return value


_confinement: Optional[ResourceConfinement] = None


def confine(limits: ResourceLimits) -> None:
    """Apply limits to this process and every process it starts later

    Once confined, processes left behind by the build are terminated
    when gbs exits, where the platform can find them.
    """
    global _confinement
    if _confinement is not None:
        return

    logger = logging.get_logger("resources")
    _confinement = ResourceConfinement(logger)
    _confinement.apply(limits)
    atexit.register(_confinement.release)
