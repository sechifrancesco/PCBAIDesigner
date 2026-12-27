"""KiCad 10 .kicad_sch schematic generator with symbol flattening, functional layout, and orthogonal wire routing."""

from __future__ import annotations

import copy
import heapq
import math
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pcbaidesigner.tools.pcb_builder import (
    Atom,
    QStr,
    find_child,
    find_children,
    format_sexp,
    parse_sexp,
)

GRID = 2.54       # Symbol placement grid (100 mil = 2.54 mm)
WIRE_GRID = 1.27  # Wire routing grid (50 mil = 1.27 mm; exact for 3.81mm R/C/LED pins!)


def snap(val: float, grid: float = GRID) -> float:
    return round(round(val / grid) * grid, 2)


def _is_gnd_net(name: str) -> bool:
    u = name.strip().upper().lstrip("/")
    return u in ("GND", "AGND", "DGND", "PGND", "VSS", "0")


def _is_power_net(name: str) -> bool:
    u = name.strip().upper().lstrip("/")
    return _is_gnd_net(u) or any(
        tok in u for tok in ("VCC", "VDD", "VIN", "VOUT", "5V", "3V3", "3.3V", "12V", "VBUS", "PWR")
    )


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------


@dataclass
class SchNetlistComponent:
    ref: str
    value: str
    footprint: str
    lib: str
    part: str


@dataclass
class SchNetlistNet:
    code: int
    name: str
    nodes: list[tuple[str, str]]  # (ref, pin_num)


@dataclass
class SchNetlistData:
    components: dict[str, SchNetlistComponent]
    nets: dict[int, SchNetlistNet]
    pin_to_net: dict[tuple[str, str], tuple[int, str]]


@dataclass
class SymPinDef:
    num: str
    name: str
    electrical_type: str
    lx: float  # KiCad symbol coords (+Y up)
    ly: float
    angle: float  # Direction pin points INTO symbol body (0=R, 90=U, 180=L, 270=D)
    length: float


@dataclass
class SymDef:
    lib: str
    part: str
    lib_id: str  # "Lib:Part"
    sexp: list[Any]  # Flattened symbol ready for (lib_symbols ...)
    pins: list[SymPinDef]
    bbox: tuple[float, float, float, float]  # local sheet-oriented (xmin, ymin, xmax, ymax) with +Y down
    ref_offset: tuple[float, float]
    val_offset: tuple[float, float]


@dataclass
class PlacedPin:
    ref: str
    pin_num: str
    pin_name: str
    electrical_type: str
    net_code: int
    net_name: str
    x: float  # Sheet coordinates (+Y down)
    y: float
    out_dx: int  # Unit outward direction away from symbol body (-1, 0, 1)
    out_dy: int


@dataclass
class PlacedSymbol:
    ref: str
    value: str
    footprint: str
    sym_def: SymDef
    x: float
    y: float
    rotation: float
    pins: list[PlacedPin]
    body_box: tuple[float, float, float, float]  # Sheet coords (xmin, ymin, xmax, ymax)
    is_power: bool = False
    unit: int = 1
    in_bom: bool = True
    on_board: bool = True


# ---------------------------------------------------------------------------
# Netlist parser (with libsource)
# ---------------------------------------------------------------------------


def parse_netlist_for_schematic(netlist_path: Path) -> SchNetlistData:
    root = parse_sexp(netlist_path.read_text(encoding="utf-8"))
    if not isinstance(root, list):
        raise ValueError(f"Invalid netlist file: {netlist_path}")

    components: dict[str, SchNetlistComponent] = {}
    comps_node = find_child(root, "components")
    if comps_node:
        for comp in find_children(comps_node, "comp"):
            ref_n = find_child(comp, "ref")
            val_n = find_child(comp, "value")
            fp_n = find_child(comp, "footprint")
            ls_n = find_child(comp, "libsource")
            if not ref_n or len(ref_n) < 2 or not ls_n:
                continue
            lib_n = find_child(ls_n, "lib")
            part_n = find_child(ls_n, "part")
            if not lib_n or not part_n:
                continue
            ref = str(ref_n[1])
            components[ref] = SchNetlistComponent(
                ref=ref,
                value=str(val_n[1]) if val_n and len(val_n) >= 2 else "",
                footprint=str(fp_n[1]) if fp_n and len(fp_n) >= 2 else "",
                lib=str(lib_n[1]),
                part=str(part_n[1]),
            )

    nets: dict[int, SchNetlistNet] = {}
    pin_to_net: dict[tuple[str, str], tuple[int, str]] = {}
    nets_node = find_child(root, "nets")
    if nets_node:
        for net_n in find_children(nets_node, "net"):
            code_n = find_child(net_n, "code")
            name_n = find_child(net_n, "name")
            if not code_n or not name_n:
                continue
            code = int(str(code_n[1]))
            name = str(name_n[1])
            nodes: list[tuple[str, str]] = []
            for node_n in find_children(net_n, "node"):
                r_n = find_child(node_n, "ref")
                p_n = find_child(node_n, "pin")
                if r_n and p_n and len(r_n) >= 2 and len(p_n) >= 2:
                    ref = str(r_n[1])
                    pin = str(p_n[1])
                    nodes.append((ref, pin))
                    pin_to_net[(ref, pin)] = (code, name)
            nets[code] = SchNetlistNet(code=code, name=name, nodes=nodes)

    return SchNetlistData(components=components, nets=nets, pin_to_net=pin_to_net)


# ---------------------------------------------------------------------------
# KiCad 10 .kicad_sym loader with (extends ...) inheritance flattening
# ---------------------------------------------------------------------------


_LIB_PARSE_CACHE: dict[Path, dict[str, list[Any]]] = {}


def _load_sym_library_map(sym_file: Path) -> dict[str, list[Any]]:
    resolved = sym_file.resolve()
    if resolved in _LIB_PARSE_CACHE:
        return _LIB_PARSE_CACHE[resolved]
    root = parse_sexp(resolved.read_text(encoding="utf-8"))
    if not isinstance(root, list):
        return {}
    mapping: dict[str, list[Any]] = {}
    for sym in find_children(root, "symbol"):
        if len(sym) >= 2:
            mapping[str(sym[1])] = sym
    _LIB_PARSE_CACHE[resolved] = mapping
    return mapping


