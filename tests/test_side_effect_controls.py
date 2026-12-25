import re

import pytest
from sim_support import assert_tb_passed, generate_sources, run_hdl_tb
from systemrdl import RDLCompiler, RDLWalker
from test_narrow_registers import _directed

from bus_generator.bus_generator import (
    FieldsGatheringListener,
    warn_unsupported_side_effects,
)


@pytest.mark.sim
@pytest.mark.parametrize("control", ["we", "wel"])
@pytest.mark.parametrize("precedence", ["sw", "hw"])
@pytest.mark.parametrize("effect", [None, "woclr", "rclr"])
def test_hardware_priority_and_effects(tmp_path, control, precedence, effect):
    active = 1 if control == "we" else 0
    inactive = 1 - active
    prop = (
        ""
        if effect is None
        else f"{'onread' if effect == 'rclr' else 'onwrite'}={effect};"
    )
    expected = (
        0x5AC3
        if precedence == "hw"
        else {
            None: 0x5AF0,
            "woclr": 0x5A0C,
            "rclr": 0x00F0,
        }[effect]
    )
    steps = "arm = 1;"
    if effect == "rclr":
        steps += "fork expect_word(0, 32'ha65c); write_word(0, 32'hf0, 4'h1); join\n"
        steps += 'if (concurrent != 1) $fatal(1, "TEST FAILED: missing concurrent read/write");'
    else:
        steps += "write_word(0, 32'hf0, 4'h1);"
    steps += f"""
        if (collisions != 1 || control_value_out !== 16'h{expected:x})
            $fatal(1, "TEST FAILED: hardware/software priority");
        @(negedge clk); enable = {active};
        repeat (3) @(negedge clk);
        if (control_value_out !== 16'h5ac3) $fatal(1, "TEST FAILED: enabled hardware update");
        enable = {inactive}; control_value_in = 16'hcafe;
        repeat (3) @(negedge clk);
        if (control_value_out !== 16'h5ac3) $fatal(1, "TEST FAILED: disabled hardware update");
        reset_dut;
        if (control_value_out !== 16'ha65c) $fatal(1, "TEST FAILED: reset priority");
    """
    _directed(
        tmp_path,
        f"""
        signal {{ signalwidth=1; }} enable;
        reg {{ field {{ sw=rw; hw=rw; {control}=enable; precedence={precedence};
            {prop} reset=16'ha65c;
        }} value[15:0]; }} control;
    """,
        3,
        {
            "control_value_in": (16, "16'h5ac3"),
            "control_value_out": (16, None),
            "enable": (1, str(inactive)),
        },
        steps,
        helpers=f"""
        reg arm = 0;
        integer collisions = 0, concurrent = 0;
        always @(negedge clk) if (resetn && arm && DUT.local_wr_en) enable = {active};
        always @(posedge clk) if (resetn && arm && DUT.local_wr_en) begin
            if (DUT.local_rd_en) concurrent = concurrent + 1;
            #1;
            if (control_value_out !== 16'h{expected:x})
                $fatal(1, "TEST FAILED: collision value got %h", control_value_out);
            arm = 0; enable = {inactive}; collisions = collisions + 1;
        end
    """,
    )


@pytest.mark.sim
@pytest.mark.parametrize("control", ["we", "wel"])
@pytest.mark.parametrize("reference", ["implicit", "signal", "field"])
def test_hardware_control_references(tmp_path, control, reference):
    active = 1 if control == "we" else 0
    inactive = 1 - active
    if reference == "implicit":
        prefix, value, name = "", "true", f"control_value_{control}"
    elif reference == "signal":
        prefix, value, name = "signal { signalwidth=1; } enable;", "enable", "enable"
    else:
        prefix, value, name = "", "gate.enabled", None
    hardware = {
        "control_value_in": (8, "8'hc3"),
        "control_value_out": (8, None),
        "gate_enabled_out": (1, None),
    }
    if name:
        hardware[name] = (1, str(inactive))
        enable = f"@(negedge clk); {name} = {active};"
        disable = f"@(negedge clk); {name} = {inactive};"
    else:
        enable = f"write_word(4, {active}, 4'h1);"
        disable = f"write_word(4, {inactive}, 4'h1);"
    control_property = f"{control}={value};" if reference != "field" else ""
    control_assignment = (
        f"control.value->{control} = gate.enabled;" if reference == "field" else ""
    )
    _directed(
        tmp_path,
        f"""
        {prefix}
        reg {{ field {{ sw=rw; hw=r; reset={inactive}; }} enabled[0:0]; }} gate @ 4;
        reg {{ field {{ sw=rw; hw=rw; {control_property} reset=8'ha6; }} value[7:0]; }} control @ 0;
        {control_assignment}
    """,
        3,
        hardware,
        f"""
        write_word(0, 32'h5a, 4'h1);
        expect_word(0, 32'h5a);
        {enable}
        repeat (3) @(negedge clk);
        if (control_value_out !== 8'hc3) $fatal(1, "TEST FAILED: enable reference");
        {disable}
        @(negedge clk); control_value_in = 8'h99;
        repeat (3) @(negedge clk);
        expect_word(0, 32'hc3);
        write_word(0, 32'h3c, 4'h1);
        expect_word(0, 32'h3c);
    """,
    )


