"""Simulation must exercise current generator output, even on a clean checkout."""

import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import sim_support as simulation


@pytest.mark.parametrize("top", ["gpio", "ram"])
@pytest.mark.parametrize("stale", [False, True])
def test_generate_sources(tmp_path, top, stale):
    dut = tmp_path / f"{top}_regs.v"
    tb = tmp_path / f"tb_{top}_regs.v"
    if stale:
        dut.write_text("stale source")
        tb.write_text("stale source")
    simulation.generate_sources(
        simulation.SAMPLES_DIR / f"{top}.rdl", tmp_path, ("axi4l", "tb_axi4l")
    )
    assert f"module {top}_regs" in dut.read_text()
    assert f"module tb_{top}_regs" in tb.read_text()


@pytest.mark.parametrize("simulator", [None, "icarus", "verilator", "questa"])
def test_hdl_runner(tmp_path, monkeypatch, simulator):
    if simulator is None:
        monkeypatch.delenv("SIM", raising=False)
    else:
        monkeypatch.setenv("SIM", simulator)
    dut, tb = tmp_path / "gpio_regs.v", tmp_path / "tb_gpio_regs.v"
    original = "module tb_gpio_regs; initial begin #10; $finish; end endmodule"
    tb.write_text(original)
    calls = []

    def build(**kwargs):
        bridge = kwargs["sources"][1]
        assert kwargs["sources"][0] == dut
        assert "cocotb_complete(0);" in bridge.read_text()
        assert kwargs["hdl_toplevel"] == "tb_gpio_regs"
        assert kwargs["build_dir"] == tmp_path and kwargs["always"]
        assert kwargs["build_args"] == (
            ["--timing"] if simulator == "verilator" else []
        )
        calls.append("build")

    def test(**kwargs):
        assert kwargs["test_module"] == "sim_support"
        assert kwargs["testcase"] == "hdl_completion"
        assert kwargs["hdl_toplevel"] == "tb_gpio_regs"
        assert kwargs["test_dir"] == tmp_path
        kwargs["log_file"].write_text("TEST PASSED")
        kwargs["results_xml"].write_text(
            '<testsuites><testsuite tests="1" failures="0" /></testsuites>'
        )
        calls.append("test")
        return kwargs["results_xml"]

    def get_runner(selected):
        assert selected == (simulator or "icarus")
        return SimpleNamespace(build=build, test=test)

    monkeypatch.setattr(simulation, "get_runner", get_runner)
    result = simulation.run_hdl_tb("gpio", dut, tb, tmp_path)
    simulation.assert_tb_passed(result)
    assert calls == ["build", "test"]
    assert tb.read_text() == original


@pytest.mark.parametrize("returncode", [0, 1])
def test_hdl_runner_preserves_expected_failure(tmp_path, monkeypatch, returncode):
    tb = tmp_path / "tb_gpio_regs.v"
    tb.write_text("module tb_gpio_regs; initial $fatal(1); endmodule")

    def test(**kwargs):
        kwargs["log_file"].write_text("TEST FAILEDdetail")
        kwargs["results_xml"].write_text(
            '<testsuites><testsuite tests="1" failures="1" /></testsuites>'
        )
        raise SystemExit(returncode)

    monkeypatch.setattr(
        simulation,
        "get_runner",
        lambda sim: SimpleNamespace(build=lambda **kw: None, test=test),
    )
    result = simulation.run_hdl_tb("gpio", "dut.v", tb, tmp_path)
    assert result == (1, "TEST FAILEDdetail")
    with pytest.raises(AssertionError):
        simulation.assert_tb_passed(result)


def test_hdl_runner_stops_on_compile_failure(tmp_path, monkeypatch):
    tb = tmp_path / "tb_gpio_regs.v"
    tb.write_text("module tb_gpio_regs; initial $finish; endmodule")
    calls = []

    def build(**kwargs):
        calls.append("build")
        raise RuntimeError("compile failed")

    monkeypatch.setattr(
        simulation,
        "get_runner",
        lambda sim: SimpleNamespace(
            build=build, test=lambda **kw: calls.append("test")
        ),
    )
    with pytest.raises(RuntimeError, match="compile failed"):
        simulation.run_hdl_tb("gpio", "dut.v", tb, tmp_path)
    assert calls == ["build"]


@pytest.mark.parametrize("tests", [None, 0, 2])
def test_hdl_runner_requires_results(tmp_path, monkeypatch, tests):
    tb = tmp_path / "tb_gpio_regs.v"
    tb.write_text("module tb_gpio_regs; initial $finish; endmodule")

    def test(**kwargs):
        kwargs["log_file"].write_text("TEST PASSED")
        if tests is not None:
            kwargs["results_xml"].write_text(
                f'<testsuites><testsuite tests="{tests}" failures="0" /></testsuites>'
            )
        raise SystemExit(0)

    monkeypatch.setattr(
        simulation,
        "get_runner",
        lambda sim: SimpleNamespace(build=lambda **kw: None, test=test),
    )
    with pytest.raises(RuntimeError if tests is None else AssertionError):
        simulation.run_hdl_tb("gpio", "dut.v", tb, tmp_path)


def test_completion_bridge_preserves_checks(tmp_path):
    tb = tmp_path / "original.v"
    original = """module tb_gpio_regs;
        reg [31:0] value = 0;
        initial begin
            if (value != 0)
                $fatal(1, "TEST FAILED: value=%h", (value & 32'hff));
            $display("TEST PASSED");
            $finish;
        end
    endmodule
    """
    tb.write_text(original)
    bridge = simulation._completion_bridge(tb, tmp_path).read_text()
    assert tb.read_text() == original
    assert "if (value != 0)\n                begin $display" in bridge
    assert '$display("TEST FAILED: value=%h", (value & 32\'hff));' in bridge
    assert '$display("TEST PASSED");' in bridge
    assert "cocotb_complete(1); end" in bridge
    assert "cocotb_complete(0);" in bridge
    assert "$finish" not in bridge and "$fatal" not in bridge