def _find_symbol_file(symbol_dirs: list[Path], lib_name: str) -> Path:
    for d in symbol_dirs:
        candidate = d / f"{lib_name}.kicad_sym"
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(f"KiCad symbol library '{lib_name}.kicad_sym' not found.")


def _flatten_symbol_sexp(
    lib_map: dict[str, list[Any]], part_name: str, depth: int = 0
) -> list[Any]:
    """Resolve (extends "<parent>") recursively so the symbol is self-contained for lib_symbols."""
    if depth > 10:
        raise ValueError(f"Circular extends chain detected for symbol '{part_name}'")
    if part_name not in lib_map:
        raise KeyError(f"Symbol '{part_name}' not found in library.")

    raw = copy.deepcopy(lib_map[part_name])
    ext_n = find_child(raw, "extends")
    if not ext_n or len(ext_n) < 2:
        # Remove embedded_fonts if present (lib_symbols entries in .kicad_sch omit it cleanly).
        return [
            item
            for item in raw
            if not (isinstance(item, list) and item and str(item[0]) == "embedded_fonts")
        ]

    parent_name = str(ext_n[1])
    parent = _flatten_symbol_sexp(lib_map, parent_name, depth + 1)

    # Child properties override parent properties of the same key.
    child_props: dict[str, list[Any]] = {}
    child_extras: list[Any] = []
    for item in raw[2:]:
        if not isinstance(item, list) or not item:
            continue
        tag = str(item[0])
        if tag in ("extends", "embedded_fonts"):
            continue
        if tag == "property" and len(item) >= 2:
            child_props[str(item[1])] = item
        else:
            child_extras.append(item)

    merged: list[Any] = [Atom("symbol"), QStr(part_name)]
    seen_props: set[str] = set()
    for item in parent[2:]:
        if not isinstance(item, list) or not item:
            continue
        tag = str(item[0])
        if tag == "embedded_fonts":
            continue
        if tag == "property" and len(item) >= 2:
            key = str(item[1])
            seen_props.add(key)
            merged.append(child_props.get(key, item))
        elif tag == "symbol" and len(item) >= 2:
            # Rename sub-unit symbol prefix from parent_name to part_name.
            sub_name = str(item[1])
            if sub_name.startswith(parent_name + "_"):
                item[1] = QStr(part_name + sub_name[len(parent_name) :])
            merged.append(item)
        else:
            merged.append(item)

    for key, prop in child_props.items():
        if key not in seen_props:
            merged.append(prop)
    merged.extend(child_extras)
    return merged


def _extract_pins_and_bbox(sym_sexp: list[Any]) -> tuple[list[SymPinDef], tuple[float, float, float, float]]:
    """Extract all pins and sheet-oriented (+Y down) bounding box from a flattened symbol."""
    pins: list[SymPinDef] = []
    xs: list[float] = []
    ys: list[float] = []  # Already converted to sheet (+Y down)

    def _add_sym_pt(lx: float, ly: float) -> None:
        xs.append(lx)
        ys.append(-ly)

    for sub in find_children(sym_sexp, "symbol"):
        for pin in find_children(sub, "pin"):
            if len(pin) < 3:
                continue
            elec_type = str(pin[1])
            at_n = find_child(pin, "at")
            len_n = find_child(pin, "length")
            name_n = find_child(pin, "name")
            num_n = find_child(pin, "number")
            if not at_n or len(at_n) < 4 or not num_n:
                continue
            lx = float(str(at_n[1]))
            ly = float(str(at_n[2]))
            ang = float(str(at_n[3])) % 360.0
            length = float(str(len_n[1])) if len_n and len(len_n) >= 2 else 2.54
            p_num = str(num_n[1])
            p_name = str(name_n[1]) if name_n and len(name_n) >= 2 else ""
            pins.append(SymPinDef(p_num, p_name, elec_type, lx, ly, ang, length))
            _add_sym_pt(lx, ly)
            rad = math.radians(ang)
            _add_sym_pt(lx + length * math.cos(rad), ly + length * math.sin(rad))

        for rect in find_children(sub, "rectangle"):
            st = find_child(rect, "start")
            en = find_child(rect, "end")
            if st and en and len(st) >= 3 and len(en) >= 3:
                _add_sym_pt(float(str(st[1])), float(str(st[2])))
                _add_sym_pt(float(str(en[1])), float(str(en[2])))

        for poly in find_children(sub, "polyline"):
            pts_n = find_child(poly, "pts")
            if pts_n:
                for xy in find_children(pts_n, "xy"):
                    if len(xy) >= 3:
                        _add_sym_pt(float(str(xy[1])), float(str(xy[2])))

        for circ in find_children(sub, "circle"):
            c_n = find_child(circ, "center")
            r_n = find_child(circ, "radius")
            if c_n and r_n and len(c_n) >= 3 and len(r_n) >= 2:
                cx, cy, r = float(str(c_n[1])), float(str(c_n[2])), float(str(r_n[1]))
                _add_sym_pt(cx - r, cy - r)
                _add_sym_pt(cx + r, cy + r)

    if not xs:
        return pins, (-2.54, -2.54, 2.54, 2.54)
    return pins, (min(xs), min(ys), max(xs), max(ys))


def load_kicad_symbol(symbol_dirs: list[Path], lib_name: str, part_name: str) -> SymDef:
    """Load and flatten a KiCad 10 symbol definition ready for .kicad_sch lib_symbols."""
    sym_file = _find_symbol_file(symbol_dirs, lib_name)
    lib_map = _load_sym_library_map(sym_file)
    flat = _flatten_symbol_sexp(lib_map, part_name)

    lib_id = f"{lib_name}:{part_name}"
    flat[1] = QStr(lib_id)

    pins, bbox = _extract_pins_and_bbox(flat)

    # Extract default Reference & Value offsets (convert from +Y up to +Y down).
    ref_off = (0.0, bbox[1] - 2.54)
    val_off = (0.0, bbox[3] + 2.54)
    for prop in find_children(flat, "property"):
        if len(prop) < 3:
            continue
        key = str(prop[1])
        at_n = find_child(prop, "at")
        if at_n and len(at_n) >= 3:
            px, py = float(str(at_n[1])), float(str(at_n[2]))
            if key == "Reference":
                ref_off = (px, -py)
            elif key == "Value":
                val_off = (px, -py)

    return SymDef(
        lib=lib_name,
        part=part_name,
        lib_id=lib_id,
        sexp=flat,
        pins=pins,
        bbox=bbox,
        ref_offset=ref_off,
        val_offset=val_off,
    )


