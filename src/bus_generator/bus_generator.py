"""Generate Verilog Control/Status RegisterNode (CSR) module from a SystemRDL
source."""

import argparse
import importlib.metadata
import logging
import os
import re
import sys
from math import ceil, log2

from jinja2 import Environment, FileSystemLoader
from systemrdl.compiler import RDLCompiler
from systemrdl.node import (
    AddressableNode,
    AddrmapNode,
    FieldNode,
    MemNode,
    Node,
    RegfileNode,
    RegNode,
    SignalNode,
    VectorNode,
)
from systemrdl.rdltypes.builtin_enums import AccessType
from systemrdl.walker import RDLListener, RDLWalker

logger = logging.getLogger(__name__)


def _resolve_version() -> str:
    """Return the installed package version, if package metadata is available."""
    try:
        return importlib.metadata.version("bus-generator")
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


__version__ = _resolve_version()

# AXI4-Lite bus geometry assumed by the generated Verilog.
DATA_WIDTH = 32
ADDR_WIDTH_LSB = 2

TEMPLATES_DIR = os.path.join(os.path.dirname(__file__), "templates")


def discover_templates() -> dict:
    """Map a friendly alias to each template stem in TEMPLATES_DIR.

    The alias is the prefix before the first ``{{...}}`` plus the label
    inside the braces, e.g. ``{{axi4l}}_regs.v`` -> ``axi4l`` and
    ``tb_{{axi4l}}_regs.v`` -> ``tb_axi4l``.
    """
    templates = {}
    for entry in sorted(os.listdir(TEMPLATES_DIR)):
        if not entry.endswith(".jinja2"):
            continue
        stem = entry[: -len(".jinja2")]
        match = re.match(r"(?P<prefix>.*?)\{\{(?P<label>[^}]+)\}\}", stem)
        alias = (match["prefix"] + match["label"]) if match else stem
        templates[alias] = stem
    return templates


class GeneralListener(RDLListener):
    """General walker listener."""

    def __init__(self):
        self._address = 0
        self._path = []
        self._root_addrmap = None
        self._addr_width = ADDR_WIDTH_LSB + 1
        self._data_width = DATA_WIDTH

    def enter_Component(self, node: Node):
        if isinstance(node, AddrmapNode):
            self._addr_width = max(
                ADDR_WIDTH_LSB + 1, max(0, node.total_size - 1).bit_length()
            )
            if self._root_addrmap is None:
                self._root_addrmap = node
            else:
                self._path.append(node.inst_name)
        else:
            self._path.append(node.inst_name)

    def exit_Component(self, node: Node):
        if node is not self._root_addrmap:
            self._path.pop()

    def enter_AddressableComponent(self, node: AddressableNode):
        self._address = node.absolute_address
        if node.current_idx:
            for c in node.current_idx:
                self._path[-1] += "_" + str(c)


class ModelPrintingListener(GeneralListener):
    """Listener used to print node hierarchy."""

    def __init__(self):
        super().__init__()

    # General node

    def enter_Component(self, node: Node):
        super().enter_Component(node)
        print("\t" * len(self._path), end="")
        print(f"{node.inst_name} ", end="")

    # Addressable node

    def enter_AddressableComponent(self, node: AddressableNode):
        super().enter_AddressableComponent(node)
        print(f"@{hex(node.absolute_address)}({hex(node.address_offset)}) ", end="")

    def enter_Addrmap(self, node: AddrmapNode):
        print(f"addrmap, size: {node.size}")

    def enter_Regfile(self, node: RegfileNode):
        print(f"regfile, size: {node.size}")

    def enter_Reg(self, node: RegNode):
        print("reg")

    def enter_Mem(self, node: MemNode):
        print(f"mem, sw: {node.get_property('sw').name}, size: {node.size}")

    # Vector node

    def enter_VectorComponent(self, node: VectorNode):
        print(f"[{node.high}:{node.low}] ", end="")

    def enter_Field(self, node: FieldNode):
        print(
            f"field, sw: {node.get_property('sw').name}, "
            f"hw: {node.get_property('hw').name}"
        )

    def enter_Signal(self, node: SignalNode):
        print("signal")


