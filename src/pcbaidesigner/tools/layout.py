"""PCB layout, component placement, and 2-layer routing tools for PCBAIDesigner."""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from pcbaidesigner.config import get_settings
from pcbaidesigner.tools.manufacturing import run_pcb_drc
from pcbaidesigner.tools.pcb_builder import (
    NetlistComponent,
    PlacedComponent,
    RouteSegment,
    RouteVia,
    auto_route_board,
    build_kicad_pcb_text,
    check_courtyard_issues,
    load_and_place_footprint,
    parse_kicad_netlist,
)

MOUNTING_HOLE_FOOTPRINTS: dict[str, tuple[str, float]] = {
    "M2": ("MountingHole:MountingHole_2.2mm_M2", 3.0),
    "M2.5": ("MountingHole:MountingHole_2.7mm_M2.5", 3.5),
    "M3": ("MountingHole:MountingHole_3.2mm_M3", 4.0),
}


class ComponentPlacement(BaseModel):
    """Placement coordinates for a single component on the PCB."""

    ref: str = Field(description="Component reference designator from the netlist, e.g. 'U1', 'R1', 'J1'.")
    x_mm: float = Field(description="X coordinate in mm from board left edge (0..board_width_mm).")
    y_mm: float = Field(description="Y coordinate in mm from board top edge (0..board_height_mm).")
    rotation_deg: float = Field(
        default=0.0,
        description="Counter-clockwise rotation in degrees (0, 90, 180, 270).",
    )


