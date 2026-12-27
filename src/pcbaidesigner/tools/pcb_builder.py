"""KiCad 10 S-expression PCB builder, netlist parser, courtyard checker, and 2-layer A* router."""

from __future__ import annotations

import heapq
import math
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


# ---------------------------------------------------------------------------
# Lightweight KiCad S-expression parser & serializer (preserves quoted atoms)
# ---------------------------------------------------------------------------


class QStr(str):
    """A quoted string atom in a KiCad S-expression."""


class Atom(str):
    """An unquoted symbol/number atom in a KiCad S-expression."""


SexpNode = list[Any] | QStr | Atom


def parse_sexp(text: str) -> SexpNode:
    """Parse a KiCad S-expression string into nested Python lists of Atom/QStr."""
    tokens: list[tuple[str, str]] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in " \t\r\n":
            i += 1
        elif ch == "(":
            tokens.append(("(", "("))
            i += 1
        elif ch == ")":
            tokens.append((")", ")"))
            i += 1
        elif ch == '"':
            j = i + 1
            buf: list[str] = []
            while j < n:
                c = text[j]
                if c == "\\" and j + 1 < n:
                    nxt = text[j + 1]
                    if nxt == "n":
                        buf.append("\n")
                    elif nxt == "t":
                        buf.append("\t")
                    elif nxt == "r":
                        buf.append("\r")
                    else:
                        buf.append(nxt)
                    j += 2
                elif c == '"':
                    j += 1
                    break
                else:
                    buf.append(c)
                    j += 1
            tokens.append(("Q", "".join(buf)))
            i = j
        else:
            j = i
            while j < n and text[j] not in ' \t\r\n()"':
                j += 1
            tokens.append(("A", text[i:j]))
            i = j

    stack: list[list[Any]] = [[]]
    for kind, val in tokens:
        if kind == "(":
            node: list[Any] = []
            stack[-1].append(node)
            stack.append(node)
        elif kind == ")":
            if len(stack) > 1:
                stack.pop()
        elif kind == "Q":
            stack[-1].append(QStr(val))
        else:
            stack[-1].append(Atom(val))

    if not stack[0]:
        raise ValueError("Empty S-expression")
    return stack[0][0]


def _escape_qstr(val: str) -> str:
    return (
        '"'
        + val.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
        + '"'
    )


def format_sexp(node: SexpNode, indent: int = 0) -> str:
    """Format an S-expression tree cleanly in KiCad style."""
    if isinstance(node, QStr):
        return _escape_qstr(str(node))
    if isinstance(node, Atom):
        return str(node)
    if not isinstance(node, list):
        return str(node)
    if not node:
        return "()"

    has_sublist = any(isinstance(x, list) for x in node)
    if not has_sublist:
        return "(" + " ".join(format_sexp(x) for x in node) + ")"

    # Keep short leaf-head lists with 1-2 simple sublists readable.
    tab = "\t" * indent
    next_tab = "\t" * (indent + 1)
    parts: list[str] = []
    # Keep leading scalar tokens on the opening line.
    idx = 0
    head_scalars: list[str] = []
    while idx < len(node) and not isinstance(node[idx], list):
        head_scalars.append(format_sexp(node[idx]))
        idx += 1
    first_line = "(" + " ".join(head_scalars)
    if idx == len(node):
        return first_line + ")"

    parts.append(first_line)
    for child in node[idx:]:
        parts.append(next_tab + format_sexp(child, indent + 1))
    return "\n".join(parts) + "\n" + tab + ")"


def find_children(node: list[Any], tag: str) -> list[list[Any]]:
    return [c for c in node if isinstance(c, list) and c and str(c[0]) == tag]


def find_child(node: list[Any], tag: str) -> list[Any] | None:
    for c in node:
        if isinstance(c, list) and c and str(c[0]) == tag:
            return c
    return None


def _replace_uuids(node: Any) -> None:
    """Regenerate all (uuid "...") values in-place so duplicate footprints never collide."""
    if not isinstance(node, list):
        return
    if len(node) == 2 and str(node[0]) == "uuid":
        node[1] = QStr(str(uuid.uuid4()))
        return
    for item in node:
        if isinstance(item, list):
            _replace_uuids(item)


# ---------------------------------------------------------------------------
# Netlist & PCB data models
# ---------------------------------------------------------------------------


@dataclass
class NetlistComponent:
    ref: str
    value: str
    footprint: str


@dataclass
class NetlistNet:
    code: int
    name: str
    nodes: list[tuple[str, str]]  # (ref, pin_num)


@dataclass
class NetlistData:
    components: dict[str, NetlistComponent]
    nets: dict[int, NetlistNet]
    pin_to_net: dict[tuple[str, str], tuple[int, str]]


@dataclass
class PadInfo:
    ref: str
    pad_num: str
    net_code: int
    net_name: str
    x: float
    y: float
    width: float
    height: float
    pad_type: str  # "smd" | "thru_hole" | "np_thru_hole"
    layers: list[str]

    @property
    def is_thru_hole(self) -> bool:
        return self.pad_type in ("thru_hole", "np_thru_hole") or "*.Cu" in self.layers

    @property
    def has_front(self) -> bool:
        return self.is_thru_hole or "F.Cu" in self.layers

    @property
    def has_back(self) -> bool:
        return self.is_thru_hole or "B.Cu" in self.layers


@dataclass
class PlacedComponent:
    ref: str
    value: str
    footprint: str
    x: float
    y: float
    rotation: float
    layer: str
    courtyard: tuple[float, float, float, float]  # xmin, ymin, xmax, ymax
    pads: list[PadInfo]
    sexp: list[Any]


@dataclass
class RouteSegment:
    net_code: int
    net_name: str
    layer: str
    width: float
    x1: float
    y1: float
    x2: float
    y2: float


@dataclass
class RouteVia:
    net_code: int
    net_name: str
    x: float
    y: float
    size: float = 0.6
    drill: float = 0.3


# ---------------------------------------------------------------------------
# Netlist parsing
# ---------------------------------------------------------------------------


def parse_kicad_netlist(netlist_path: Path) -> NetlistData:
    """Parse a KiCad S-expression .net file produced by SKiDL."""
    root = parse_sexp(netlist_path.read_text(encoding="utf-8"))
    if not isinstance(root, list):
        raise ValueError(f"Invalid netlist file: {netlist_path}")

    components: dict[str, NetlistComponent] = {}
    comps_node = find_child(root, "components")
    if comps_node:
        for comp in find_children(comps_node, "comp"):
            ref_n = find_child(comp, "ref")
            val_n = find_child(comp, "value")
            fp_n = find_child(comp, "footprint")
            if not ref_n or len(ref_n) < 2:
                continue
            ref = str(ref_n[1])
            val = str(val_n[1]) if val_n and len(val_n) >= 2 else ""
            fp = str(fp_n[1]) if fp_n and len(fp_n) >= 2 else ""
            components[ref] = NetlistComponent(ref=ref, value=val, footprint=fp)

    nets: dict[int, NetlistNet] = {}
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
            nets[code] = NetlistNet(code=code, name=name, nodes=nodes)

    return NetlistData(components=components, nets=nets, pin_to_net=pin_to_net)


