import pytest
from sim_support import assert_tb_passed, generate_sources, run_hdl_tb
from test_narrow_registers import _directed

pytestmark = pytest.mark.sim


def _ram_model(name, entries, latency, constant_valid):
    response = "1'b1" if constant_valid else f"{name}_en"
    delay = (
        f"""
        reg [{latency - 1}:0] {name}_responses = 0;
        reg [31:0] {name}_response_data [0:{latency - 1}];
        integer {name}_stage;
        assign {name}_valid = {name}_responses[{latency - 1}];
        assign {name}_dout = {name}_response_data[{latency - 1}];
        always @(posedge clk) begin
            if (!resetn) {name}_responses <= 0;
            else begin
                {name}_responses <= ({name}_responses << 1) | {latency}'({name}_en);
                {name}_response_data[0] <= {name}_storage[{name}_addr];
                for ({name}_stage = 1; {name}_stage < {latency}; {name}_stage = {name}_stage + 1)
                    {name}_response_data[{name}_stage] <= {name}_response_data[{name}_stage - 1];
            end
        end
    """
        if latency
        else f"""
        assign {name}_valid = {response};
        assign {name}_dout = {name}_storage[{name}_addr];
    """
    )
    return f"""
        reg [31:0] {name}_storage [0:{entries - 1}];
        integer {name}_writes = 0;
        integer {name}_byte, {name}_init;
        initial for ({name}_init = 0; {name}_init < {entries}; {name}_init = {name}_init + 1)
            {name}_storage[{name}_init] = 32'h10203040;
        always @(posedge clk) if (resetn && {name}_en) begin
            if (int'({name}_addr) >= {entries}) $fatal(1, "TEST FAILED: RAM index");
            if ({name}_we) begin
                if ({name}_be == 4'h0) $fatal(1, "TEST FAILED: RAM zero strobe");
                {name}_writes = {name}_writes + 1;
                for ({name}_byte = 0; {name}_byte < 4; {name}_byte = {name}_byte + 1)
                    if ({name}_be[{name}_byte])
                        {name}_storage[{name}_addr][{name}_byte*8 +: 8] <= {name}_din[{name}_byte*8 +: 8];
            end
        end
        {delay}
    """


@pytest.mark.parametrize("access", ["rw1", "w1"])
@pytest.mark.parametrize("entries", [1, 3, 4])
@pytest.mark.parametrize("latency,constant_valid", [(0, False), (0, True), (12, False)])
def test_memory_write_once(tmp_path, access, entries, latency, constant_valid):
    hardware = {"control_value_out": (32, None)}
    helpers = ""
    for name, count in (("table", entries), ("other", 1)):
        width = max(1, (count - 1).bit_length())
        hardware.update(
            {
                f"{name}_{suffix}": (bits, None)
                for suffix, bits in {
                    "addr": width,
                    "en": 1,
                    "we": 1,
                    "din": 32,
                    "be": 4,
                    "dout": 32,
                    "valid": 1,
                }.items()
            }
        )
        helpers += _ram_model(name, count, latency, constant_valid)
    helpers += """
        task queue_write(input [AW-1:0] addr, input [31:0] data, input [3:0] strb);
            begin
                @(negedge clk);
                awaddr = addr; awvalid = 1;
                wdata = data; wstrb = strb; wvalid = 1;
                fork
                    begin
                        @(posedge clk); while (!awready) @(posedge clk);
                        @(negedge clk); awvalid = 0;
                    end
                    begin
                        @(posedge clk); while (!wready) @(posedge clk);
                        @(negedge clk); wvalid = 0;
                    end
                join
            end
        endtask
        task drain_writes(input integer count);
            integer done;
            begin
                @(posedge clk); while (!bvalid) @(posedge clk);
                repeat (16) begin
                    @(negedge clk);
                    if (!bvalid || bresp !== 0) $fatal(1, "TEST FAILED: unstable stalled write response");
                end
                bready = 1;
                done = 0;
                while (done < count) begin
                    @(posedge clk);
                    if (bvalid) begin
                        if (bresp !== 0) $fatal(1, "TEST FAILED: ignored write not OKAY");
                        done = done + 1;
                    end
                end
                @(negedge clk); bready = 0;
            end
        endtask
        integer before_reset;
        integer arbitrated = 0;
        always @(posedge clk) if (resetn && DUT.table_rd_req && DUT.table_wr_req) begin
            arbitrated = arbitrated + 1;
            if (DUT.table_written[DUT.table_wr_index])
                $fatal(1, "TEST FAILED: arbitration locked a pending write");
        end
    """
    steps = """
        write_word(16, 32'hffffffff, 4'hf, 2'b10);
        write_word(20, 32'hffffffff, 4'h0);
        if (table_writes != 0) $fatal(1, "TEST FAILED: zero strobe locked memory");
        queue_write(20, 32'hffffffaa, 4'h1);
        queue_write(20, 32'hbbffffff, 4'h8);
        queue_write(20, 32'hffffffff, 4'hf);
        drain_writes(3);
        if (table_writes != 1 || table_storage[0] !== 32'h102030aa)
            $fatal(1, "TEST FAILED: partial first write did not lock entry");
        write_word(128, 32'h12345678, 4'hf);
        write_word(128, 32'hffffffff, 4'hf);
        if (other_writes != 1 || other_storage[0] !== 32'h12345678)
            $fatal(1, "TEST FAILED: independent memory lock");
    """
    for index in range(1, entries):
        steps += f"""
        write_word({20 + index * 4}, 32'h{0xA5F01230 + index:08x}, 4'hf);
        write_word({20 + index * 4}, 0, 4'hf);
        if (table_storage[{index}] !== 32'h{0xA5F01230 + index:08x})
            $fatal(1, "TEST FAILED: independent entry lock");
        """
    steps += f"""
        write_word({20 + entries * 4}, 0, 4'hf, 2'b10);
        if (table_writes != {entries}) $fatal(1, "TEST FAILED: physical write count");
    """
    if access == "rw1":
        steps += "expect_word(20, 32'h102030aa); expect_word(128, 32'h12345678);"
    else:
        steps += "expect_word(20, 0, 2'b10); expect_word(128, 0, 2'b10);"
    steps += """
        reset_dut;
        before_reset = table_writes;
    """
    if access == "rw1":
        steps += """
        fork
            expect_word(20, 32'h102030aa);
            write_word(20, 32'h76543210, 4'hf);
        join
        if (arbitrated == 0) $fatal(1, "TEST FAILED: read/write arbitration not exercised");
        expect_word(20, 32'h76543210);
        """
    else:
        steps += "write_word(20, 32'h76543210, 4'hf);"
    steps += """
        if (table_writes != before_reset + 1) $fatal(1, "TEST FAILED: reset unlock");
        reset_dut;
        before_reset = table_writes;
        queue_write(20, 32'h89abcdef, 4'hf);
        @(negedge clk);
        while (table_writes == before_reset) @(negedge clk);
        reset_dut;
        if (bvalid || rvalid) $fatal(1, "TEST FAILED: reset did not flush responses");
        write_word(20, 32'h13579bdf, 4'hf);
        if (table_writes != before_reset + 2 || table_storage[0] !== 32'h13579bdf)
            $fatal(1, "TEST FAILED: reset of in-flight write lock");
        write_word(128, 32'h87654321, 4'hf);
        if (other_storage[0] !== 32'h87654321) $fatal(1, "TEST FAILED: second memory reset");
    """
    _directed(
        tmp_path,
        f"""
        reg {{ field {{ sw=rw; hw=r; }} value[31:0]; }} control @ 0;
        external mem {{ memwidth=32; mementries={entries}; sw={access}; }} table @ 0x14;
        external mem {{ memwidth=32; mementries=1; sw={access}; }} other @ 0x80;
    """,
        8,
        hardware,
        steps,
        helpers=helpers,
    )


