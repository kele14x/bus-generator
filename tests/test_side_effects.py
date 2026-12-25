import re
import subprocess
import sys

import pytest
from sim_support import assert_tb_passed, generate_sources, run_hdl_tb
from systemrdl import RDLCompiler, RDLWalker
from test_narrow_registers import _directed

from bus_generator.bus_generator import (
    FieldsGatheringListener,
    MemGatheringListener,
    warn_unsupported_side_effects,
)

WRITE_EFFECTS = {
    "woset": lambda old, data: old | data,
    "woclr": lambda old, data: old & ~data,
    "wot": lambda old, data: old ^ data,
    "wzs": lambda old, data: old | ~data,
    "wzc": lambda old, data: old & data,
    "wzt": lambda old, data: old ^ ~data,
    "wclr": lambda old, data: 0,
    "wset": lambda old, data: -1,
}


def test_side_effect_metadata_and_shorthands():
    compiler = RDLCompiler()
    compiler.compile_file("samples/side_effects.rdl")
    top = compiler.elaborate().top
    listener = FieldsGatheringListener()
    RDLWalker(unroll=True).walk(top, listener)
    fields = {field["name"]: field for field in listener.fields}
    assert fields["effects_read_clear"]["onread"] == "rclr"
    assert fields["effects_write_set"]["onwrite"] == "woset"
    assert fields["effects_write_once_rw"]["write_once"]
    assert fields["effects_write_once_w"]["write_once"]
    assert fields["pulse_control_pulse"]["singlepulse"]
    assert not fields["ordinary_ordinary_rw"]["has_side_effects"]
    memories = MemGatheringListener()
    RDLWalker(unroll=True).walk(top, memories)
    assert memories.mems[0]["write_once"]


@pytest.mark.parametrize("prop", ["ruser", "wuser"])
def test_user_defined_effects_still_warn(tmp_path, caplog, prop):
    rdl = tmp_path / "user_effect.rdl"
    key = "onread" if prop == "ruser" else "onwrite"
    rdl.write_text(
        f"addrmap user_effect {{ external reg {{ field {{ sw=rw; {key}={prop}; }} value[7:0]; }} control; }};"
    )
    compiler = RDLCompiler()
    compiler.compile_file(str(rdl))
    with caplog.at_level("WARNING"):
        warn_unsupported_side_effects(compiler.elaborate().top)
    assert len(caplog.records) == 1
    assert f"user_effect.control.value': {key}={prop}" in caplog.text


@pytest.mark.parametrize("quiet", [False, True])
@pytest.mark.parametrize("effect", ["ruser", "wuser"])
def test_unsupported_effect_cli_warning(tmp_path, quiet, effect):
    rdl = tmp_path / "user_effect.rdl"
    prop = "onread" if effect == "ruser" else "onwrite"
    rdl.write_text(
        f"addrmap user_effect {{ external reg {{ field {{ sw=rw; {prop}={effect}; }} value[7:0]; }} control; }};"
    )
    command = [
        sys.executable,
        "-m",
        "bus_generator.bus_generator",
        str(rdl),
        "-o",
        str(tmp_path),
        "-t",
        "axi4l",
        "c_header",
        "tb_axi4l",
    ]
    if quiet:
        command.append("-q")
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert (f"{prop}={effect}" in result.stderr) is not quiet
    for name in ("user_effect_regs.v", "user_effect.h", "tb_user_effect_regs.v"):
        assert (tmp_path / name).is_file()


