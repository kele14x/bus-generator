# Known Issues

Open correctness, compatibility, and verification issues identified during the project review or test. Resolved issues are removed from this document. Source references reflect the reviewed revision; line numbers may change.

- **P0:** High priority: incorrect data, possible deadlock, unsupported semantics, or verification that can conceal these failures.
- **P1:** Medium priority: protocol compliance, generation/tool compatibility, or gaps in verification.
- **P2:** Low priority: improvements or UX friendly.

The following issues were reproduced at revision `5b17b8f`.

## Function

### KI-16 — P0: Register aliases do not share storage

Alias fields have `implements_storage=False` and are rendered independently instead of referencing the primary field. For a software-writable, hardware-readable register, alias reads return the reset constant and alias writes return OKAY without updating the primary register. Implement shared storage and alias address decoding, or reject aliases explicitly before generation.

Source: `src/bus_generator/templates/{{axi4l}}_regs.v.jinja2:402–436`.

### KI-17 — P1: Property-reference hardware write controls are unsupported

`precedence=sw/hw` and boolean, signal, and field-valued `we`/`wel` are implemented and tested. Property references such as `we=gate.enabled->anded` still generate without write gating; a warning now identifies the field and unsupported reference. Implement these references or reject them explicitly before relying on their gating semantics.

Source: `src/bus_generator/bus_generator.py` (`UnsupportedSideEffectWarningListener` and `FieldsGatheringListener._control`).

### KI-18 — P1: Generated identifiers can collide

Flattening hierarchical names with underscores maps distinct paths such as `a.b_c` and `a_b.c` to the same RTL identifier, producing duplicate declarations. Separately, uppercasing C macro names merges case-sensitive paths such as `ctrl.value` and `CTRL.value`, causing macro redefinitions and losing one register's address. Preserve uniqueness or detect and reject collisions before emitting artifacts.

Source: `src/bus_generator/bus_generator.py:279`; `src/bus_generator/templates/{{c_header}}.h.jinja2:7–18`.

### KI-19 — P1: Signal-valued resets crash generation

SystemRDL permits a signal reference as a field reset value, but the generator passes it directly to integer hexadecimal formatting. A valid `reset=reset_value` signal reference raises `TypeError: unsupported format string passed to SignalNode.__format__`. Support reference-valued resets or reject them with a clear validation error before rendering.

Source: `src/bus_generator/bus_generator.py:289`; `src/bus_generator/templates/{{axi4l}}_regs.v.jinja2:411`.

## Verification

### KI-20 — P1: Write-only field checks miss broken software updates

The generated testbench checks partial and zero-strobe write values only for software-readable fields, and its transient software/hardware merge checker excludes write-only fields. Mutations that ignore write strobes on `sw=w; hw=r` fields or disable software updates on `sw=w; hw=rw` fields still pass. Check observable hardware outputs, including transient merges, for write-only fields.

Source: `src/bus_generator/templates/tb_{{axi4l}}_regs.v.jinja2:319`; `src/bus_generator/templates/tb_{{axi4l}}_regs.v.jinja2:503–561`.

### KI-21 — P1: Read-only memory data is not checked by generated testbenches

Memory reference data is populated through software writes, and read-data comparisons require software writeability. Replacing every read-only memory response with `0xbadc0ffe` still passes the generated `mem_access` testbench. Initialize known, distinguishable memory contents and compare every permitted read. This gap concerns generated testbenches; the cocotb memory checker has stronger coverage.

Source: `src/bus_generator/templates/tb_{{axi4l}}_regs.v.jinja2:628–655`.

### KI-22 — P1: Standalone generated testbenches can hang on missing responses

The shared pytest runner now bounds HDL completion with a 1 ms cocotb timeout, and a forced-low `BVALID` correctly fails there. However, generated testbenches run directly without that runner still have unbounded handshake waits and no watchdog; the same mutation requires an external timeout. Add a watchdog to the generated testbench so standalone simulations also terminate with a failure.

Source: `src/bus_generator/templates/tb_{{axi4l}}_regs.v.jinja2:109–190`; `tests/sim_support.py:31–36`.
