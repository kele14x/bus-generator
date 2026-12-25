# TODO

- **P0:** Planned and important
- **P1:** Planned but not important
- **P2:** Not planned, may never do

## TODO List

- [P2] Support user-defined `onread=ruser` and `onwrite=wuser` through an explicit external interface. Standard read/write side effects, `singlepulse`, and field/memory write-once access are implemented and covered by regression tests; see README for the supported set and timing. User-defined effects still generate warnings identifying the affected field and property, suppressed by quiet mode.
- [P2] Support registers spanning multiple aligned 32-bit AXI words, including narrow registers that straddle a word boundary (e.g. 16 bits at `0x3`) and registers wider than 32 bits (e.g. `regwidth=64; accesswidth=32`). Preserve logical fields and hardware ports while adding per-word read slices, byte-lane write masks, and regression tests. Until implemented, the CLI and `convert()` reject these layouts before rendering, even when only low register bits contain fields. This is a generator limitation, not invalid SystemRDL. Packed narrow registers contained within one word use byte-lane mapping; C field addresses, masks, and offsets describe aligned 32-bit MMIO words.
- [P2] Consider supporting 16-bit and 8-bit memory entries, and entry widths that are multiples of 32 bits. Require memory bases to be 16-bit (2-byte), 8-bit (1-byte), and 32-bit (4-byte) aligned, respectively. Until implemented, the CLI and `convert()` reject memories unless `memwidth=32` and the absolute base address is a multiple of 4 bytes.
- [P2] Use `wire` declarations and continuous assignments for non-storage fields instead of `reg` with `initial` for constants or `always @(*)` for hardware passthroughs, improving intent and synthesis portability.
- [P2] Remove redundant self-assignments from clocked logic, such as `ar_fifo_count <= ar_fifo_count`; registers already hold their values when no assignment occurs. Preserve the shift-on-push FIFO structure and intentionally unreset payload storage.
- [P2] Name repeated response handshake expressions (`b_resp_fire`, `r_resp_fire`) and AXI response codes (`AXI_RESP_OKAY`, `AXI_RESP_SLVERR`) to make response accounting easier to audit.
- [P2] Emit `sw_byte_mask` only when software-writable storage needs it. Retain intentional unused AXI protection inputs and use narrowly scoped lint waivers rather than disabling unused-signal checks globally.