def _pin_sheet_pos(
    sx: float, sy: float, rot_deg: float, pin: SymPinDef
) -> tuple[float, float, int, int]:
    """Compute pin tip (x, y) and unit outward wire direction on the schematic sheet (+Y down)."""
    # In KiCad schematics: symbol local coords have +Y up; rotation is CCW in math (+Y up) coords.
    rad = math.radians(rot_deg)
    rx = pin.lx * math.cos(rad) - pin.ly * math.sin(rad)
    ry = pin.lx * math.sin(rad) + pin.ly * math.cos(rad)
    px = round(sx + rx, 2)
    py = round(sy - ry, 2)

    # Pin angle points INTO the body in +Y up coords; outward direction is angle + 180°.
    out_ang = (pin.angle + rot_deg + 180.0) % 360.0
    out_rad = math.radians(out_ang)
    odx = int(round(math.cos(out_rad)))
    ody = int(round(-math.sin(out_rad)))  # Invert Y for sheet coords (+Y down).
    return px, py, odx, ody


def _clean_text_offsets(sym_def: SymDef, rot_deg: float) -> tuple[tuple[float, float, str], tuple[float, float, str]]:
    """Compute clean, non-overlapping (dx, dy, justify) offsets for Reference and Value."""
    if sym_def.lib == "power":
        return (
            (sym_def.ref_offset[0], sym_def.ref_offset[1], "center"),
            (sym_def.val_offset[0], sym_def.val_offset[1], "center"),
        )

    # Transform bbox corners under rotation to get exact sheet-oriented extents.
    bx0, by0, bx1, by1 = sym_def.bbox
    corners = [(bx0, by0), (bx1, by0), (bx1, by1), (bx0, by1)]
    rad = math.radians(rot_deg)
    rxs, rys = [], []
    for cx, cy in corners:
        # Convert sheet (+Y down) to math (+Y up), rotate, convert back.
        mx, my = cx, -cy
        rx = mx * math.cos(rad) - my * math.sin(rad)
        ry = mx * math.sin(rad) + my * math.cos(rad)
        rxs.append(rx)
        rys.append(-ry)
    xmin, xmax = min(rxs), max(rxs)
    ymin, ymax = min(rys), max(rys)

    # Vertical 2-pin passives (R, C): put Reference & Value neatly to the right of the body.
    if len(sym_def.pins) == 2 and all(abs(p.lx) < 0.1 for p in sym_def.pins) and (rot_deg % 180 == 0):
        tx = round(xmax + 1.5, 2)
        return ((tx, -1.27, "left"), (tx, 1.27, "left"))

    # General symbols (ICs, LEDs, switches, connectors): Reference cleanly above, Value cleanly below.
    return (
        (0.0, round(ymin - 2.0, 2), "center"),
        (0.0, round(ymax + 2.2, 2), "center"),
    )


def _compute_body_box(sx: float, sy: float, sym_def: SymDef, rot_deg: float) -> tuple[float, float, float, float]:
    """Compute sheet-oriented bounding box of the symbol body (strictly inside pin tips)."""
    xs: list[float] = []
    ys: list[float] = []
    for p in sym_def.pins:
        rad_p = math.radians(p.angle)
        bx = p.lx + p.length * math.cos(rad_p)
        by = p.ly + p.length * math.sin(rad_p)
        rad_r = math.radians(rot_deg)
        rx = bx * math.cos(rad_r) - by * math.sin(rad_r)
        ry = bx * math.sin(rad_r) + by * math.cos(rad_r)
        xs.append(sx + rx)
        ys.append(sy - ry)
    if not xs:
        b = sym_def.bbox
        return (sx + b[0], sy + b[1], sx + b[2], sy + b[3])
    return (min(xs), min(ys), max(xs), max(ys))


# ---------------------------------------------------------------------------
# Functional schematic placement (Left -> Right, 2.54 mm grid)
# ---------------------------------------------------------------------------


def _classify_column(
    comp: SchNetlistComponent,
    sym_def: SymDef,
    netlist: SchNetlistData,
) -> int:
    """Assign each component to a logical left-to-right column (0..6)."""
    ref = comp.ref.upper()
    lib = comp.lib.lower()
    part = comp.part.lower()

    comp_nets = {
        net_name.upper().lstrip("/")
        for (r, _), (_, net_name) in netlist.pin_to_net.items()
        if r == comp.ref
    }
    has_vin = any(any(k in n for k in ("VIN", "5V", "VBUS", "IN")) for n in comp_nets)
    has_vreg = any(any(k in n for k in ("3V3", "3.3V", "VCC", "VDD")) for n in comp_nets)
    has_gnd = any(_is_gnd_net(n) for n in comp_nets)
    pin_types = {p.electrical_type for p in sym_def.pins}

    # Regulators (AMS1117, LDOs, buck converters)
    if "regulator" in lib or "power_out" in pin_types:
        return 2

    # MCUs / Main ICs / RF modules
    if "mcu" in lib or "rf_module" in lib or (ref.startswith("U") and len(sym_def.pins) >= 4):
        return 4

    # Connectors: input power connectors on far left, output/expansion headers on far right
    if "connector" in lib or ref.startswith("J"):
        if has_vin and not has_vreg:
            return 0
        if ref == "J1" and not has_vreg:
            return 0
        return 6

    # Decoupling capacitors (2-pin C connected to power + GND)
    if part in ("c", "c_small", "cp", "c_polarized") or ref.startswith("C"):
        if has_vin and has_gnd:
            return 1
        if has_vreg and has_gnd:
            # Place MCU decoupling cap near MCU if already multiple output caps, else col 3.
            return 3
        return 3

    # Switches (reset / user buttons) near MCU
    if "switch" in lib or ref.startswith("SW"):
        return 4

    # LEDs & interface resistors on right-side stage
    if "led" in part or ref.startswith("D"):
        return 5

    if part in ("r", "r_us", "r_small") or ref.startswith("R"):
        # Reset pull-up near MCU, other resistors in stage 5
        if any("RST" in n or "RESET" in n for n in comp_nets):
            return 4
        if has_vin and not has_vreg:
            return 1
        return 5

    return 4