def _sanitize_project_name(name: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", name.strip()).strip("_").lower()
    return slug or "pcb_project"


def _project_paths(project_name: str) -> tuple[str, Path, Path, Path, Path]:
    settings = get_settings()
    safe = _sanitize_project_name(project_name)
    proj_dir = settings.output_dir / safe
    net_path = proj_dir / f"{safe}.net"
    pcb_path = proj_dir / f"{safe}.kicad_pcb"
    state_path = proj_dir / "pcb_state.json"
    return safe, proj_dir, net_path, pcb_path, state_path


def _default_grid_placements(
    refs: list[str], board_width: float, board_height: float
) -> dict[str, dict[str, float]]:
    """Fallback grid placement for any netlist components not explicitly placed."""
    cols = max(1, int(math.ceil(math.sqrt(len(refs)))))
    rows = max(1, int(math.ceil(len(refs) / cols)))
    margin_x = min(5.0, board_width * 0.15)
    margin_y = min(5.0, board_height * 0.15)
    usable_w = max(2.0, board_width - 2 * margin_x)
    usable_h = max(2.0, board_height - 2 * margin_y)

    result: dict[str, dict[str, float]] = {}
    for idx, ref in enumerate(sorted(refs)):
        r = idx // cols
        c = idx % cols
        x = margin_x + (usable_w * (c + 0.5) / cols)
        y = margin_y + (usable_h * (r + 0.5) / rows)
        result[ref] = {"x_mm": round(x, 2), "y_mm": round(y, 2), "rotation_deg": 0.0}
    return result


def _build_mounting_holes(
    state: dict[str, Any], footprint_dir: Path
) -> list[PlacedComponent]:
    mh_size = str(state.get("mounting_hole_size", "none")).upper()
    if mh_size not in MOUNTING_HOLE_FOOTPRINTS:
        return []
    fp_name, default_inset = MOUNTING_HOLE_FOOTPRINTS[mh_size]
    inset = float(state.get("mounting_hole_inset_mm") or default_inset)
    w = float(state["board_width_mm"])
    h = float(state["board_height_mm"])
    corners = [
        ("H1", inset, inset),
        ("H2", w - inset, inset),
        ("H3", w - inset, h - inset),
        ("H4", inset, h - inset),
    ]
    holes: list[PlacedComponent] = []
    for ref, hx, hy in corners:
        holes.append(
            load_and_place_footprint(
                comp=NetlistComponent(ref=ref, value=mh_size, footprint=fp_name),
                x=hx,
                y=hy,
                rotation=0.0,
                layer="F.Cu",
                footprint_dir=footprint_dir,
                pin_to_net={},
                hide_reference=True,
            )
        )
    return holes


def _materialize_board(
    project_name: str,
    state: dict[str, Any],
    segments: list[RouteSegment],
    vias: list[RouteVia],
) -> tuple[Path, list[PlacedComponent], dict[str, list[str]], dict[int, Any]]:
    settings = get_settings()
    safe, _, net_path, pcb_path, state_path = _project_paths(project_name)
    netlist = parse_kicad_netlist(net_path)

    placed: list[PlacedComponent] = []
    for ref, comp in sorted(netlist.components.items()):
        p = state["placements"][ref]
        placed.append(
            load_and_place_footprint(
                comp=comp,
                x=float(p["x_mm"]),
                y=float(p["y_mm"]),
                rotation=float(p.get("rotation_deg", 0.0)),
                layer="F.Cu",
                footprint_dir=settings.footprint_dir,
                pin_to_net=netlist.pin_to_net,
            )
        )

    holes = _build_mounting_holes(state, settings.footprint_dir)
    all_placed = placed + holes

    # Check overlaps across components + mounting holes, and board edge bounds on components.
    issues_all = check_courtyard_issues(
        placed=all_placed,
        board_width=float(state["board_width_mm"]),
        board_height=float(state["board_height_mm"]),
    )
    issues_comps = check_courtyard_issues(
        placed=placed,
        board_width=float(state["board_width_mm"]),
        board_height=float(state["board_height_mm"]),
    )
    issues = {
        "overlaps": issues_all["overlaps"],
        "out_of_bounds": issues_comps["out_of_bounds"],
    }

    pcb_text = build_kicad_pcb_text(
        board_width=float(state["board_width_mm"]),
        board_height=float(state["board_height_mm"]),
        nets=netlist.nets,
        placed=all_placed,
        segments=segments,
        vias=vias,
        gnd_pour_bottom=bool(state.get("gnd_pour_bottom", True)),
        title=safe,
        corner_radius_mm=float(state.get("corner_radius_mm", 0.0)),
    )
    pcb_path.write_text(pcb_text, encoding="utf-8")

    state["segment_count"] = len(segments)
    state["via_count"] = len(vias)
    state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
    return pcb_path, all_placed, issues, netlist.nets


def init_and_place_pcb(
    project_name: str,
    board_width_mm: float,
    board_height_mm: float,
    placements: list[ComponentPlacement] | None = None,
    gnd_pour_bottom: bool = True,
    mounting_hole_size: str = "none",
    mounting_hole_inset_mm: float = 0.0,
    corner_radius_mm: float = 0.0,
) -> dict[str, Any]:
    """Create or update a KiCad 10 .kicad_pcb from the project's verified netlist and place components.

    Reads `output/<project_name>/<project_name>.net`, loads real KiCad 10 `.kicad_mod`
    footprints, places every component at the specified (x_mm, y_mm, rotation_deg),
    optionally adds 4 corner mounting holes and rounded board corners, checks courtyard
    overlaps and board boundaries, and returns exact pad coordinates.

    Args:
        project_name: Project identifier previously built with `build_and_check_circuit`.
        board_width_mm: PCB width in millimeters (e.g. 50.0).
        board_height_mm: PCB height in millimeters (e.g. 35.0).
        placements: List of component placements (`ref`, `x_mm`, `y_mm`, `rotation_deg`).
            Any netlist component not listed receives an automatic fallback position.
            Place input/output connectors near opposite board edges, keep decoupling
            capacitors close to IC power pins, and keep parts clear of corner mounting holes.
        gnd_pour_bottom: If True, adds a B.Cu GND copper pour zone (filled automatically on DRC).
        mounting_hole_size: Optional 4 corner mounting holes: "none", "M2", "M2.5", or "M3".
        mounting_hole_inset_mm: Distance of mounting hole centers from board edges in mm
            (0.0 uses a safe default: 3.0mm for M2, 3.5mm for M2.5, 4.0mm for M3).
        corner_radius_mm: Optional rounded corner radius in mm (e.g. 2.0 or 3.0).

    Returns:
        Dict with `success`, `pcb_path`, `courtyard_overlaps`, `out_of_bounds`,
        `components` (with courtyard boxes), and `pads_by_net`.
    """
    safe, _, net_path, _, state_path = _project_paths(project_name)
    if not net_path.is_file():
        return {
            "success": False,
            "error": f"Netlist not found at {net_path}. Run build_and_check_circuit first.",
        }

    netlist = parse_kicad_netlist(net_path)
    if not netlist.components:
        return {"success": False, "error": "Netlist contains no components."}

    # Start from existing placements if updating an existing board, else auto-grid fallback.
    merged: dict[str, dict[str, float]] = _default_grid_placements(
        list(netlist.components.keys()), board_width_mm, board_height_mm
    )
    if state_path.is_file():
        try:
            old = json.loads(state_path.read_text(encoding="utf-8"))
            for ref, coords in old.get("placements", {}).items():
                if ref in merged:
                    merged[ref] = coords
        except Exception:
            pass

    unknown_refs: list[str] = []
    for item in placements or []:
        if isinstance(item, ComponentPlacement):
            ref, x, y, rot = item.ref, item.x_mm, item.y_mm, item.rotation_deg
        else:
            ref = str(item["ref"])
            x = float(item["x_mm"])
            y = float(item["y_mm"])
            rot = float(item.get("rotation_deg", 0.0))
        if ref not in netlist.components:
            unknown_refs.append(ref)
            continue
        merged[ref] = {"x_mm": round(x, 3), "y_mm": round(y, 3), "rotation_deg": round(rot, 2)}

    state = {
        "project_name": safe,
        "board_width_mm": round(float(board_width_mm), 3),
        "board_height_mm": round(float(board_height_mm), 3),
        "gnd_pour_bottom": bool(gnd_pour_bottom),
        "mounting_hole_size": str(mounting_hole_size).strip() or "none",
        "mounting_hole_inset_mm": round(float(mounting_hole_inset_mm), 3),
        "corner_radius_mm": round(float(corner_radius_mm), 3),
        "placements": merged,
    }

    try:
        pcb_path, placed, issues, _ = _materialize_board(
            project_name=safe,
            state=state,
            segments=[],
            vias=[],
        )
    except Exception as exc:
        return {"success": False, "error": f"{type(exc).__name__}: {exc}"}

    pads_by_net: dict[str, list[dict[str, Any]]] = {}
    for comp in placed:
        for pad in comp.pads:
            if pad.net_name:
                pads_by_net.setdefault(pad.net_name, []).append(
                    {
                        "ref": pad.ref,
                        "pad": pad.pad_num,
                        "x_mm": pad.x,
                        "y_mm": pad.y,
                        "type": pad.pad_type,
                    }
                )

    has_issues = bool(issues["overlaps"] or issues["out_of_bounds"])
    return {
        "success": not has_issues,
        "project_name": safe,
        "pcb_path": str(pcb_path),
        "board_size_mm": [board_width_mm, board_height_mm],
        "unknown_refs_ignored": unknown_refs,
        "courtyard_overlaps": issues["overlaps"],
        "out_of_bounds": issues["out_of_bounds"],
        "components": [
            {
                "ref": c.ref,
                "value": c.value,
                "footprint": c.footprint,
                "x_mm": c.x,
                "y_mm": c.y,
                "rotation_deg": c.rotation,
                "courtyard_mm": {
                    "xmin": c.courtyard[0],
                    "ymin": c.courtyard[1],
                    "xmax": c.courtyard[2],
                    "ymax": c.courtyard[3],
                },
            }
            for c in placed
        ],
        "pads_by_net": pads_by_net,
    }


def route_pcb(
    project_name: str,
    trace_width_mm: float = 0.35,
    power_trace_width_mm: float = 0.6,
    clearance_mm: float = 0.25,
    gnd_pour_bottom: bool = True,
    run_drc: bool = True,
) -> dict[str, Any]:
    """Auto-route all nets on the placed 2-layer PCB, refill copper zones, and run KiCad 10 DRC.

    Uses a 2-layer (F.Cu + B.Cu) octilinear A* router with real pad/trace clearance checks,
    wider tracks for power nets, and GND via stitching into the B.Cu GND plane.

    Args:
        project_name: Project identifier previously placed with `init_and_place_pcb`.
        trace_width_mm: Signal trace width in mm (default 0.35).
        power_trace_width_mm: Power rail trace width in mm (default 0.60).
        clearance_mm: Minimum copper clearance in mm (default 0.25).
        gnd_pour_bottom: Whether to keep the B.Cu GND copper pour and stitch SMD GND pads via vias.
        run_drc: If True (default), runs `kicad-cli pcb drc --refill-zones --save-board`
            immediately after routing so zones are filled and violations are reported.

    Returns:
        Dict with `success`, `pcb_path`, `segment_count`, `via_count`,
        `failed_connections`, and `drc` summary.
    """
    settings = get_settings()
    safe, _, net_path, _, state_path = _project_paths(project_name)
    if not state_path.is_file() or not net_path.is_file():
        return {
            "success": False,
            "error": f"PCB placement not initialized for '{safe}'. Run init_and_place_pcb first.",
        }

    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["gnd_pour_bottom"] = bool(gnd_pour_bottom)
    netlist = parse_kicad_netlist(net_path)

    placed: list[PlacedComponent] = []
    for ref, comp in sorted(netlist.components.items()):
        p = state["placements"][ref]
        placed.append(
            load_and_place_footprint(
                comp=comp,
                x=float(p["x_mm"]),
                y=float(p["y_mm"]),
                rotation=float(p.get("rotation_deg", 0.0)),
                layer="F.Cu",
                footprint_dir=settings.footprint_dir,
                pin_to_net=netlist.pin_to_net,
            )
        )

    holes = _build_mounting_holes(state, settings.footprint_dir)
    all_placed = placed + holes

    segments, vias, failed_connections = auto_route_board(
        board_width=float(state["board_width_mm"]),
        board_height=float(state["board_height_mm"]),
        placed=all_placed,
        nets=netlist.nets,
        trace_width_mm=float(trace_width_mm),
        power_trace_width_mm=float(power_trace_width_mm),
        clearance_mm=float(clearance_mm),
        gnd_pour_bottom=bool(gnd_pour_bottom),
    )

    pcb_path, _, issues, _ = _materialize_board(
        project_name=safe,
        state=state,
        segments=segments,
        vias=vias,
    )

    result: dict[str, Any] = {
        "project_name": safe,
        "pcb_path": str(pcb_path),
        "segment_count": len(segments),
        "via_count": len(vias),
        "failed_connections": failed_connections,
        "courtyard_overlaps": issues["overlaps"],
        "out_of_bounds": issues["out_of_bounds"],
    }

    if run_drc:
        drc = run_pcb_drc(safe)
        result["drc"] = drc
        result["success"] = (
            not failed_connections
            and not issues["overlaps"]
            and not issues["out_of_bounds"]
            and bool(drc.get("passed", False))
        )
    else:
        result["success"] = not failed_connections

    return result