# ---------------------------------------------------------------------------
# Footprint loading, coordinate transform, and courtyard computation
# ---------------------------------------------------------------------------


def local_to_world(
    fx: float, fy: float, rot_deg: float, lx: float, ly: float
) -> tuple[float, float]:
    """Transform footprint-local (lx, ly) to KiCad board world (wx, wy).

    In KiCad PCB coordinates (+X right, +Y down), positive rotation is counter-clockwise:
      wx = fx + lx * cos(theta) + ly * sin(theta)
      wy = fy - lx * sin(theta) + ly * cos(theta)
    """
    rad = math.radians(rot_deg)
    c = math.cos(rad)
    s = math.sin(rad)
    return (round(fx + lx * c + ly * s, 4), round(fy - lx * s + ly * c, 4))


def resolve_footprint_file(footprint_dir: Path, fp_spec: str) -> Path:
    """Resolve 'Library:Footprint' to its .kicad_mod file path."""
    if ":" not in fp_spec:
        raise FileNotFoundError(
            f"Footprint '{fp_spec}' must be in 'Library:Footprint' format."
        )
    lib, fp_name = fp_spec.split(":", 1)
    path = footprint_dir / f"{lib}.pretty" / f"{fp_name}.kicad_mod"
    if not path.is_file():
        raise FileNotFoundError(f"Footprint file not found: {path}")
    return path


def _extract_local_courtyard_points(fp_sexp: list[Any]) -> list[tuple[float, float]]:
    pts: list[tuple[float, float]] = []
    for tag in ("fp_line", "fp_rect"):
        for item in find_children(fp_sexp, tag):
            layer_n = find_child(item, "layer")
            if not layer_n or len(layer_n) < 2:
                continue
            layer = str(layer_n[1])
            if layer not in ("F.CrtYd", "B.CrtYd"):
                continue
            st = find_child(item, "start")
            en = find_child(item, "end")
            if st and en and len(st) >= 3 and len(en) >= 3:
                x1, y1 = float(str(st[1])), float(str(st[2]))
                x2, y2 = float(str(en[1])), float(str(en[2]))
                pts.extend([(x1, y1), (x2, y2), (x1, y2), (x2, y1)])
    for item in find_children(fp_sexp, "fp_poly"):
        layer_n = find_child(item, "layer")
        if layer_n and str(layer_n[1]) in ("F.CrtYd", "B.CrtYd"):
            pts_n = find_child(item, "pts")
            if pts_n:
                for xy in find_children(pts_n, "xy"):
                    if len(xy) >= 3:
                        pts.append((float(str(xy[1])), float(str(xy[2]))))
    for item in find_children(fp_sexp, "fp_circle"):
        layer_n = find_child(item, "layer")
        if layer_n and str(layer_n[1]) in ("F.CrtYd", "B.CrtYd"):
            c_n = find_child(item, "center")
            e_n = find_child(item, "end")
            if c_n and e_n and len(c_n) >= 3 and len(e_n) >= 3:
                cx, cy = float(str(c_n[1])), float(str(c_n[2]))
                ex, ey = float(str(e_n[1])), float(str(e_n[2]))
                r = math.hypot(ex - cx, ey - cy)
                pts.extend([(cx - r, cy - r), (cx + r, cy + r), (cx - r, cy + r), (cx + r, cy - r)])
    return pts


def load_and_place_footprint(
    comp: NetlistComponent,
    x: float,
    y: float,
    rotation: float,
    layer: str,
    footprint_dir: Path,
    pin_to_net: dict[tuple[str, str], tuple[int, str]],
    hide_reference: bool = False,
) -> PlacedComponent:
    """Load a KiCad 10 .kicad_mod, assign ref/value/nets, and transform to board coordinates."""
    fp_path = resolve_footprint_file(footprint_dir, comp.footprint)
    fp_sexp = parse_sexp(fp_path.read_text(encoding="utf-8"))
    if not isinstance(fp_sexp, list) or str(fp_sexp[0]) != "footprint":
        raise ValueError(f"Invalid .kicad_mod file: {fp_path}")

    # Set fully qualified footprint name.
    fp_sexp[1] = QStr(comp.footprint)

    # Strip .kicad_mod-only top-level tags that do not belong inside embedded footprints.
    strip_tags = {"version", "generator", "generator_version", "embedded_fonts", "at", "uuid"}
    cleaned: list[Any] = [fp_sexp[0], fp_sexp[1]]
    for item in fp_sexp[2:]:
        if isinstance(item, list) and item and str(item[0]) in strip_tags:
            continue
        cleaned.append(item)
    fp_sexp = cleaned

    # Ensure unique UUIDs across all embedded footprints/pads/graphics.
    _replace_uuids(fp_sexp)

    # Insert board-level layer, uuid, and placement (at x y [rot]).
    layer_node = find_child(fp_sexp, "layer")
    if layer_node and len(layer_node) >= 2:
        layer_node[1] = QStr(layer)
    else:
        fp_sexp.insert(2, [Atom("layer"), QStr(layer)])

    at_node = [Atom("at"), Atom(f"{x:.4f}"), Atom(f"{y:.4f}")]
    if abs(rotation % 360) > 1e-6:
        at_node.append(Atom(f"{rotation % 360:.2f}"))
    fp_sexp.insert(3, [Atom("uuid"), QStr(str(uuid.uuid4()))])
    fp_sexp.insert(4, at_node)

    # Update Reference and Value properties.
    for prop in find_children(fp_sexp, "property"):
        if len(prop) >= 3:
            key = str(prop[1])
            if key == "Reference":
                prop[2] = QStr(comp.ref)
                if hide_reference and not find_child(prop, "hide"):
                    prop.append([Atom("hide"), Atom("yes")])
            elif key == "Value":
                prop[2] = QStr(comp.value or comp.ref)

    # Extract pads, attach net assignments, and compute world coordinates.
    pads: list[PadInfo] = []
    pad_world_corners: list[tuple[float, float]] = []
    for pad in find_children(fp_sexp, "pad"):
        if len(pad) < 4:
            continue
        pad_num = str(pad[1])
        pad_type = str(pad[2])

        at_p = find_child(pad, "at")
        size_p = find_child(pad, "size")
        layers_p = find_child(pad, "layers")
        if not at_p or not size_p:
            continue

        lx = float(str(at_p[1]))
        ly = float(str(at_p[2]))
        local_pad_rot = float(str(at_p[3])) if len(at_p) >= 4 else 0.0
        pw = float(str(size_p[1]))
        ph = float(str(size_p[2]))
        pad_layers = [str(x) for x in layers_p[1:]] if layers_p else ["F.Cu"]

        # Adjust pad rotation in KiCad: embedded pad (at lx ly pad_rot) uses TOTAL board angle!
        # In KiCad .kicad_pcb files, a pad's rotation attribute is the absolute orientation
        # (footprint_rotation + local_pad_rotation).
        total_pad_rot = (rotation + local_pad_rot) % 360.0
        if abs(total_pad_rot) > 1e-6:
            if len(at_p) >= 4:
                at_p[3] = Atom(f"{total_pad_rot:.2f}")
            else:
                at_p.append(Atom(f"{total_pad_rot:.2f}"))

        wx, wy = local_to_world(x, y, rotation, lx, ly)

        # Effective world bounding width/height of the pad.
        rad = math.radians(total_pad_rot)
        eff_w = abs(pw * math.cos(rad)) + abs(ph * math.sin(rad))
        eff_h = abs(pw * math.sin(rad)) + abs(ph * math.cos(rad))
        pad_world_corners.extend(
            [
                (wx - eff_w / 2, wy - eff_h / 2),
                (wx + eff_w / 2, wy + eff_h / 2),
            ]
        )

        net_info = pin_to_net.get((comp.ref, pad_num))
        if net_info:
            net_code, net_name = net_info
            # Remove any stale net child before appending.
            pad[:] = [
                c
                for c in pad
                if not (isinstance(c, list) and c and str(c[0]) == "net")
            ]
            pad.append([Atom("net"), Atom(str(net_code)), QStr(net_name)])
        else:
            net_code, net_name = 0, ""

        if not find_child(pad, "uuid"):
            pad.append([Atom("uuid"), QStr(str(uuid.uuid4()))])

        pads.append(
            PadInfo(
                ref=comp.ref,
                pad_num=pad_num,
                net_code=net_code,
                net_name=net_name,
                x=wx,
                y=wy,
                width=round(eff_w, 4),
                height=round(eff_h, 4),
                pad_type=pad_type,
                layers=pad_layers,
            )
        )

    # Compute world courtyard AABB.
    local_cy = _extract_local_courtyard_points(fp_sexp)
    if local_cy:
        world_cy = [local_to_world(x, y, rotation, lx, ly) for lx, ly in local_cy]
    else:
        world_cy = pad_world_corners or [(x - 1.0, y - 1.0), (x + 1.0, y + 1.0)]

    xmin = round(min(p[0] for p in world_cy), 3)
    ymin = round(min(p[1] for p in world_cy), 3)
    xmax = round(max(p[0] for p in world_cy), 3)
    ymax = round(max(p[1] for p in world_cy), 3)

    return PlacedComponent(
        ref=comp.ref,
        value=comp.value,
        footprint=comp.footprint,
        x=round(x, 4),
        y=round(y, 4),
        rotation=round(rotation % 360.0, 2),
        layer=layer,
        courtyard=(xmin, ymin, xmax, ymax),
        pads=pads,
        sexp=fp_sexp,
    )


