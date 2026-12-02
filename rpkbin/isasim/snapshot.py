"""Immutable checkpoint values and explicit configuration compatibility."""

from __future__ import annotations

import json as _json
import os
import re as _re
from copy import deepcopy as _deepcopy

from .errors import SnapshotError
from .events import _WIDE_INT_LIMIT, _json_safe_value
from .stimulus import Device as _Device

_WIDE_HEX_RE = _re.compile(r"-?0x[1-9a-f][0-9a-f]*")
_COW_PAGE_SHIFT = 8
_COW_PAGE_SIZE = 1 << _COW_PAGE_SHIFT


def _decode_wide_ints(value):
    if (
        isinstance(value, str)
        and len(value) >= 500
        and _WIDE_HEX_RE.fullmatch(value) is not None
    ):
        parsed = int(value, 16)
        return parsed if abs(parsed) >= _WIDE_INT_LIMIT else value
    if isinstance(value, list):
        return [_decode_wide_ints(item) for item in value]
    if isinstance(value, dict):
        return {key: _decode_wide_ints(val) for key, val in value.items()}
    return value


class Snapshot:
    __slots__ = ("_raw_data", "_cow")

    def __init__(self, _data):
        object.__setattr__(self, "_raw_data", _deepcopy(_data))
        object.__setattr__(self, "_cow", None)

    @classmethod
    def _from_cow(
        cls, mcu_name, signature, state_meta, mem_pages, init_pages
    ) -> Snapshot:
        obj = cls.__new__(cls)
        cow = {
            "mcu_name": mcu_name,
            "signature": _deepcopy(signature),
            "registers": dict(state_meta["registers"]),
            "irq": dict(state_meta["irq"]),
            "cycle": state_meta["cycle"],
            "steps": state_meta["steps"],
            "instructions": state_meta["instructions"],
            "stimuli": _deepcopy(state_meta["stimuli"]),
            "devices": _deepcopy(state_meta["devices"]),
            "mem_pages": mem_pages,
            "init_pages": init_pages,
        }
        object.__setattr__(obj, "_raw_data", None)
        object.__setattr__(obj, "_cow", cow)
        return obj

    @property
    def _data(self):
        if self._raw_data is not None:
            return self._raw_data
        cow = self._cow
        return {
            "mcu_name": cow["mcu_name"],
            "signature": cow["signature"],
            "state": {
                "registers": cow["registers"],
                "memory": {
                    space: [cell for page in pages for cell in page]
                    for space, pages in cow["mem_pages"].items()
                },
                "initialized": {
                    space: [cell for page in pages for cell in page]
                    for space, pages in cow["init_pages"].items()
                },
                "irq": cow["irq"],
                "cycle": cow["cycle"],
                "steps": cow["steps"],
                "instructions": cow["instructions"],
                "stimuli": cow["stimuli"],
                "devices": cow["devices"],
            },
        }

    def __repr__(self) -> str:
        if self._cow is not None:
            cow = self._cow
            return (
                f"Snapshot(mcu={cow['mcu_name']!r}, "
                f"cycle={cow['cycle']}, steps={cow['steps']})"
            )
        mcu_name = self._raw_data.get("mcu_name")
        state = self._raw_data.get("state", {})
        return f"Snapshot(mcu={mcu_name!r}, cycle={state.get('cycle')}, steps={state.get('steps')})"

    def __setattr__(self, name, value):
        raise AttributeError("Snapshot is immutable")

    def save(self, path: str | os.PathLike[str]) -> None:
        try:
            payload = _json.dumps(_json_safe_value(self._data), separators=(",", ":"))
            with open(path, "w", encoding="utf-8", newline="\n") as stream:
                stream.write(payload)
        except (OSError, TypeError, ValueError) as error:
            raise SnapshotError(f"path={path!r}: {error}") from error

    @staticmethod
    def load(path: str | os.PathLike[str]) -> Snapshot:
        try:
            with open(path, encoding="utf-8-sig") as stream:
                data = _json.load(stream)
        except (OSError, ValueError) as error:
            raise SnapshotError(f"path={path!r}: {error}") from error
        # JSON object order is not required for external checkpoint files.
        if (
            not isinstance(data, dict)
            or list(data.keys()) != ["mcu_name", "signature", "state"]
        ) and (
            not isinstance(data, dict)
            or len(data) != 3
            or any(key not in data for key in ("mcu_name", "signature", "state"))
        ):
            raise SnapshotError(f"path={path!r}: invalid top-level keys")
        if (
            not isinstance(data["mcu_name"], str)
            or not isinstance(data["signature"], dict)
            or not isinstance(data["state"], dict)
        ):
            raise SnapshotError(f"path={path!r}: invalid checkpoint types")
        data["signature"] = _decode_wide_ints(data["signature"])
        data["state"] = _decode_wide_ints(data["state"])
        return Snapshot(data)