class UnsupportedSideEffectWarningListener(RDLListener):
    """Warn when field side-effect semantics cannot be represented in RTL."""

    def enter_Field(self, node: FieldNode):
        ignored_semantics = []

        onread = node.get_property("onread")
        if onread is not None and onread.name == "ruser":
            ignored_semantics.append(f"onread={onread.name}")

        onwrite = node.get_property("onwrite")
        if onwrite is not None and onwrite.name == "wuser":
            ignored_semantics.append(f"onwrite={onwrite.name}")

        for prop in ("we", "wel"):
            value = node.get_property(prop)
            if not isinstance(value, (bool, FieldNode, SignalNode)):
                ignored_semantics.append(f"{prop}={value} (property reference)")

        if ignored_semantics:
            logger.warning(
                "Ignoring unsupported SystemRDL side-effect semantics on field "
                "'%s': %s; generation will continue without implementing these side effects.",
                node.get_path(),
                ", ".join(ignored_semantics),
            )


def warn_unsupported_side_effects(top: AddrmapNode):
    """Emit compatibility warnings for unsupported field side effects."""
    RDLWalker(unroll=True).walk(top, UnsupportedSideEffectWarningListener())


def warn_memory_alignment(top: AddrmapNode):
    for node in top.descendants(unroll=True):
        if not isinstance(node, MemNode):
            continue
        alignment = 1 << (node.size - 1).bit_length()
        if node.absolute_address % alignment:
            logger.warning(
                "Memory '%s' at 0x%x is not aligned to its %d-byte address window; "
                "consider aligning its base to a multiple of 0x%x so synthesis can "
                "eliminate address subtraction.",
                node.get_path(), node.absolute_address, alignment, alignment,
            )


class UnsupportedDataWidthError(ValueError):
    """Raised when an RDL component cannot fit the fixed AXI data bus."""


class DataWidthValidationListener(RDLListener):
    """Collect RDL components that cannot be represented on the AXI data bus."""

    def __init__(self):
        self.errors = []

    def enter_Reg(self, node: RegNode):
        address = node.absolute_address
        end_address = address + node.size - 1
        if (address >> ADDR_WIDTH_LSB) != (end_address >> ADDR_WIDTH_LSB):
            self.errors.append(
                f"Register '{node.get_path()}' at 0x{address:x} with regwidth "
                f"{node.get_property('regwidth')} occupies bytes "
                f"0x{address:x}-0x{end_address:x} across a {DATA_WIDTH}-bit "
                "AXI word boundary; multiword registers are not supported."
            )

    def enter_Field(self, node: FieldNode):
        width = node.high - node.low + 1
        if width > DATA_WIDTH:
            self.errors.append(
                f"Field '{node.get_path()}' is {width} bits wide "
                f"([{node.high}:{node.low}]); it exceeds the fixed "
                f"{DATA_WIDTH}-bit DATA_WIDTH."
            )
        elif node.high >= DATA_WIDTH:
            self.errors.append(
                f"Field '{node.get_path()}' uses bits [{node.high}:{node.low}], "
                f"which do not fit the fixed {DATA_WIDTH}-bit DATA_WIDTH."
            )

    def enter_Mem(self, node: MemNode):
        width = node.get_property("memwidth")
        if width != DATA_WIDTH:
            self.errors.append(
                f"Memory '{node.get_path()}' has memwidth {width}; "
                f"only {DATA_WIDTH}-bit memories are supported."
            )
        alignment = 1 << ADDR_WIDTH_LSB
        if node.absolute_address % alignment:
            self.errors.append(
                f"Memory '{node.get_path()}' at 0x{node.absolute_address:x} "
                f"is not aligned to a {DATA_WIDTH}-bit AXI word; "
                f"memory base addresses must be multiples of {alignment} bytes."
            )


def validate_supported_data_widths(top: AddrmapNode):
    """Reject RDL widths that the fixed 32-bit AXI4-Lite RTL cannot represent."""
    listener = DataWidthValidationListener()
    RDLWalker(unroll=True).walk(top, listener)
    if listener.errors:
        raise UnsupportedDataWidthError("\n".join(listener.errors))