def check_courtyard_issues(
    placed: list[PlacedComponent],
    board_width: float,
    board_height: float,
    edge_margin: float = 0.5,
) -> dict[str, list[str]]:
    """Check courtyard overlaps between components and board edge violations."""
    overlaps: list[str] = []
    out_of_bounds: list[str] = []

    for c in placed:
        x1, y1, x2, y2 = c.courtyard
        if (
            x1 < edge_margin
            or y1 < edge_margin
            or x2 > board_width - edge_margin
            or y2 > board_height - edge_margin
        ):
            out_of_bounds.append(
                f"{c.ref} courtyard [{x1:.2f}, {y1:.2f}]..[{x2:.2f}, {y2:.2f}] "
                f"exceeds board [0, 0]..[{board_width:.2f}, {board_height:.2f}] "
                f"(margin {edge_margin}mm)"
            )

    for i in range(len(placed)):
        a = placed[i]
        ax1, ay1, ax2, ay2 = a.courtyard
        for j in range(i + 1, len(placed)):
            b = placed[j]
            if a.layer != b.layer:
                continue
            bx1, by1, bx2, by2 = b.courtyard
            if ax1 < bx2 and ax2 > bx1 and ay1 < by2 and ay2 > by1:
                overlaps.append(
                    f"{a.ref} overlaps {b.ref} "
                    f"({a.courtyard} vs {b.courtyard})"
                )

    return {"overlaps": overlaps, "out_of_bounds": out_of_bounds}


# ---------------------------------------------------------------------------
# 2-Layer Grid Octilinear A* Router + Bottom GND Plane Via Stitcher
# ---------------------------------------------------------------------------


def _is_gnd_net(name: str) -> bool:
    upper = name.strip().upper().lstrip("/")
    return upper in ("GND", "AGND", "DGND", "PGND", "VSS", "0")


def _is_power_net(name: str) -> bool:
    upper = name.strip().upper().lstrip("/")
    return _is_gnd_net(upper) or any(
        tok in upper for tok in ("VCC", "VDD", "VIN", "VOUT", "5V", "3V3", "3.3V", "12V", "PWR")
    )


def _dist(a: tuple[float, float], b: tuple[float, float]) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def _mst_edges(points: list[tuple[float, float]]) -> list[tuple[int, int]]:
    """Compute a Minimum Spanning Tree over pad indices using Prim's algorithm."""
    n = len(points)
    if n <= 1:
        return []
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
                d = _dist(points[u], points[v])
                if d < best_d:
                    best_d = d
                    best = (u, v)
        if best is None:
            break
        u, v = best
        in_tree[v] = True
        edges.append((u, v))
    return edges


def _point_to_segment_dist(
    px: float, py: float, x1: float, y1: float, x2: float, y2: float
) -> float:
    dx, dy = x2 - x1, y2 - y1
    l2 = dx * dx + dy * dy
    if l2 < 1e-12:
        return math.hypot(px - x1, py - y1)
    t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / l2))
    proj_x = x1 + t * dx
    proj_y = y1 + t * dy
    return math.hypot(px - proj_x, py - proj_y)