@pytest.mark.sim
@pytest.mark.parametrize("control", ["we", "wel"])
def test_root_signal_control(tmp_path, monkeypatch, control):
    active = 1 if control == "we" else 0
    inactive = 1 - active

    def generate_with_root_signal(path, body):
        rdl = path / "narrow.rdl"
        rdl.write_text(
            "signal { signalwidth=1; } enable;\n"
            + "addrmap narrow {\n" + body + "\n};\n"
        )
        generate_sources(rdl, path)
        return path / "narrow_regs.v"

    # Reuse the directed AXI bench with a signal outside its addrmap wrapper.
    monkeypatch.setattr("test_narrow_registers._generate", generate_with_root_signal)
    _directed(
        tmp_path,
        f"""
        reg {{ field {{ sw=rw; hw=rw; {control}=enable; reset=8'ha6; }} value[7:0]; }} first @ 0;
        reg {{ field {{ sw=rw; hw=rw; {control}=enable; reset=8'h5a; }} value[7:0]; }} second @ 4;
    """,
        3,
        {
            "first_value_in": (8, "8'hc3"),
            "first_value_out": (8, None),
            "second_value_in": (8, "8'h69"),
            "second_value_out": (8, None),
            "enable": (1, str(inactive)),
        },
        f"""
        expect_word(0, 32'ha6);
        expect_word(4, 32'h5a);
        @(negedge clk); enable = {active};
        repeat (3) @(negedge clk);
        if (first_value_out !== 8'hc3 || second_value_out !== 8'h69)
            $fatal(1, "TEST FAILED: enabled root-level hardware writes");
        expect_word(0, 32'hc3);
        expect_word(4, 32'h69);
        @(negedge clk); enable = {inactive};
        first_value_in = 8'h99; second_value_in = 8'h42;
        repeat (3) @(negedge clk);
        if (first_value_out !== 8'hc3 || second_value_out !== 8'h69)
            $fatal(1, "TEST FAILED: disabled root-level hardware writes");
        expect_word(0, 32'hc3);
        expect_word(4, 32'h69);
        write_word(0, 32'h3c, 4'h1);
        write_word(4, 32'h96, 4'h1);
        expect_word(0, 32'h3c);
        expect_word(4, 32'h96);
    """,
    )
    source = (tmp_path / "narrow_regs.v").read_text()
    assert source.count("input  wire        enable") == 1


def test_shared_nested_signal_control(tmp_path):
    rdl = tmp_path / "controls.rdl"
    rdl.write_text("""addrmap controls {
        regfile {
            signal { signalwidth=1; } enable;
            reg { field { sw=rw; hw=rw; we=enable; } value[7:0]; } first;
            reg { field { sw=rw; hw=rw; wel=enable; } value[7:0]; } second;
        } bank[2];
    };""")
    compiler = RDLCompiler()
    compiler.compile_file(str(rdl))
    listener = FieldsGatheringListener()
    RDLWalker(unroll=True).walk(compiler.elaborate().top, listener)
    assert list(listener.control_inputs) == ["bank_0_enable", "bank_1_enable"]
    assert [field["we"] or field["wel"] for field in listener.fields] == [
        "bank_0_enable",
        "bank_0_enable",
        "bank_1_enable",
        "bank_1_enable",
    ]
    generate_sources(rdl, tmp_path, ("axi4l", "tb_axi4l"))
    source = (tmp_path / "controls_regs.v").read_text()
    assert source.count("input  wire        bank_0_enable") == 1
    assert source.count("input  wire        bank_1_enable") == 1