def place_schematic_symbols(
    netlist: SchNetlistData,
    sym_defs: dict[tuple[str, str], SymDef],
) -> tuple[list[PlacedSymbol], str, float, float]:
    """Place all circuit symbols cleanly on a 2.54mm grid with left-to-right functional flow."""
    n_parts = len(netlist.components)
    if n_parts <= 18:
        paper, sheet_w, sheet_h = "A4", 297.0, 210.0
    else:
        paper, sheet_w, sheet_h = "A3", 420.0, 297.0

    # Group components by functional column.
    cols: dict[int, list[SchNetlistComponent]] = {}
    for ref, comp in sorted(netlist.components.items()):
        sdef = sym_defs[(comp.lib, comp.part)]
        col = _classify_column(comp, sdef, netlist)
        cols.setdefault(col, []).append(comp)

    active_cols = sorted(cols.keys())
    num_cols = max(1, len(active_cols))

    left_margin = 40.64
    right_margin = 35.56
    top_margin = 43.18
    bottom_margin = 38.10  # Leaves room for KiCad title block at bottom-right.

    usable_w = sheet_w - left_margin - right_margin
    usable_h = sheet_h - top_margin - bottom_margin

    placed: list[PlacedSymbol] = []
    for c_idx, col_id in enumerate(active_cols):
        comps = cols[col_id]
        # Sort so larger ICs sit centered nicely and passive caps stack neatly.
        comps.sort(key=lambda c: (-len(sym_defs[(c.lib, c.part)].pins), c.ref))

        if num_cols == 1:
            col_x = snap(sheet_w / 2.0)
        else:
            col_x = snap(left_margin + usable_w * (c_idx / (num_cols - 1)))

        # Compute vertical positions with generous clearance.
        heights = []
        for comp in comps:
            b = sym_defs[(comp.lib, comp.part)].bbox
            heights.append(max(20.32, (b[3] - b[1]) + 17.78))

        total_h = sum(heights)
        # If column is tall, compress slightly; otherwise center vertically.
        if total_h > usable_h and len(comps) > 1:
            step_scale = usable_h / total_h
            heights = [max(17.78, h * step_scale) for h in heights]
            total_h = sum(heights)

        cur_y = top_margin + max(0.0, (usable_h - total_h) / 2.0)

        for comp, slot_h in zip(comps, heights):
            sdef = sym_defs[(comp.lib, comp.part)]
            cy = snap(cur_y + slot_h / 2.0)
            # Rotate left-column input connectors 180° so their pins face RIGHT into the circuit.
            rot = 0.0
            if col_id == 0 and sdef.pins and all(p.angle == 0.0 for p in sdef.pins):
                rot = 180.0

            placed_pins: list[PlacedPin] = []
            for pdef in sdef.pins:
                px, py, odx, ody = _pin_sheet_pos(col_x, cy, rot, pdef)
                net_info = netlist.pin_to_net.get((comp.ref, pdef.num))
                nc, nn = net_info if net_info else (0, "")
                placed_pins.append(
                    PlacedPin(
                        ref=comp.ref,
                        pin_num=pdef.num,
                        pin_name=pdef.name,
                        electrical_type=pdef.electrical_type,
                        net_code=nc,
                        net_name=nn,
                        x=px,
                        y=py,
                        out_dx=odx,
                        out_dy=ody,
                    )
                )

            body_box = _compute_body_box(col_x, cy, sdef, rot)
            placed.append(
                PlacedSymbol(
                    ref=comp.ref,
                    value=comp.value,
                    footprint=comp.footprint,
                    sym_def=sdef,
                    x=col_x,
                    y=cy,
                    rotation=rot,
                    pins=placed_pins,
                    body_box=body_box,
                )
            )
            cur_y += slot_h

    return placed, paper, sheet_w, sheet_h


# ---------------------------------------------------------------------------
# Orthogonal Manhattan Schematic Wire Router (2.54 mm grid)
# ---------------------------------------------------------------------------


@dataclass
class SchWire:
    x1: float
    y1: float
    x2: float
    y2: float
    net_code: int


@dataclass
class SchLabel:
    text: str
    x: float
    y: float
    angle: float = 0.0


