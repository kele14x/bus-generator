# Bus Generator

**Bus Generator** is a script to generate a Verilog AXI slave CSR (Control & Status Register) block from [SystemRDL](https://www.accellera.org/downloads/standards/systemrdl) source.

## Dependency

Python 3.14 and [uv](https://docs.astral.sh/uv/). Runtime and dev dependencies are declared in `pyproject.toml`.

## Installation

1. Install [uv](https://docs.astral.sh/uv/getting-started/installation/).

2. Sync the environment (creates `.venv` and installs everything):

    ```bash
    uv sync
    ```

## Usage

```bash
uv run bus-generator <input_files> -o <output_dir>
```

By default the AXI4-Lite register block template (`axi4l`) is rendered. Select one or more templates by alias with `-t`. Available aliases: `axi4l`, `c_header`, `tb_axi4l`. Sample RDL files are in `samples/`. For example:

```bash
uv run bus-generator samples/gpio.rdl -o out -t axi4l c_header
```

## AXI read and write ordering

Reads and writes can issue independently. If a local CSR read and write issue on the same clock edge, the read returns the pre-edge value and the write updates the selected byte lanes. To guarantee a read sees a completed write, wait for the AXI write response before issuing the read.

Responses stay in order within each AXI channel. A read or write waits before switching targets (local CSRs or an external RAM) until earlier responses on that channel have been captured, even if AXI has not yet accepted those responses. A pending read does not block a write to another target, or vice versa, when the other request is otherwise eligible.

## SystemRDL side effects

The `axi4l` template implements the following standard field properties, including the `rclr`, `rset`, `woclr`, and `woset` shorthand properties. `samples/side_effects.rdl` demonstrates these behaviors; the generated `tb_axi4l` testbench checks their state transitions and pre-side-effect read values.

| Property | Effect |
| --- | --- |
| `onread=rclr` / `rset` | Return the old field value, then clear / set every field bit. |
| `onwrite=woset` / `woclr` / `wot` | Set / clear / toggle bits whose written data is one. |
| `onwrite=wzs` / `wzc` / `wzt` | Set / clear / toggle bits whose written data is zero. |
| `onwrite=wclr` / `wset` | Clear / set every field bit on an effective write. |
| `singlepulse=true` | Return to zero on the next clock unless a new update takes priority; SystemRDL requires a one-bit field with reset zero. |
| `sw=rw1` / `w1` | Allow one effective software write per field between resets; `w1` is not software-readable. |

Side effects occur once at the clock edge where the local request issues, not when AXI accepts the address or response. Read responses retain the pre-edge value under backpressure. Bitwise write effects honor `WSTRB`; unselected bytes are unchanged unless another update applies. A zero strobe, or one selecting no byte overlapping the field, does not trigger a write effect or consume its write-once allowance. For `wclr` and `wset`, selecting any overlapping byte updates the entire field. Packed narrow and `msb0` fields use their mapped AXI byte lanes.

A write-once field locks the entire field, even after a partial write or a write that leaves its value unchanged. Reads and hardware updates remain independent of that lock. Write-once memories use one lock bit per entry: the first nonzero-strobe physical write locks the entire entry at issue, and subsequent writes return AXI OKAY without accessing the RAM. Other entries and memories remain independently writable. Reset clears all locks and flushes pending requests and responses without resetting external RAM contents.

Hardware-writable storage samples its `_in` port every clock by default. `we` and `wel` gate that update active-high and active-low respectively: boolean `true` adds a one-bit `<field>_we` or `<field>_wel` input, a signal reference adds one shared input with its flattened hierarchy name, and a field reference uses that field's stored value. `precedence=sw` (the default) gives software updates priority over enabled hardware updates; `precedence=hw` gives the hardware update priority. Unstrobed bytes can still take the hardware value. Reset has highest priority.

When a software read effect and write issue together on the same field, the read returns the old value and the write takes priority on its selected bytes. Bitwise write formulas use the pre-edge value, while unselected bytes retain any read effect. A `singlepulse` write formula instead starts from zero so a previous pulse cannot extend an otherwise inactive write.

User-defined `onread=ruser` / `onwrite=wuser` and property-reference-valued `we` / `wel` are not implemented; generation warns with the affected field path and property, and `-q` suppresses those warnings. Other SystemRDL features such as counters, interrupts, `hwset` / `hwclr`, and `swwe` / `swwel` are outside this supported side-effect set. Successful generation is not a claim of full SystemRDL implementation.

## External RAM interface contract

Each generated RAM port accepts at most one request per cycle. When an eligible read and write both target the same port, that port arbitrates in round-robin order; the losing request stays pending. Each generated RAM interface uses the following contract on `s_axi_aclk`:

1. Each asserted `ram_en` at a rising clock edge represents an accepted request.
2. Every request, including writes, produces exactly one response.
3. Responses arrive in request order, at most one per clock.
4. `ram_valid` qualifies `ram_dout`; data need not remain valid afterward.
5. Consecutive cycles with `ram_valid=1` represent consecutive responses; for zero-latency RAMs with `ram_valid` tied high, idle cycles are ignored.
6. Zero latency is supported, including combinational `ram_valid = ram_en`. Tying `ram_valid` to `1'b1` is also supported when `ram_dout` is combinationally available at each request edge.
7. Reset flushes pending responses in both the adapter and external RAM; the external RAM must not return pre-reset responses after reset.

Here `ram_` stands for the generated memory instance's signal prefix. Physical RAM writes are acknowledged on AXI only after their RAM response, not at issue.

With continuous requests to one RAM and AXI response readiness held high, zero-latency RAMs can sustain one read or one write per cycle. One-cycle RAM responses sustain two reads or two writes every three cycles because each response channel has two outstanding credits. These rates are tested for reads and writes independently; mixed reads and writes share the RAM port's one-request-per-cycle limit.

RAM entry indices are derived from byte addresses relative to each memory's base. For minimal address logic, align the base to the next power of two of the memory size in bytes: three or four 32-bit entries both use a 16-byte alignment window. This allows synthesis to eliminate address subtraction. Other base alignments remain supported, with an advisory warning that can be suppressed with `-q`.

## Testing

```bash
uv run pytest
```

Simulator-marked tests select a backend through `SIM`, which defaults to `icarus` (Icarus Verilog's `iverilog`/`vvp`). Cocotb manages installed simulator backends and their compiler/run commands; the selected simulator must be installed. `SIM=verilator` optionally overrides the default:

```bash
SIM=verilator uv run pytest -m sim
```

The full `uv run pytest` suite includes simulator-marked tests and defaults to Icarus without requiring an environment variable. Use `uv run pytest -m "not sim"` for tests that do not need a simulator.

Simulation tests generate fresh RTL and testbenches in their test/build directories. They do not require or reuse `generated/`; `make artifacts` maintains that directory separately for manual use.
