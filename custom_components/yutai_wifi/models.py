"""Explicit, reviewed model profiles. Unknown models never inherit a mapping."""

from dataclasses import dataclass
import math
from types import MappingProxyType


@dataclass(frozen=True)
class Property:
    key: str
    siid: int
    piid: int
    kind: type
    minimum: float = 0
    maximum: float = 65535

    def valid(self, value) -> bool:
        if self.kind is str:
            return isinstance(value, str) and len(value) <= 128
        if self.kind is bool:
            return type(value) is bool
        if self.kind is int and type(value) is not int:
            return False
        if type(value) not in (int, float):
            return False
        return math.isfinite(value) and self.minimum <= value <= self.maximum


@dataclass(frozen=True)
class ModelProfile:
    model: str
    name: str
    properties: tuple[Property, ...]
    settings: tuple[Property, ...] = ()


JDLS1 = ModelProfile(
    model="yutai.plug.jdls1",
    name="Yutai JDLS1",
    properties=(
        Property("relay", 2, 1, bool),
        Property("energy", 3, 1, float),
        Property("power", 3, 2, int, maximum=10000),
        Property("current", 3, 4, float),
        Property("voltage", 3, 5, int),
    ),
    settings=(
        Property("power_on", 2, 2, int, maximum=2),
        Property("indicator", 4, 1, bool),
        Property("dnd", 7, 1, str),
        Property("cycle", 7, 2, str),
        Property("power_limit", 7, 3, int, maximum=5000),
        Property("double_click", 7, 4, int, maximum=1439),
        Property("jog", 7, 6, int, maximum=0xFFFFFFFF),
        Property("child_lock", 7, 7, bool),
        Property("timers", 7, 8, str),
    ),
)
SOCN1 = ModelProfile(
    model="yutai.plug.socn1",
    name="Yutai SOCN1",
    properties=(Property("relay", 2, 1, bool),),
    settings=(
        Property("power_on", 2, 2, int, maximum=2),
        Property("indicator", 4, 1, bool),
        Property("dnd", 7, 1, str),
        Property("cycle", 7, 2, str),
        Property("double_click", 7, 4, int, maximum=1439),
        Property("jog", 7, 6, int, maximum=0xFFFFFFFF),
        Property("child_lock", 7, 7, bool),
        Property("timers", 7, 8, str),
    ),
)
PROFILES = MappingProxyType({profile.model: profile for profile in (JDLS1, SOCN1)})