class SchematicRouter:
    """Routes orthogonal 1.27mm-grid schematic wires avoiding symbol bodies and other-net overlaps."""

    def __init__(
        self,
        sheet_w: float,
        sheet_h: float,
        symbols: list[PlacedSymbol],
    ) -> None:
        self.sheet_w = sheet_w
        self.sheet_h = sheet_h
        self.nx = int(round(sheet_w / WIRE_GRID)) + 1
        self.ny = int(round(sheet_h / WIRE_GRID)) + 1
        self.symbols = symbols

        # Track occupied grid edges by net_code so different nets NEVER share collinear edges
        # or touch at vertices, while allowing clean perpendicular crossings (no junction!).
        self.h_edge_net: dict[tuple[int, int], int] = {}  # (gx, gy) -> segment to (gx+1, gy)
        self.v_edge_net: dict[tuple[int, int], int] = {}  # (gx, gy) -> segment to (gx, gy+1)
        self.node_net: dict[tuple[int, int], set[int]] = {}

        # Pin locations map (gx, gy) -> set of net_codes owning that pin
        self.pin_cells: dict[tuple[int, int], set[int]] = {}
        self.body_blocked: set[tuple[int, int]] = set()

        for sym in symbols:
            for p in sym.pins:
                g = self.to_grid(p.x, p.y)
                self.pin_cells.setdefault(g, set()).add(p.net_code)

            x1, y1, x2, y2 = sym.body_box
            gx0 = max(1, int(math.floor(x1 / WIRE_GRID)))
            gx1 = min(self.nx - 2, int(math.ceil(x2 / WIRE_GRID)))
            gy0 = max(1, int(math.floor(y1 / WIRE_GRID)))
            gy1 = min(self.ny - 2, int(math.ceil(y2 / WIRE_GRID)))
            for gx in range(gx0, gx1 + 1):
                for gy in range(gy0, gy1 + 1):
                    if (gx, gy) not in self.pin_cells:
                        self.body_blocked.add((gx, gy))

        self.wires: list[SchWire] = []
        self.labels: list[SchLabel] = []
        self.no_connects: list[tuple[float, float]] = []

    def to_grid(self, x: float, y: float) -> tuple[int, int]:
        return (int(round(x / WIRE_GRID)), int(round(y / WIRE_GRID)))

    def to_sheet(self, gx: int, gy: int) -> tuple[float, float]:
        return (round(gx * WIRE_GRID, 2), round(gy * WIRE_GRID, 2))

    def _record_step(self, a: tuple[int, int], b: tuple[int, int], net_code: int) -> None:
        ax, ay = a
        bx, by = b
        if ay == by:
            lo = min(ax, bx)
            self.h_edge_net[(lo, ay)] = net_code
        elif ax == bx:
            lo = min(ay, by)
            self.v_edge_net[(ax, lo)] = net_code
        self.node_net.setdefault(a, set()).add(net_code)
        self.node_net.setdefault(b, set()).add(net_code)

    def add_grid_path(self, path: list[tuple[int, int]], net_code: int) -> None:
        """Record a grid path and emit collapsed straight wire segments."""
        if len(path) < 2:
            return
        for i in range(len(path) - 1):
            self._record_step(path[i], path[i + 1], net_code)

        # Collapse collinear grid steps into minimal KiCad (wire ...) segments.
        run_start = path[0]
        prev = path[0]
        prev_dir: tuple[int, int] | None = None
        for pt in path[1:]:
            d = (pt[0] - prev[0], pt[1] - prev[1])
            if prev_dir is not None and d != prev_dir:
                x1, y1 = self.to_sheet(*run_start)
                x2, y2 = self.to_sheet(*prev)
                if (x1, y1) != (x2, y2):
                    self.wires.append(SchWire(x1, y1, x2, y2, net_code))
                run_start = prev
            prev_dir = d
            prev = pt
        x1, y1 = self.to_sheet(*run_start)
        x2, y2 = self.to_sheet(*prev)
        if (x1, y1) != (x2, y2):
            self.wires.append(SchWire(x1, y1, x2, y2, net_code))

    def _step_allowed(
        self,
        cur: tuple[int, int],
        nxt: tuple[int, int],
        net_code: int,
        goal: tuple[int, int],
        prev_dir: int,
        cur_dir: int,
    ) -> tuple[bool, float]:
        """Check whether moving from cur -> nxt is legal for net_code and return extra cost."""
        nx_c, ny_c = nxt
        if not (8 <= nx_c <= self.nx - 10 and 8 <= ny_c <= self.ny - 12):
            return False, 0.0

        # Never step into a symbol body (unless exact goal pin).
        if nxt != goal and nxt in self.body_blocked:
            return False, 0.0

        # Never step onto a pin belonging to another net.
        pin_owners = self.pin_cells.get(nxt)
        if pin_owners and net_code not in pin_owners:
            return False, 0.0

        # Check edge collision with another net (collinear overlap is strictly forbidden!).
        cx, cy = cur
        if cy == ny_c:
            edge_owner = self.h_edge_net.get((min(cx, nx_c), cy))
        else:
            edge_owner = self.v_edge_net.get((cx, min(cy, ny_c)))

        if edge_owner is not None and edge_owner != net_code:
            return False, 0.0

        # Check vertex collision at `cur` when turning onto another net's wire!
        # In KiCad, two perpendicular wires crossing straight through a point do NOT connect
        # (unless a junction dot is added), whereas turning 90° at another net's wire OR
        # ending on another net's wire WOULD short or look ambiguous.
        cur_other_nets = self.node_net.get(cur, set()) - {net_code}
        if cur_other_nets and prev_dir != -1 and prev_dir != cur_dir:
            return False, 0.0

        # Also disallow ending a wire (at goal) on another net's node.
        nxt_other_nets = self.node_net.get(nxt, set()) - {net_code}
        if nxt == goal and nxt_other_nets:
            return False, 0.0

        extra_cost = 0.0
        # Reward sharing same-net edges (clean bus/tree merging!).
        if edge_owner == net_code:
            extra_cost -= 0.4
        # Penalize crossing another net (so crossings are minimized).
        if nxt_other_nets:
            extra_cost += 6.0
        return True, extra_cost

    def route_net_pins(
        self,
        pins: list[PlacedPin],
        net_code: int,
        net_name: str,
        add_label: bool = True,
    ) -> bool:
        """Route a multi-pin net cleanly using orthogonal grid A* over an MST."""
        if len(pins) < 2:
            return True

        # Compute MST over pins by Manhattan distance.
        n = len(pins)
        in_tree = [False] * n
        in_tree[0] = True
        edges: list[tuple[int, int]] = []
        for _ in range(n - 1):
            best = None
            best_d = float("inf")
            for u in range(n):
                if not in_tree[u]:
                    continue
                for v in range(n):
                    if in_tree[v]:
                        continue
                    d = abs(pins[u].x - pins[v].x) + abs(pins[u].y - pins[v].y)
                    if d < best_d:
                        best_d = d
                        best = (u, v)
            if best is None:
                break
            in_tree[best[1]] = True
            edges.append(best)

        all_ok = True
        label_pt: tuple[float, float] | None = None

        for u, v in edges:
            pa, pb = pins[u], pins[v]
            start = self.to_grid(pa.x, pa.y)
            goal = self.to_grid(pb.x, pb.y)
            path = self._astar(start, goal, net_code, pa.out_dx, pa.out_dy)
            if path:
                self.add_grid_path(path, net_code)
                if label_pt is None:
                    # Pick an exact interior grid vertex on a horizontal segment of this path.
                    for i in range(len(path) - 1):
                        if path[i][1] == path[i + 1][1]:
                            # Prefer a point not shared with another net.
                            cand = path[i + 1] if i + 1 < len(path) - 1 else path[i]
                            if not (self.node_net.get(cand, set()) - {net_code}):
                                label_pt = self.to_sheet(*cand)
                                break
                    if label_pt is None and len(path) >= 2:
                        label_pt = self.to_sheet(*path[len(path) // 2])
            else:
                all_ok = False

        if add_label and net_name and not net_name.startswith("N$") and label_pt is not None:
            self.labels.append(SchLabel(text=net_name, x=label_pt[0], y=label_pt[1], angle=0.0))

        return all_ok

    def _astar(
        self,
        start: tuple[int, int],
        goal: tuple[int, int],
        net_code: int,
        pref_dx: int = 0,
        pref_dy: int = 0,
    ) -> list[tuple[int, int]] | None:
        if start == goal:
            return [start]

        dirs = ((1, 0), (-1, 0), (0, 1), (0, -1))
        pq: list[tuple[float, float, int, int, int]] = []
        g_cost: dict[tuple[int, int, int], float] = {}
        parent: dict[tuple[int, int, int], tuple[int, int, int] | None] = {}

        init_state = (start[0], start[1], -1)
        g_cost[init_state] = 0.0
        parent[init_state] = None
        h0 = abs(start[0] - goal[0]) + abs(start[1] - goal[1])
        heapq.heappush(pq, (float(h0), 0.0, start[0], start[1], -1))

        found: tuple[int, int, int] | None = None
        expansions = 0
        max_exp = 60000

        while pq and expansions < max_exp:
            _, cur_g, cx, cy, pdir = heapq.heappop(pq)
            state = (cx, cy, pdir)
            if cur_g > g_cost.get(state, float("inf")) + 1e-9:
                continue
            if (cx, cy) == goal:
                found = state
                break
            expansions += 1

            for d_idx, (dx, dy) in enumerate(dirs):
                nxt = (cx + dx, cy + dy)
                ok, extra = self._step_allowed((cx, cy), nxt, net_code, goal, pdir, d_idx)
                if not ok:
                    continue
                bend = 1.2 if (pdir != -1 and pdir != d_idx) else 0.0
                # Strongly prefer stepping OUTWARD from the start pin on step 1.
                outward_bonus = 0.0
                if pdir == -1 and (pref_dx or pref_dy):
                    if (dx, dy) != (pref_dx, pref_dy):
                        outward_bonus = 3.0
                ng = cur_g + max(0.2, 1.0 + extra) + bend + outward_bonus
                nxt_state = (nxt[0], nxt[1], d_idx)
                if ng < g_cost.get(nxt_state, float("inf")):
                    g_cost[nxt_state] = ng
                    parent[nxt_state] = state
                    h = abs(nxt[0] - goal[0]) + abs(nxt[1] - goal[1])
                    heapq.heappush(pq, (ng + h, ng, nxt[0], nxt[1], d_idx))

        if found is None:
            return None

        pts: list[tuple[int, int]] = []
        cur: tuple[int, int, int] | None = found
        while cur is not None:
            pts.append((cur[0], cur[1]))
            cur = parent[cur]
        pts.reverse()
        return pts

    def compute_junctions(self) -> list[tuple[float, float]]:
        """Return exact (x, y) sheet coordinates for every T-junction / 3+-way same-net node."""
        degree: dict[tuple[int, int, int], int] = {}

        def _inc(gx: int, gy: int, nc: int) -> None:
            key = (gx, gy, nc)
            degree[key] = degree.get(key, 0) + 1

        for (gx, gy), nc in self.h_edge_net.items():
            _inc(gx, gy, nc)
            _inc(gx + 1, gy, nc)
        for (gx, gy), nc in self.v_edge_net.items():
            _inc(gx, gy, nc)
            _inc(gx, gy + 1, nc)

        junctions: list[tuple[float, float]] = []
        seen: set[tuple[int, int]] = set()
        for (gx, gy, nc), deg in degree.items():
            # A junction is needed if >= 3 same-net wire segments meet at (gx, gy),
            # OR if a pin sits in the middle of a wire (deg >= 2 at a pin cell of same net).
            has_pin = nc in self.pin_cells.get((gx, gy), set())
            if (deg >= 3 or (has_pin and deg >= 2)) and (gx, gy) not in seen:
                # Only need junction at pin if wires enter from opposite/multiple directions (deg>=2).
                seen.add((gx, gy))
                junctions.append(self.to_sheet(gx, gy))
        return junctions


# ---------------------------------------------------------------------------
# Full KiCad 10 .kicad_sch serializer
# ---------------------------------------------------------------------------


def _serialize_placed_symbol(
    sym: PlacedSymbol,
    project_name: str,
    root_uuid: str,
) -> list[Any]:
    sym_uuid = str(uuid.uuid4())
    at_node = [Atom("at"), Atom(f"{sym.x:.2f}"), Atom(f"{sym.y:.2f}"), Atom(f"{int(sym.rotation)}")]

    (ref_dx, ref_dy, ref_just), (val_dx, val_dy, val_just) = _clean_text_offsets(
        sym.sym_def, sym.rotation
    )
    ref_x = round(sym.x + ref_dx, 2)
    ref_y = round(sym.y + ref_dy, 2)
    val_x = round(sym.x + val_dx, 2)
    val_y = round(sym.y + val_dy, 2)

    ref_effects: list[Any] = [
        Atom("effects"),
        [Atom("font"), [Atom("size"), Atom("1.27"), Atom("1.27")]],
    ]
    if ref_just != "center":
        ref_effects.append([Atom("justify"), Atom(ref_just)])
    if sym.is_power:
        ref_effects.append([Atom("hide"), Atom("yes")])

    ref_prop: list[Any] = [
        Atom("property"),
        QStr("Reference"),
        QStr(sym.ref),
        [Atom("at"), Atom(f"{ref_x:.2f}"), Atom(f"{ref_y:.2f}"), Atom("0")],
        ref_effects,
    ]

    val_effects: list[Any] = [
        Atom("effects"),
        [Atom("font"), [Atom("size"), Atom("1.27"), Atom("1.27")]],
    ]
    if val_just != "center":
        val_effects.append([Atom("justify"), Atom(val_just)])

    val_prop: list[Any] = [
        Atom("property"),
        QStr("Value"),
        QStr(sym.value),
        [Atom("at"), Atom(f"{val_x:.2f}"), Atom(f"{val_y:.2f}"), Atom("0")],
        val_effects,
    ]

    fp_prop: list[Any] = [
        Atom("property"),
        QStr("Footprint"),
        QStr(sym.footprint),
        [Atom("at"), Atom(f"{sym.x:.2f}"), Atom(f"{sym.y:.2f}"), Atom("0")],
        [
            Atom("effects"),
            [Atom("font"), [Atom("size"), Atom("1.27"), Atom("1.27")]],
            [Atom("hide"), Atom("yes")],
        ],
    ]

    ds_prop: list[Any] = [
        Atom("property"),
        QStr("Datasheet"),
        QStr(""),
        [Atom("at"), Atom(f"{sym.x:.2f}"), Atom(f"{sym.y:.2f}"), Atom("0")],
        [
            Atom("effects"),
            [Atom("font"), [Atom("size"), Atom("1.27"), Atom("1.27")]],
            [Atom("hide"), Atom("yes")],
        ],
    ]

    node: list[Any] = [
        Atom("symbol"),
        [Atom("lib_id"), QStr(sym.sym_def.lib_id)],
        at_node,
        [Atom("unit"), Atom(str(sym.unit))],
        [Atom("exclude_from_sim"), Atom("no")],
        [Atom("in_bom"), Atom("yes" if sym.in_bom else "no")],
        [Atom("on_board"), Atom("yes" if sym.on_board else "no")],
        [Atom("dnp"), Atom("no")],
        [Atom("fields_autoplaced"), Atom("yes")],
        [Atom("uuid"), QStr(sym_uuid)],
        ref_prop,
        val_prop,
        fp_prop,
        ds_prop,
    ]

    for p in sym.sym_def.pins:
        node.append([Atom("pin"), QStr(p.num), [Atom("uuid"), QStr(str(uuid.uuid4()))]])

    node.append(
        [
            Atom("instances"),
            [
                Atom("project"),
                QStr(project_name),
                [
                    Atom("path"),
                    QStr(f"/{root_uuid}"),
                    [Atom("reference"), QStr(sym.ref)],
                    [Atom("unit"), Atom(str(sym.unit))],
                ],
            ],
        ]
    )
    return node


def build_kicad_schematic(
    project_name: str,
    netlist_path: Path,
    symbol_dirs: list[Path],
) -> tuple[str, dict[str, Any]]:
    """Build a complete KiCad 10 .kicad_sch file from a verified SKiDL .net netlist."""
    netlist = parse_netlist_for_schematic(netlist_path)
    if not netlist.components:
        raise ValueError("Netlist contains no components.")

    # Load and flatten every needed symbol + power:GND and power:PWR_FLAG.
    sym_defs: dict[tuple[str, str], SymDef] = {}
    for comp in netlist.components.values():
        key = (comp.lib, comp.part)
        if key not in sym_defs:
            sym_defs[key] = load_kicad_symbol(symbol_dirs, comp.lib, comp.part)

    gnd_sym = load_kicad_symbol(symbol_dirs, "power", "GND")
    pwr_flag_sym = load_kicad_symbol(symbol_dirs, "power", "PWR_FLAG")
    sym_defs[("power", "GND")] = gnd_sym
    sym_defs[("power", "PWR_FLAG")] = pwr_flag_sym

    placed_symbols, paper, sheet_w, sheet_h = place_schematic_symbols(netlist, sym_defs)
    router = SchematicRouter(sheet_w, sheet_h, placed_symbols)

    # Group all placed pins by net_code.
    pins_by_net: dict[int, list[PlacedPin]] = {}
    for sym in placed_symbols:
        for p in sym.pins:
            if p.net_code > 0:
                pins_by_net.setdefault(p.net_code, []).append(p)
            else:
                # Explicitly mark unconnected pins with KiCad no_connect X-marker.
                router.no_connects.append((p.x, p.y))

    power_instances: list[PlacedSymbol] = []
    pwr_idx = 1
    flg_idx = 1
    unrouted_nets: list[str] = []

    def _add_power_sym(
        sdef: SymDef, ref_prefix: str, idx: int, value: str, x: float, y: float
    ) -> PlacedSymbol:
        return PlacedSymbol(
            ref=f"{ref_prefix}{idx:02d}",
            value=value,
            footprint="",
            sym_def=sdef,
            x=round(x, 2),
            y=round(y, 2),
            rotation=0.0,
            pins=[],
            body_box=(x - 1.27, y - 1.27, x + 1.27, y + 1.27),
            is_power=True,
            in_bom=False,
            on_board=False,
        )

    # 1. Wire GND pins cleanly to local power:GND symbols (short orthogonal stub + GND symbol).
    gnd_flag_placed = False
    for code, net_pins in sorted(pins_by_net.items()):
        net_name = netlist.nets[code].name if code in netlist.nets else net_pins[0].net_name
        if not _is_gnd_net(net_name):
            continue

        for p in net_pins:
            pg = router.to_grid(p.x, p.y)
            # Step 2-4 WIRE_GRID units (2.54-5.08mm) outward to place the GND triangle cleanly.
            if p.out_dy == 1:
                gnd_g = (pg[0], pg[1] + 2)
                path = [pg, (pg[0], pg[1] + 1), gnd_g]
            elif p.out_dy == -1:
                gnd_g = (pg[0] + 4, pg[1] + 2)
                path = [
                    pg,
                    (pg[0], pg[1] - 1),
                    (pg[0], pg[1] - 2),
                    (pg[0] + 1, pg[1] - 2),
                    (pg[0] + 2, pg[1] - 2),
                    (pg[0] + 3, pg[1] - 2),
                    (pg[0] + 4, pg[1] - 2),
                    (pg[0] + 4, pg[1] - 1),
                    (pg[0] + 4, pg[1]),
                    (pg[0] + 4, pg[1] + 1),
                    gnd_g,
                ]
            else:
                dx = p.out_dx or 1
                gnd_g = (pg[0] + dx * 3, pg[1] + 2)
                path = [
                    pg,
                    (pg[0] + dx, pg[1]),
                    (pg[0] + dx * 2, pg[1]),
                    (pg[0] + dx * 3, pg[1]),
                    (pg[0] + dx * 3, pg[1] + 1),
                    gnd_g,
                ]

            router.add_grid_path(path, code)
            gx_s, gy_s = router.to_sheet(*gnd_g)
            power_instances.append(_add_power_sym(gnd_sym, "#PWR", pwr_idx, "GND", gx_s, gy_s))
            pwr_idx += 1
            # Reserve small clearance below the GND triangle so later wires route cleanly around it.
            for bx in range(gnd_g[0] - 1, gnd_g[0] + 2):
                for by in range(gnd_g[1], gnd_g[1] + 4):
                    if (bx, by) not in router.pin_cells:
                        router.body_blocked.add((bx, by))

        # Place ONE tidy GND + PWR_FLAG pair in the quiet bottom-left legend area.
        if not gnd_flag_placed:
            lx, ly = snap(38.10), snap(sheet_h - 33.02)
            lg = router.to_grid(lx, ly)
            fg = (lg[0], lg[1] - 2)
            router.add_grid_path([lg, (lg[0], lg[1] - 1), fg], code)
            power_instances.append(_add_power_sym(gnd_sym, "#PWR", pwr_idx, "GND", lx, ly))
            pwr_idx += 1
            fx_s, fy_s = router.to_sheet(*fg)
            power_instances.append(
                _add_power_sym(pwr_flag_sym, "#FLG", flg_idx, "PWR_FLAG", fx_s, fy_s)
            )
            flg_idx += 1
            gnd_flag_placed = True

    # 2. Route all signal nets first, then non-GND power rails (with PWR_FLAG if passively driven).
    def _net_order(code: int) -> tuple[int, int]:
        name = netlist.nets[code].name if code in netlist.nets else ""
        return (1 if _is_power_net(name) else 0, len(pins_by_net[code]))

    for code in sorted(pins_by_net.keys(), key=_net_order):
        net_pins = pins_by_net[code]
        net_name = netlist.nets[code].name if code in netlist.nets else net_pins[0].net_name
        if _is_gnd_net(net_name):
            continue

        ok = router.route_net_pins(net_pins, code, net_name, add_label=True)
        if not ok:
            unrouted_nets.append(net_name)

        # If this net contains a power_in pin but NO power_out pin (e.g. VIN_5V from header J1),
        # attach a PWR_FLAG cleanly onto the rail so KiCad 10 ERC passes with 0 errors.
        pin_types = {p.electrical_type for p in net_pins}
        if "power_in" in pin_types and "power_out" not in pin_types:
            # Attach PWR_FLAG off the first passive connector pin (or first pin) on this rail.
            anchor = next((p for p in net_pins if p.electrical_type == "passive"), net_pins[0])
            ag = router.to_grid(anchor.x, anchor.y)
            dx = anchor.out_dx or 1
            fg = (ag[0] + dx * 4, ag[1] - 4)
            path = router._astar(ag, fg, code, anchor.out_dx, anchor.out_dy)
            if path:
                router.add_grid_path(path, code)
                fx_s, fy_s = router.to_sheet(*fg)
                power_instances.append(
                    _add_power_sym(pwr_flag_sym, "#FLG", flg_idx, "PWR_FLAG", fx_s, fy_s)
                )
                flg_idx += 1

    # Assemble KiCad 10 .kicad_sch S-expression.
    root_uuid = str(uuid.uuid4())
    lib_symbols_node: list[Any] = [Atom("lib_symbols")]
    for key in sorted(sym_defs.keys()):
        lib_symbols_node.append(sym_defs[key].sexp)

    sch_root: list[Any] = [
        Atom("kicad_sch"),
        [Atom("version"), Atom("20250114")],
        [Atom("generator"), QStr("pcbaidesigner")],
        [Atom("generator_version"), QStr("0.1.0")],
        [Atom("uuid"), QStr(root_uuid)],
        [Atom("paper"), QStr(paper)],
        [
            Atom("title_block"),
            [Atom("title"), QStr(project_name)],
            [Atom("company"), QStr("PCBAIDesigner")],
        ],
        lib_symbols_node,
    ]

    # Junctions
    junctions = router.compute_junctions()
    for jx, jy in junctions:
        sch_root.append(
            [
                Atom("junction"),
                [Atom("at"), Atom(f"{jx:.2f}"), Atom(f"{jy:.2f}")],
                [Atom("diameter"), Atom("0")],
                [Atom("color"), Atom("0"), Atom("0"), Atom("0"), Atom("0")],
                [Atom("uuid"), QStr(str(uuid.uuid4()))],
            ]
        )

    # No-connect markers
    for nx_p, ny_p in router.no_connects:
        sch_root.append(
            [
                Atom("no_connect"),
                [Atom("at"), Atom(f"{nx_p:.2f}"), Atom(f"{ny_p:.2f}")],
                [Atom("uuid"), QStr(str(uuid.uuid4()))],
            ]
        )

    # Wires
    for w in router.wires:
        sch_root.append(
            [
                Atom("wire"),
                [
                    Atom("pts"),
                    [Atom("xy"), Atom(f"{w.x1:.2f}"), Atom(f"{w.y1:.2f}")],
                    [Atom("xy"), Atom(f"{w.x2:.2f}"), Atom(f"{w.y2:.2f}")],
                ],
                [Atom("stroke"), [Atom("width"), Atom("0")], [Atom("type"), Atom("default")]],
                [Atom("uuid"), QStr(str(uuid.uuid4()))],
            ]
        )

    # Net labels placed directly on routed wires
    for lbl in router.labels:
        sch_root.append(
            [
                Atom("label"),
                QStr(lbl.text),
                [Atom("at"), Atom(f"{lbl.x:.2f}"), Atom(f"{lbl.y:.2f}"), Atom(f"{int(lbl.angle)}")],
                [Atom("fields_autoplaced"), Atom("yes")],
                [
                    Atom("effects"),
                    [Atom("font"), [Atom("size"), Atom("1.27"), Atom("1.27")]],
                    [Atom("justify"), Atom("left"), Atom("bottom")],
                ],
                [Atom("uuid"), QStr(str(uuid.uuid4()))],
            ]
        )

    # Circuit symbols + Power/PWR_FLAG symbols
    for sym in placed_symbols + power_instances:
        sch_root.append(_serialize_placed_symbol(sym, project_name, root_uuid))

    sch_root.append(
        [
            Atom("sheet_instances"),
            [Atom("path"), QStr("/"), [Atom("page"), QStr("1")]],
        ]
    )

    stats = {
        "paper": paper,
        "component_count": len(placed_symbols),
        "power_symbol_count": len(power_instances),
        "wire_count": len(router.wires),
        "junction_count": len(junctions),
        "label_count": len(router.labels),
        "no_connect_count": len(router.no_connects),
        "unrouted_nets": unrouted_nets,
    }
    return format_sexp(sch_root) + "\n", stats