class GridRouter:
    """2-layer (F.Cu=0, B.Cu=1) octilinear A* PCB router with real pad/trace clearances."""

    LAYER_NAMES = ("F.Cu", "B.Cu")

    def __init__(
        self,
        board_width: float,
        board_height: float,
        all_pads: list[PadInfo],
        grid_mm: float = 0.25,
        edge_clearance: float = 0.6,
        via_size: float = 0.6,
        via_drill: float = 0.3,
    ) -> None:
        self.board_width = board_width
        self.board_height = board_height
        self.all_pads = all_pads
        self.grid_mm = grid_mm
        self.edge_clearance = edge_clearance
        self.via_size = via_size
        self.via_drill = via_drill
        self.nx = int(round(board_width / grid_mm)) + 1
        self.ny = int(round(board_height / grid_mm)) + 1

        self.segments: list[RouteSegment] = []
        self.vias: list[RouteVia] = []

    def _to_grid(self, x: float, y: float) -> tuple[int, int]:
        gx = max(0, min(self.nx - 1, int(round(x / self.grid_mm))))
        gy = max(0, min(self.ny - 1, int(round(y / self.grid_mm))))
        return gx, gy

    def _to_world(self, gx: int, gy: int) -> tuple[float, float]:
        return (round(gx * self.grid_mm, 4), round(gy * self.grid_mm, 4))

    def _build_blocked_grids(
        self,
        net_code: int,
        trace_width: float,
        clearance: float,
    ) -> list[bytearray]:
        """Mark grid cells that violate clearance to other nets' pads, traces, vias, or edges."""
        nx, ny = self.nx, self.ny
        g = self.grid_mm
        blocked = [bytearray(nx * ny), bytearray(nx * ny)]

        # Board edge keepout.
        margin_cells = int(math.ceil((self.edge_clearance + trace_width / 2.0) / g))
        for layer_idx in (0, 1):
            grid = blocked[layer_idx]
            for gy in range(ny):
                if gy < margin_cells or gy > ny - 1 - margin_cells:
                    row_off = gy * nx
                    for gx in range(nx):
                        grid[row_off + gx] = 1
                else:
                    row_off = gy * nx
                    for gx in range(min(margin_cells, nx)):
                        grid[row_off + gx] = 1
                    for gx in range(max(0, nx - margin_cells), nx):
                        grid[row_off + gx] = 1

        # Pad keepout for ALL pads belonging to other nets (and non-plated mounting holes).
        inflate = trace_width / 2.0 + clearance + g * 0.45
        for pad in self.all_pads:
            if pad.net_code == net_code and pad.net_code != 0:
                continue
            extra = max(clearance, 0.55) if pad.pad_type == "np_thru_hole" else clearance
            pad_inf = trace_width / 2.0 + extra + g * 0.45
            hw = pad.width / 2.0 + pad_inf
            hh = pad.height / 2.0 + pad_inf
            gx0 = max(0, int(math.floor((pad.x - hw) / g)))
            gx1 = min(nx - 1, int(math.ceil((pad.x + hw) / g)))
            gy0 = max(0, int(math.floor((pad.y - hh) / g)))
            gy1 = min(ny - 1, int(math.ceil((pad.y + hh) / g)))
            layers_to_block: list[int] = []
            if pad.has_front or pad.pad_type == "np_thru_hole":
                layers_to_block.append(0)
            if pad.has_back or pad.pad_type == "np_thru_hole":
                layers_to_block.append(1)
            for l_idx in layers_to_block:
                grid = blocked[l_idx]
                for gy in range(gy0, gy1 + 1):
                    row_off = gy * nx
                    for gx in range(gx0, gx1 + 1):
                        grid[row_off + gx] = 1

        # Existing segments of other nets.
        for seg in self.segments:
            if seg.net_code == net_code:
                continue
            l_idx = 0 if seg.layer == "F.Cu" else 1
            r = seg.width / 2.0 + trace_width / 2.0 + clearance + g * 0.55
            gx0 = max(0, int(math.floor((min(seg.x1, seg.x2) - r) / g)))
            gx1 = min(nx - 1, int(math.ceil((max(seg.x1, seg.x2) + r) / g)))
            gy0 = max(0, int(math.floor((min(seg.y1, seg.y2) - r) / g)))
            gy1 = min(ny - 1, int(math.ceil((max(seg.y1, seg.y2) + r) / g)))
            grid = blocked[l_idx]
            for gy in range(gy0, gy1 + 1):
                wy = gy * g
                row_off = gy * nx
                for gx in range(gx0, gx1 + 1):
                    wx = gx * g
                    if _point_to_segment_dist(wx, wy, seg.x1, seg.y1, seg.x2, seg.y2) <= r:
                        grid[row_off + gx] = 1

        # Existing vias of other nets (block both layers).
        for via in self.vias:
            if via.net_code == net_code:
                continue
            r = via.size / 2.0 + trace_width / 2.0 + clearance + g * 0.55
            gx0 = max(0, int(math.floor((via.x - r) / g)))
            gx1 = min(nx - 1, int(math.ceil((via.x + r) / g)))
            gy0 = max(0, int(math.floor((via.y - r) / g)))
            gy1 = min(ny - 1, int(math.ceil((via.y + r) / g)))
            for l_idx in (0, 1):
                grid = blocked[l_idx]
                for gy in range(gy0, gy1 + 1):
                    wy = gy * g
                    row_off = gy * nx
                    for gx in range(gx0, gx1 + 1):
                        wx = gx * g
                        if math.hypot(wx - via.x, wy - via.y) <= r:
                            grid[row_off + gx] = 1

        return blocked

    def _is_via_clear(
        self,
        wx: float,
        wy: float,
        net_code: int,
        clearance: float,
    ) -> bool:
        """Check whether a via at (wx, wy) satisfies clearance to board edges, pads, traces, and vias."""
        vr = self.via_size / 2.0
        if (
            wx < self.edge_clearance + vr
            or wy < self.edge_clearance + vr
            or wx > self.board_width - self.edge_clearance - vr
            or wy > self.board_height - self.edge_clearance - vr
        ):
            return False

        # Never drop a via overlapping ANY pad (even same-net SMD pads -> avoids via-in-pad).
        for pad in self.all_pads:
            if pad.pad_type == "np_thru_hole":
                pad_margin = max(clearance, 0.55) + vr + 0.15
            else:
                pad_margin = clearance + vr + (0.25 if pad.net_code == net_code else 0.15)
            if (
                abs(wx - pad.x) < pad.width / 2.0 + pad_margin
                and abs(wy - pad.y) < pad.height / 2.0 + pad_margin
            ):
                return False

        for via in self.vias:
            min_d = vr + via.size / 2.0 + clearance + 0.1
            if math.hypot(wx - via.x, wy - via.y) < min_d:
                return False

        for seg in self.segments:
            if seg.net_code == net_code:
                continue
            min_d = vr + seg.width / 2.0 + clearance + 0.1
            if _point_to_segment_dist(wx, wy, seg.x1, seg.y1, seg.x2, seg.y2) < min_d:
                return False

        return True

    def stitch_gnd_pad_to_bottom_plane(
        self,
        pad: PadInfo,
        trace_width: float,
        clearance: float,
    ) -> bool:
        """Connect an SMD F.Cu GND pad to the B.Cu copper pour via a trace + GND via."""
        if pad.is_thru_hole or pad.has_back:
            # Through-hole pad already connects directly to B.Cu pour via thermal relief.
            return True

        # Cap stub trace width to fit fine-pitch IC pads cleanly (e.g. SOIC-8 0.6mm pad height).
        eff_w = min(trace_width, max(0.25, min(pad.width, pad.height) * 0.9))
        blocked = self._build_blocked_grids(pad.net_code, eff_w, clearance)
        nx, ny = self.nx, self.ny
        sx, sy = self._to_grid(pad.x, pad.y)

        # Collect candidate clean via locations sorted by distance from the pad.
        candidates: list[tuple[float, float, float]] = []
        max_radius_cells = int(round(10.0 / self.grid_mm))
        for r in range(3, max_radius_cells + 1):
            for dy in range(-r, r + 1):
                for dx in range(-r, r + 1):
                    if max(abs(dx), abs(dy)) != r:
                        continue
                    gx, gy = sx + dx, sy + dy
                    if not (1 <= gx < nx - 1 and 1 <= gy < ny - 1):
                        continue
                    if blocked[0][gy * nx + gx] or blocked[1][gy * nx + gx]:
                        continue
                    wx, wy = self._to_world(gx, gy)
                    if not self._is_via_clear(wx, wy, pad.net_code, clearance):
                        continue
                    candidates.append((math.hypot(wx - pad.x, wy - pad.y), wx, wy))
            if len(candidates) >= 24:
                break

        candidates.sort(key=lambda item: item[0])

        # Fast path: clean straight stub on F.Cu to nearest clear via.
        for _, vx, vy in candidates:
            if self._segment_clear_other_nets(
                pad.x, pad.y, vx, vy, pad.net_code, "F.Cu", eff_w, clearance
            ):
                self.segments.append(
                    RouteSegment(
                        net_code=pad.net_code,
                        net_name=pad.net_name,
                        layer="F.Cu",
                        width=eff_w,
                        x1=pad.x,
                        y1=pad.y,
                        x2=vx,
                        y2=vy,
                    )
                )
                self.vias.append(
                    RouteVia(
                        net_code=pad.net_code,
                        net_name=pad.net_name,
                        x=vx,
                        y=vy,
                        size=self.via_size,
                        drill=self.via_drill,
                    )
                )
                return True

        # Fallback: route on F.Cu using A* around neighbor IC pads/traces to a clear via.
        for _, vx, vy in candidates[:8]:
            via_target = PadInfo(
                ref="VIA",
                pad_num="1",
                net_code=pad.net_code,
                net_name=pad.net_name,
                x=vx,
                y=vy,
                width=self.via_size,
                height=self.via_size,
                pad_type="smd",
                layers=["F.Cu"],
            )
            if self.route_two_pads(
                pad, via_target, trace_width=eff_w, clearance=clearance, allow_back_layer=False
            ):
                self.vias.append(
                    RouteVia(
                        net_code=pad.net_code,
                        net_name=pad.net_name,
                        x=vx,
                        y=vy,
                        size=self.via_size,
                        drill=self.via_drill,
                    )
                )
                return True

        return False

    def _segment_clear_other_nets(
        self,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        net_code: int,
        layer: str,
        trace_width: float,
        clearance: float,
    ) -> bool:
        steps = max(6, int(math.ceil(math.hypot(x2 - x1, y2 - y1) / 0.15)))
        for pad in self.all_pads:
            if pad.net_code == net_code and pad.net_code != 0:
                continue
            if layer == "F.Cu" and not (pad.has_front or pad.pad_type == "np_thru_hole"):
                continue
            if layer == "B.Cu" and not (pad.has_back or pad.pad_type == "np_thru_hole"):
                continue
            extra = max(clearance, 0.55) if pad.pad_type == "np_thru_hole" else clearance
            hw = pad.width / 2.0 + trace_width / 2.0 + extra
            hh = pad.height / 2.0 + trace_width / 2.0 + extra
            for s in range(steps + 1):
                t = s / steps
                px = x1 + t * (x2 - x1)
                py = y1 + t * (y2 - y1)
                if abs(px - pad.x) < hw and abs(py - pad.y) < hh:
                    return False
        for seg in self.segments:
            if seg.net_code == net_code or seg.layer != layer:
                continue
            min_d = seg.width / 2.0 + trace_width / 2.0 + clearance
            for s in range(steps + 1):
                t = s / steps
                px = x1 + t * (x2 - x1)
                py = y1 + t * (y2 - y1)
                if _point_to_segment_dist(px, py, seg.x1, seg.y1, seg.x2, seg.y2) < min_d:
                    return False
        return True

    def route_two_pads(
        self,
        pad_a: PadInfo,
        pad_b: PadInfo,
        trace_width: float,
        clearance: float,
        allow_back_layer: bool = True,
    ) -> bool:
        """Route a 2-layer octilinear A* path between pad_a and pad_b."""
        net_code = pad_a.net_code
        net_name = pad_a.net_name
        blocked = self._build_blocked_grids(net_code, trace_width, clearance)
        nx, ny = self.nx, self.ny

        sx, sy = self._to_grid(pad_a.x, pad_a.y)
        tx, ty = self._to_grid(pad_b.x, pad_b.y)

        # Ensure start & target pad cells are walkable on their valid layers.
        start_layers = [0] if pad_a.has_front else []
        if allow_back_layer and pad_a.has_back:
            start_layers.append(1)
        if not start_layers:
            start_layers = [0]

        goal_layers = set()
        if pad_b.has_front:
            goal_layers.add(0)
        if allow_back_layer and pad_b.has_back:
            goal_layers.add(1)
        if not goal_layers:
            goal_layers.add(0)

        for l_idx in start_layers:
            blocked[l_idx][sy * nx + sx] = 0
        for l_idx in goal_layers:
            blocked[l_idx][ty * nx + tx] = 0

        # Directions: 4 orthogonal + 4 diagonal (octilinear routing).
        dirs = (
            (1, 0, 1.0),
            (-1, 0, 1.0),
            (0, 1, 1.0),
            (0, -1, 1.0),
            (1, 1, 1.4142),
            (1, -1, 1.4142),
            (-1, 1, 1.4142),
            (-1, -1, 1.4142),
        )
        via_cost = 14.0
        back_layer_penalty = 1.15

        def heuristic(gx: int, gy: int) -> float:
            dx = abs(gx - tx)
            dy = abs(gy - ty)
            return max(dx, dy) + 0.4142 * min(dx, dy)

        # State: (gx, gy, layer)
        pq: list[tuple[float, float, int, int, int, int]] = []
        g_cost: dict[tuple[int, int, int], float] = {}
        parent: dict[tuple[int, int, int], tuple[int, int, int] | None] = {}

        for l_idx in start_layers:
            st = (sx, sy, l_idx)
            g_cost[st] = 0.0
            parent[st] = None
            heapq.heappush(pq, (heuristic(sx, sy), 0.0, sx, sy, l_idx, -1))

        goal_state: tuple[int, int, int] | None = None
        expansions = 0
        max_expansions = nx * ny * 3

        while pq and expansions < max_expansions:
            _, cur_g, cx, cy, cl, prev_dir = heapq.heappop(pq)
            state = (cx, cy, cl)
            if cur_g > g_cost.get(state, float("inf")) + 1e-9:
                continue
            if cx == tx and cy == ty and cl in goal_layers:
                goal_state = state
                break
            expansions += 1

            grid_cur = blocked[cl]
            layer_mult = 1.0 if cl == 0 else back_layer_penalty

            for d_idx, (dx, dy, step_c) in enumerate(dirs):
                nx_c, ny_c = cx + dx, cy + dy
                if not (0 <= nx_c < nx and 0 <= ny_c < ny):
                    continue
                if grid_cur[ny_c * nx + nx_c]:
                    continue
                # Prevent corner-cutting through two adjacent blocked orthogonal cells.
                if dx != 0 and dy != 0:
                    if grid_cur[cy * nx + nx_c] and grid_cur[ny_c * nx + cx]:
                        continue
                bend_pen = 0.08 if (prev_dir != -1 and prev_dir != d_idx) else 0.0
                ng = cur_g + step_c * layer_mult + bend_pen
                nxt_state = (nx_c, ny_c, cl)
                if ng < g_cost.get(nxt_state, float("inf")):
                    g_cost[nxt_state] = ng
                    parent[nxt_state] = state
                    heapq.heappush(
                        pq, (ng + heuristic(nx_c, ny_c), ng, nx_c, ny_c, cl, d_idx)
                    )

            # Layer transition via (only where a via is clear of all pads & other-net objects).
            if allow_back_layer:
                other_l = 1 - cl
                if not blocked[other_l][cy * nx + cx]:
                    wx, wy = self._to_world(cx, cy)
                    if self._is_via_clear(wx, wy, net_code, clearance):
                        ng = cur_g + via_cost
                        nxt_state = (cx, cy, other_l)
                        if ng < g_cost.get(nxt_state, float("inf")):
                            g_cost[nxt_state] = ng
                            parent[nxt_state] = state
                            heapq.heappush(
                                pq, (ng + heuristic(cx, cy), ng, cx, cy, other_l, -1)
                            )

        if goal_state is None:
            return False

        # Reconstruct path.
        raw_path: list[tuple[int, int, int]] = []
        cur: tuple[int, int, int] | None = goal_state
        while cur is not None:
            raw_path.append(cur)
            cur = parent[cur]
        raw_path.reverse()

        # Collapse collinear runs on each layer and emit exact segments + vias.
        if not raw_path:
            return False

        # Connect exact start pad center to first grid point if offset.
        first_wx, first_wy = self._to_world(raw_path[0][0], raw_path[0][1])
        first_layer = self.LAYER_NAMES[raw_path[0][2]]
        if math.hypot(pad_a.x - first_wx, pad_a.y - first_wy) > 1e-4:
            self.segments.append(
                RouteSegment(
                    net_code=net_code,
                    net_name=net_name,
                    layer=first_layer,
                    width=trace_width,
                    x1=pad_a.x,
                    y1=pad_a.y,
                    x2=first_wx,
                    y2=first_wy,
                )
            )

        run_start = raw_path[0]
        prev_pt = raw_path[0]
        prev_vec: tuple[int, int] | None = None

        for pt in raw_path[1:]:
            if pt[2] != prev_pt[2]:
                # Finish current layer run before dropping via.
                if (run_start[0], run_start[1]) != (prev_pt[0], prev_pt[1]):
                    x1, y1 = self._to_world(run_start[0], run_start[1])
                    x2, y2 = self._to_world(prev_pt[0], prev_pt[1])
                    self.segments.append(
                        RouteSegment(
                            net_code=net_code,
                            net_name=net_name,
                            layer=self.LAYER_NAMES[run_start[2]],
                            width=trace_width,
                            x1=x1,
                            y1=y1,
                            x2=x2,
                            y2=y2,
                        )
                    )
                vx, vy = self._to_world(pt[0], pt[1])
                self.vias.append(
                    RouteVia(
                        net_code=net_code,
                        net_name=net_name,
                        x=vx,
                        y=vy,
                        size=self.via_size,
                        drill=self.via_drill,
                    )
                )
                run_start = pt
                prev_pt = pt
                prev_vec = None
                continue

            vec = (pt[0] - prev_pt[0], pt[1] - prev_pt[1])
            if prev_vec is not None and vec != prev_vec:
                x1, y1 = self._to_world(run_start[0], run_start[1])
                x2, y2 = self._to_world(prev_pt[0], prev_pt[1])
                self.segments.append(
                    RouteSegment(
                        net_code=net_code,
                        net_name=net_name,
                        layer=self.LAYER_NAMES[run_start[2]],
                        width=trace_width,
                        x1=x1,
                        y1=y1,
                        x2=x2,
                        y2=y2,
                    )
                )
                run_start = prev_pt
            prev_vec = vec
            prev_pt = pt

        if (run_start[0], run_start[1]) != (prev_pt[0], prev_pt[1]):
            x1, y1 = self._to_world(run_start[0], run_start[1])
            x2, y2 = self._to_world(prev_pt[0], prev_pt[1])
            self.segments.append(
                RouteSegment(
                    net_code=net_code,
                    net_name=net_name,
                    layer=self.LAYER_NAMES[run_start[2]],
                    width=trace_width,
                    x1=x1,
                    y1=y1,
                    x2=x2,
                    y2=y2,
                )
            )

        # Connect last grid point to exact target pad center if offset.
        last_wx, last_wy = self._to_world(raw_path[-1][0], raw_path[-1][1])
        last_layer = self.LAYER_NAMES[raw_path[-1][2]]
        if math.hypot(pad_b.x - last_wx, pad_b.y - last_wy) > 1e-4:
            self.segments.append(
                RouteSegment(
                    net_code=net_code,
                    net_name=net_name,
                    layer=last_layer,
                    width=trace_width,
                    x1=last_wx,
                    y1=last_wy,
                    x2=pad_b.x,
                    y2=pad_b.y,
                )
            )

        return True


