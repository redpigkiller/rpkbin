# `rpkbin.mcucc` Reference

Compiles a narrowed, static-typed Python subset (`rpkbin.mcucc.lang`) into custom MCU assembly, verifies `V1`–`V11` safety properties on every compile, and differentially tests behavior against an `isasim` `SIM`. Requires **Python >= 3.11** (uses AST `feature_version=(3, 11)`). Current package version: `0.7.1`.

## Public API

- `rpkbin.mcucc`:
  - `CompileConfig(spill_pool: Mapping, comments: bool, *, park_depth=0, park_policy='smallest', source_lines=False, apply_rewrites=True, pool_overlay=False, split_live_ranges=False, disabled_forms=())`
    - `park_policy`: `'smallest' | 'stack_first' | 'slot_first'`.
    - `disabled_forms`: tuple of `Form.id` or `Form.op` names to ignore at compile time. Unknown names raise `ConfigError`; the `Target` object is never mutated.
    - `pool_overlay` shares spill slots with disjoint lifetimes; `split_live_ranges` enables live-range splitting; `source_lines` adds source line comments; `apply_rewrites` applies `Target.rewrites`.
  - `compile_source(source, target, config, filename='<source>') -> CompileResult`
  - `compile_file(path, target, config) -> CompileResult`
  - `CompileResult(asm: str, functions: dict[str, FunctionResult])` (`.report()` omits MIR internals and includes `pool_contract`, `parks`, `push_depth`).
- `rpkbin.mcucc.target`:
  - `load_target(path) -> Target`
  - `load_target_file(path) -> tuple[Target, Any, Any]` (`target, sim, stubs`; `sim`/`stubs` are `None` if omitted)
  - Declarative classes: `Target`, `Space`, `Reg`, `Alias`, `Cls`, `Flag`, `Form`, `Abi`, `MemLoc`, `RewriteRule`, `R`, `I`, `M`, `P`, `T`, `SimBinding`, `TargetError`.
  - Optional `Target` fields: `imm_format`, `libcalls` (`("mul"|"div"|"mod"|"sdiv"|"smod", width)`), `expand_msb0`, `rewrites`, `auto_abi`.
  - Optional `Form` fields: `steps`, `cond` (`"nz"`/`"z"` for `br_dec`, comparison kinds for `br_cmp`). Optional `SimBinding` fields: `names`, `init`, `stack_bounds`, `data_bounds`.
  - `Form.op` values include `mov const add sub mul and or xor not neg shl shr ashr sext zext trunc hi bset bclr bswap cmp ld ld_ind st st_ind jmp br br_cmp br_bit br_dec call ret push pop`. Shift `b` may be a register (runtime shift) or a constant `I`.
  - Flag semantics: `zero carry borrow nborrow borrow_msb0 nborrow_msb0 borrow_signed nborrow_signed shift_out undef`.
- `rpkbin.mcucc.assemble`: `assemble(result, target, origin) -> Program` (`origin` required, nonnegative).
- `rpkbin.mcucc.formcheck`: `check_forms(target, sim, seeds) -> list[Failure]` (`seeds` is an iterable such as `(0,)`).
- `rpkbin.mcucc.diff`: `run_differential(source, target, sim, config, *, stubs=None, seeds=..., inputs_per_function=..., window=..., post_check=None)`; `verify_assembly(asm_text, target, sim, *, mcu, fn_name, abi, arg_widths, ret_width, expected_fn, window, ...)` checks hand-written or external assembly against a Python reference.
- `rpkbin.mcucc.bridge`: `isasim_encoder(mcu, form_asm, ...)` and `isasim_form(mcu, form_id, op, width, operands, bind, asm, ...)` derive `Form.encode` and byte length from an `isasim` `MCU`.
- `rpkbin.mcucc.synth`: `probe_flags(target, sim, ...)`, `superopt(target, sim, spec_fn=..., width=..., in_regs=..., out_reg=..., ...)`, `synth(target, sim, ...)` (returns verified `RewriteRule` candidates).
- `rpkbin.mcucc.lang`: `u8`, `u16`, `i8`, `i16`, `Ptr`, `mem`, `fn`, `extern`, `asm`, `run_reference(...)`.
  - `@fn(args=..., ret=..., preserves=..., inline_ops=False, auto_abi=None, inline=False)` overrides the ABI. `inline=True` expands the body at each call site (no `call`/`ret`; supports `Ptr`, `mem`, branches, loops, multiple `return`; recursion raises `SourceError`).
  - Tuple returns (`-> tuple[u16, u16]`) and unpacking are supported.
  - `i8`/`i16` are two's-complement wrapping; runtime `<<`/`>>` saturate when `k >= width` (`0`, or sign fill for signed `>>`). Signed `//`/`%` need `libcalls` `("sdiv", w)`/`("smod", w)`, otherwise `UnsupportedError`.