class FieldsGatheringListener(GeneralListener):
    def __init__(self):
        super().__init__()
        self.fields = []
        self.control_inputs = {}

    def _control(self, node, prop, field_name):
        value = node.get_property(prop)
        if value is False:
            return None
        if value is True:
            name = f"{field_name}_{prop}"
            self.control_inputs[name] = {"name": name}
            return name
        if isinstance(value, (FieldNode, SignalNode)):
            path = value.get_rel_path(self._root_addrmap)
            if path.startswith("^"):
                # External references use their absolute scope, not upward markers.
                path = value.get_path()
            name = re.sub(r"\[(\d+)\]", r"_\1", path)
            name = name.replace(".", "_")
            if isinstance(value, SignalNode):
                self.control_inputs[name] = {"name": name}
                return name
            return f"{name}_value"
        return None

    def exit_Field(self, node: FieldNode):
        high, low = node.high, node.low
        if node.parent.is_msb0_order:
            regwidth = node.parent.get_property("regwidth")
            high, low = regwidth - 1 - low, regwidth - 1 - high
        byte_offset = self._address % (1 << ADDR_WIDTH_LSB)
        bit_offset = byte_offset * 8
        mask = 2 ** (high + 1) - 2**low
        bus_mask = mask << bit_offset
        field = {
            "name": "_".join(self._path),
            "desc": node.get_property("desc"),
            "hierarchy": ".".join(self._path),
            "address": self._address,
            "aligned_address": self._address >> ADDR_WIDTH_LSB,
            "bus_address": self._address - byte_offset,
            "bus_msb": high + bit_offset,
            "bus_lsb": low + bit_offset,
            "bus_low": low + bit_offset,
            "bus_mask": bus_mask,
            "reset": node.get_property("reset") or 0,
            "width": high - low + 1,
            "high": high,
            "mask": mask,
            "low": low,
            "msb": high,
            "lsb": low,
            "wstrb_cases": [
                {"be": 1 << byte, "mask": bus_mask & (0xFF << (byte * 8))}
                for byte in range(
                    byte_offset + low // 8, byte_offset + high // 8 + 1
                )
            ],
            "implements_storage": node.implements_storage,
            "sw": node.get_property("sw").name,
            "is_sw_writable": node.is_sw_writable,
            "is_sw_readable": node.is_sw_readable,
            "is_hw_writable": node.is_hw_writable,
            "is_hw_readable": node.is_hw_readable,
            "onread": getattr(node.get_property("onread"), "name", None),
            "onwrite": getattr(node.get_property("onwrite"), "name", None),
            "singlepulse": node.get_property("singlepulse"),
            "write_once": node.get_property("sw") in {AccessType.rw1, AccessType.w1},
            "precedence": node.get_property("precedence").name,
            "we": self._control(node, "we", "_".join(self._path)),
            "wel": self._control(node, "wel", "_".join(self._path)),
            "we_is_field": isinstance(node.get_property("we"), FieldNode),
            "wel_is_field": isinstance(node.get_property("wel"), FieldNode),
        }
        field["has_side_effects"] = bool(
            field["onread"]
            or field["onwrite"]
            or field["singlepulse"]
            or field["write_once"]
            or field["we"]
            or field["wel"]
            or field["precedence"] == "hw"
        )
        self.fields.append(field)


class MemGatheringListener(GeneralListener):
    def __init__(self):
        super().__init__()
        self.mems = []

    def exit_Mem(self, node: MemNode):
        mem = {
            "name": "_".join(self._path),
            "desc": node.get_property("desc"),
            "hierarchy": ".".join(self._path),
            "address": node.absolute_address,
            "size": node.size,
            "mementries": node.get_property("mementries"),
            "addr_width": max(1, ceil(log2(node.size)) - ceil(log2(self._data_width / 8))),
            "addr_msb": ceil(log2(node.size)) - 1,
            "addr_lsb": ceil(log2(self._data_width / 8)),
            "width": node.get_property("memwidth"),
            "sw": node.get_property("sw").name,
            "is_sw_writable": node.is_sw_writable,
            "is_sw_readable": node.is_sw_readable,
            "write_once": node.get_property("sw") in {AccessType.rw1, AccessType.w1},
        }
        self.mems.append(mem)


class RegistersGatheringListener(GeneralListener):
    def __init__(self):
        super().__init__()
        self.regs = []

    def exit_Reg(self, node: RegNode):
        reg = {
            "name": "_".join(self._path),
            "hierarchy": ".".join(self._path),
            "address": node.absolute_address,
            "aligned_address": int(node.absolute_address / 4),
            "has_sw_writable": node.has_sw_writable,
            "has_sw_readable": node.has_sw_readable,
            "has_hw_writable": node.has_hw_writable,
            "has_hw_readable": node.has_hw_readable,
        }
        self.regs.append(reg)