@pytest.mark.sim
@pytest.mark.parametrize("effect", WRITE_EFFECTS)
@pytest.mark.parametrize("layout", ["word", "cross_byte", "msb0"])
def test_write_effects(tmp_path, effect, layout):
    width, reset, bus_low = (32, 0x96A55A69, 0) if layout == "word" else (8, 0xA6, 12)
    bits = "31:0" if layout == "word" else "4:11" if layout == "msb0" else "11:4"
    geometry = "" if layout == "word" else "regwidth=16; accesswidth=16;"
    body = (
        ("msb0;" if layout == "msb0" else "")
        + f"""
        reg {{ {geometry}
            field {{ sw=rw; hw=r; onwrite={effect}; reset=0x{reset:x}; }} value[{bits}];
        }} control @ {0 if layout == "word" else 1};
    """
    )
    mask = (1 << width) - 1
    state = reset
    steps = [f"expect_word(0, 32'h{state << bus_low:08x});"]
    for data, strobe in [
        (0xFFFFFFFF, 0),
        (0x01234567, 1),
        (0xD5C36A9E, 15),
        (0xFFFFFFFF, 2),
        (0, 4),
        (0xA58B713C, 15),
        (0, 15),
    ]:
        lane_mask = sum(0xFF << (byte * 8) for byte in range(4) if strobe & (1 << byte))
        selected = (lane_mask >> bus_low) & mask
        if selected:
            result = WRITE_EFFECTS[effect](state, (data >> bus_low) & mask) & mask
            state = (
                result
                if effect in {"wclr", "wset"}
                else (state & ~selected) | (result & selected)
            )
        steps += [
            f"write_word(0, 32'h{data:08x}, 4'h{strobe:x});",
            f"expect_word(0, 32'h{state << bus_low:08x});",
            f'if (control_value_out !== {width}\'h{state:x}) $fatal(1, "TEST FAILED: write effect output");',
        ]
    steps += ["reset_dut;", f"expect_word(0, 32'h{reset << bus_low:08x});"]
    _directed(tmp_path, body, 3, {"control_value_out": (width, None)}, "\n".join(steps))


@pytest.mark.sim
@pytest.mark.parametrize("effect", ["rclr", "rset"])
@pytest.mark.parametrize("access", ["r", "rw"])
@pytest.mark.parametrize("shorthand", [False, True])
def test_read_effects(tmp_path, effect, access, shorthand):
    prop = effect if shorthand else f"onread={effect}"
    after = 0 if effect == "rclr" else 255
    steps = f"""
        expect_word(0, 32'h00a60000);
        if (control_value_out !== 8'h{after:x}) $fatal(1, "TEST FAILED: read effect");
        expect_word(2, 32'h{after << 16:08x});
        expect_word(4, 0, 2'b10);
        write_word(4, 32'hffffffff, 4'hf, 2'b10);
        expect_word(0, 32'h{after << 16:08x});
        reset_dut;
        expect_word(0, 32'h00a60000);
    """
    if access == "rw":
        steps += f"""
        write_word(0, 32'h005a0000, 4'h4);
        expect_word(0, 32'h005a0000);
        expect_word(0, 32'h{after << 16:08x});
        reset_dut;
        fork
            expect_word(0, 32'h00a60000);
            write_word(0, 32'h003c0000, 4'h4);
        join
        expect_word(0, 32'h003c0000);
        expect_word(0, 32'h{after << 16:08x});
        if (concurrent_issues != 1) $fatal(1, "TEST FAILED: not concurrent");
        """
    _directed(
        tmp_path,
        f"""reg {{ regwidth=8; accesswidth=8;
            field {{ sw={access}; hw=r; {prop}; reset=8'ha6; }} value[7:0];
        }} control @ 2;""",
        3,
        {"control_value_out": (8, None)},
        steps,
        helpers="""
        integer concurrent_issues = 0;
        always @(posedge clk) if (resetn && DUT.local_rd_en && DUT.local_wr_en)
            concurrent_issues = concurrent_issues + 1;
        """,
    )