def _generate_adjacent_memories(tmp_path, access, first_entries, second_entries):
    top = "adjacent"
    rdl = tmp_path / f"{top}.rdl"
    rdl.write_text(f"""addrmap {top} {{
        external mem {{ memwidth=32; mementries={first_entries}; sw={access}; }} first @ 0;
        external mem {{ memwidth=32; mementries={second_entries}; sw={access}; }} second @ {first_entries * 4};
    }};""")
    generate_sources(rdl, tmp_path, ("axi4l", "tb_axi4l"))
    return top, tmp_path / f"{top}_regs.v", tmp_path / f"tb_{top}_regs.v"


@pytest.mark.parametrize("access", ["rw1", "w1"])
@pytest.mark.parametrize(
    "first_entries,second_entries", [(1, 1), (4, 1), (4, 4), (3, 1), (3, 3), (1, 3)]
)
@pytest.mark.parametrize("remove_gating", [False, True])
def test_generated_adjacent_memory_write_once(
    tmp_path, access, first_entries, second_entries, remove_gating
):
    top, dut, tb = _generate_adjacent_memories(
        tmp_path, access, first_entries, second_entries
    )
    if remove_gating:
        source = dut.read_text()
        gating = " && !second_written[second_wr_index]"
        assert source.count(gating) == 1
        dut.write_text(source.replace(gating, ""))
    result = run_hdl_tb(top, dut, tb, tmp_path)
    if not remove_gating:
        assert_tb_passed(result)
    else:
        status, output = result
        assert status != 0 and "TEST FAILED" in output, output
        assert "second ignored write issued a physical memory access" in output, output
        assert "TEST PASSED" not in output, output
        if access == "rw1":
            assert "data got =" in output, output


@pytest.mark.parametrize("access", ["rw1", "w1"])
@pytest.mark.parametrize("be,expected", [(1, 0x102030DD), (5, 0x10BB30DD), (8, 0xAA203040)])
def test_generated_memory_write_once_requested_byte_strobes(tmp_path, access, be, expected):
    top, dut, tb = _generate_adjacent_memories(tmp_path, access, 4, 4)
    source = tb.read_text()
    marker = "        // Write / read test"
    assert source.count(marker) == 1
    # Initialize model and reference separately; no DUT data feeds expectations.
    source = source.replace(
        marker,
        f"""
        for (i = 0; i < 4; i = i + 1) begin
            second_mem[i] = 32'h10203040;
            second_exp[i] = 32'h10203040;
        end
        axi_write_be(16, 32'hffffffff, 4'h0, resp);
        check_resp(16, resp);
        axi_write_be(16, 32'haabbccdd, 4'h{be:x}, resp);
        check_resp(16, resp);
        axi_write_be(16, 32'hffffffff, 4'hf, resp);
        check_resp(16, resp);
        check_data(16, second_exp[0], 32'h{expected:08x});
{marker}""",
    )
    tb.write_text(source)
    assert_tb_passed(run_hdl_tb(top, dut, tb, tmp_path))
