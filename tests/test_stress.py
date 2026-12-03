#!/usr/bin/env python3
"""Pytest wrappers and cocotb stress tests for generated AXI4-Lite RTL.

The pytest wrappers build generated AXI4-Lite RTL for each sample RDL and select
one ``@cocotb.test`` case from this module. Cocotb owns pass/fail;
``runner.test()`` exits non-zero under pytest if the selected test fails or
times out.

Sources are freshly generated from the sample RDL in each test's build directory.
``SIM`` selects the cocotb backend and defaults to Icarus (``icarus``).
Use ``SIM=verilator`` for an optional override; cocotb manages compiler/run
commands for the installed simulator.
Missing simulator executables or generation failures fail rather than skip.
"""

import os
import random
import re
import sys
from collections import Counter, deque
from functools import partial
from types import SimpleNamespace

import cocotb
import pytest
from cocotb.clock import Clock
from cocotb.triggers import (
    FallingEdge,
    RisingEdge,
    SimTimeoutError,
    Timer,
    with_timeout,
)
from sim_support import SAMPLES_DIR, run_cocotb
from systemrdl.compiler import RDLCompiler
from systemrdl.walker import RDLWalker

from bus_generator.bus_generator import FieldsGatheringListener, MemGatheringListener

DATA_WIDTH = 32
STRB_WIDTH = DATA_WIDTH // 8
DATA_MASK = (1 << DATA_WIDTH) - 1
STRB_MASK = (1 << STRB_WIDTH) - 1
SAMPLES = [
    pytest.param("gpio", id="gpio"),
    pytest.param("mem_access", id="mem_access"),
    pytest.param("ram", id="ram"),
    pytest.param("simple", id="simple"),
    pytest.param("wstrb", id="wstrb"),
]


def _random_wstrb():
    return random.getrandbits(STRB_WIDTH)