@pytest.mark.sim
@pytest.mark.parametrize("access", ["rw1", "w1"])
def test_field_write_once(tmp_path, access):
    readable = access == "rw1"

    def read_check(value):
        return (
            f"expect_word(0, 32'h{value << 16:08x});"
            if readable
            else "expect_word(0, 0, 2'b10);"
        )

    _directed(
        tmp_path,
        f"""reg {{ regwidth=16; accesswidth=16;
            field {{ sw={access}; hw=r; reset=12'ha65; }} value[11:0];
        }} control @ 2;""",
        3,
        {"control_value_out": (12, None)},
        f"""
        write_word(0, 32'hffffffff, 4'h0);
        write_word(0, 32'hffffffff, 4'h3);
        if (control_value_out !== 12'ha65) $fatal(1, "TEST FAILED: zero/irrelevant strobe");
        write_word(0, 32'h003c0000, 4'h4);
        if (control_value_out !== 12'ha3c) $fatal(1, "TEST FAILED: first partial write");
        {read_check(0xA3C)}
        write_word(0, 32'h05f00000, 4'h8);
        write_word(0, 32'hffffffff, 4'hf);
        if (control_value_out !== 12'ha3c) $fatal(1, "TEST FAILED: write-once lock");
        {read_check(0xA3C)}
        reset_dut;
        write_word(0, 32'h09870000, 4'hc);
        if (control_value_out !== 12'h987) $fatal(1, "TEST FAILED: reset unlock");
        {read_check(0x987)}
        """,
    )


@pytest.mark.sim
@pytest.mark.parametrize("access", ["rw", "w", "rw1"])
def test_singlepulse(tmp_path, access):
    _directed(
        tmp_path,
        f"reg {{ field {{ sw={access}; hw=r; singlepulse; reset=0; }} value[20:20]; }} control;",
        3,
        {"control_value_out": (1, None)},
        f"""
        write_word(0, 32'h00100000, 4'h0);
        write_word(0, 32'h00100000, 4'h1);
        write_word(0, 32'h00100000, 4'h4);
        write_word(0, 32'h00100000, 4'h4);
        write_word(0, 32'h00000000, 4'h4);
        if (pulses != {1 if access == "rw1" else 2}) $fatal(1, "TEST FAILED: pulse count %d", pulses);
        reset_dut;
        write_word(0, 32'h00100000, 4'h4);
        if (pulses != {2 if access == "rw1" else 3}) $fatal(1, "TEST FAILED: pulse reset");
        """,
        helpers="""
        integer pulses = 0;
        reg previous = 0;
        always @(negedge clk) begin
            if (resetn && control_value_out) begin
                if (previous) $fatal(1, "TEST FAILED: pulse lasted multiple cycles");
                pulses = pulses + 1;
            end
            previous = control_value_out;
        end
        """,
    )


@pytest.mark.sim
@pytest.mark.parametrize("effect", ["rclr", "rset"])
def test_read_effects_under_backpressure(tmp_path, effect):
    after = 0 if effect == "rclr" else 255
    _directed(
        tmp_path,
        f"""
        reg {{ regwidth=8; accesswidth=8;
            field {{ sw=rw; hw=r; onread={effect}; reset=8'ha6; }} value[7:0];
        }} control @ 0;
        reg {{ regwidth=8; accesswidth=8;
            field {{ sw=rw; hw=r; reset=8'h3c; }} value[7:0];
        }} neighbor @ 1;
    """,
        3,
        {"control_value_out": (8, None), "neighbor_value_out": (8, None)},
        f"""
        queue_read;
        @(posedge clk); while (!rvalid) @(posedge clk);
        @(negedge clk);
        if (control_value_out !== 8'h{after:x}) $fatal(1, "TEST FAILED: effect not at issue");
        write_word(0, 32'h5a, 4'h1);
        repeat (16) begin
            @(negedge clk);
            if (!rvalid || rdata !== 32'h3ca6 || rresp !== 0 || control_value_out !== 8'h5a)
                $fatal(1, "TEST FAILED: repeated effect or unstable stalled read");
        end
        queue_read;
        @(negedge clk); while (reads != 2) @(negedge clk);
        if (control_value_out !== 8'h{after:x}) $fatal(1, "TEST FAILED: second read effect");
        write_word(0, 32'h99, 4'h1);
        repeat (8) @(negedge clk);
        if (rdata !== 32'h3ca6) $fatal(1, "TEST FAILED: response overwritten");
        rready = 1;
        @(posedge clk);
        @(negedge clk); rready = 0;
        @(posedge clk); while (!rvalid) @(posedge clk);
        if (rdata !== 32'h3c5a || rresp !== 0) $fatal(1, "TEST FAILED: queued read order");
        repeat (8) @(negedge clk);
        rready = 1;
        @(posedge clk);
        @(negedge clk); rready = 0;
        if (control_value_out !== 8'h99 || neighbor_value_out !== 8'h3c || reads != 2)
            $fatal(1, "TEST FAILED: response acceptance reapplied effect");
    """,
        helpers="""
        integer reads = 0;
        always @(posedge clk) if (resetn && DUT.local_rd_en) reads = reads + 1;
        task queue_read;
            begin
                @(negedge clk); araddr = 0; arvalid = 1;
                @(posedge clk); while (!arready) @(posedge clk);
                @(negedge clk); arvalid = 0;
            end
        endtask
    """,
    )


