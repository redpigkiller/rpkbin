"""Explicit compilation settings and target-dependent pool validation."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType

from .errors import ConfigError
from .machine import _ret_locs
from .target import MemLoc


@dataclass(frozen=True)
class CompileConfig:
    spill_pool: Mapping
    comments: bool
    park_depth: int = field(default=0, kw_only=True)
    park_policy: str = field(default="smallest", kw_only=True)
    source_lines: bool = field(default=False, kw_only=True)
    apply_rewrites: bool = field(default=True, kw_only=True)
    pool_overlay: bool = field(default=False, kw_only=True)
    split_live_ranges: bool = field(default=False, kw_only=True)
    disabled_forms: tuple = field(default=(), kw_only=True)

    def __post_init__(self):
        if type(self.park_depth) is not int or self.park_depth < 0:
            raise ConfigError(f"park_depth {self.park_depth!r}: expected nonnegative integer")
        if not isinstance(self.park_policy, str) or self.park_policy not in ("smallest", "stack_first", "slot_first"):
            raise ConfigError(f"park_policy {self.park_policy!r}: expected smallest, stack_first or slot_first")
        for flag_name in ("source_lines", "apply_rewrites", "pool_overlay", "split_live_ranges"):
            if type(getattr(self, flag_name)) is not bool:
                raise ConfigError(f"{flag_name} {getattr(self, flag_name)!r}: expected bool")
        if not isinstance(self.disabled_forms, tuple) or any(not isinstance(item, str) or not item for item in self.disabled_forms):
            raise ConfigError(f"disabled_forms {self.disabled_forms!r}: expected tuple of nonempty form names")
        if not isinstance(self.spill_pool, Mapping) or len(self.spill_pool) > 1:
            raise ConfigError(f"spill_pool {self.spill_pool!r}: expected at most one data space")
        if type(self.comments) is not bool:
            raise ConfigError(f"comments {self.comments!r}: expected bool")
        for space, bounds in self.spill_pool.items():
            if not isinstance(space, str) or not isinstance(bounds, tuple) or len(bounds) != 2 or any(type(v) is not int for v in bounds) or bounds[0] < 0 or bounds[0] > bounds[1]:
                raise ConfigError(f"spill_pool {space!r}={bounds!r}: expected nonnegative inclusive interval")
        object.__setattr__(self, "spill_pool", MappingProxyType(dict(self.spill_pool)))


def _validate_config(target, config, functions):
    if config.disabled_forms:
        form_ids = {f.id for f in target.forms}
        form_ops = {f.op for f in target.forms}
        unknown = [name for name in config.disabled_forms if name not in form_ids and name not in form_ops]
        if unknown:
            raise ConfigError(f"disabled_forms {tuple(unknown)!r}: unknown form id or op")
    spaces = {s.name: s for s in target.spaces}
    locations = [loc for candidates in target.abi.arg_locs.values() for loc in candidates]
    locations.extend(target.abi.ret_locs.values())
    for fn in functions.values():
        locations.extend(fn.abi.get("args", ()))
        locations.extend(_ret_locs(fn.abi))
    for name, (low, high) in config.spill_pool.items():
        if name not in spaces or spaces[name].kind != "data" or high >= 1 << spaces[name].addr_bits:
            raise ConfigError(f"spill_pool {name!r}={low, high!r}: unknown data space or out of range")
        for loc in locations:
            if isinstance(loc, MemLoc) and loc.space == name and not (loc.addr + loc.n <= low or loc.addr > high):
                raise ConfigError(f"spill_pool {name!r}={low, high!r}: overlaps ABI location {loc!r}")