@pytest.mark.sim
@pytest.mark.parametrize("reference", ["signal", "field"])
def test_generated_control_checker(tmp_path, reference):
    rdl = tmp_path / "controls.rdl"
    source = "enable_value" if reference == "signal" else "gate.enabled"
    rdl.write_text(f"""addrmap controls {{
        signal {{ signalwidth=1; }} enable_value;
        reg {{ field {{ sw=rw; hw=r; reset=1; }} enabled[0:0]; }} gate;
        reg {{
            field {{ sw=rw; hw=rw; onwrite=woclr; reset=8'ha6; }} first[7:0];
            field {{ sw=rw; hw=rw; onread=rset; precedence=hw; }} second[15:8];
        }} control;
        control.first->we = {source};
        control.second->wel = {source};
    }};""")
    generate_sources(rdl, tmp_path, ("axi4l", "tb_axi4l"))
    assert_tb_passed(
        run_hdl_tb(
            "controls",
            tmp_path / "controls_regs.v",
            tmp_path / "tb_controls_regs.v",
            tmp_path,
        )
    )


def test_property_reference_control_warns(tmp_path, caplog):
    rdl = tmp_path / "controls.rdl"
    rdl.write_text("""addrmap controls {
        reg { field { sw=rw; hw=r; anded; } enabled[1:0]; } gate;
        reg { field { sw=rw; hw=rw; } value[7:0]; } control;
        control.value->we = gate.enabled->anded;
    };""")
    compiler = RDLCompiler()
    compiler.compile_file(str(rdl))
    with caplog.at_level("WARNING"):
        warn_unsupported_side_effects(compiler.elaborate().top)
    assert len(caplog.records) == 1
    assert "we=" in caplog.text and "property reference" in caplog.text


@pytest.mark.sim
@pytest.mark.parametrize("control", ["we", "wel"])
@pytest.mark.parametrize("reference", ["implicit", "signal", "root_signal"])
@pytest.mark.parametrize("effect", [None, "woclr"])
@pytest.mark.parametrize("mutation", ["missing_update", "ungated"])
def test_generated_hardware_stimulus_rejects_mutation(
    tmp_path, control, reference, effect, mutation
):
    signal = "signal { signalwidth=1; } enable;"
    prefix = signal if reference == "root_signal" else ""
    body = signal if reference == "signal" else ""
    source_control = f"control_value_{control}" if reference == "implicit" else "enable"
    control_value = "true" if reference == "implicit" else "enable"
    prop = f"onwrite={effect};" if effect else ""
    body += f"""
        reg {{ field {{ sw=rw; hw=rw; {control}={control_value}; {prop}
            reset=8'ha6; }} value[7:0]; }} control @ 0;
    """
    if reference != "implicit":
        # Both fields share the exported signal; no DUT internals are driven.
        body += f"""
            reg {{ field {{ sw=rw; hw=rw; {control}=enable; reset=8'h69;
            }} value[7:0]; }} neighbor @ 4;
        """
    rdl = tmp_path / "controls.rdl"
    rdl.write_text(f"{prefix}\naddrmap controls {{ {body} }};")
    generate_sources(rdl, tmp_path, ("axi4l", "tb_axi4l"))
    dut, tb = tmp_path / "controls_regs.v", tmp_path / "tb_controls_regs.v"
    assert_tb_passed(run_hdl_tb("controls", dut, tb, tmp_path))
    source = dut.read_text()
    gate = source_control if control == "we" else f"!{source_control}"
    if mutation == "missing_update":
        update = "control_value_value <= control_value_in;"
        assert source.count(update) == 1
        source = source.replace(update, "control_value_value <= control_value_value;")
        # Plain read/write fields also use the hardware source in software merges.
        merge = f"{gate} ? control_value_in : control_value_value"
        assert source.count(merge) == (0 if effect else 1)
        source = source.replace(merge, f"{gate} ? control_value_value : control_value_value")
    else:
        update = f"if ({gate}) begin\n                control_value_value <= control_value_in;"
        assert source.count(update) == 1
        source = source.replace(
            update, "if (1'b1) begin\n                control_value_value <= control_value_in;"
        )
        source, count = re.subn(
            rf"{re.escape(gate)} \? control_value_in : control_value_value",
            "1'b1 ? control_value_in : control_value_value",
            source,
        )
        assert count == (0 if effect else 1)
    dut.write_text(source)
    status, output = run_hdl_tb("controls", dut, tb, tmp_path)
    assert status != 0 and "TEST FAILED" in output, output
    assert "control.value side-effect state mismatch" in output, output
    assert "TEST PASSED" not in output, output