def _wstrb_to_mask(wstrb, width=DATA_WIDTH):
    mask = 0
    for byte in range((width + 7) // 8):
        if wstrb & (1 << byte):
            mask |= 0xFF << (byte * 8)
    return mask & ((1 << width) - 1)


MAX_IDLE = 4
MAX_BP = 4
SEED = 0xC0FFEE

MAX_IDLE_B = 3
MAX_BP_GAP = 16
SEED_B = 0xBEEF
SEED_R = 0x1234
SEED_MIXED = 0xACE5

MEM_READ_LATENCY_MIN = 1
MEM_READ_LATENCY_MAX = 6


def _initial_memory(mem, number):
    mask = (1 << mem["width"]) - 1
    return [
        (0x13579BDF ^ ((number + 1) * 0x10203040) ^ (index * 0x01010101)) & mask
        for index in range(mem["mementries"])
    ]


class RdlStressModel:
    def __init__(self, top):
        fields, mems = _load_rdl_metadata(top)
        self.regs = {}
        # Initialize before the external models copy these reference contents.
        self.mems = {m["name"]: _initial_memory(m, i) for i, m in enumerate(mems)}
        self.hw_fields = [f for f in fields if f["is_hw_writable"]]
        self.mem_specs = mems

        for field in fields:
            addr = field["address"]
            reg = self.regs.setdefault(
                addr,
                {"value": 0, "read_mask": 0, "write_mask": 0},
            )
            reset = (field["reset"] << field["low"]) & field["mask"]
            reg["value"] = (reg["value"] & ~field["mask"]) | reset
            if field["is_sw_readable"]:
                reg["read_mask"] |= field["mask"]
            if field["is_sw_writable"]:
                reg["write_mask"] |= field["mask"]

        self.read_ops = []
        self.write_ops = []
        for addr, reg in sorted(self.regs.items()):
            if reg["read_mask"]:
                self.read_ops.append({"kind": "reg", "addr": addr})
            if reg["write_mask"]:
                self.write_ops.append({"kind": "reg", "addr": addr})

        for mem in mems:
            for idx in range(mem["mementries"]):
                op = {
                    "kind": "mem",
                    "addr": mem["address"] + idx * 4,
                    "mem": mem,
                    "idx": idx,
                }
                if mem["is_sw_readable"]:
                    self.read_ops.append(op)
                if mem["is_sw_writable"]:
                    self.write_ops.append(op)

    def write(self, op, data, wstrb, dut):
        data &= DATA_MASK
        wstrb &= STRB_MASK
        if op["kind"] == "reg":
            reg = self.regs[op["addr"]]
            write_mask = reg["write_mask"] & _wstrb_to_mask(wstrb)
            reg["value"] = (reg["value"] & ~write_mask) | (data & write_mask)
            self.drive_hw_inputs(dut)
        else:
            mem = op["mem"]
            mask = _wstrb_to_mask(wstrb, mem["width"])
            value = self.mems[mem["name"]][op["idx"]]
            self.mems[mem["name"]][op["idx"]] = (value & ~mask) | (data & mask)

    def expected_read(self, op):
        if op["kind"] == "reg":
            reg = self.regs[op["addr"]]
            return reg["value"] & reg["read_mask"], reg["read_mask"]
        mem = op["mem"]
        mask = (1 << mem["width"]) - 1
        return self.mems[mem["name"]][op["idx"]] & mask, mask

    def drive_hw_inputs(self, dut):
        for field in self.hw_fields:
            sig = getattr(dut, f"{field['name']}_in", None)
            if sig is None:
                continue
            value = (self.regs[field["address"]]["value"] & field["mask"]) >> field[
                "low"
            ]
            sig.value = value


class ExternalMemoryModel:
    """FIFO RAM with independent storage and a minimum one-cycle response latency."""

    def __init__(
        self,
        dut,
        mem,
        values,
        *,
        invalid_data=0xDEADBEEF,
        latency=(MEM_READ_LATENCY_MIN, MEM_READ_LATENCY_MAX),
    ):
        self.clk = dut.s_axi_aclk
        self.resetn = dut.s_axi_aresetn
        self.addr = getattr(dut, f"{mem['name']}_addr")
        self.en = getattr(dut, f"{mem['name']}_en")
        self.we = getattr(dut, f"{mem['name']}_we")
        self.be = getattr(dut, f"{mem['name']}_be")
        self.din = getattr(dut, f"{mem['name']}_din")
        self.dout = getattr(dut, f"{mem['name']}_dout")
        self.valid = getattr(dut, f"{mem['name']}_valid")
        self.values = list(values)
        self.mask = (1 << mem["width"]) - 1
        self.invalid_data = invalid_data
        self.latency = latency
        assert 1 <= latency[0] <= latency[1]
        self.hold = False
        self.response_budget = None
        self.pending = deque()
        seed = SEED ^ sum(ord(c) for c in mem["name"])
        self.random = random.Random(seed)

    async def run(self):
        cycle = 0
        inactive = 0 if self.invalid_data is None else self.invalid_data & self.mask
        self.dout.value = inactive
        self.valid.value = 0
        while True:
            await RisingEdge(self.clk)
            if not int(self.resetn.value):
                self.pending.clear()
                self.dout.value = inactive
                self.valid.value = 0
                cycle = 0
                continue

            cycle += 1
            if int(self.en.value):
                addr = int(self.addr.value)
                assert 0 <= addr < len(self.values), (
                    f"RAM address out of bounds: {addr}"
                )
                payload = self.values[addr] & self.mask  # Read BEFORE this write.
                latency = self.random.randint(*self.latency)
                self.pending.append((cycle + latency - 1, payload))
                if int(self.we.value):
                    mask = _wstrb_to_mask(int(self.be.value), self.mask.bit_length())
                    self.values[addr] = (payload & ~mask) | (int(self.din.value) & mask)

            self.valid.value = 0
            if self.invalid_data is not None:
                self.dout.value = self.invalid_data & self.mask
            # Inspect only the oldest request, never a younger ready request.
            if (
                self.pending
                and self.pending[0][0] <= cycle
                and not self.hold
                and self.response_budget != 0
            ):
                _, payload = self.pending.popleft()
                self.dout.value = payload
                self.valid.value = 1
                if self.response_budget is not None:
                    self.response_budget -= 1


class AxiLiteMaster:
    """Hand-rolled AXI4-Lite master BFM driving the DUT's s_axi_* ports."""

    def __init__(self, dut):
        self.dut = dut
        self.clk = dut.s_axi_aclk
        dut.s_axi_awvalid.value = 0
        dut.s_axi_wvalid.value = 0
        dut.s_axi_arvalid.value = 0
        dut.s_axi_bready.value = 0
        dut.s_axi_rready.value = 0
        dut.s_axi_awaddr.value = 0
        dut.s_axi_awprot.value = 0
        dut.s_axi_wdata.value = 0
        dut.s_axi_wstrb.value = 0
        dut.s_axi_araddr.value = 0
        dut.s_axi_arprot.value = 0

    async def _idle(self):
        for _ in range(random.randint(0, MAX_IDLE)):
            await RisingEdge(self.clk)

    async def _send(self, valid_sig, ready_sig):
        while True:
            await RisingEdge(self.clk)
            if int(valid_sig.value) == 1 and int(ready_sig.value) == 1:
                valid_sig.value = 0
                break

    async def _recv(self, valid_sig, ready_sig, read_payload):
        policy = random.choice(["early", "late"])
        ready_sig.value = 1 if policy == "early" else 0
        while True:
            await RisingEdge(self.clk)
            valid = int(valid_sig.value) == 1
            ready = int(ready_sig.value) == 1
            if valid and ready:
                payload = read_payload()
                ready_sig.value = 0
                return payload
            if valid and policy == "late":
                for _ in range(random.randint(0, MAX_BP)):
                    await RisingEdge(self.clk)
                ready_sig.value = 1

    async def _drive_aw(self, addr):
        await self._idle()
        self.dut.s_axi_awaddr.value = addr
        self.dut.s_axi_awprot.value = 0
        self.dut.s_axi_awvalid.value = 1
        await self._send(self.dut.s_axi_awvalid, self.dut.s_axi_awready)

    async def _drive_w(self, data, wstrb):
        await self._idle()
        self.dut.s_axi_wdata.value = data
        self.dut.s_axi_wstrb.value = wstrb
        self.dut.s_axi_wvalid.value = 1
        await self._send(self.dut.s_axi_wvalid, self.dut.s_axi_wready)

    async def write(self, addr, data, wstrb):
        aw_task = cocotb.start_soon(self._drive_aw(addr))
        w_task = cocotb.start_soon(self._drive_w(data, wstrb))
        await aw_task
        await w_task
        return await self._recv(
            self.dut.s_axi_bvalid,
            self.dut.s_axi_bready,
            lambda: int(self.dut.s_axi_bresp.value),
        )

    async def read(self, addr):
        await self._idle()
        self.dut.s_axi_araddr.value = addr
        self.dut.s_axi_arprot.value = 0
        self.dut.s_axi_arvalid.value = 1
        await self._send(self.dut.s_axi_arvalid, self.dut.s_axi_arready)
        return await self._recv(
            self.dut.s_axi_rvalid,
            self.dut.s_axi_rready,
            lambda: (
                int(self.dut.s_axi_rdata.value),
                int(self.dut.s_axi_rresp.value),
            ),
        )


class PipelinedWriteMaster:
    """AXI4-Lite master that issues AW+W without blocking on B."""

    def __init__(self, dut):
        self.dut = dut
        self.clk = dut.s_axi_aclk
        dut.s_axi_awvalid.value = 0
        dut.s_axi_wvalid.value = 0
        dut.s_axi_arvalid.value = 0
        dut.s_axi_bready.value = 0
        dut.s_axi_rready.value = 0
        dut.s_axi_awaddr.value = 0
        dut.s_axi_awprot.value = 0
        dut.s_axi_wdata.value = 0
        dut.s_axi_wstrb.value = 0
        dut.s_axi_araddr.value = 0
        dut.s_axi_arprot.value = 0
        self.b_count = 0
        self.b_errors = 0
        self.write_count = 0

    async def _idle(self):
        for _ in range(random.randint(0, MAX_IDLE_B)):
            await RisingEdge(self.clk)

    async def _send(self, valid_sig, ready_sig):
        while True:
            await RisingEdge(self.clk)
            if int(valid_sig.value) == 1 and int(ready_sig.value) == 1:
                valid_sig.value = 0
                break

    async def _drive_aw(self, addr):
        await self._idle()
        self.dut.s_axi_awaddr.value = addr
        self.dut.s_axi_awprot.value = 0
        self.dut.s_axi_awvalid.value = 1
        await self._send(self.dut.s_axi_awvalid, self.dut.s_axi_awready)

    async def _drive_w(self, data, wstrb):
        await self._idle()
        self.dut.s_axi_wdata.value = data
        self.dut.s_axi_wstrb.value = wstrb
        self.dut.s_axi_wvalid.value = 1
        await self._send(self.dut.s_axi_wvalid, self.dut.s_axi_wready)

    async def issue_write(self, addr, data, wstrb):
        if random.random() < 0.5:
            await self._drive_aw(addr)
            await self._drive_w(data, wstrb)
        else:
            await self._drive_w(data, wstrb)
            await self._drive_aw(addr)
        self.write_count += 1

    async def issue_write_aw_first(self, addr, data, wstrb):
        await self._drive_aw(addr)
        await self._drive_w(data, wstrb)
        self.write_count += 1

    async def b_drain(self, expected):
        self.dut.s_axi_bready.value = 0
        gap = random.randint(0, MAX_BP_GAP)
        while self.b_count < expected:
            await RisingEdge(self.clk)
            bvalid = int(self.dut.s_axi_bvalid.value)
            bready = int(self.dut.s_axi_bready.value)
            if bvalid == 1 and bready == 1:
                bresp = int(self.dut.s_axi_bresp.value)
                self.b_count += 1
                if bresp != 0:
                    self.b_errors += 1
                    self.dut._log.error(f"B[{self.b_count}] bresp={bresp}, expected 0")
                self.dut.s_axi_bready.value = 0
                gap = random.randint(0, MAX_BP_GAP)
            elif gap > 0:
                gap -= 1
            else:
                self.dut.s_axi_bready.value = 1

    async def read(self, addr):
        await self._idle()
        self.dut.s_axi_araddr.value = addr
        self.dut.s_axi_arprot.value = 0
        self.dut.s_axi_arvalid.value = 1
        await self._send(self.dut.s_axi_arvalid, self.dut.s_axi_arready)
        self.dut.s_axi_rready.value = 1
        while True:
            await RisingEdge(self.clk)
            if (
                int(self.dut.s_axi_rvalid.value) == 1
                and int(self.dut.s_axi_rready.value) == 1
            ):
                rdata = int(self.dut.s_axi_rdata.value)
                rresp = int(self.dut.s_axi_rresp.value)
                self.dut.s_axi_rready.value = 0
                return rdata, rresp


class PipelinedReadMaster:
    def __init__(self, dut):
        self.dut = dut
        self.clk = dut.s_axi_aclk
        dut.s_axi_awvalid.value = 0
        dut.s_axi_wvalid.value = 0
        dut.s_axi_arvalid.value = 0
        dut.s_axi_bready.value = 0
        dut.s_axi_rready.value = 0
        dut.s_axi_awaddr.value = 0
        dut.s_axi_awprot.value = 0
        dut.s_axi_wdata.value = 0
        dut.s_axi_wstrb.value = 0
        dut.s_axi_araddr.value = 0
        dut.s_axi_arprot.value = 0
        self.r_count = 0
        self.r_errors = 0
        self.read_count = 0

    async def _idle(self):
        for _ in range(random.randint(0, MAX_IDLE_B)):
            await RisingEdge(self.clk)

    async def issue_read(self, addr):
        await self._idle()
        self.dut.s_axi_araddr.value = addr
        self.dut.s_axi_arprot.value = 0
        self.dut.s_axi_arvalid.value = 1
        while True:
            await RisingEdge(self.clk)
            if (
                int(self.dut.s_axi_arvalid.value) == 1
                and int(self.dut.s_axi_arready.value) == 1
            ):
                self.dut.s_axi_arvalid.value = 0
                self.read_count += 1
                break

    async def r_drain(self, expected, count):
        self.dut.s_axi_rready.value = 0
        while self.r_count < count:
            for _ in range(random.randint(0, MAX_BP_GAP)):
                await RisingEdge(self.clk)
            self.dut.s_axi_rready.value = 1
            while True:
                await RisingEdge(self.clk)
                if (
                    int(self.dut.s_axi_rvalid.value) == 1
                    and int(self.dut.s_axi_rready.value) == 1
                ):
                    rdata = int(self.dut.s_axi_rdata.value)
                    rresp = int(self.dut.s_axi_rresp.value)
                    expected_data, mask, addr = expected[self.r_count]
                    self.r_count += 1
                    if rresp != 0 or (rdata & mask) != expected_data:
                        self.r_errors += 1
                        self.dut._log.error(
                            f"R[{self.r_count}] addr=0x{addr:02x} data=0x{rdata:08x} "
                            f"expected=0x{expected_data:08x} mask=0x{mask:08x} resp={rresp}"
                        )
                    self.dut.s_axi_rready.value = 0
                    break


def _load_rdl_metadata(top):
    rdlc = RDLCompiler()
    rdlc.compile_file(str(SAMPLES_DIR / f"{top}.rdl"))
    root = rdlc.elaborate()
    walker = RDLWalker(unroll=True)

    field_listener = FieldsGatheringListener()
    walker.walk(root.top, field_listener)

    mem_listener = MemGatheringListener()
    walker.walk(root.top, mem_listener)

    return field_listener.fields, mem_listener.mems


def _stress_top(dut):
    top = os.environ.get("STRESS_TOP")
    if top:
        return top
    name = str(dut._name)
    return name.removesuffix("_regs")


def _start_memory_models(dut, model):
    tasks = []
    for mem in model.mem_specs:
        memory = ExternalMemoryModel(dut, mem, model.mems[mem["name"]])
        tasks.append(cocotb.start_soon(memory.run()))
    return tasks


async def _setup_stress(dut, seed, master_cls):
    random.seed(seed)
    top = _stress_top(dut)
    model = RdlStressModel(top)
    cocotb.start_soon(Clock(dut.s_axi_aclk, 10, units="ns").start())
    _start_memory_models(dut, model)
    dut.s_axi_aresetn.value = 0
    master = master_cls(dut)
    model.drive_hw_inputs(dut)
    for _ in range(10):
        await RisingEdge(dut.s_axi_aclk)
    dut.s_axi_aresetn.value = 1
    await RisingEdge(dut.s_axi_aclk)
    await RisingEdge(dut.s_axi_aclk)
    model.drive_hw_inputs(dut)
    return top, model, master


async def _check_readback(dut, master, model):
    errors = 0
    for op in model.read_ops:
        rdata, rresp = await master.read(op["addr"])
        expected, mask = model.expected_read(op)
        if rresp != 0 or (rdata & mask) != expected:
            errors += 1
            dut._log.error(
                f"readback addr=0x{op['addr']:02x} data=0x{rdata:08x} "
                f"expected=0x{expected:08x} mask=0x{mask:08x} resp={rresp}"
            )
    return errors


async def _check_memory_read_timing(dut, *, invalid_data):
    random.seed(SEED_R)
    fields, mems = _load_rdl_metadata(_stress_top(dut))
    dut.s_axi_aresetn.value = 0
    master = AxiLiteMaster(dut)
    for field in fields:
        if field["is_hw_writable"]:
            getattr(dut, f"{field['name']}_in").value = 0

    expected_reads = []
    for mem_index, mem in enumerate(mems):
        mask = (1 << mem["width"]) - 1
        values = [
            (0x12345678 + mem_index * 0x10000 + index) & mask
            for index in range(mem["mementries"])
        ]
        memory = ExternalMemoryModel(dut, mem, values, invalid_data=invalid_data)
        cocotb.start_soon(memory.run())
        if mem["is_sw_readable"]:
            for index in (0, mem["mementries"] - 1):
                expected_reads.append((mem["address"] + index * 4, values[index]))

    assert expected_reads
    cocotb.start_soon(Clock(dut.s_axi_aclk, 10, unit="ns").start())
    for _ in range(10):
        await RisingEdge(dut.s_axi_aclk)
    dut.s_axi_aresetn.value = 1
    await RisingEdge(dut.s_axi_aclk)

    for address, expected in expected_reads:
        data, response = await master.read(address)
        assert response == 0, f"addr=0x{address:x}: unexpected RRESP={response}"
        assert data == expected, (
            f"addr=0x{address:x}: expected=0x{expected:08x}, actual=0x{data:08x}, "
            f"invalid_data={invalid_data!r}"
        )


@cocotb.test(timeout_time=10, timeout_unit="us")
async def memory_read_held_data(dut):
    await _check_memory_read_timing(dut, invalid_data=None)


@cocotb.test(timeout_time=10, timeout_unit="us")
async def memory_read_valid_pulse(dut):
    await _check_memory_read_timing(dut, invalid_data=0xDEADBEEF)


@cocotb.test(timeout_time=1, timeout_unit="ms")
async def memory_write_scoreboard(dut):
    """Readback must detect omitted/corrupted writes without changing expectations."""
    _, model, master = await _setup_stress(dut, SEED, AxiLiteMaster)
    ops = [
        op
        for op in model.write_ops
        if op["kind"] == "mem"
        and op["mem"]["is_sw_readable"]
        and op["idx"] in (0, op["mem"]["mementries"] - 1)
    ]
    assert ops
    assert await _check_readback(dut, master, model) == 0

    for op in ops:
        for wstrb in (STRB_MASK, 0x5, 0xA, 0):
            previous, _ = model.expected_read(op)
            data = previous ^ DATA_MASK
            model.write(op, data, wstrb, dut)
            expected = model.expected_read(op)
            assert (expected[0] != previous) == bool(wstrb)

            # No AXI write: an expected update must not reach physical RAM.
            assert await _check_readback(dut, master, model) == int(bool(wstrb))
            if wstrb:
                byte = (wstrb & -wstrb).bit_length() - 1
                corrupted = data ^ (1 << (8 * byte))
                assert await master.write(op["addr"], corrupted, wstrb) == 0
                assert model.expected_read(op) == expected
                assert await _check_readback(dut, master, model) == 1

            assert await master.write(op["addr"], data, wstrb) == 0
            assert model.expected_read(op) == expected
            assert await _check_readback(dut, master, model) == 0


@cocotb.test(timeout_time=1, timeout_unit="ms")
async def stress_random_axi(dut):
    """Random read/write traffic with randomized AXI handshaking + checker."""
    top, model, master = await _setup_stress(dut, SEED, AxiLiteMaster)

    count = int(os.environ.get("STRESS_COUNT", "200"))
    errors = 0

    for i in range(count):
        do_write = bool(model.write_ops) and (
            not model.read_ops or random.random() < 0.5
        )
        if do_write:
            op = random.choice(model.write_ops)
            data = random.getrandbits(DATA_WIDTH)
            wstrb = _random_wstrb()
            model.write(op, data, wstrb, dut)
            bresp = await master.write(op["addr"], data, wstrb)
            if bresp != 0:
                errors += 1
                dut._log.error(
                    f"[{i}] write addr=0x{op['addr']:02x} wstrb=0x{wstrb:x} "
                    f"got bresp={bresp}, expected 0"
                )
        else:
            op = random.choice(model.read_ops)
            rdata, rresp = await master.read(op["addr"])
            expected, mask = model.expected_read(op)
            if (rdata & mask) != expected or rresp != 0:
                errors += 1
                dut._log.error(
                    f"[{i}] read  addr=0x{op['addr']:02x} data=0x{rdata:08x} "
                    f"expected=0x{expected:08x} mask=0x{mask:08x} resp={rresp}"
                )

    assert errors == 0, f"{errors}/{count} mismatches"
    dut._log.info(f"{top} stress passed: {count} transactions, 0 mismatches")


@cocotb.test(timeout_time=2, timeout_unit="ms")
async def stress_write_overlap(dut):
    top, model, master = await _setup_stress(dut, SEED_B, PipelinedWriteMaster)

    count = int(os.environ.get("STRESS_B_COUNT", "64"))
    writes = []
    for _ in range(count):
        op = random.choice(model.write_ops)
        writes.append((op, random.getrandbits(DATA_WIDTH), _random_wstrb()))

    dut._log.info(f"issuing {count} {top} overlapped writes with B backpressure")

    drain_task = cocotb.start_soon(master.b_drain(count))
    for op, data, wstrb in writes:
        model.write(op, data, wstrb, dut)
        await master.issue_write(op["addr"], data, wstrb)
    await drain_task

    errors = master.b_errors
    if master.b_count != count:
        errors += 1
        dut._log.error(f"B count mismatch: received {master.b_count}, expected {count}")

    errors += await _check_readback(dut, master, model)

    assert errors == 0, (
        f"{errors} errors (b_errors={master.b_errors}, b_count={master.b_count})"
    )
    dut._log.info(
        f"{top} write-overlap stress passed: {count} writes, "
        f"{master.b_count} B responses, 0 errors"
    )


async def _initialize_read_overlap(dut, model):
    """Seed software-owned registers and read-only hardware inputs independently."""
    initializer = AxiLiteMaster(dut)
    for number, op in enumerate(op for op in model.write_ops if op["kind"] == "reg"):
        value = (0x89ABCDEF ^ (number * 0x10204081)) & DATA_MASK
        assert await initializer.write(op["addr"], value, STRB_MASK) == 0
        model.write(op, value, STRB_MASK, dut)

    for number, field in enumerate(model.hw_fields):
        if field["is_sw_readable"] and not field["is_sw_writable"]:
            value = (0x76543210 ^ (number * 0x01020408)) & DATA_MASK
            reg = model.regs[field["address"]]
            reg["value"] = (reg["value"] & ~field["mask"]) | (
                (value << field["low"]) & field["mask"]
            )
    model.drive_hw_inputs(dut)

    # RAM (including read-only RAM) was seeded before the physical models
    # copied it in _setup_stress. Reject weak fixtures before issuing traffic.
    expected = [(*model.expected_read(op), op["addr"]) for op in model.read_ops]
    for data, mask, addr in expected:
        assert data != 0, f"read-overlap addr=0x{addr:x} was not initialized"
        for other_data, _, other_addr in expected:
            if other_addr != addr:
                assert (other_data & mask) != data, (
                    f"read-overlap addresses 0x{addr:x} and 0x{other_addr:x} "
                    "have indistinguishable data"
                )


@cocotb.test(timeout_time=2, timeout_unit="ms")
async def stress_read_overlap(dut):
    top, model, master = await _setup_stress(dut, SEED_R, PipelinedReadMaster)
    await _initialize_read_overlap(dut, model)

    count = int(os.environ.get("STRESS_R_COUNT", "64"))
    # Cover every location at least once, then add randomized repeated reads.
    reads = list(model.read_ops)
    random.shuffle(reads)
    reads += [random.choice(model.read_ops) for _ in range(max(0, count - len(reads)))]
    count = len(reads)
    expected = []
    for op in reads:
        data, mask = model.expected_read(op)
        expected.append((data, mask, op["addr"]))

    dut._log.info(f"issuing {count} {top} overlapped reads with R backpressure")

    drain_task = cocotb.start_soon(master.r_drain(expected, count))
    for op in reads:
        await master.issue_read(op["addr"])
    await drain_task

    assert master.r_errors == 0, (
        f"{master.r_errors} errors (r_count={master.r_count}, expected={count})"
    )
    dut._log.info(f"{top} read-overlap stress passed: {count} reads, 0 errors")


@cocotb.test(timeout_time=2, timeout_unit="ms")
async def read_overlap_scoreboard(dut):
    """Correct counts/statuses must not hide data returned in the wrong order."""
    _, model, master = await _setup_stress(dut, SEED_R, PipelinedReadMaster)
    await _initialize_read_overlap(dut, model)
    assert len(model.read_ops) >= 2
    reads = [model.read_ops[0], model.read_ops[-1]]
    expected = [(*model.expected_read(op), op["addr"]) for op in reads]
    drain_task = cocotb.start_soon(master.r_drain(expected, len(reads)))
    # Deliberately submit reversed addresses while retaining original expectations.
    for op in reversed(reads):
        await master.issue_read(op["addr"])
    await drain_task
    assert master.r_count == 2
    assert master.r_errors == 2, "read checker accepted swapped address data"


@cocotb.test(timeout_time=3, timeout_unit="ms")
async def stress_mixed_overlap(dut):
    random.seed(SEED_MIXED)
    top = _stress_top(dut)
    model = RdlStressModel(top)
    cocotb.start_soon(Clock(dut.s_axi_aclk, 10, units="ns").start())
    _start_memory_models(dut, model)
    dut.s_axi_aresetn.value = 0
    write_master = PipelinedWriteMaster(dut)
    read_master = PipelinedReadMaster(dut)
    model.drive_hw_inputs(dut)
    for _ in range(10):
        await RisingEdge(dut.s_axi_aclk)
    dut.s_axi_aresetn.value = 1
    await RisingEdge(dut.s_axi_aclk)
    await RisingEdge(dut.s_axi_aclk)
    model.drive_hw_inputs(dut)

    addrs = sorted(
        {op["addr"] for op in model.read_ops} & {op["addr"] for op in model.write_ops}
    )
    write_addrs = set(addrs[::2])
    if not write_addrs or write_addrs == set(addrs):
        write_addrs = set(addrs[:1])
    write_ops = [op for op in model.write_ops if op["addr"] in write_addrs]
    read_ops = [op for op in model.read_ops if op["addr"] not in write_addrs]
    if not read_ops:
        read_ops = model.read_ops

    write_count = int(os.environ.get("STRESS_MIXED_W_COUNT", "48"))
    read_count = int(os.environ.get("STRESS_MIXED_R_COUNT", "48"))
    writes = [
        (random.choice(write_ops), random.getrandbits(DATA_WIDTH), _random_wstrb())
        for _ in range(write_count)
    ]
    reads = [random.choice(read_ops) for _ in range(read_count)]
    expected_reads = []
    for op in reads:
        data, mask = model.expected_read(op)
        expected_reads.append((data, mask, op["addr"]))

    dut._log.info(
        f"issuing {top} mixed overlap: {write_count} writes, {read_count} reads"
    )

    b_drain_task = cocotb.start_soon(write_master.b_drain(write_count))
    r_drain_task = cocotb.start_soon(read_master.r_drain(expected_reads, read_count))

    async def issue_writes():
        for op, data, wstrb in writes:
            model.write(op, data, wstrb, dut)
            await write_master.issue_write_aw_first(op["addr"], data, wstrb)

    async def issue_reads():
        for op in reads:
            await read_master.issue_read(op["addr"])

    write_task = cocotb.start_soon(issue_writes())
    read_task = cocotb.start_soon(issue_reads())
    try:
        await with_timeout(write_task, 100, "us")
        await with_timeout(read_task, 100, "us")
        await with_timeout(b_drain_task, 100, "us")
        await with_timeout(r_drain_task, 100, "us")
    except SimTimeoutError:
        dut._log.error(
            "mixed overlap stalled: "
            f"writes issued={write_master.write_count}/{write_count}, "
            f"B received={write_master.b_count}/{write_count}, "
            f"reads issued={read_master.read_count}/{read_count}, "
            f"R received={read_master.r_count}/{read_count}, "
            f"AW valid/ready={int(dut.s_axi_awvalid.value)}/{int(dut.s_axi_awready.value)}, "
            f"W valid/ready={int(dut.s_axi_wvalid.value)}/{int(dut.s_axi_wready.value)}, "
            f"B valid/ready={int(dut.s_axi_bvalid.value)}/{int(dut.s_axi_bready.value)}, "
            f"AR valid/ready={int(dut.s_axi_arvalid.value)}/{int(dut.s_axi_arready.value)}, "
            f"R valid/ready={int(dut.s_axi_rvalid.value)}/{int(dut.s_axi_rready.value)}"
        )
        raise

    errors = write_master.b_errors + read_master.r_errors
    if write_master.b_count != write_count:
        errors += 1
        dut._log.error(
            f"B count mismatch: received {write_master.b_count}, expected {write_count}"
        )
    if read_master.r_count != read_count:
        errors += 1
        dut._log.error(
            f"R count mismatch: received {read_master.r_count}, expected {read_count}"
        )

    errors += await _check_readback(dut, write_master, model)

    assert errors == 0, (
        f"{errors} errors (b_errors={write_master.b_errors}, "
        f"r_errors={read_master.r_errors})"
    )
    dut._log.info(
        f"{top} mixed-overlap stress passed: {write_count} writes, "
        f"{read_count} reads, 0 errors"
    )


RAM_DIRECTIONS = (("r", "rd", "r"), ("w", "wr", "b"))


def _monitor_widths(mems, address_width):
    """Export checked internals through wrapper ports, even under Verilator."""
    widths = {
        name: 1
        for name in (
            "ar_pop",
            "wr_pop",
            "b_credit",
            "r_credit",
            "local_rd_ack",
            "local_wr_ack",
            "local_rd_err",
            "local_wr_err",
            "b_fifo_idx",
            "r_fifo_idx",
        )
    }
    for _, kind, _ in RAM_DIRECTIONS:
        prefix = f"int_{kind}_"
        widths.update(
            {prefix + name: 1 for name in ("valid", "idle", "req", "en", "ack", "err")}
        )
        widths[prefix + "addr"] = address_width
        widths[prefix + "target"] = len(mems) + 1
        widths[prefix + "active_target"] = len(mems) + 1
    widths.update(
        {
            name: 2
            for name in [
                "b_outstanding",
                "r_outstanding",
                "b_wait_ack",
                "r_wait_ack",
                "b_fifo_count",
                "r_fifo_count",
                "b_err_fifo",
                "r_err_fifo",
                "ar_fifo_count",
                "aw_fifo_count",
                "w_fifo_count",
            ]
        }
    )
    widths.update(
        int_wr_data=DATA_WIDTH,
        int_wr_strb=STRB_WIDTH,
        int_rd_data=DATA_WIDTH,
        local_rd_data=DATA_WIDTH,
        r_data_fifo=2 * DATA_WIDTH,
    )
    for mem in mems:
        prefix = mem["name"] + "_"
        widths.update(
            {
                prefix + name: 1
                for name in [
                    "rd_req",
                    "wr_req",
                    "rd_grant",
                    "wr_grant",
                    "read_priority",
                    "tag_empty",
                    "tag_bypass",
                    "tag_push",
                    "tag_pop",
                    "response",
                    "response_we",
                    "rd_done",
                    "wr_done",
                    "rd_ack",
                    "wr_ack",
                ]
            }
        )
        widths.update(
            {
                prefix + "tag_fifo": 4,
                prefix + "tag_fifo_idx": 2,
                prefix + "tag_fifo_count": 3,
                prefix + "rd_data": 32,
            }
        )
    return widths


class RamContractBench:
    """Validate physical issue order against independently submitted AXI contents."""

    def __init__(
        self, dut, *, latency=(1, 6), combinational=False, constant_valid=False
    ):
        self.dut = dut
        self.constant_valid = constant_valid
        self.reference = RdlStressModel(_stress_top(dut))
        self.mems = self.reference.mem_specs
        assert self.mems, "directed RAM coverage requires memories"
        self.widths = _monitor_widths(self.mems, len(dut.s_axi_araddr))
        self.memories = {}
        self.tasks = []
        if not combinational:
            for mem in self.mems:
                model = ExternalMemoryModel(
                    dut, mem, self.reference.mems[mem["name"]], latency=latency
                )
                self.memories[mem["name"]] = model
                self.tasks.append(cocotb.start_soon(model.run()))
        self.cover = Counter()
        self.transitions = {ch: set() for ch, _, _ in RAM_DIRECTIONS}
        self.tag_pairs = set()
        self.tag_transitions = set()
        self.latencies = set()
        self.last_tag = {}
        self.cycle = 0
        self.submitted = self.retired = self.aborted = 0
        self.bready = self.rready = False
        self._clear_queues()
        AxiLiteMaster(dut)
        dut.s_axi_aresetn.value = 0
        self.reference.drive_hw_inputs(dut)
        self.clock = cocotb.start_soon(Clock(dut.s_axi_aclk, 10, unit="ns").start())

    def _clear_queues(self):
        self.drive = {ch: deque() for ch in ("aw", "w", "ar")}
        self.requests = {ch: deque() for ch in ("aw", "w", "ar")}
        self.slots = dict.fromkeys(("r", "w"))
        self.active_target = dict.fromkeys(self.slots, 1)
        self.last_target = dict.fromkeys(self.slots)
        self.read_priority = {mem["name"]: True for mem in self.mems}
        self.expected = {ch: deque() for ch in ("r", "w")}
        self.responses = {ch: deque() for ch in ("r", "w")}
        self.inflight = {ch: deque() for ch in ("r", "w")}
        self.buffered = {ch: deque() for ch in ("r", "w")}
        self.tags = {mem["name"]: deque() for mem in self.mems}
        self.drained_tags = set()
        self.next_acks = {}
        self.stalled = {}
        self.last_response_cycle = {}

    def submit(self, write, addr, data=0, strb=STRB_MASK):
        tx = {
            "write": bool(write),
            "addr": addr,
            "data": data & DATA_MASK,
            "strb": strb & STRB_MASK,
            "accepted": set(),
            "issued": False,
        }
        ch = "w" if write else "r"
        self.expected[ch].append(tx)
        self.responses[ch].append(tx)
        for bus in ("aw", "w") if write else ("ar",):
            self.drive[bus].append(tx)
        self.submitted += 1
        return tx

    def _sample(self):
        storage = {
            "b_err_fifo": ("b_fifo_count", 1),
            "r_err_fifo": ("r_fifo_count", 1),
            "r_data_fifo": ("r_fifo_count", DATA_WIDTH),
        }
        storage.update(
            {
                m["name"] + "_tag_fifo": (m["name"] + "_tag_fifo_count", 1)
                for m in self.mems
            }
        )
        sample = {
            name: int(getattr(self.dut, "mon_" + name).value)
            for name in self.widths
            if name not in storage
        }
        # Ignore unoccupied FIFO bits, but fail on any X in an occupied entry.
        for name, (count, width) in storage.items():
            bits = sample[count] * width
            assert 0 <= bits <= self.widths[name], f"invalid FIFO occupancy: {count}"
            sample[name] = (
                int(str(getattr(self.dut, "mon_" + name).value)[-bits:], 2)
                if bits
                else 0
            )
        for suffix in [
            "awvalid",
            "awready",
            "wvalid",
            "wready",
            "arvalid",
            "arready",
            "bvalid",
            "bready",
            "rvalid",
            "rready",
        ]:
            sample["axi_" + suffix] = int(getattr(self.dut, "s_axi_" + suffix).value)
        for suffix in ("bresp", "rresp", "rdata"):
            sample["axi_" + suffix] = (
                int(getattr(self.dut, "s_axi_" + suffix).value)
                if sample["axi_" + suffix[0] + "valid"]
                else 0
            )
        for mem in self.mems:
            for suffix in ("en", "we", "addr", "din", "be", "valid", "dout"):
                name = mem["name"] + "_" + suffix
                sample[name] = int(getattr(self.dut, name).value)
        return sample

    async def step(self, *, reset=False):
        await FallingEdge(self.dut.s_axi_aclk)
        self.dut.s_axi_aresetn.value = int(not reset)
        for bus in ("aw", "w", "ar"):
            queue = self.drive[bus]
            getattr(self.dut, "s_axi_" + bus + "valid").value = int(
                bool(queue) and not reset
            )
            if queue and not reset:
                tx = queue[0]
                if bus == "w":
                    self.dut.s_axi_wdata.value = tx["data"]
                    self.dut.s_axi_wstrb.value = tx["strb"]
                else:
                    getattr(self.dut, "s_axi_" + bus + "addr").value = tx["addr"]
        self.dut.s_axi_bready.value = int(self.bready and not reset)
        self.dut.s_axi_rready.value = int(self.rready and not reset)
        # Sample before the edge to avoid races with RTL and RAM response updates.
        await Timer(1, unit="ns")
        sample = None if reset else self._sample()
        await RisingEdge(self.dut.s_axi_aclk)
        if sample is not None:
            self.cycle += 1
            self._check_edge(sample)
        await Timer(1, unit="ns")

    async def until(self, predicate, description, limit=300):
        for _ in range(limit):
            if predicate():
                return
            await self.step()
        raise AssertionError(
            f"timeout waiting for {description}; coverage={self.cover}"
        )

    async def issue(self, write, addr, data=0, strb=STRB_MASK):
        tx = self.submit(write, addr, data, strb)
        await self.until(lambda: tx["issued"], f"physical/local issue of {tx}")
        return tx

    async def reset(self):
        self.aborted += sum(map(len, self.responses.values()))
        self._clear_queues()
        self.last_tag.clear()
        # RAM storage survives reset, but registers and ALL pending work do not.
        fresh = RdlStressModel(_stress_top(self.dut))
        self.reference.regs = fresh.regs
        self.reference.drive_hw_inputs(self.dut)
        for _ in range(3):
            await self.step(reset=True)
        state = self._sample()
        for name in [
            "b_outstanding",
            "r_outstanding",
            "b_wait_ack",
            "r_wait_ack",
            "b_fifo_count",
            "r_fifo_count",
            "int_rd_valid",
            "int_wr_valid",
            "int_rd_ack",
            "int_wr_ack",
            "ar_fifo_count",
            "aw_fifo_count",
            "w_fifo_count",
            "local_rd_ack",
            "local_wr_ack",
            "local_rd_data",
            "axi_bvalid",
            "axi_rvalid",
        ]:
            assert state[name] == 0, f"reset did not clear {name}"
        for mem in self.mems:
            name = mem["name"]
            if self.constant_valid:
                assert state[name + "_valid"] == 1
            for suffix in ("tag_fifo_count", "rd_ack", "wr_ack", "rd_data"):
                assert state[name + "_" + suffix] == 0, (
                    f"reset did not clear {name}_{suffix}"
                )
            if name in self.memories:
                assert not self.memories[name].pending
        await self.step()

    async def drain(self):
        self.bready = self.rready = True
        for memory in self.memories.values():
            memory.hold = False
            memory.response_budget = None
        await self.until(
            lambda: not any(self.responses.values()), "all AXI completions"
        )
        # Detect late duplicate/unsolicited completions, not just missing ones.
        for _ in range(8):
            await self.step()
        assert not any(self.expected.values()) and not any(self.drive.values())
        assert not any(self.requests.values()) and not any(self.slots.values())
        assert not any(self.inflight.values()) and not any(self.buffered.values())
        assert not any(self.tags.values()) and not self.next_acks
        assert self.retired + self.aborted == self.submitted
        for name, memory in self.memories.items():
            assert not memory.pending
            assert memory.values == self.reference.mems[name]

    def _decode(self, tx):
        addr, write = tx["addr"], tx["write"]
        for i, mem in enumerate(self.mems):
            if mem["address"] <= addr < mem["address"] + 4 * mem["mementries"]:
                permitted = mem["is_sw_writable" if write else "is_sw_readable"]
                physical = permitted and (not write or tx["strb"] != 0)
                return (
                    (1 << (i + 1)) if physical else 1,
                    mem,
                    (addr - mem["address"]) // 4,
                    not permitted,
                )
        reg = self.reference.regs.get(addr)
        permitted = reg and reg["write_mask" if write else "read_mask"]
        return 1, None, None, not permitted

    def _check_issue_paths(self, s):
        requested = {}
        credit = {}
        for ch, kind, bus in RAM_DIRECTIONS:
            prefix = f"int_{kind}_"
            tx = self.slots[ch]
            wait = self.inflight[ch]
            active = self.active_target[ch]
            assert s[prefix + "valid"] == (tx is not None)
            assert s[prefix + "idle"] == (not wait)
            assert s[prefix + "active_target"] == active
            assert all(item["target"] == active for item in wait)

            retiring = s[f"axi_{bus}valid"] and s[f"axi_{bus}ready"]
            credit[ch] = len(wait) + len(self.buffered[ch]) < 2 or bool(retiring)
            assert s[bus + "_credit"] == credit[ch]
            if tx is not None:
                target, _, _, _ = self._decode(tx)
                assert s[prefix + "addr"] == tx["addr"]
                assert s[prefix + "target"] == target
                if ch == "w":
                    assert (s["int_wr_data"], s["int_wr_strb"]) == (
                        tx["data"],
                        tx["strb"],
                    )
                if credit[ch] and (not wait or target == active):
                    requested[ch] = target
            assert s[prefix + "req"] == (ch in requested)

        issuing = {ch for ch, target in requested.items() if target == 1}
        for i, mem in enumerate(self.mems):
            name = mem["name"]
            target = 1 << (i + 1)
            read = requested.get("r") == target
            write = requested.get("w") == target
            priority = self.read_priority[name]
            grants = {
                "r": read and (not write or priority),
                "w": write and (not read or not priority),
            }
            assert s[name + "_read_priority"] == priority, name
            assert s[name + "_rd_req"] == read and s[name + "_wr_req"] == write, name
            for ch, kind, _ in RAM_DIRECTIONS:
                assert s[f"{name}_{kind}_grant"] == grants[ch], (name, kind)
                if grants[ch]:
                    issuing.add(ch)
                    if read and write:
                        self.cover[f"contended_{kind}"] += 1
                    self.read_priority[name] = ch == "w"
            assert s[name + "_en"] == any(grants.values()), name
            assert s[name + "_we"] == grants["w"], name

        for ch, kind, _ in RAM_DIRECTIONS:
            assert s[f"int_{kind}_en"] == (ch in issuing), kind
        self.cover["parallel_issue"] += len(issuing) == 2

        queued = {
            "r": bool(self.requests["ar"]),
            "w": bool(self.requests["aw"] and self.requests["w"]),
        }
        pops = {
            ch
            for ch in self.slots
            if queued[ch] and credit[ch] and (self.slots[ch] is None or ch in issuing)
        }
        assert s["ar_pop"] == ("r" in pops)
        assert s["wr_pop"] == ("w" in pops)
        self.cover["parallel_pop"] += len(pops) == 2
        return issuing, pops

    def _check_edge(self, s):
        for ch, _, prefix in RAM_DIRECTIONS:
            wait, pending = len(self.inflight[ch]), len(self.buffered[ch])
            assert s[prefix + "_wait_ack"] == wait
            assert s[prefix + "_fifo_count"] == pending
            assert s[prefix + "_fifo_idx"] == ((pending - 1) & 1)
            assert s[prefix + "_outstanding"] == wait + pending <= 2
            assert s["axi_" + prefix + "valid"] == bool(pending)
            newest_first = list(reversed(self.buffered[ch]))
            assert s[prefix + "_err_fifo"] == sum(
                (tx["resp"] != 0) << slot for slot, tx in enumerate(newest_first)
            )
            if ch == "r":
                assert s["r_data_fifo"] == sum(
                    tx["result"] << (slot * DATA_WIDTH)
                    for slot, tx in enumerate(newest_first)
                )

        for bus, queue in self.requests.items():
            assert s[bus + "_fifo_count"] == len(queue) <= 2
            assert s["axi_" + bus + "ready"] == (len(queue) < 2)

        issuing, pops = self._check_issue_paths(s)

        # Each direction may ACK independently, but its source and order are exact.
        sources = ["local"] + [m["name"] for m in self.mems]
        for ch, kind, _ in RAM_DIRECTIONS:
            active = [name for name in sources if s[name + "_" + kind + "_ack"]]
            expected_sources = [
                name for name, channel in self.next_acks if channel == ch
            ]
            assert len(active) <= 1 and active == expected_sources, (
                active,
                expected_sources,
            )
            assert s["int_" + kind + "_ack"] == bool(active)
            if active:
                tx = self.next_acks[(active[0], ch)]
                assert self.inflight[ch] and self.inflight[ch][0] is tx, (
                    "completion reordered/duplicated"
                )
                assert s["int_" + kind + "_err"] == (tx["resp"] != 0)
                if ch == "r":
                    assert s[active[0] + "_rd_data"] == tx["result"]
                    assert s["int_rd_data"] == tx["result"], (
                        "ACK/data misalignment or unmasked source"
                    )
        self.cover["parallel_ack"] += len(self.next_acks) == 2

        # Capture replacements before accepting this edge's new AXI handshakes.
        replacements = {}
        if "r" in pops:
            replacements["r"] = self.requests["ar"].popleft()
        if "w" in pops:
            replacements["w"] = self.requests["aw"].popleft()
            assert replacements["w"] is self.requests["w"].popleft()
        for bus, queue in self.drive.items():
            if s["axi_" + bus + "valid"] and s["axi_" + bus + "ready"]:
                tx = queue.popleft()
                tx["accepted"].add(bus)
                self.requests[bus].append(tx)
        for ch, bus in (("r", "r"), ("w", "b")):
            valid, ready = s["axi_" + bus + "valid"], s["axi_" + bus + "ready"]
            payload = (
                (s["axi_rdata"], s["axi_rresp"]) if ch == "r" else (s["axi_bresp"],)
            )
            if bus in self.stalled:
                assert valid and payload == self.stalled[bus], (
                    f"{bus.upper()} payload changed under backpressure"
                )
                self.cover["stable_" + bus] += 1
            self.stalled.pop(bus, None)
            if valid:
                assert self.buffered[ch], "unsolicited AXI response"
                tx = self.buffered[ch][0]
                assert self.responses[ch][0] is tx, "AXI per-channel order violated"
                expected = (tx["result"], tx["resp"]) if ch == "r" else (tx["resp"],)
                assert payload == expected, f"{bus}: {payload} != {expected}; tx={tx}"
                pushed = next(
                    (
                        item
                        for (_, channel), item in self.next_acks.items()
                        if channel == ch
                    ),
                    None,
                )
                if pushed is not None:
                    assert len(self.buffered[ch]) == 1, "response push without credit"
                    event = bus + ("_push_pop_one" if ready else "_push_stalled")
                    self.cover[event] += 1
                    self.cover[event + "_mixed"] += tx["resp"] != pushed["resp"]
                    if ch == "r":
                        self.cover[event + "_distinct"] += (
                            tx["result"] != pushed["result"]
                        )
                if ready:
                    self.buffered[ch].popleft()
                    self.responses[ch].popleft()
                    self.retired += 1
                else:
                    self.stalled[bus] = payload

        for (source, ch), tx in self.next_acks.items():
            self.inflight[ch].popleft()
            self.buffered[ch].append(tx)
            if source != "local" and not self.tags[source]:
                parked = self.slots[ch]
                if parked is not None and self._decode(parked)[0] != tx["target"]:
                    assert ch not in issuing, "lock released before ACK capture"
                    self.cover["empty_ack_blocked"] += 1

        issued, next_acks = self._record_issues(s, issuing)
        for ch in self.slots:
            if ch in issuing or ch in replacements:
                self.slots[ch] = replacements.get(ch)
        self._check_memory_responses(s, issued, next_acks)

    def _record_issues(self, s, issuing):
        issued = {}
        next_acks = {}
        # A CSR read and write on the same edge observe the pre-write value.
        for ch, kind, _ in RAM_DIRECTIONS:
            if ch not in issuing:
                continue
            tx = self.slots[ch]
            assert self.expected[ch].popleft() is tx, "internal issue reordered"
            assert tx["accepted"] == ({"aw", "w"} if ch == "w" else {"ar"})
            target, mem, index, error = self._decode(tx)
            if s[f"int_{kind}_idle"]:
                self.active_target[ch] = target
            last = self.last_target[ch]
            if last is not None and target != last:
                self.transitions[ch].add((last, target))
            self.last_target[ch] = target
            tx.update(
                target=target,
                resp=2 if error else 0,
                result=0,
                issued=True,
                cycle=self.cycle,
            )
            if target != 1:
                name = mem["name"]
                assert s[name + "_addr"] == index, name
                tx["snapshot"] = self.reference.mems[name][index]
                if ch == "w":
                    assert s[name + "_din"] == tx["data"] & ((1 << mem["width"]) - 1)
                    assert s[name + "_be"] == tx["strb"]
                    mask = _wstrb_to_mask(tx["strb"], mem["width"])
                    self.reference.mems[name][index] = (tx["snapshot"] & ~mask) | (
                        tx["data"] & mask
                    )
                else:
                    tx["result"] = tx["snapshot"]
                assert name not in issued, "two issues on one physical port"
                issued[name] = tx
                if name in self.last_tag:
                    self.tag_pairs.add((self.last_tag[name], tx["write"]))
                self.last_tag[name] = tx["write"]
                self.cover["physical"] += 1
            else:
                if not error and mem is None:
                    reg = self.reference.regs[tx["addr"]]
                    if ch == "w":
                        mask = reg["write_mask"] & _wstrb_to_mask(tx["strb"])
                        reg["value"] = (reg["value"] & ~mask) | (tx["data"] & mask)
                    else:
                        tx["result"] = reg["value"] & reg["read_mask"]
                next_acks[("local", ch)] = tx
                self.cover["local_error" if error else "local_okay"] += 1
            self.inflight[ch].append(tx)
        return issued, next_acks

    def _check_memory_responses(self, s, issued, next_acks):
        for mem in self.mems:
            name = mem["name"]
            queue = self.tags[name]
            old_count = len(queue)
            assert s[name + "_tag_fifo_count"] == old_count <= 4
            assert s[name + "_tag_empty"] == (old_count == 0)
            assert s[name + "_tag_fifo_idx"] == ((old_count - 1) & 3)
            assert s[name + "_tag_fifo"] == sum(
                tx["write"] << slot for slot, tx in enumerate(reversed(queue))
            )
            req, valid = s[name + "_en"], s[name + "_valid"]
            if self.constant_valid:
                assert valid, f"RAM valid is not tied high on {name}"
            bypass = not old_count and req and valid
            push, pop = req and not bypass, bool(old_count) and valid
            response = valid and (old_count or req)
            for suffix, expected in (
                ("tag_bypass", bypass),
                ("tag_push", push),
                ("tag_pop", pop),
                ("response", bool(response)),
            ):
                assert s[name + "_" + suffix] == bool(expected), (name, suffix)
            if req:
                queue.append(issued[name])
            if valid and not response:
                assert self.constant_valid, f"unsolicited RAM response on {name}"
                self.cover["idle_valid"] += 1
            if response:
                tx = queue.popleft()
                ch = "w" if tx["write"] else "r"
                assert s[name + "_response_we"] == tx["write"]
                assert s[name + "_rd_done"] == (not tx["write"])
                assert s[name + "_wr_done"] == tx["write"]
                assert s[name + "_dout"] == tx["snapshot"], (
                    "RAM did not return request-edge snapshot"
                )
                next_acks[(name, ch)] = tx
                self.latencies.add(self.cycle - tx["cycle"])
                self.cover["raw_responses"] += 1
                if self.last_response_cycle.get(name) == self.cycle - 1:
                    self.cover["consecutive_responses"] += 1
                self.last_response_cycle[name] = self.cycle
            else:
                assert not s[name + "_rd_done"] and not s[name + "_wr_done"]
                assert s[name + "_dout"] == 0xDEADBEEF & ((1 << mem["width"]) - 1)
            assert len(queue) <= 4
            self.cover["max_tags"] = max(self.cover["max_tags"], len(queue))
            self.cover["bypass"] += bool(bypass)
            self.cover["enqueue_empty"] += bool(push and not old_count)
            self.cover["push_pop"] += bool(push and pop)
            if push and pop and tx["write"] != issued[name]["write"]:
                self.cover["push_pop_different_tag"] += 1
            self.tag_transitions.add((old_count, len(queue)))
            if push and not old_count and name in self.drained_tags:
                self.cover["tag_reuse"] += 1
            if pop and not queue:
                self.cover["tag_drain"] += 1
                self.drained_tags.add(name)
        self.next_acks = next_acks


def _rw_memory(bench):
    return next(m for m in bench.mems if m["is_sw_readable"] and m["is_sw_writable"])


def _unmapped_address(bench):
    for address in range(0, 1 << len(bench.dut.s_axi_araddr), 4):
        if address not in bench.reference.regs and all(
            not m["address"] <= address < m["address"] + 4 * m["mementries"]
            for m in bench.mems
        ):
            return address
    raise AssertionError("sample needs an unmapped address for error coverage")


@cocotb.test(timeout_time=100, timeout_unit="us")
async def ram_tag_fifo_delayed(dut):
    bench = RamContractBench(dut)
    await bench.reset()
    mem = _rw_memory(bench)
    memory = bench.memories[mem["name"]]
    addr = mem["address"]
    for batch, sequence in enumerate(
        (
            (False, True, False, True),
            (False, False, True, True),
            (True, True, False, False),
        )
    ):
        memory.hold = True
        bench.bready = bench.rready = False
        raw_before = bench.cover["raw_responses"]
        for index, write in enumerate(sequence):
            await bench.issue(
                write,
                addr,
                0xA1B2C3D4 ^ (batch * 0x11111111 + index),
                (0x5, 0xA, 0x3, 0xC)[index],
            )
        assert len(bench.tags[mem["name"]]) == 4
        assert bench.cover["raw_responses"] == raw_before, (
            "not four requests before first response"
        )
        bench.cover["four_before_response"] += 1
        # Fill AXI response slots and check payload stability before draining.
        if batch == 0:
            memory.hold = False
            memory.response_budget = 1
            bench.bready = bench.rready = True
            retired = bench.retired
            await bench.until(
                lambda retired=retired: bench.retired == retired + 1,
                "first read retirement",
            )
            replacement = bench.submit(False, addr)
            await bench.until(
                lambda replacement=replacement: replacement["accepted"] == {"ar"},
                "replacement read acceptance",
            )
            # Release the old W response one edge before the new R physically issues.
            memory.response_budget = 1
            await bench.until(
                lambda replacement=replacement: replacement["issued"],
                "simultaneous old-W pop/new-R push",
            )
            assert bench.cover["push_pop_different_tag"], (
                "simultaneous push/pop was not exercised"
            )
        bench.bready = bench.rready = False
        memory.hold = False
        memory.response_budget = None
        await bench.until(
            lambda: not any(bench.inflight.values()), "registered ACK capture"
        )
        for _ in range(5):
            await bench.step()
        await bench.drain()
    assert bench.cover["four_before_response"] == 3 and bench.cover["max_tags"] == 4
    assert bench.tag_pairs == {
        (False, False),
        (False, True),
        (True, False),
        (True, True),
    }
    for coverage in (
        "enqueue_empty",
        "push_pop",
        "tag_drain",
        "tag_reuse",
        "stable_b",
        "stable_r",
        "consecutive_responses",
    ):
        assert bench.cover[coverage], f"missing coverage: {coverage}"
    assert {
        (0, 1),
        (1, 2),
        (2, 3),
        (3, 4),
        (4, 3),
        (3, 2),
        (2, 1),
        (1, 0),
    } <= bench.tag_transitions
    assert len(bench.latencies) > 1 and max(bench.latencies) > 6


@cocotb.test(timeout_time=100, timeout_unit="us")
async def ram_long_latency(dut):
    bench = RamContractBench(dut, latency=(1, 1))
    await bench.reset()
    bench.bready = bench.rready = True
    mem = _rw_memory(bench)
    name, addr = mem["name"], mem["address"]
    bench.memories[name].hold = True

    issued = [
        await bench.issue(False, addr),
        await bench.issue(True, addr, 0x12345678),
        await bench.issue(False, addr),
        await bench.issue(True, addr + 4, 0x89ABCDEF),
    ]
    pending_read = bench.submit(False, addr + 4)
    pending_write = bench.submit(True, addr, 0xFEDCBA98, 0xA)
    await bench.until(
        lambda: pending_read["accepted"] == {"ar"}
        and pending_write["accepted"] == {"aw", "w"},
        "AXI to accept requests while RAM credits are exhausted",
    )

    hold_cycles = 64
    for _ in range(hold_cycles):
        await bench.step()
    assert list(bench.tags[name]) == issued
    assert bench.cover["raw_responses"] == bench.retired == 0
    assert not pending_read["issued"] and not pending_write["issued"]

    await bench.drain()
    assert bench.retired == 6 and max(bench.latencies) >= hold_cycles
    assert pending_read["issued"] and pending_write["issued"]
    assert pending_read["result"] == 0x89ABCDEF


async def _delayed_switch(bench, source, operation):
    write = operation[0]
    ch, other = ("w", "r") if write else ("r", "w")
    memory = bench.memories[source["name"]]
    memory.hold = True
    bench.bready = bench.rready = False
    first = await bench.issue(write, source["address"], 0xD7C6B5A4, 0x6)
    parked = bench.submit(*operation)
    await bench.until(lambda: bench.slots[ch] is parked, "parked cross-target request")

    # The other direction may issue and complete while this target stays locked.
    independent = bench.submit(not write, _unmapped_address(bench))
    await bench.until(
        lambda: independent in bench.buffered[other], "opposite ACK capture"
    )
    assert list(bench.inflight[ch]) == [first] and not parked["issued"], (
        "same-direction target switch overtook delayed RAM"
    )
    before = bench.cover["empty_ack_blocked"]
    memory.hold = False
    await bench.until(lambda: parked["issued"], "target switch with buffered response")
    assert bench.cover["empty_ack_blocked"] == before + 1, (
        "missed tag-empty/ACK-pending boundary"
    )
    assert bench.buffered[ch][0] is first, "target switch required AXI response drain"
    for _ in range(12):
        await bench.step()
    await bench.drain()


@cocotb.test(timeout_time=200, timeout_unit="us")
async def ram_block_switching(dut):
    bench = RamContractBench(dut)
    await bench.reset()
    source = _rw_memory(bench)
    # Check target changes and data masking between distinct RAMs and LOCAL.
    if bench.reference.regs:
        local = next(
            addr
            for addr, reg in bench.reference.regs.items()
            if reg["read_mask"] and reg["write_mask"]
        )
        await bench.issue(True, local, 0xCAFEBABE)
        await bench.drain()
        await _delayed_switch(bench, source, (False, local))
        await _delayed_switch(bench, source, (True, local, 0x12345678, 0x9))
        await bench.issue(False, local)
        await bench.issue(False, source["address"])
        await bench.drain()

    source_bit = 1 << (bench.mems.index(source) + 1)
    for write, ch, permission in (
        (False, "r", "is_sw_readable"),
        (True, "w", "is_sw_writable"),
    ):
        for i, mem in enumerate(bench.mems):
            if mem is source or not mem[permission]:
                continue
            await _delayed_switch(bench, source, (write, mem["address"], 0x13579BDF))
            await _delayed_switch(
                bench, mem, (write, source["address"] + 4, 0x2468ACE0)
            )
            bit = 1 << (i + 1)
            assert {(source_bit, bit), (bit, source_bit)} <= bench.transitions[ch]
        if bench.reference.regs:
            assert {(1, source_bit), (source_bit, 1)} <= bench.transitions[ch]

    operations = [(True, source["address"], 0xFFFFFFFF, 0)]
    for mem in bench.mems:
        for write in (False, True):
            if not mem["is_sw_writable" if write else "is_sw_readable"]:
                operations.append((write, mem["address"], 0xFEDCBA98, STRB_MASK))
                if write:
                    operations.append((write, mem["address"], 0xFFFFFFFF, 0))
    hole = _unmapped_address(bench)
    operations += [(False, hole), (True, hole, 0x11223344, 0xF), (True, hole, 0, 0)]
    for operation in operations:
        await _delayed_switch(bench, source, operation)

    # A direction can leave a RAM after its own ACK, with opposite tags still queued.
    memory = bench.memories[source["name"]]
    for write in (False, True):
        ch = "w" if write else "r"
        memory.hold = True
        bench.bready = bench.rready = False
        first = await bench.issue(write, source["address"], 0xABCDEF01, 0x5)
        opposite = await bench.issue(not write, source["address"] + 4, 0x76543210)
        parked = bench.submit(write, hole)
        await bench.until(
            lambda ch=ch, parked=parked: bench.slots[ch] is parked,
            "target change to park behind RAM",
        )
        memory.hold = False
        memory.response_budget = 1
        await bench.until(
            lambda parked=parked: parked["issued"], "direction to leave nonempty RAM"
        )
        assert list(bench.tags[source["name"]]) == [opposite]
        assert list(bench.buffered[ch]) == [first]
        await bench.drain()

    for mem in bench.mems:
        if mem["is_sw_writable"]:
            await bench.issue(True, mem["address"], 0x87654321, 0xB)
        if mem["is_sw_readable"]:
            await bench.issue(False, mem["address"])
        await bench.drain()
    assert bench.cover["local_error"] and bench.cover["local_okay"]
    assert bench.cover["stable_b"] and bench.cover["stable_r"]


@cocotb.test(timeout_time=100, timeout_unit="us")
async def ram_split_ports(dut):
    bench = RamContractBench(dut, latency=(1, 1))
    await bench.reset()
    pairs = [
        (read, write)
        for read in bench.mems
        if read["is_sw_readable"]
        for write in bench.mems
        if write["is_sw_writable"] and write is not read
    ]
    assert pairs, "split-port coverage requires distinct read and write memories"
    for read, write in pairs:
        bench.bready = bench.rready = False
        before = bench.cover.copy()
        reads, writes = [], []
        for index in range(2):
            reads.append(bench.submit(False, read["address"] + 4 * index))
            writes.append(
                bench.submit(
                    True,
                    write["address"] + 4 * (1 - index),
                    0x01234567 ^ (index * DATA_MASK),
                    0x5 << index,
                )
            )
        await bench.until(
            lambda: all(len(queue) == 2 for queue in bench.buffered.values()),
            "both directions' stalled response FIFOs to fill",
        )
        assert reads[0]["cycle"] + 1 == reads[1]["cycle"]
        assert [tx["cycle"] for tx in reads] == [tx["cycle"] for tx in writes]
        for event in ("parallel_pop", "parallel_issue", "parallel_ack"):
            assert bench.cover[event] == before[event] + 2, event
        assert (
            list(bench.buffered["r"]) == reads and list(bench.buffered["w"]) == writes
        )
        await bench.drain()


@cocotb.test(timeout_time=100, timeout_unit="us")
async def ram_memory_round_robin(dut):
    bench = RamContractBench(dut)
    mem = _rw_memory(bench)
    memory = bench.memories[mem["name"]]
    addr = mem["address"]
    for priming, order in (
        ((), (False, True, False, True)),
        ((False,), (True, False)),
        ((False, True), (False, True)),
    ):
        await bench.reset()
        memory.hold = True
        bench.bready = bench.rready = False
        for write in priming:
            await bench.issue(write, addr, 0x09F8E7D6, 0x6)
        # Both slots arrive together; lone grants above also update the preference.
        txs = [
            bench.submit(write, addr, 0xA1B2C3D4 ^ index, 0x5 << (index % 2))
            for index, write in enumerate(order)
        ]
        await bench.until(
            lambda txs=txs: all(tx["issued"] for tx in txs), "contending issues"
        )
        start = txs[0]["cycle"]
        assert [tx["cycle"] for tx in txs] == list(range(start, start + len(txs)))
        assert list(bench.tags[mem["name"]])[-len(txs) :] == txs
        await bench.drain()
    assert bench.cover["contended_rd"] and bench.cover["contended_wr"]


@cocotb.test(timeout_time=100, timeout_unit="us")
async def ram_reset_outstanding(dut):
    bench = RamContractBench(dut)
    await bench.reset()
    mem = _rw_memory(bench)
    memory = bench.memories[mem["name"]]
    for ack_pending in (False, True):
        bench.bready = bench.rready = False
        memory.hold = True
        memory.response_budget = None
        hole = _unmapped_address(bench)
        for write in (False, True):
            await bench.issue(write, mem["address"], 0x1234ABCD, 0xA)
        # Leave both issue slots and all input FIFOs occupied when reset arrives.
        for write in (False, True):
            bench.submit(write, mem["address"] + 4, 0xABCDEF01, 0x3)
            bench.submit(write, hole)
            bench.submit(write, hole)
        await bench.until(
            lambda: all(len(queue) == 2 for queue in bench.inflight.values()),
            "four issued transactions before reset",
        )
        assert all(bench.slots.values()) and all(bench.requests.values())
        if ack_pending:
            memory.hold = False
            memory.response_budget = 1
            await bench.until(
                lambda: bool(bench.next_acks), "raw response before ACK capture"
            )
        assert any(bench.inflight.values()) and bench.tags[mem["name"]]
        await bench.reset()
        memory.hold = False
        memory.response_budget = None
        bench.bready = bench.rready = True
        for _ in range(12):
            await bench.step()
        # Reference retains already-applied writes but forgets aborted responses.
        for write in (False, True, False):
            await bench.issue(write, mem["address"], 0x76543210, 0x5)
        await bench.drain()
        bench.cover["reset_ack" if ack_pending else "reset_tags"] += 1
    assert bench.aborted == 16
    assert bench.cover["reset_ack"] and bench.cover["reset_tags"]


@cocotb.test(timeout_time=100, timeout_unit="us")
async def ram_credit_arbitration(dut):
    bench = RamContractBench(dut)
    await bench.reset()
    mem = _rw_memory(bench)
    memory = bench.memories[mem["name"]]
    for saturated_write in (False, True):
        memory.hold = True
        bench.bready = bench.rready = False
        ch = "w" if saturated_write else "r"
        addr = mem["address"]
        first = bench.submit(saturated_write, addr, 0x32107654, 0x3)
        second = bench.submit(saturated_write, addr + 4, 0xBA98FEDC, 0xC)
        parked = bench.submit(saturated_write, addr, 0x01234567)
        queued = bench.submit(saturated_write, addr + 4, 0x76543210)
        await bench.until(lambda second=second: second["issued"], "saturating issues")
        assert bench.slots[ch] is parked

        independent = (
            bench.submit(not saturated_write, addr, 0x89ABCDEF, 0x5),
            bench.submit(not saturated_write, addr + 4, 0xFEDCBA98, 0xA),
        )
        await bench.until(
            lambda independent=independent: all(tx["issued"] for tx in independent),
            "opposite-credit issues",
        )
        assert queued["accepted"] and not queued["issued"]
        assert bench.slots[ch] is parked and not parked["issued"]
        assert list(bench.inflight[ch]) == [first, second]
        assert len(bench.tags[mem["name"]]) == 4

        memory.hold = False
        memory.response_budget = 1
        await bench.until(lambda ch=ch: bool(bench.buffered[ch]), "first ACK capture")
        bench.bready, bench.rready = saturated_write, not saturated_write
        await bench.step()
        assert parked["issued"] and bench.slots[ch] is queued, (
            "same-edge retirement did not restore issue and refill credit"
        )
        await bench.drain()


@cocotb.test(timeout_time=100, timeout_unit="us")
async def ram_response_fifo(dut):
    bench = RamContractBench(dut, latency=(1, 1))
    await bench.reset()
    addr = _rw_memory(bench)["address"]
    hole = _unmapped_address(bench)

    async def capture(write, error, data=0x6B42D915):
        tx = await bench.issue(write, hole if error else addr, data)
        await bench.until(
            lambda: not bench.inflight["w" if write else "r"], "response FIFO capture"
        )
        return tx

    for write, bus in ((False, "r"), (True, "b")):
        ch = "w" if write else "r"
        # Reverse OKAY/SLVERR order to expose both data and error tap mistakes.
        for error_first in (False, True):
            for simultaneous in (False, True):
                bench.bready = bench.rready = False
                first = await capture(write, error_first)
                second = await bench.issue(
                    write, addr if error_first else hole, 0xA5C317E9
                )
                event = bus + ("_push_pop_one" if simultaneous else "_push_stalled")
                before = bench.cover[event + "_mixed"]
                if simultaneous:
                    # Align READY with ACK capture to exercise simultaneous push/pop.
                    await bench.until(
                        lambda ch=ch: any(key[1] == ch for key in bench.next_acks),
                        "second response ACK before capture",
                    )
                    assert len(bench.buffered[ch]) == 1
                    bench.bready = bench.rready = True
                    await bench.step()
                    bench.bready = bench.rready = False
                    assert list(bench.buffered[ch]) == [second]
                else:
                    await bench.until(
                        lambda ch=ch: len(bench.buffered[ch]) == 2,
                        "push into stalled response FIFO",
                    )
                assert bench.cover[event + "_mixed"] == before + 1
                if not write:
                    assert first["result"] != second["result"]
                for _ in range(4):
                    await bench.step()
                await bench.drain()

    for bus in ("b", "r"):
        for event in ("_push_stalled", "_push_pop_one"):
            assert bench.cover[bus + event + "_mixed"] == 2
            if bus == "r":
                assert bench.cover[bus + event + "_distinct"] == 2

    # Opposite errors and new data expose stale FIFO contents after reset/refill.
    for depth in (1, 2):
        bench.bready = bench.rready = False
        for write in (True, False):
            for error in (False, True)[:depth]:
                await capture(write, error, 0x12345678)
        assert all(len(queue) == depth for queue in bench.buffered.values())
        stale_data = bench.buffered["r"][0]["result"]
        await bench.reset()
        for _ in range(5):
            await bench.step()
        for write in (True, False):
            for error in (True, False):
                tx = await capture(write, error, 0xFEDCBA98 ^ depth)
                if not write and not error:
                    assert tx["result"] != stale_data
        assert all(len(queue) == 2 for queue in bench.buffered.values())
        for _ in range(4):
            await bench.step()
        await bench.drain()
    assert bench.aborted == 6
    assert bench.cover["stable_b"] and bench.cover["stable_r"]


async def _latency_contract(dut, *, combinational, constant_valid=False):
    bench = RamContractBench(
        dut, latency=(1, 1), combinational=combinational, constant_valid=constant_valid
    )
    await bench.reset()
    bench.bready = bench.rready = True
    mem = _rw_memory(bench)
    for batch in range(4):
        for index, write in enumerate((False, True, True, False)):
            bench.submit(
                write,
                mem["address"] + 4 * (index % 2),
                0x10293847 ^ (batch * 0x1234567 + index),
                (0xF, 0x5, 0xA, 0xF)[index],
            )
        await bench.drain()
    # Isolate each channel so arbitration cannot alternate the request types.
    for write in (False, True):
        for index in range(2):
            bench.submit(write, mem["address"] + index * 4, 0xABCDEF01 ^ index, 0xF)
        await bench.drain()
    for spec in bench.mems:
        for write in (False, True):
            await bench.issue(write, spec["address"], 0x7654ABCD, 0x3)
            await bench.drain()
    if combinational:
        # A RAM bypass and a local error can produce registered ACKs together.
        hole = _unmapped_address(bench)
        before = bench.cover["parallel_ack"]
        for write in (False, True):
            bench.submit(write, mem["address"], 0x7654BA98, 0xC)
            bench.submit(not write, hole)
            await bench.drain()
        assert bench.cover["parallel_ack"] == before + 2
    assert bench.latencies == ({0} if combinational else {1}), bench.latencies
    assert bench.tag_pairs == {
        (False, False),
        (False, True),
        (True, False),
        (True, True),
    }
    assert bench.cover["consecutive_responses"]
    if combinational:
        assert bench.cover["bypass"] == bench.cover["physical"] > 0
        assert bench.cover["max_tags"] == 0
    else:
        assert bench.cover["enqueue_empty"] and not bench.cover["bypass"]
        assert bench.cover["tag_drain"] and bench.cover["tag_reuse"]
        assert {(0, 1), (1, 0)} <= bench.tag_transitions
    if constant_valid:
        idle_before = bench.cover["idle_valid"]
        for write in (False, True):
            bench.bready = bench.rready = False
            channel = "w" if write else "r"
            for index in range(2):
                bench.submit(
                    write,
                    mem["address"] + 4 * index,
                    0xAA551234 ^ index,
                    0x5,
                )
            await bench.until(
                lambda channel=channel: len(bench.buffered[channel]) == 2,
                "two responses under AXI backpressure",
            )
            for _ in range(8):
                await bench.step()
            await bench.reset()
            await bench.drain()
        for index in range(mem["mementries"]):
            bench.submit(False, mem["address"] + 4 * index)
        await bench.drain()
        assert bench.cover["idle_valid"] > idle_before
        assert bench.cover["stable_r"] and bench.cover["stable_b"]


@cocotb.test(timeout_time=100, timeout_unit="us")
async def ram_csr_overlap(dut):
    bench = RamContractBench(dut, combinational=True)
    await bench.reset()
    csr = next(
        addr
        for addr, reg in bench.reference.regs.items()
        if reg["read_mask"] == reg["write_mask"] == DATA_MASK
    )
    ram = _rw_memory(bench)["address"]
    await bench.issue(True, csr, 0x12345678)
    await bench.issue(True, ram, 0x89ABCDEF)
    await bench.drain()

    for read_addr, write_addr, data, strb, expected in (
        (csr, ram, 0x76543210, 0x5, 0x12345678),
        (ram, csr, 0xFEDCBA98, 0xA, 0x8954CD10),
    ):
        before = bench.cover["parallel_ack"]
        read = bench.submit(False, read_addr)
        write = bench.submit(True, write_addr, data, strb)
        await bench.drain()
        assert read["cycle"] == write["cycle"]
        assert bench.cover["parallel_ack"] == before + 1
        assert (read["resp"], read["result"], write["resp"]) == (0, expected, 0)

    readback = await bench.issue(False, csr)
    await bench.drain()
    assert (readback["resp"], readback["result"]) == (0, 0xFE34BA78)


@cocotb.test(timeout_time=100, timeout_unit="us")
async def ram_latency_zero(dut):
    await _latency_contract(dut, combinational=True)


@cocotb.test(timeout_time=100, timeout_unit="us")
async def ram_latency_one(dut):
    await _latency_contract(dut, combinational=False)


@cocotb.test(timeout_time=100, timeout_unit="us")
async def ram_valid_tied_high(dut):
    await _latency_contract(dut, combinational=True, constant_valid=True)


async def _ram_throughput(dut, *, combinational, constant_valid=False):
    bench = RamContractBench(
        dut, latency=(1, 1), combinational=combinational, constant_valid=constant_valid
    )
    await bench.reset()
    bench.bready = bench.rready = True
    mem = _rw_memory(bench)
    for write in (False, True):
        channel = "w" if write else "r"
        buses = ("aw", "w") if write else ("ar",)
        retired_before = bench.retired
        for index in range(256):
            bench.submit(
                write,
                mem["address"] + 4 * (index % mem["mementries"]),
                0x10293847 ^ (index * 0x1234567),
                (STRB_MASK, 0x5, 0xA)[index % 3],
            )
        for _ in range(12):
            await bench.step()

        request_handshakes = {bus: [] for bus in buses}
        memory_accesses = []
        response_handshakes = []
        for _ in range(180):
            pending = {bus: len(bench.drive[bus]) for bus in buses}
            accesses_pending = len(bench.expected[channel])
            retired = bench.retired
            await bench.step()
            for bus in buses:
                request_handshakes[bus].append(pending[bus] - len(bench.drive[bus]))
                assert bench.drive[bus], "stimulus exhausted during measurement"
            memory_accesses.append(accesses_pending - len(bench.expected[channel]))
            response_handshakes.append(bench.retired - retired)

        dut._log.info(
            "%s throughput over %d steady-state cycles: requests=%s, memory=%d, responses=%d (%.2f%%)",
            "Write" if write else "Read",
            len(memory_accesses),
            {bus: sum(events) for bus, events in request_handshakes.items()},
            sum(memory_accesses),
            sum(response_handshakes),
            100 * sum(response_handshakes) / len(response_handshakes),
        )
        for label, events in (
            ("Memory accepts", memory_accesses),
            ("AXI response handshakes", response_handshakes),
        ):
            dut._log.info(
                "%s, first 18 cycles: %s", label, "".join(map(str, events[:18]))
            )

        if combinational:
            assert memory_accesses == response_handshakes == [1] * 180
            expected_count = 180
        else:
            patterns = ([1, 1, 0] * 60, [1, 0, 1] * 60, [0, 1, 1] * 60)
            assert memory_accesses in patterns, memory_accesses
            assert response_handshakes == memory_accesses, response_handshakes
            expected_count = 120
        assert all(
            sum(events) == expected_count for events in request_handshakes.values()
        )
        assert bench.latencies == ({0} if combinational else {1}), bench.latencies
        await bench.drain()
        assert bench.retired - retired_before == 256
    for index in range(mem["mementries"]):
        bench.submit(False, mem["address"] + 4 * index)
    await bench.drain()
    if constant_valid:
        assert bench.cover["idle_valid"] > 0


@cocotb.test(timeout_time=100, timeout_unit="us")
async def ram_throughput_one(dut):
    await _ram_throughput(dut, combinational=False)


@cocotb.test(timeout_time=100, timeout_unit="us")
async def ram_throughput_zero(dut):
    await _ram_throughput(dut, combinational=True)


@cocotb.test(timeout_time=100, timeout_unit="us")
async def ram_throughput_constant_valid(dut):
    await _ram_throughput(dut, combinational=True, constant_valid=True)


def _write_contract_wrapper(
    source, top, build_dir, *, combinational, constant_valid=False
):
    """Build a test-only wrapper; no generated DUT artifact is modified."""
    _, mems = _load_rdl_metadata(top)
    header = source.read_text().split(");", 1)[0]
    ports = re.findall(
        r"^\s*(input|output)\s+wire\s*(\[[^\]]+\])?\s*(\w+)", header, re.MULTILINE
    )
    assert ports, f"could not parse ports in {source}"
    address_width = next(
        int(width.strip("[]").split(":")[0]) + 1
        for _, width, name in ports
        if name == "s_axi_araddr"
    )
    monitors = _monitor_widths(mems, address_width)
    outputs = {mem["name"] + suffix for mem in mems for suffix in ("_valid", "_dout")}
    declarations = [
        f"    {'output' if combinational and name in outputs else direction} wire {width} {name}"
        for direction, width, name in ports
    ]
    declarations += [
        f"    output wire [{width - 1}:0] mon_{name}"
        for name, width in monitors.items()
    ]
    lines = [
        "`timescale 1ns/1ps",
        f"module stress_{top} (",
        ",\n".join(declarations),
        ");",
        f"{top}_regs core (",
        ",\n".join(f"    .{name}({name})" for _, _, name in ports),
        ");",
    ]
    lines += [f"assign mon_{name} = core.{name};" for name in monitors]
    if combinational:
        for number, mem in enumerate(mems):
            name, width = mem["name"], mem["width"]
            lines.append(
                f"reg [{width - 1}:0] {name}_storage [0:{mem['mementries'] - 1}];"
            )
            lines.append("initial begin")
            lines += [
                f"    {name}_storage[{index}] = {width}'h{value:x};"
                for index, value in enumerate(_initial_memory(mem, number))
            ]
            valid_source = "1'b1" if constant_valid else f"s_axi_aresetn && {name}_en"
            lines += [
                "end",
                f"assign {name}_valid = {valid_source};",
                f"assign {name}_dout = {name}_en ? {name}_storage[{name}_addr] : {width}'h{0xDEADBEEF & ((1 << width) - 1):x};",
                "always @(posedge s_axi_aclk) begin",
                f"    if (s_axi_aresetn && {name}_en && {name}_we) begin",
            ]
            for byte in range((width + 7) // 8):
                high, low = min(width, byte * 8 + 8) - 1, byte * 8
                lines.append(
                    f"        if ({name}_be[{byte}]) {name}_storage[{name}_addr][{high}:{low}] <= {name}_din[{high}:{low}];"
                )
            lines += ["    end", "end"]
    lines += ["endmodule", ""]
    wrapper = build_dir / f"stress_{top}.v"
    wrapper.write_text("\n".join(lines))
    return wrapper


def _run_cocotb_test(top, testcase, build_dir):
    wrapper = None
    if testcase.startswith("ram_"):
        wrapper = partial(
            _write_contract_wrapper,
            combinational=testcase
            in (
                "ram_latency_zero",
                "ram_csr_overlap",
                "ram_valid_tied_high",
                "ram_throughput_zero",
                "ram_throughput_constant_valid",
            ),
            constant_valid=testcase
            in ("ram_valid_tied_high", "ram_throughput_constant_valid"),
        )
    run_cocotb(
        rdl=SAMPLES_DIR / f"{top}.rdl",
        top=top,
        test_module="test_stress",
        build_dir=build_dir,
        testcase=testcase,
        wrapper=wrapper,
        extra_env={"STRESS_TOP": top},
        seed=SEED,
    )


@pytest.mark.parametrize("top", ["ram", "mem_access"])
@pytest.mark.parametrize("wstrb", [STRB_MASK, 0x5, 0xA, 0])
def test_memory_storage_is_independent(top, wstrb):
    model = RdlStressModel(top)
    for mem in model.mem_specs:
        name = mem["name"]
        dut = SimpleNamespace(
            s_axi_aclk=None,
            s_axi_aresetn=None,
            **{
                f"{name}_{suffix}": None
                for suffix in ("addr", "en", "we", "be", "din", "dout", "valid")
            },
        )
        initial = list(model.mems[name])
        memory = ExternalMemoryModel(dut, mem, model.mems[name])
        assert memory.values == initial
        assert memory.values is not model.mems[name]

        for op in model.write_ops:
            if op["kind"] == "mem" and op["mem"] is mem:
                model.write(op, initial[op["idx"]] ^ DATA_MASK, wstrb, dut)
        assert memory.values == initial

        expected = list(model.mems[name])
        for index in range(len(memory.values)):
            memory.values[index] ^= DATA_MASK
        assert model.mems[name] == expected


@pytest.mark.sim
@pytest.mark.parametrize("top", ["ram", "mem_access"])
def test_memory_write_scoreboard(top, tmp_path):
    _run_cocotb_test(top, "memory_write_scoreboard", tmp_path)


@pytest.mark.sim
@pytest.mark.parametrize(
    "testcase", ["memory_read_held_data", "memory_read_valid_pulse"]
)
def test_memory_read_timing(testcase, tmp_path):
    _run_cocotb_test("ram", testcase, tmp_path)


@pytest.mark.sim
@pytest.mark.parametrize("top", ["ram", "mem_access"])
@pytest.mark.parametrize(
    "testcase",
    [
        "ram_tag_fifo_delayed",
        "ram_long_latency",
        "ram_block_switching",
        "ram_split_ports",
        "ram_memory_round_robin",
        "ram_reset_outstanding",
        "ram_credit_arbitration",
        "ram_response_fifo",
        "ram_latency_zero",
        "ram_latency_one",
        "ram_valid_tied_high",
    ],
)
def test_ram_contract(top, testcase, tmp_path):
    _run_cocotb_test(top, testcase, tmp_path)


@pytest.mark.sim
def test_ram_csr_overlap(tmp_path):
    _run_cocotb_test("ram", "ram_csr_overlap", tmp_path)


@pytest.mark.sim
@pytest.mark.parametrize("top", ["ram", "mem_access"])
@pytest.mark.parametrize(
    "testcase",
    ["ram_throughput_one", "ram_throughput_zero", "ram_throughput_constant_valid"],
)
def test_ram_throughput(top, testcase, tmp_path):
    _run_cocotb_test(top, testcase, tmp_path)


@pytest.mark.sim
@pytest.mark.parametrize("top", SAMPLES)
def test_stress_random_axi(top, tmp_path):
    _run_cocotb_test(top, "stress_random_axi", tmp_path)


@pytest.mark.sim
@pytest.mark.parametrize("top", SAMPLES)
def test_stress_write_overlap(top, tmp_path):
    _run_cocotb_test(top, "stress_write_overlap", tmp_path)


@pytest.mark.sim
@pytest.mark.parametrize("top", SAMPLES)
def test_stress_read_overlap(top, tmp_path):
    _run_cocotb_test(top, "stress_read_overlap", tmp_path)


@pytest.mark.sim
@pytest.mark.parametrize("top", SAMPLES)
def test_read_overlap_scoreboard(top, tmp_path):
    _run_cocotb_test(top, "read_overlap_scoreboard", tmp_path)


@pytest.mark.sim
@pytest.mark.parametrize("top", SAMPLES)
def test_stress_mixed_overlap(top, tmp_path):
    _run_cocotb_test(top, "stress_mixed_overlap", tmp_path)


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, *sys.argv[1:]]))
