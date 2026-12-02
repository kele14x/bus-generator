import os
import re
import sys
from pathlib import Path

import cocotb
from cocotb.triggers import ReadOnly, RisingEdge
from cocotb_tools.runner import get_results, get_runner

from bus_generator import main

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent
SAMPLES_DIR = REPO_ROOT / "samples"


def generate_sources(rdl, output_dir, templates=("axi4l",)):
    main([str(rdl), "-o", str(output_dir), "-t", *templates])


def _run_test(runner, **kwargs):
    old_path = sys.path[:]
    try:
        if str(TESTS_DIR) not in sys.path:
            sys.path.insert(0, str(TESTS_DIR))
        return runner.test(**kwargs)
    finally:
        sys.path[:] = old_path


@cocotb.test(timeout_time=1, timeout_unit="ms")
async def hdl_completion(dut):
    if not int(dut.cocotb_done.value):
        await RisingEdge(dut.cocotb_done)
    await ReadOnly()
    assert not int(dut.cocotb_failed.value), "HDL testbench reported failure"


def _completion_bridge(tb, build_dir):
    source = tb.read_text()
    source = re.sub(r"\$finish\s*;", "cocotb_complete(0);", source)
    source = re.sub(
        r"\$fatal\(\s*1\s*(?:,\s*(.*?))?\);",
        lambda match: (
            "begin "
            + (f"$display({match[1]}); " if match[1] else "")
            + "cocotb_complete(1); end"
        ),
        source,
        flags=re.DOTALL,
    )
    assert "$finish" not in source and "$fatal" not in source
    # Report termination to cocotb without stopping its result writer.
    completion = """
    reg cocotb_done = 0;
    reg cocotb_failed = 0;
    task cocotb_complete(input failed);
        begin
            cocotb_failed = failed;
            cocotb_done = 1;
            wait (!cocotb_done);
        end
    endtask
"""
    assert source.count("endmodule") == 1
    source = source.replace("endmodule", completion + "endmodule")
    bridge = build_dir / f"{tb.stem}_cocotb.sv"
    bridge.write_text(source)
    return bridge


def run_hdl_tb(top, dut, tb, build_dir):
    simulator = os.environ.get("SIM", "icarus")
    runner = get_runner(simulator)
    toplevel = f"tb_{top}_regs"
    bridge = _completion_bridge(tb, build_dir)
    runner.build(
        sources=[dut, bridge],
        hdl_toplevel=toplevel,
        build_dir=build_dir,
        always=True,
        build_args=["--timing"] if simulator == "verilator" else [],
    )
    results = build_dir / "results.xml"
    log = build_dir / "simulation.log"
    returncode = 0
    try:
        _run_test(
            runner,
            test_module="sim_support",
            hdl_toplevel=toplevel,
            testcase="hdl_completion",
            test_dir=build_dir,
            results_xml=results,
            log_file=log,
        )
    except SystemExit as error:
        returncode = error.code
    tests, failed = get_results(results)
    assert tests == 1, f"Expected one HDL completion test, got {tests}"
    return returncode or int(bool(failed)), log.read_text()


def assert_tb_passed(result):
    returncode, output = result
    assert returncode == 0, f"Simulator exited {returncode}:\n{output}"
    assert "TEST PASSED" in output, f"TB did not pass:\n{output}"
    assert "TEST FAILED" not in output, f"TB reported failures:\n{output}"


def run_cocotb(
    *,
    rdl,
    top,
    test_module,
    build_dir,
    testcase=None,
    wrapper=None,
    extra_env=None,
    waves=False,
    seed=None,
):
    runner = get_runner(os.environ.get("SIM", "icarus"))
    source_dir = build_dir / "sources"
    generate_sources(rdl, source_dir)
    dut = source_dir / f"{top}_regs.v"
    sources = [dut]
    hdl_toplevel = f"{top}_regs"
    if wrapper is not None:
        wrapper_source = wrapper(dut, top, build_dir)
        sources.append(wrapper_source)
        hdl_toplevel = wrapper_source.stem
    runner.build(
        sources=sources,
        hdl_toplevel=hdl_toplevel,
        build_dir=build_dir,
        always=True,
        waves=waves,
    )
    _run_test(
        runner,
        test_module=test_module,
        hdl_toplevel=hdl_toplevel,
        testcase=testcase,
        test_dir=build_dir,
        extra_env=extra_env or {},
        waves=waves,
        seed=seed,
    )
