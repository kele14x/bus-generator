#!/usr/bin/env python3
"""Run generated Verilog testbenches with the simulator selected by SIM."""

import sys

import pytest
from sim_support import SAMPLES_DIR, assert_tb_passed, generate_sources, run_hdl_tb


@pytest.mark.sim
@pytest.mark.parametrize(
    "top", ["field_access", "gpio", "mem_access", "ram", "simple", "wstrb"]
)
def test_self_check_tb(top, tmp_path):
    generate_sources(SAMPLES_DIR / f"{top}.rdl", tmp_path, ("axi4l", "tb_axi4l"))
    dut = tmp_path / f"{top}_regs.v"
    tb = tmp_path / f"tb_{top}_regs.v"
    assert_tb_passed(run_hdl_tb(top, dut, tb, tmp_path))


@pytest.mark.sim
@pytest.mark.parametrize("base", [0x0, 0x4, 0x100])
def test_single_entry_memory_tb(tmp_path, base):
    top = "single_entry"
    rdl = tmp_path / f"{top}.rdl"
    rdl.write_text(f"""addrmap {top} {{
        external mem {{
            mementries = 1;
            memwidth = 32;
            sw = rw;
        }} ram @ 0x{base:x};
        reg {{ field {{ sw = rw; hw = r; }} data[31:0]; }} control @ 0x200;
    }};
    """)
    generate_sources(rdl, tmp_path, ("axi4l", "tb_axi4l"))
    dut = tmp_path / f"{top}_regs.v"
    tb = tmp_path / f"tb_{top}_regs.v"
    assert_tb_passed(run_hdl_tb(top, dut, tb, tmp_path))


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, *sys.argv[1:]]))
