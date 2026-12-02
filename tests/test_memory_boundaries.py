"""Generated memory-boundary checks must honor neighboring address mappings."""

import pytest
from sim_support import assert_tb_passed, generate_sources, run_hdl_tb

pytestmark = pytest.mark.sim


@pytest.mark.parametrize(
    "neighbor",
    [
        "mem_rw",
        "mem_r",
        "mem_w",
        "mem_na",
        "reg_rw",
        "reg_r",
        "reg_w",
        "packed",
        "hole",
        "bus_end",
    ],
)
def test_memory_boundary_testbench(tmp_path, neighbor):
    top = "boundary"
    first_address, entries = (0, 2) if neighbor == "bus_end" else (0x100, 16)
    if neighbor.startswith("mem_"):
        following = f"""external mem {{
            memwidth = 32; mementries = 2; sw = {neighbor[4:]};
        }} second @ 0x140;"""
    elif neighbor.startswith("reg_"):
        following = f"""regfile {{
            reg {{ field {{ sw = {neighbor[4:]}; hw = r; }} value[31:0]; }}
                words[2] @ 0 += 4;
        }} bank @ 0x140;"""
    elif neighbor == "packed":
        following = """reg {
            regwidth = 16;
            field { sw = r; hw = r; } value[15:0];
        } low @ 0x140;
        reg {
            regwidth = 16;
            field { sw = w; hw = r; } value[15:0];
        } high @ 0x142;"""
    else:
        following = ""
    rdl = tmp_path / f"{top}.rdl"
    rdl.write_text(f"""addrmap {top} {{
        external mem {{ memwidth = 32; mementries = {entries}; sw = rw; }}
            first @ {first_address};
        {following}
    }};
    """)
    generate_sources(rdl, tmp_path, templates=("axi4l", "tb_axi4l"))
    dut = tmp_path / f"{top}_regs.v"
    tb = tmp_path / f"tb_{top}_regs.v"
    assert_tb_passed(run_hdl_tb(top, dut, tb, tmp_path))


@pytest.mark.parametrize(
    "access, diagnostic",
    [
        ("rw", "WSTRB=0 issued a physical memory access"),
        ("r", "prohibited write reached external memory"),
    ],
)
def test_memory_write_checker_rejects_spurious_ram_read(tmp_path, access, diagnostic):
    top = "write_checker"
    rdl = tmp_path / f"{top}.rdl"
    rdl.write_text(f"""addrmap {top} {{
        external mem {{ memwidth = 32; mementries = 2; sw = {access}; }} ram @ 0;
    }};
    """)
    generate_sources(rdl, tmp_path, templates=("axi4l", "tb_axi4l"))
    dut = tmp_path / f"{top}_regs.v"
    tb = tmp_path / f"tb_{top}_regs.v"
    source = dut.read_text()
    enable = "assign ram_en   = ram_rd_grant || ram_wr_grant;"
    rejected_write = "int_wr_en && !(|int_wr_addr)"
    if access == "rw":
        rejected_write += " && !(|int_wr_strb)"
    assert source.count(enable) == 1
    dut.write_text(source.replace(enable, f"{enable[:-1]} || ({rejected_write});"))

    _, output = run_hdl_tb(top, dut, tb, tmp_path)
    assert diagnostic in output, output
    assert "TEST FAILED" in output, output
    assert "TEST PASSED" not in output, output