class _Snapshots:
    def _stimulus_runtime(self, runtime):
        if not isinstance(runtime, list) or len(runtime) != len(self._stimuli):
            raise ValueError(f"stimuli={runtime!r}: invalid runtime list")
        validated = []
        for index, (entry, item) in enumerate(zip(self._stimuli, runtime)):
            keys = (
                ("position",)
                if entry["kind"] == "read_seq"
                else ("seen", "fired", "pending")
            )
            if (
                not isinstance(item, dict)
                or len(item) != len(keys)
                or any(key not in item for key in keys)
            ):
                raise ValueError(
                    f"stimuli[{index}]={item!r}: expected runtime keys {keys!r}"
                )
            for key in keys:
                value = item[key]
                if key == "pending":
                    valid = isinstance(value, list) and all(
                        type(cycle) is int and cycle >= 0 for cycle in value
                    )
                else:
                    valid = type(value) is int and value >= 0
                if not valid:
                    raise ValueError(
                        f"stimuli[{index}].{key}={value!r}: invalid runtime value"
                    )
            validated.append({key: _deepcopy(item[key]) for key in keys})
        return validated

    def _signature(self):
        signature = {
            "spaces": [
                [name, s["cell_bits"], s["size"], s["is_program"]]
                for name, s in self._mcu._spaces.items()
            ],
            "registers": [
                [
                    name,
                    r["bits"],
                    r["is_pc"],
                    [[key, high, low] for key, (high, low) in r["fields"].items()],
                ]
                for name, r in self._mcu._registers.items()
            ],
            "irq_lines": list(self._mcu._irqs),
            "devices": [
                [e["space"], e["lo"], e["hi"], type(e["obj"]).__name__]
                for e in self._devices
            ],
            "stimuli": [self._stimulus_signature(e) for e in self._stimuli],
        }
        if self._mcu._aliases:
            signature["aliases"] = [list(item) for item in self._mcu._aliases.items()]
        if self._mem_aliases:
            signature["mem_aliases"] = [
                [
                    info.name,
                    info.target,
                    info.space,
                    info.lo,
                    info.hi,
                    info.bit_hi,
                    info.bit_lo,
                    info.endian,
                    info.bit_order,
                    info.bits,
                ]
                for info in self._mem_aliases.values()
            ]
        regions = [
            [name, [list(region) for region in space["regions"]]]
            for name, space in self._mcu._spaces.items()
            if space.get("regions")
        ]
        if regions:
            signature["regions"] = regions
        return signature

    def _device_state(self, device):
        get = getattr(device, "get_state", None)
        put = getattr(device, "set_state", None)
        if (
            not callable(get)
            or not callable(put)
            or getattr(put, "__func__", None) is _Device.set_state
        ):
            raise SnapshotError(
                f"device={type(device).__name__}: get_state/set_state required"
            )
        try:
            return get()
        except NotImplementedError as error:
            raise SnapshotError(
                f"device={type(device).__name__}: get_state/set_state required"
            ) from error

    def _capture_cow_pages(self):
        if self._cow_mem_pages is None:
            mem_pages = {}
            init_pages = {}
            dirty = {}
            for name, meta in self._mcu._spaces.items():
                mem = self._memory[name]
                init = self._initialized[name]
                size = meta["size"]
                mem_pages[name] = [
                    tuple(mem[start : start + _COW_PAGE_SIZE])
                    for start in range(0, size, _COW_PAGE_SIZE)
                ]
                init_pages[name] = [
                    tuple(init[start : start + _COW_PAGE_SIZE])
                    for start in range(0, size, _COW_PAGE_SIZE)
                ]
                dirty[name] = set()
            self._cow_mem_pages = mem_pages
            self._cow_init_pages = init_pages
            self._cow_dirty = dirty
        else:
            for name in self._mcu._spaces:
                dirty_indices = self._cow_dirty[name]
                if not dirty_indices:
                    continue
                mem = self._memory[name]
                init = self._initialized[name]
                m_pages = self._cow_mem_pages[name]
                i_pages = self._cow_init_pages[name]
                for page_idx in dirty_indices:
                    start = page_idx << _COW_PAGE_SHIFT
                    end = start + _COW_PAGE_SIZE
                    m_pages[page_idx] = tuple(mem[start:end])
                    i_pages[page_idx] = tuple(init[start:end])
                dirty_indices.clear()
        return (
            {name: tuple(pages) for name, pages in self._cow_mem_pages.items()},
            {name: tuple(pages) for name, pages in self._cow_init_pages.items()},
        )

    def snapshot(self) -> Snapshot:
        device_states = [self._device_state(e["obj"]) for e in self._devices]
        runtime = []
        for entry in self._stimuli:
            runtime.append(
                {
                    key: _deepcopy(value)
                    for key, value in entry.items()
                    if key in ("position", "seen", "fired", "pending")
                }
            )
        mem_pages, init_pages = self._capture_cow_pages()
        state_meta = {
            "registers": self._registers,
            "irq": self._irq,
            "cycle": self._cycle,
            "steps": self._steps,
            "instructions": self._instructions,
            "stimuli": runtime,
            "devices": device_states,
        }
        return Snapshot._from_cow(
            self._mcu._name,
            self._signature(),
            state_meta,
            mem_pages,
            init_pages,
        )

    def _validate_snapshot_header(self, mcu_name, actual) -> None:
        if mcu_name != self._mcu._name:
            raise SnapshotError(f"mcu_name={mcu_name!r}: incompatible")
        signature = self._signature()
        if actual != signature:
            for key in dict.fromkeys((*signature, *actual)):
                if (
                    key not in actual
                    or key not in signature
                    or actual[key] != signature[key]
                ):
                    raise SnapshotError(
                        f"signature {key}={actual.get(key)!r}: expected {signature.get(key)!r}"
                    )

    def _validate_state_meta(
        self, registers, irq, cycle, steps, instructions, stimuli, devices
    ):
        for name, meta in self._mcu._registers.items():
            if type(registers[name]) is not int or not 0 <= registers[name] < (
                1 << meta["bits"]
            ):
                raise ValueError(f"register {name}")
        for value in (cycle, steps, instructions):
            if type(value) is not int or value < 0:
                raise ValueError("counters")
        if list(irq) != list(self._irq) or any(
            v not in (0, 1) for v in irq.values()
        ):
            raise ValueError("irq")
        if len(stimuli) != len(self._stimuli) or len(devices) != len(self._devices):
            raise ValueError("runtime configuration")
        return self._stimulus_runtime(stimuli)

    def _restore_devices(self, device_states) -> None:
        prior_states = []
        for entry in self._devices:
            device = entry["obj"]
            put = getattr(device, "set_state", None)
            if (
                not callable(put)
                or getattr(put, "__func__", None) is _Device.set_state
            ):
                raise SnapshotError(
                    f"device={type(device).__name__}: get_state/set_state required"
                )
            try:
                prior = _deepcopy(self._device_state(device))
            except (ValueError, KeyError, TypeError) as error:
                raise SnapshotError(
                    f"device={type(device).__name__}: {error}"
                ) from error
            prior_states.append((device, put, prior))
        applied = []
        for (device, put, prior), device_state in zip(prior_states, device_states):
            try:
                put(_deepcopy(device_state))
            except (NotImplementedError, ValueError, KeyError, TypeError) as error:
                for prev_put, prev_state in reversed(applied):
                    try:
                        prev_put(_deepcopy(prev_state))
                    except Exception:
                        pass
                if isinstance(error, NotImplementedError):
                    raise SnapshotError(
                        f"device={type(device).__name__}: set_state required"
                    ) from error
                raise SnapshotError(
                    f"device={type(device).__name__}: {error}"
                ) from error
            applied.append((put, prior))

    def _apply_restored_meta(
        self, registers, irq, cycle, steps, instructions, runtime
    ) -> None:
        self._registers = dict(registers)
        self._irq = dict(irq)
        self._cycle = cycle
        self._steps = steps
        self._instructions = instructions
        self._next_pc = self.state.pc
        for entry, item in zip(self._stimuli, runtime):
            if entry["kind"] == "read_seq":
                entry["position"] = item["position"]
            else:
                entry["seen"] = item["seen"]
                entry["fired"] = item["fired"]
                entry["pending"] = item["pending"]

    def restore(self, snap: Snapshot) -> None:
        self._require_idle()
        if not isinstance(snap, Snapshot):
            raise SnapshotError(f"snapshot={snap!r}: expected Snapshot")
        if snap._cow is not None:
            cow = snap._cow
            self._validate_snapshot_header(cow["mcu_name"], cow["signature"])
            try:
                runtime = self._validate_state_meta(
                    cow["registers"],
                    cow["irq"],
                    cow["cycle"],
                    cow["steps"],
                    cow["instructions"],
                    cow["stimuli"],
                    cow["devices"],
                )
            except (KeyError, TypeError, ValueError) as error:
                raise SnapshotError(f"state={cow!r}: {error}") from error
            self._restore_devices(cow["devices"])
            snap_mem = cow["mem_pages"]
            snap_init = cow["init_pages"]
            if self._cow_mem_pages is not None:
                for name in self._mcu._spaces:
                    cur_mem_pages = self._cow_mem_pages[name]
                    cur_init_pages = self._cow_init_pages[name]
                    dirty = self._cow_dirty[name]
                    target_mem = self._memory[name]
                    target_init = self._initialized[name]
                    for page_idx, (snap_mp, snap_ip) in enumerate(
                        zip(snap_mem[name], snap_init[name])
                    ):
                        if (
                            cur_mem_pages[page_idx] is not snap_mp
                            or cur_init_pages[page_idx] is not snap_ip
                            or page_idx in dirty
                        ):
                            start = page_idx << _COW_PAGE_SHIFT
                            end = start + len(snap_mp)
                            target_mem[start:end] = snap_mp
                            target_init[start:end] = snap_ip
                    self._cow_mem_pages[name] = list(snap_mem[name])
                    self._cow_init_pages[name] = list(snap_init[name])
                    dirty.clear()
            else:
                for name in self._mcu._spaces:
                    self._memory[name] = [
                        cell for page in snap_mem[name] for cell in page
                    ]
                    self._initialized[name] = [
                        cell for page in snap_init[name] for cell in page
                    ]
                self._cow_mem_pages = {
                    name: list(snap_mem[name]) for name in self._mcu._spaces
                }
                self._cow_init_pages = {
                    name: list(snap_init[name]) for name in self._mcu._spaces
                }
                self._cow_dirty = {name: set() for name in self._mcu._spaces}
            self._apply_restored_meta(
                cow["registers"],
                cow["irq"],
                cow["cycle"],
                cow["steps"],
                cow["instructions"],
                runtime,
            )
            self._emit(self._event("external", text="restore"))
            return

        data = _deepcopy(snap._data)
        self._validate_snapshot_header(data["mcu_name"], data["signature"])
        state = data["state"]
        try:
            for key in (
                "registers",
                "memory",
                "initialized",
                "irq",
                "cycle",
                "steps",
                "instructions",
                "stimuli",
                "devices",
            ):
                state[key]
            for name, meta in self._mcu._spaces.items():
                if (
                    len(state["memory"][name]) != meta["size"]
                    or len(state["initialized"][name]) != meta["size"]
                ):
                    raise ValueError(f"space {name}")
                if any(
                    type(v) is not int or not 0 <= v < (1 << meta["cell_bits"])
                    for v in state["memory"][name]
                ):
                    raise ValueError(f"cell {name}")
                if any(type(v) is not bool for v in state["initialized"][name]):
                    raise ValueError(f"initialized {name}")
            runtime = self._validate_state_meta(
                state["registers"],
                state["irq"],
                state["cycle"],
                state["steps"],
                state["instructions"],
                state["stimuli"],
                state["devices"],
            )
        except (KeyError, TypeError, ValueError) as error:
            raise SnapshotError(f"state={state!r}: {error}") from error
        self._restore_devices(state["devices"])
        self._memory = state["memory"]
        self._initialized = state["initialized"]
        self._invalidate_cow()
        self._apply_restored_meta(
            state["registers"],
            state["irq"],
            state["cycle"],
            state["steps"],
            state["instructions"],
            runtime,
        )
        self._emit(self._event("external", text="restore"))
