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
