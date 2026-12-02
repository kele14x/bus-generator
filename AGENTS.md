# AGENTS.md

This file provides guidance to the AI agent when working with code in this repository.

## What this is

A CLI that generates a Verilog AXI4-Lite CSR register block (and C header, testbench) from a SystemRDL source file. It walks the compiled RDL model with `RDLListener`/`RDLWalker`, gathers fields/regs/mems into dicts, then renders Jinja2 templates.

## Commands

- Run: `uv run bus-generator <input.rdl> -o <output_dir> [-t <template_name>]`
- Test: `uv run pytest`
- Templates are selected by friendly alias via `-t`; default is `axi4l`. Available aliases: `axi4l`, `c_header`, `tb_axi4l` (e.g. `-t axi4l c_header`).

## Non-obvious details

- Templates live in `src/bus_generator/templates/` and are named with literal `{{...}}` braces (e.g. `{{axi4l}}_regs.v.jinja2`). The `{{...}}` in the output filename is regex-replaced with the RDL top instance name at generation time — it is NOT a Jinja placeholder in the filename. The `-t` aliases are auto-discovered by `discover_templates()`: the alias is the prefix before `{{...}}` plus the label inside the braces (so `tb_{{axi4l}}_regs.v.jinja2` -> `tb_axi4l`).
- Bus geometry is fixed by the `DATA_WIDTH` (32) and `ADDR_WIDTH_LSB` (2) module constants in `bus_generator.py`. Generated Verilog assumes a 32-bit AXI4-Lite bus.
- `__version__` comes from `git describe --tags`; falls back to `"unknown"` with no tags. Don't rely on it in tests.
- Cocotb dev-dependency is used for simulating generated Verilog; `sim_build/` is gitignored.

## Entry point

`bus_generator.__init__:main(argv=None)` is the console-script entry (see `[project.scripts]`); it forwards to `cli(argv)`. Tests import `from bus_generator import main` and call `main([...])`.

## Style conventions

### Coding

- Use four-space indentation, `snake_case` for Python functions and variables, `PascalCase` for classes, and `UPPER_SNAKE_CASE` for constants. Preserve framework-defined callback names such as `enter_Component`.
- Follow the surrounding Python and Jinja2/Verilog style. Keep changes focused; avoid unrelated refactoring, formatting, or new abstractions.
- Prefer clear names over comments. Add brief comments only to explain non-obvious constraints or decisions.
- Run `uv run ruff check .` for linting and `uv run pytest` for verification when changing code. Add regression tests for behavior changes; verify generated RTL changes with simulator-marked tests.

### Documentation

- Write Markdown prose with one physical line per paragraph or list item; do not manually wrap prose. Preserve indentation and line breaks in code blocks and nested lists.
- Separate paragraphs and sections with blank lines. Use ATX headings (`#`, `##`, `###`), single backticks for ordinary inline code, and fenced code blocks with a language label for examples.
- Keep wording concise and accurate. Update relevant documentation when changing CLI behavior or interface contracts.

### Commits

- Commit only when explicitly requested. Keep each commit focused on one logical change and exclude unrelated files or generated artifacts.
- Use a short imperative subject, such as `Fix RAM address decoding` or `Simplify simulation tests`. Existing subjects generally omit a prefix; `doc:` is also used for documentation-only changes.
- Explain the reason for the change in the body when the subject is insufficient. Review the staged diff and run relevant checks before committing; do not bypass hooks.

## Verification Notes

Tests select the simulator through `SIM`, defaulting to `icarus` (Icarus Verilog's `iverilog`/`vvp`), so `uv run pytest` does not require an environment variable. Cocotb manages installed simulator backends and all compiler/run commands; there is no custom multi-simulator support. `SIM=verilator` remains an optional cocotb backend override. The selected simulator must be installed; cocotb reports missing executables.

The external-memory overlapping-read timeout was resolved by the edge-synchronous cocotb BFM refactor.