def auto_route_board(
    board_width: float,
    board_height: float,
    placed: list[PlacedComponent],
    nets: dict[int, NetlistNet],
    existing_segments: list[RouteSegment] | None = None,
    existing_vias: list[RouteVia] | None = None,
    trace_width_mm: float = 0.35,
    power_trace_width_mm: float = 0.6,
    clearance_mm: float = 0.25,
    gnd_pour_bottom: bool = True,
) -> tuple[list[RouteSegment], list[RouteVia], list[str]]:
    """Route all nets on a 2-layer board using octilinear A* + B.Cu GND plane stitching."""
    all_pads = [p for c in placed for p in c.pads]
    # Detect fine-pitch pads to choose adaptive grid resolution.
    min_pad_dim = min((min(p.width, p.height) for p in all_pads if p.net_code > 0), default=1.0)
    grid_mm = 0.20 if min_pad_dim < 0.7 else 0.25
    router = GridRouter(
        board_width=board_width,
        board_height=board_height,
        all_pads=all_pads,
        grid_mm=grid_mm,
        edge_clearance=0.6,
    )
    if existing_segments:
        router.segments.extend(existing_segments)
    if existing_vias:
        router.vias.extend(existing_vias)

    pads_by_net: dict[int, list[PadInfo]] = {}
    for pad in all_pads:
        if pad.net_code > 0:
            pads_by_net.setdefault(pad.net_code, []).append(pad)

    # Order nets: short signal nets first, then non-GND power rails, then GND last.
    def net_sort_key(code: int) -> tuple[int, int]:
        name = nets[code].name if code in nets else ""
        if _is_gnd_net(name):
            return (2, len(pads_by_net.get(code, [])))
        if _is_power_net(name):
            return (1, len(pads_by_net.get(code, [])))
        return (0, len(pads_by_net.get(code, [])))

    failed_connections: list[str] = []

    for code in sorted(pads_by_net.keys(), key=net_sort_key):
        net_pads = pads_by_net[code]
        if len(net_pads) < 2:
            continue
        net_name = nets[code].name if code in nets else net_pads[0].net_name
        w = power_trace_width_mm if _is_power_net(net_name) else trace_width_mm

        if gnd_pour_bottom and _is_gnd_net(net_name):
            # Stitch every SMD GND pad down to the B.Cu GND plane.
            for pad in net_pads:
                ok = router.stitch_gnd_pad_to_bottom_plane(pad, w, clearance_mm)
                if not ok:
                    failed_connections.append(
                        f"GND via stitch failed for {pad.ref}.{pad.pad_num}"
                    )
            continue

        # Route MST edges for this net.
        coords = [(p.x, p.y) for p in net_pads]
        edges = _mst_edges(coords)
        for u, v in edges:
            pa, pb = net_pads[u], net_pads[v]
            ok = router.route_two_pads(pa, pb, trace_width=w, clearance=clearance_mm)
            if not ok:
                # Retry with narrower trace width as fallback before reporting failure.
                ok = router.route_two_pads(
                    pa, pb, trace_width=max(0.20, w * 0.65), clearance=max(0.20, clearance_mm - 0.05)
                )
            if not ok:
                failed_connections.append(
                    f"Net '{net_name}': could not route {pa.ref}.{pa.pad_num} -> {pb.ref}.{pb.pad_num}"
                )

    return router.segments, router.vias, failed_connections