@pytest.mark.sim
def test_combined_read_write_and_write_once(tmp_path):
    _directed(
        tmp_path,
        """
        reg { field { sw=rw1; hw=r; onread=rclr; onwrite=woset; reset=16'ha65c;
        } value[15:0]; } control;
    """,
        3,
        {"control_value_out": (16, None)},
        """
        expect_word(0, 32'ha65c);
        write_word(0, 32'hffff, 4'h0);
        write_word(0, 32'hf0, 4'h1);
        expect_word(0, 32'hf0);
        write_word(0, 32'hffff, 4'hf);
        expect_word(0, 0);
        reset_dut;
        write_word(0, 0, 4'hf);
        write_word(0, 32'hffff, 4'hf);
        expect_word(0, 32'ha65c);
        reset_dut;
        fork
            expect_word(0, 32'ha65c);
            write_word(0, 32'hf0, 4'h1);
        join
        expect_word(0, 32'hfc);
        expect_word(0, 0);
    """,
    )


@pytest.mark.sim
@pytest.mark.parametrize("effect", ["woclr", "woset"])
def test_write_effect_shorthands(tmp_path, effect):
    expected = 0xA05C if effect == "woclr" else 0xAF5C
    _directed(
        tmp_path,
        f"""
        reg {{ field {{ sw=rw; hw=r; {effect}; reset=16'ha65c; }} value[15:0]; }} control;
    """,
        3,
        {"control_value_out": (16, None)},
        f"""
        write_word(0, 32'h0f00, 4'h2);
        expect_word(0, 32'h{expected:x});
    """,
    )


@pytest.mark.sim
@pytest.mark.parametrize("effect", ["woset", "wot", "wzs", "wzt", "wset", "wzc"])
def test_singlepulse_write_effects(tmp_path, effect):
    trigger = 0 if effect in {"wzs", "wzt"} else 1
    idle = 1 - trigger
    count = 0 if effect == "wzc" else 3 if effect == "wset" else 2
    _directed(
        tmp_path,
        f"""
        reg {{ field {{ sw=rw; hw=r; singlepulse; onwrite={effect}; reset=0; }} value[0:0]; }} control;
    """,
        3,
        {"control_value_out": (1, None)},
        f"""
        write_word(0, {trigger}, 4'h1);
        write_word(0, {idle}, 4'h1);
        write_word(0, {trigger}, 4'h1);
        if (pulses != {count}) $fatal(1, "TEST FAILED: pulse write effect");
        expect_word(0, 0);
    """,
        helpers="""
        integer pulses = 0;
        always @(negedge clk) if (resetn && control_value_out) pulses = pulses + 1;
    """,
    )


@pytest.mark.sim
def test_generated_side_effect_tb(tmp_path):
    generate_sources("samples/side_effects.rdl", tmp_path, ("axi4l", "tb_axi4l"))
    assert_tb_passed(
        run_hdl_tb(
            "side_effects",
            tmp_path / "side_effects_regs.v",
            tmp_path / "tb_side_effects_regs.v",
            tmp_path,
        )
    )