## CLI (`rpk-mcucc` / `python -m rpkbin.mcucc`)

```bash
rpk-mcucc check-forms rpkbin/mcucc/examples/target.py.txt --seeds 1
rpk-mcucc compile prog.py --target target.py --spill-pool data:0x60-0x6f --report -o out.asm
rpk-mcucc verify prog.py --target target.py --spill-pool data:0x60-0x6f --window 256
rpk-mcucc lint-target target.py
rpk-mcucc probe-flags target.py --seeds 1
rpk-mcucc superopt target.py --width 8 --in-regs a,b --out-reg a --expr "a + b" --max-len 2
rpk-mcucc synth target.py --max-len 2
rpk-mcucc --version
```

- `compile` and `verify` also accept `--park-depth N`, `--park-policy`, `--pool-overlay`, `--split-live-ranges`, and repeatable `--disable-form NAME` (matches `Form.id` or `Form.op`). `compile` adds `--no-comments`, `--source-lines`, `-o`, `--report`; `verify` adds `--window`, `--inputs`, `--seed`.
- `probe-flags`, `superopt` and `synth` need a `SIM`; without it they print `unverified: no SIM` and exit `0`.

Note: `--window` accepts either a positive integer cell count from `0` or repeatable named ranges `SPACE:LO-HI` of width `>= 512`.

## Gotchas

- `unverified: no SIM` exits `0` when `SIM` is absent; check stdout/result flags before assuming simulator differential verification ran.
- `run_reference(module_path_or_source, ...)` accepts `Path(...)` directly for `.py.txt` bundled examples or plain source strings.
- Targets using `borrow_msb0` / `nborrow_msb0` restrict unmasked comparisons to proven MSB-0 inputs (e.g. `(a & 0x7F) < (b & 0x7F)`). With `expand_msb0=True` the compiler masks operands itself; this also works when the target declares `bclr` (verified from 0.7.0).
- Without `borrow_signed` flags or a `sext` form, signed comparisons and sign extension are lowered automatically (high-bit flip, software `sext`).
- `@fn(inline=True)` helpers are not emitted as standalone functions and do not consume ABI slots.
- Optional forms (`bset`, `bclr`, `br_dec`, `bswap`, `sext`, variable shifts) are matched only when declared; otherwise the plain `or`/`and`/loop lowering is used.

## Recipes

### 1. Compile, Inspect Report, Assemble & Check Reference Semantics

```python
from pathlib import Path
from rpkbin.mcucc import CompileConfig, compile_file
from rpkbin.mcucc.assemble import assemble
from rpkbin.mcucc.lang import run_reference
from rpkbin.mcucc.target import load_target

target = load_target("rpkbin/mcucc/examples/target.py.txt")
config = CompileConfig({"data": (0x60, 0x6F)}, False)
result = compile_file("rpkbin/mcucc/examples/program.py.txt", target, config)
prog = assemble(result, target, origin=0)
ret, _ = run_reference(
    Path("rpkbin/mcucc/examples/program.py.txt"),
    "add2",
    (250, 9),
    {"data": [0] * 256},
    addr_bits={"data": 8},
)
assert len(prog.cells) > 0 and ret == 3
```