def parse_arguments(argv=None) -> argparse.Namespace:
    """Parse arguments for program."""
    # Input and output
    parser = argparse.ArgumentParser()
    parser.add_argument("input", help="read input from specified file(s)", nargs="+")
    parser.add_argument(
        "-p", "--print", help="print model hierarchy", action="store_true"
    )
    template_aliases = list(discover_templates())
    parser.add_argument(
        "-t",
        "--templates",
        help="template(s) to render (choices: %(choices)s)",
        choices=template_aliases,
        default=["axi4l"],
        metavar="TEMPLATE",
        nargs="+",
    )
    parser.add_argument("-o", "--output", help="write output to specified folder")
    # By default, the logging level is set to WARNING, which means all
    # warning, error and critical error messages will be shown.
    # Using -q -v or -d to set the logging level.
    parser.add_argument(
        "-q",
        "--quiet",
        help="show only critical and errors",
        dest="verbosity",
        action="store_const",
        const=logging.ERROR,
        default=logging.WARNING,
    )
    parser.add_argument(
        "-v",
        "--verbose",
        help="show almost all messages, excluding debug messages",
        dest="verbosity",
        action="store_const",
        const=logging.INFO,
    )
    parser.add_argument(
        "-d",
        "--debug",
        help="show all messages, including debug messages",
        dest="verbosity",
        action="store_const",
        const=logging.DEBUG,
    )
    # Get the version string of this script.
    parser.add_argument("-V", "--version", action="version", version=__version__)
    args = parser.parse_args(argv)
    if args.output is None and not args.print:
        parser.error("either --output or --print is required")
    return args


def print_hierarchy(top: AddrmapNode):
    """Print compiled hierarchy for node."""
    walker = RDLWalker(unroll=True)
    listener = ModelPrintingListener()
    walker.walk(top, listener)


def convert(top: AddrmapNode, template_name: str):
    """Convert compiled node hierarchy to generator friendly format."""
    validate_supported_data_widths(top)
    walker = RDLWalker(unroll=True)

    listener = FieldsGatheringListener()
    walker.walk(top, listener)
    fields = listener.fields
    control_inputs = list(listener.control_inputs.values())

    listener = RegistersGatheringListener()
    walker.walk(top, listener)
    regs = listener.regs

    listener = MemGatheringListener()
    walker.walk(top, listener)
    mems = listener.mems

    # Get Jinja2 Environment
    env = Environment(
        loader=FileSystemLoader(TEMPLATES_DIR),
        newline_sequence="\n",
        autoescape=False,
        keep_trailing_newline=True,
    )

    # Render and write target files
    template = env.get_template(template_name)
    content = template.render(
        {
            "top_name": top.inst_name,
            "addr_width": max(ADDR_WIDTH_LSB + 1, max(0, top.total_size - 1).bit_length()),
            "addr_width_lsb": ADDR_WIDTH_LSB,
            "data_width": DATA_WIDTH,
            "fields": fields,
            "control_inputs": control_inputs,
            "regs": regs,
            "mems": mems,
        }
    )

    return content


def write_file(output_dir, content, name):
    output_dir = os.path.abspath(output_dir)
    if os.path.isdir(output_dir):
        logger.info(f'Folder "{output_dir}" already exists.')
    elif os.path.exists(output_dir):
        logger.error(f'File "{output_dir} already exists but is not a folder, abort.')
        sys.exit(2)
    else:
        logger.info(f'Create folder "{output_dir}".')
        os.makedirs(output_dir, exist_ok=True)

    target_file = os.path.join(output_dir, name)

    if os.path.isfile(target_file):
        logger.info(f'File "{target_file}" already exists, it will be overwrite.')
    elif os.path.exists(target_file):
        logger.error(
            f'File "{target_file}" already exists but is not a regular file, abort.'
        )
        sys.exit(2)

    with open(target_file, mode="w", encoding="utf8", newline="\n") as fd:
        fd.write(content)


def cli(argv=None):
    """Will be called if script is executed as script."""
    args = parse_arguments(argv)

    logging.basicConfig(
        level=args.verbosity,
        format="%(levelname)s: %(funcName)s(): L%(lineno)d: %(message)s",
    )
    logger.debug(f"Python version: {sys.version.split()[0]}")
    logger.debug(f"Script version: {__version__}")
    logger.debug(f"Arguments: {vars(args)}")

    # Collect input files from the command line arguments
    input_files = args.input

    # Create an instance of the compiler
    rdlc = RDLCompiler()
    try:
        # Compile all the files provided
        for input_file in input_files:
            rdlc.compile_file(input_file)
        # Elaborate the design
        root = rdlc.elaborate()
        top = root.top
    except RuntimeError:
        # A compilation error occurred. Exit with error code
        sys.exit(1)

    try:
        validate_supported_data_widths(top)
    except UnsupportedDataWidthError as error:
        logger.error("%s", error)
        sys.exit(1)

    warn_unsupported_side_effects(top)
    warn_memory_alignment(top)

    # Print
    if args.print:
        print_hierarchy(top)

    # Render template
    templates = discover_templates()
    for alias in args.templates:
        stem = templates[alias]
        # Export a implementation
        content = convert(top, template_name=stem + ".jinja2")
        name = re.sub(r"{{.*}}", root.top.inst_name, stem)
        if args.output is not None:
            write_file(args.output, content, name)


if __name__ == "__main__":
    cli(sys.argv[1:])