@pytest.mark.sim
@pytest.mark.parametrize("effect", ["rclr", "rset", "singlepulse", "rw1", "memory_rw1"])
def test_generated_state_checker_rejects_mutation(tmp_path, effect):
    rdl = tmp_path / "effects.rdl"
    if effect == "memory_rw1":
        body = "external mem { memwidth=32; mementries=3; sw=rw1; } ram @0x10;"
    else:
        prop = (
            f"onread={effect};"
            if effect in {"rclr", "rset"}
            else "singlepulse;"
            if effect == "singlepulse"
            else ""
        )
        access = "rw1" if effect == "rw1" else "rw"
        width, reset = (1, 0) if effect == "singlepulse" else (8, 0xA6)
        body = f"reg {{ field {{ sw={access}; hw=r; {prop} reset={reset}; }} value[{width - 1}:0]; }} control;"
    rdl.write_text(f"addrmap effects {{ {body} }};")
    generate_sources(rdl, tmp_path, ("axi4l", "tb_axi4l"))
    dut, tb = tmp_path / "effects_regs.v", tmp_path / "tb_effects_regs.v"
    assert_tb_passed(run_hdl_tb("effects", dut, tb, tmp_path))
    source = dut.read_text()
    if effect in {"rclr", "rset"}:
        original = f"control_value_value <= 8'h{'0' if effect == 'rclr' else 'ff'};"
        replacement = "control_value_value <= control_value_value;"
    elif effect == "singlepulse":
        original = "end else begin\n            control_value_value <= 1'h0;"
        replacement = "end else begin"
    else:
        original = (
            " && !ram_written[ram_wr_index]"
            if effect == "memory_rw1"
            else " && !control_value_written"
        )
        replacement = ""
    assert source.count(original) == 1
    dut.write_text(source.replace(original, replacement))
    status, output = run_hdl_tb("effects", dut, tb, tmp_path)
    assert status != 0 and "TEST FAILED" in output
    assert (
        "ignored write issued a physical memory access"
        if effect == "memory_rw1"
        else "side-effect state mismatch"
    ) in output


@pytest.mark.sim
@pytest.mark.parametrize("effect", WRITE_EFFECTS)
def test_generated_effect_checker_rejects_mutation(tmp_path, effect):
    rdl = tmp_path / "effects.rdl"
    rdl.write_text(
        f"addrmap effects {{ reg {{ field {{ sw=rw; hw=r; onwrite={effect}; reset=8'ha6; }} value[7:0]; }} control; }};"
    )
    generate_sources(rdl, tmp_path, ("axi4l", "tb_axi4l"))
    dut = tmp_path / "effects_regs.v"
    tb = tmp_path / "tb_effects_regs.v"
    assert_tb_passed(run_hdl_tb("effects", dut, tb, tmp_path))
    source = dut.read_text()
    source, count = re.subn(
        r"(control_value_value(?:\[7:0\])?\s*<=)[^;]+;", r"\g<1> 8'ha6;", source
    )
    assert count >= 2
    dut.write_text(source)
    status, output = run_hdl_tb("effects", dut, tb, tmp_path)
    assert status != 0
    assert "side-effect state mismatch" in output