# ---------------------------------------------------------------------------
# Full KiCad 10 .kicad_pcb file serializer
# ---------------------------------------------------------------------------


def build_kicad_pcb_text(
    board_width: float,
    board_height: float,
    nets: dict[int, NetlistNet],
    placed: list[PlacedComponent],
    segments: list[RouteSegment],
    vias: list[RouteVia],
    gnd_pour_bottom: bool = True,
    title: str = "",
    corner_radius_mm: float = 0.0,
) -> str:
    """Serialize a complete KiCad 10 .kicad_pcb file."""
    root: list[Any] = [
        Atom("kicad_pcb"),
        [Atom("version"), Atom("20241229")],
        [Atom("generator"), QStr("pcbaidesigner")],
        [Atom("generator_version"), QStr("0.1.0")],
        [Atom("general"), [Atom("thickness"), Atom("1.6")], [Atom("legacy_teardrops"), Atom("no")]],
        [Atom("paper"), QStr("A4")],
        [
            Atom("title_block"),
            [Atom("title"), QStr(title)],
            [Atom("company"), QStr("PCBAIDesigner")],
        ],
        [
            Atom("layers"),
            [Atom("0"), QStr("F.Cu"), Atom("signal")],
            [Atom("2"), QStr("B.Cu"), Atom("signal")],
            [Atom("9"), QStr("F.Adhes"), Atom("user"), QStr("F.Adhesive")],
            [Atom("11"), QStr("B.Adhes"), Atom("user"), QStr("B.Adhesive")],
            [Atom("13"), QStr("F.Paste"), Atom("user")],
            [Atom("15"), QStr("B.Paste"), Atom("user")],
            [Atom("5"), QStr("F.SilkS"), Atom("user"), QStr("F.Silkscreen")],
            [Atom("7"), QStr("B.SilkS"), Atom("user"), QStr("B.Silkscreen")],
            [Atom("1"), QStr("F.Mask"), Atom("user")],
            [Atom("3"), QStr("B.Mask"), Atom("user")],
            [Atom("17"), QStr("Dwgs.User"), Atom("user"), QStr("User.Drawings")],
            [Atom("19"), QStr("Cmts.User"), Atom("user"), QStr("User.Comments")],
            [Atom("21"), QStr("Eco1.User"), Atom("user"), QStr("User.Eco1")],
            [Atom("23"), QStr("Eco2.User"), Atom("user"), QStr("User.Eco2")],
            [Atom("25"), QStr("Edge.Cuts"), Atom("user")],
            [Atom("27"), QStr("Margin"), Atom("user")],
            [Atom("31"), QStr("F.CrtYd"), Atom("user"), QStr("F.Courtyard")],
            [Atom("29"), QStr("B.CrtYd"), Atom("user"), QStr("B.Courtyard")],
            [Atom("35"), QStr("F.Fab"), Atom("user")],
            [Atom("33"), QStr("B.Fab"), Atom("user")],
        ],
        [
            Atom("setup"),
            [Atom("pad_to_mask_clearance"), Atom("0")],
            [Atom("allow_soldermask_bridges_in_footprints"), Atom("no")],
            [
                Atom("pcbplotparams"),
                [Atom("layerselection"), Atom("0x00010fc_ffffffff")],
                [Atom("plot_on_all_layers_selection"), Atom("0x0000000_00000000")],
                [Atom("disableapertmacros"), Atom("no")],
                [Atom("usegerberextensions"), Atom("yes")],
                [Atom("usegerberattributes"), Atom("yes")],
                [Atom("usegerberadvancedattributes"), Atom("yes")],
                [Atom("creategerberjobfile"), Atom("yes")],
                [Atom("dashed_line_dash_ratio"), Atom("12.000000")],
                [Atom("dashed_line_gap_ratio"), Atom("3.000000")],
                [Atom("svgprecision"), Atom("4")],
                [Atom("plotframeref"), Atom("no")],
                [Atom("viasonmask"), Atom("no")],
                [Atom("mode"), Atom("1")],
                [Atom("useauxorigin"), Atom("no")],
                [Atom("hpglpennumber"), Atom("1")],
                [Atom("hpglpenspeed"), Atom("20")],
                [Atom("hpglpendiameter"), Atom("15.000000")],
                [Atom("pdf_front_fp_property_popups"), Atom("yes")],
                [Atom("pdf_back_fp_property_popups"), Atom("yes")],
                [Atom("dxfpolygonmode"), Atom("yes")],
                [Atom("dxfimperialunits"), Atom("yes")],
                [Atom("dxfusepcbnewfont"), Atom("yes")],
                [Atom("psnegative"), Atom("no")],
                [Atom("psa4output"), Atom("no")],
                [Atom("plotreference"), Atom("yes")],
                [Atom("plotvalue"), Atom("no")],
                [Atom("plotfptext"), Atom("yes")],
                [Atom("plotinvisibletext"), Atom("no")],
                [Atom("sketchpadsonfab"), Atom("no")],
                [Atom("subtractmaskfromsilk"), Atom("yes")],
                [Atom("outputformat"), Atom("1")],
                [Atom("mirror"), Atom("no")],
                [Atom("drillshape"), Atom("1")],
                [Atom("scaleselection"), Atom("1")],
                [Atom("outputdirectory"), QStr("gerbers/")],
            ],
        ],
    ]

    # Always emit net 0, followed by all netlist nets.
    root.append([Atom("net"), Atom("0"), QStr("")])
    gnd_net: NetlistNet | None = None
    for code in sorted(nets.keys()):
        net = nets[code]
        if code == 0:
            continue
        root.append([Atom("net"), Atom(str(net.code)), QStr(net.name)])
        if gnd_net is None and _is_gnd_net(net.name):
            gnd_net = net

    # Embedded footprints.
    for comp in placed:
        root.append(comp.sexp)

    # Board outline on Edge.Cuts (rectangular or rounded rectangle).
    r = max(0.0, min(float(corner_radius_mm), min(board_width, board_height) / 4.0))
    if r >= 0.2:
        w, h = board_width, board_height
        k = r * (1.0 - math.sqrt(0.5))

        def _edge_line(x1: float, y1: float, x2: float, y2: float) -> list[Any]:
            return [
                Atom("gr_line"),
                [Atom("start"), Atom(f"{x1:.4f}"), Atom(f"{y1:.4f}")],
                [Atom("end"), Atom(f"{x2:.4f}"), Atom(f"{y2:.4f}")],
                [Atom("stroke"), [Atom("width"), Atom("0.1")], [Atom("type"), Atom("solid")]],
                [Atom("layer"), QStr("Edge.Cuts")],
                [Atom("uuid"), QStr(str(uuid.uuid4()))],
            ]

        def _edge_arc(
            sx: float, sy: float, mx: float, my: float, ex: float, ey: float
        ) -> list[Any]:
            return [
                Atom("gr_arc"),
                [Atom("start"), Atom(f"{sx:.4f}"), Atom(f"{sy:.4f}")],
                [Atom("mid"), Atom(f"{mx:.4f}"), Atom(f"{my:.4f}")],
                [Atom("end"), Atom(f"{ex:.4f}"), Atom(f"{ey:.4f}")],
                [Atom("stroke"), [Atom("width"), Atom("0.1")], [Atom("type"), Atom("solid")]],
                [Atom("layer"), QStr("Edge.Cuts")],
                [Atom("uuid"), QStr(str(uuid.uuid4()))],
            ]

        # 4 straight sides
        root.append(_edge_line(r, 0.0, w - r, 0.0))
        root.append(_edge_line(w, r, w, h - r))
        root.append(_edge_line(w - r, h, r, h))
        root.append(_edge_line(0.0, h - r, 0.0, r))
        # 4 corner arcs (TL, TR, BR, BL)
        root.append(_edge_arc(0.0, r, k, k, r, 0.0))
        root.append(_edge_arc(w - r, 0.0, w - k, k, w, r))
        root.append(_edge_arc(w, h - r, w - k, h - k, w - r, h))
        root.append(_edge_arc(r, h, k, h - k, 0.0, h - r))
    else:
        root.append(
            [
                Atom("gr_rect"),
                [Atom("start"), Atom("0"), Atom("0")],
                [Atom("end"), Atom(f"{board_width:.4f}"), Atom(f"{board_height:.4f}")],
                [Atom("stroke"), [Atom("width"), Atom("0.1")], [Atom("type"), Atom("solid")]],
                [Atom("fill"), Atom("none")],
                [Atom("layer"), QStr("Edge.Cuts")],
                [Atom("uuid"), QStr(str(uuid.uuid4()))],
            ]
        )

    # Board silkscreen title at top-left edge if space permits.
    if title:
        root.append(
            [
                Atom("gr_text"),
                QStr(title),
                [Atom("at"), Atom(f"{board_width / 2:.2f}"), Atom(f"{board_height - 1.5:.2f}")],
                [Atom("layer"), QStr("F.SilkS")],
                [Atom("uuid"), QStr(str(uuid.uuid4()))],
                [
                    Atom("effects"),
                    [Atom("font"), [Atom("size"), Atom("1.0"), Atom("1.0")], [Atom("thickness"), Atom("0.15")]],
                ],
            ]
        )

    # Copper trace segments.
    for seg in segments:
        root.append(
            [
                Atom("segment"),
                [Atom("start"), Atom(f"{seg.x1:.4f}"), Atom(f"{seg.y1:.4f}")],
                [Atom("end"), Atom(f"{seg.x2:.4f}"), Atom(f"{seg.y2:.4f}")],
                [Atom("width"), Atom(f"{seg.width:.4f}")],
                [Atom("layer"), QStr(seg.layer)],
                [Atom("net"), Atom(str(seg.net_code))],
                [Atom("uuid"), QStr(str(uuid.uuid4()))],
            ]
        )

    # Vias.
    for via in vias:
        root.append(
            [
                Atom("via"),
                [Atom("at"), Atom(f"{via.x:.4f}"), Atom(f"{via.y:.4f}")],
                [Atom("size"), Atom(f"{via.size:.4f}")],
                [Atom("drill"), Atom(f"{via.drill:.4f}")],
                [Atom("layers"), QStr("F.Cu"), QStr("B.Cu")],
                [Atom("net"), Atom(str(via.net_code))],
                [Atom("uuid"), QStr(str(uuid.uuid4()))],
            ]
        )

    # Bottom copper GND pour (filled natively by `kicad-cli pcb drc --refill-zones --save-board`).
    if gnd_pour_bottom and gnd_net is not None:
        m = 0.4
        root.append(
            [
                Atom("zone"),
                [Atom("net"), Atom(str(gnd_net.code))],
                [Atom("net_name"), QStr(gnd_net.name)],
                [Atom("layer"), QStr("B.Cu")],
                [Atom("uuid"), QStr(str(uuid.uuid4()))],
                [Atom("hatch"), Atom("edge"), Atom("0.5")],
                [Atom("connect_pads"), [Atom("clearance"), Atom("0.3")]],
                [Atom("min_thickness"), Atom("0.25")],
                [Atom("filled_areas_thickness"), Atom("no")],
                [
                    Atom("fill"),
                    [Atom("thermal_gap"), Atom("0.3")],
                    [Atom("thermal_bridge_width"), Atom("0.4")],
                ],
                [
                    Atom("polygon"),
                    [
                        Atom("pts"),
                        [Atom("xy"), Atom(f"{m:.4f}"), Atom(f"{m:.4f}")],
                        [Atom("xy"), Atom(f"{board_width - m:.4f}"), Atom(f"{m:.4f}")],
                        [Atom("xy"), Atom(f"{board_width - m:.4f}"), Atom(f"{board_height - m:.4f}")],
                        [Atom("xy"), Atom(f"{m:.4f}"), Atom(f"{board_height - m:.4f}")],
                    ],
                ],
            ]
        )

    return format_sexp(root) + "\n"