@pytest.mark.parametrize(
    "result",
    [(1, "TEST PASSED"), (0, "no result"), (0, "TEST PASSED\nTEST FAILED")],
)
def test_pass_checker_rejects_false_pass(result):
    with pytest.raises(AssertionError):
        simulation.assert_tb_passed(result)


@pytest.mark.parametrize("top", ["gpio", "ram"])
@pytest.mark.parametrize("stale", [False, True])
@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("simulator", [None, "verilator"])
def test_cocotb_generates_sources(
    tmp_path, monkeypatch, top, stale, wrapped, simulator
):
    if simulator is None:
        monkeypatch.delenv("SIM", raising=False)
    else:
        monkeypatch.setenv("SIM", simulator)
    dut = tmp_path / "sources" / f"{top}_regs.v"
    if stale:
        dut.parent.mkdir()
        dut.write_text("stale source")
    calls = []
    wrapper_source = tmp_path / f"stress_{top}.v"
    testcase = "stress_random_axi" if top == "gpio" else "test_ram_read"
    module = "test_stress" if top == "gpio" else "test_ram_regs"
    hdl_toplevel = f"stress_{top}" if wrapped else f"{top}_regs"
    monkeypatch.setenv("STRESS_TOP", "parent")
    parent_path = sys.path[:]

    def wrapper(source, name, build_dir):
        assert source == dut and name == top and build_dir == tmp_path
        assert f"module {top}_regs" in source.read_text()
        wrapper_source.write_text(f"module stress_{top}; endmodule")
        calls.append("wrapper")
        return wrapper_source

    def build(**kwargs):
        assert kwargs["sources"] == ([dut, wrapper_source] if wrapped else [dut])
        assert f"module {top}_regs" in dut.read_text()
        assert kwargs["hdl_toplevel"] == hdl_toplevel
        assert kwargs["build_dir"] == tmp_path and kwargs["always"]
        assert kwargs["waves"]
        calls.append("build")

    def test(**kwargs):
        assert kwargs["test_module"] == module
        assert kwargs["testcase"] == testcase
        assert kwargs["hdl_toplevel"] == hdl_toplevel
        assert kwargs["test_dir"] == tmp_path
        assert kwargs["extra_env"] == {"STRESS_TOP": top}
        assert kwargs["seed"] == 0xC0FFEE and kwargs["waves"]
        assert os.environ["STRESS_TOP"] == "parent"
        calls.append("test")

    def get_runner(selected):
        assert selected == (simulator or "icarus")
        return SimpleNamespace(build=build, test=test)

    monkeypatch.setattr(simulation, "get_runner", get_runner)
    simulation.run_cocotb(
        rdl=simulation.SAMPLES_DIR / f"{top}.rdl",
        top=top,
        test_module=module,
        build_dir=tmp_path,
        testcase=testcase,
        wrapper=wrapper if wrapped else None,
        extra_env={"STRESS_TOP": top},
        seed=0xC0FFEE,
        waves=True,
    )
    assert calls == (["wrapper", "build", "test"] if wrapped else ["build", "test"])
    assert sys.path == parent_path
    assert os.environ["STRESS_TOP"] == "parent"


def test_cocotb_restores_python_path_on_failure(tmp_path, monkeypatch):
    parent_path = [path for path in sys.path if path != str(simulation.TESTS_DIR)]
    monkeypatch.setattr(sys, "path", parent_path[:])

    def test(**kwargs):
        assert str(simulation.TESTS_DIR) in sys.path
        raise AssertionError("simulation failed")

    monkeypatch.setattr(
        simulation,
        "get_runner",
        lambda sim: SimpleNamespace(build=lambda **kw: None, test=test),
    )
    with pytest.raises(AssertionError, match="simulation failed"):
        simulation.run_cocotb(
            rdl=simulation.SAMPLES_DIR / "ram.rdl",
            top="ram",
            test_module="test_ram_regs",
            build_dir=tmp_path,
        )
    assert sys.path == parent_path


@pytest.mark.parametrize("source", ["bus_generator.py", "__init__.py"])
def test_make_rebuilds_artifacts_for_generator_changes(tmp_path, source):
    root = simulation.REPO_ROOT
    shutil.copy(root / "Makefile", tmp_path / "Makefile")
    prerequisites = [
        root / "samples/gpio.rdl",
        *(root / "src/bus_generator").glob("*.py"),
        *(root / "src/bus_generator/templates").glob("*.jinja2"),
    ]
    for path in prerequisites:
        dest = tmp_path / path.relative_to(root)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.touch()
        os.utime(dest, (100, 100))
    for artifact in ("axi4l/gpio_regs.v", "c_header/gpio.h", "tb_axi4l/tb_gpio_regs.v"):
        dest = tmp_path / "generated" / artifact
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.touch()
        os.utime(dest, (200, 200))

    command = ["make", "-n", "SAMPLES=gpio", "artifacts"]
    unchanged = subprocess.check_output(command, cwd=tmp_path, text=True)
    assert "uv run bus-generator" not in unchanged
    changed = subprocess.check_output(
        [*command, "-W", str(Path("src/bus_generator") / source)],
        cwd=tmp_path,
        text=True,
    )
    assert changed.count("uv run bus-generator") == 3