@pytest.mark.sim
@pytest.mark.parametrize("effect", ["rclr", "rset", "rw1", "wot"])
@pytest.mark.parametrize("layout", ["word", "packed", "msb0"])
def test_generated_read_checker_rejects_corrupt_axi_data(tmp_path, effect, layout):
    rdl = tmp_path / "effects.rdl"
    prop = "" if effect == "rw1" else f"{'onread' if effect in {'rclr', 'rset'} else 'onwrite'}={effect};"
    access = "rw1" if effect == "rw1" else "rw"
    if layout == "word":
        body = f"reg {{ field {{ sw={access}; hw=r; {prop} reset=8'ha6; }} value[7:0]; }} control;"
    else:
        bits, peer_bits = ("4:11", "0:3") if layout == "msb0" else ("11:4", "15:12")
        body = f"""
            {'msb0;' if layout == 'msb0' else ''}
            reg {{ regwidth=8; accesswidth=8;
                field {{ sw=r; hw=r; reset=8'h3c; }} value[7:0];
            }} neighbor @ 0;
            reg {{ regwidth=16; accesswidth=16;
                field {{ sw={access}; hw=r; {prop} reset=8'ha6; }} value[{bits}];
                field {{ sw=r; hw=r; onread=rset; reset=4'h5; }} peer[{peer_bits}];
            }} control @ 1;
        """
    # Read a different AXI word after the effect word to expose stale pending checks.
    body += "reg { field { sw=r; hw=r; reset=8'h5a; } value[7:0]; } unrelated @ 4;"
    rdl.write_text(f"addrmap effects {{ {body} }};")
    generate_sources(rdl, tmp_path, ("axi4l", "tb_axi4l"))
    dut, tb = tmp_path / "effects_regs.v", tmp_path / "tb_effects_regs.v"
    assert_tb_passed(run_hdl_tb("effects", dut, tb, tmp_path))
    source, count = re.subn(
        r"(assign s_axi_rdata\s*=)[^;]+;", r"\g<1> 32'hbadc0ffe;", dut.read_text()
    )
    assert count == 1
    dut.write_text(source)
    status, output = run_hdl_tb("effects", dut, tb, tmp_path)
    assert status != 0 and "TEST FAILED" in output, output
    assert "control.value AXI read response mismatch" in output, output
    assert "side-effect state mismatch" not in output, output
    assert "read did not return pre-side-effect value" not in output, output


@pytest.mark.sim
def test_generated_read_checker_samples_response_acceptance(tmp_path):
    rdl = tmp_path / "effects.rdl"
    rdl.write_text("""addrmap effects {
        reg { field { sw=rw; hw=r; onread=rclr; reset=8'ha6; } value[7:0]; } control;
    };""")
    generate_sources(rdl, tmp_path, ("axi4l", "tb_axi4l"))
    dut, tb = tmp_path / "effects_regs.v", tmp_path / "tb_effects_regs.v"
    assert_tb_passed(run_hdl_tb("effects", dut, tb, tmp_path))
    source, count = re.subn(
        r"(assign s_axi_rdata\s*=)([^;]+);",
        r"\g<1> s_axi_rready ? 32'hbadc0ffe : (\g<2>);",
        dut.read_text(),
    )
    assert count == 1
    dut.write_text(source)
    status, output = run_hdl_tb("effects", dut, tb, tmp_path)
    assert status != 0 and "control.value AXI read response mismatch" in output, output


@pytest.mark.sim
def test_generated_read_checker_reset_discards_pending_response(tmp_path):
    rdl = tmp_path / "effects.rdl"
    rdl.write_text("""addrmap effects {
        reg { field { sw=rw; hw=r; onread=rclr; reset=8'ha6; } value[7:0]; } control;
    };""")
    generate_sources(rdl, tmp_path, ("axi4l", "tb_axi4l"))
    dut, tb = tmp_path / "effects_regs.v", tmp_path / "tb_effects_regs.v"
    marker = "        // Write / read test"
    source = tb.read_text()
    assert source.count(marker) == 1
    tb.write_text(source.replace(marker, f"""
        @(negedge s_axi_aclk);
        s_axi_araddr = 0; s_axi_arvalid = 1;
        @(posedge s_axi_aclk); while (!s_axi_arready) @(posedge s_axi_aclk);
        @(negedge s_axi_aclk); s_axi_arvalid = 0;
        wait (control_value_read_pending);
        @(negedge s_axi_aclk);
        reset();
        if (control_value_read_pending !== 0) begin
            errors = errors + 1;
            $display("FAIL: reset retained pending AXI read expectation");
        end
{marker}"""))
    assert_tb_passed(run_hdl_tb("effects", dut, tb, tmp_path))
