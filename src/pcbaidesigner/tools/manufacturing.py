"""KiCad 10 CLI wrappers for DRC verification, 3D rendering, and manufacturing file export."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

from pcbaidesigner.config import get_settings


def _sanitize_project_name(name: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", name.strip()).strip("_").lower()
    return slug or "pcb_project"


def _run_kicad_cli(args: list[str], cwd: Path, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    settings = get_settings()
    cli = settings.kicad_cli
    if not cli.is_file():
        raise FileNotFoundError(
            f"kicad-cli executable not found at {cli}. Set KICAD_CLI_PATH in .env."
        )
    env = settings.build_skidl_env()
    return subprocess.run(
        [str(cli), *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def run_pcb_drc(project_name: str, refill_zones: bool = True) -> dict[str, Any]:
    """Run KiCad 10 Design Rules Check (DRC) on the project's .kicad_pcb file.

    Automatically refills copper zones and saves the filled board so copper pours
    (such as B.Cu GND planes) are evaluated accurately by KiCad's DRC engine.

    Args:
        project_name: Project identifier whose `.kicad_pcb` exists in `output/<project_name>/`.
        refill_zones: If True (default), refill copper zones and save board before checking.

    Returns:
        Dict with `passed` (True when error_count == 0 and unconnected_count == 0),
        `error_count`, `warning_count`, `unconnected_count`, `violations`, and `unconnected_items`.
    """
    settings = get_settings()
    safe = _sanitize_project_name(project_name)
    proj_dir = settings.output_dir / safe
    pcb_path = proj_dir / f"{safe}.kicad_pcb"
    drc_json_path = proj_dir / f"{safe}_drc.json"

    if not pcb_path.is_file():
        return {
            "passed": False,
            "error": f"PCB file not found at {pcb_path}. Run init_and_place_pcb first.",
        }

    cmd = [
        "pcb",
        "drc",
        "--format",
        "json",
        "--units",
        "mm",
        "--severity-all",
        "--output",
        str(drc_json_path),
    ]
    if refill_zones:
        cmd.extend(["--refill-zones", "--save-board"])
    cmd.append(str(pcb_path))

    try:
        proc = _run_kicad_cli(cmd, cwd=proj_dir)
    except Exception as exc:
        return {"passed": False, "error": f"{type(exc).__name__}: {exc}"}

    if not drc_json_path.is_file():
        return {
            "passed": False,
            "error": f"kicad-cli exited with {proc.returncode} without writing DRC report.",
            "stderr": proc.stderr[-2000:],
        }

    report = json.loads(drc_json_path.read_text(encoding="utf-8"))
    raw_violations = report.get("violations", [])
    raw_unconnected = report.get("unconnected_items", [])

    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    for v in raw_violations:
        severity = str(v.get("severity", "error")).lower()
        items = [
            {
                "description": it.get("description", ""),
                "pos_mm": it.get("pos", {}),
            }
            for it in v.get("items", [])
        ]
        entry = {
            "type": v.get("type", ""),
            "severity": severity,
            "description": v.get("description", ""),
            "items": items[:4],
        }
        if severity == "error":
            errors.append(entry)
        else:
            warnings.append(entry)

    unconnected: list[dict[str, Any]] = []
    for u in raw_unconnected:
        unconnected.append(
            {
                "description": u.get("description", ""),
                "items": [
                    {
                        "description": it.get("description", ""),
                        "pos_mm": it.get("pos", {}),
                    }
                    for it in u.get("items", [])
                ][:4],
            }
        )

    passed = len(errors) == 0 and len(unconnected) == 0
    return {
        "passed": passed,
        "project_name": safe,
        "pcb_path": str(pcb_path),
        "drc_report_path": str(drc_json_path),
        "error_count": len(errors),
        "warning_count": len(warnings),
        "unconnected_count": len(unconnected),
        "errors": errors[:25],
        "warnings": warnings[:15],
        "unconnected_items": unconnected[:25],
    }


def export_pcb_manufacturing(
    project_name: str,
    include_step: bool = True,
    include_renders: bool = True,
) -> dict[str, Any]:
    """Export Gerbers, Excellon drill files, Pick & Place (CPL), 2D SVG, 3D STEP, and 3D PNG renders.

    Args:
        project_name: Project identifier whose routed `.kicad_pcb` exists in `output/<project_name>/`.
        include_step: If True, also export a 3D STEP model of the board + components.
        include_renders: If True, render top and bottom 3D PNG views using `kicad-cli pcb render`.

    Returns:
        Dict with `success`, `manufacturing_dir`, `gerber_count`, `artifacts`, and any `errors`.
    """
    settings = get_settings()
    safe = _sanitize_project_name(project_name)
    proj_dir = settings.output_dir / safe
    pcb_path = proj_dir / f"{safe}.kicad_pcb"

    if not pcb_path.is_file():
        return {
            "success": False,
            "error": f"PCB file not found at {pcb_path}.",
        }

    mfg_dir = proj_dir / "manufacturing"
    gerber_dir = mfg_dir / "gerbers"
    gerber_dir.mkdir(parents=True, exist_ok=True)

    errors: list[str] = []
    artifacts: dict[str, Any] = {
        "manufacturing_dir": str(mfg_dir),
        "gerbers_dir": str(gerber_dir),
    }

    # 1. Gerbers
    gerber_layers = "F.Cu,B.Cu,F.Mask,B.Mask,F.SilkS,B.SilkS,F.Paste,B.Paste,Edge.Cuts"
    proc = _run_kicad_cli(
        [
            "pcb",
            "export",
            "gerbers",
            "--layers",
            gerber_layers,
            "--output",
            str(gerber_dir) + "\\",
            str(pcb_path),
        ],
        cwd=proj_dir,
    )
    if proc.returncode != 0:
        errors.append(f"gerbers export failed: {proc.stderr.strip()[-400:]}")
    gerber_files = sorted(p.name for p in gerber_dir.iterdir() if p.is_file())
    artifacts["gerber_files"] = gerber_files

    # 2. Excellon Drill
    proc = _run_kicad_cli(
        [
            "pcb",
            "export",
            "drill",
            "--format",
            "excellon",
            "--drill-origin",
            "absolute",
            "--excellon-units",
            "mm",
            "--generate-map",
            "--output",
            str(gerber_dir) + "\\",
            str(pcb_path),
        ],
        cwd=proj_dir,
    )
    if proc.returncode != 0:
        errors.append(f"drill export failed: {proc.stderr.strip()[-400:]}")
    artifacts["drill_files"] = sorted(
        p.name for p in gerber_dir.glob("*.drl")
    )

    # 3. Pick & Place (CPL / Position CSV)
    pos_path = mfg_dir / f"{safe}_pos.csv"
    proc = _run_kicad_cli(
        [
            "pcb",
            "export",
            "pos",
            "--format",
            "csv",
            "--units",
            "mm",
            "--side",
            "both",
            "--output",
            str(pos_path),
            str(pcb_path),
        ],
        cwd=proj_dir,
    )
    if proc.returncode == 0 and pos_path.is_file():
        artifacts["pos_csv"] = str(pos_path)
    else:
        errors.append(f"pos export failed: {proc.stderr.strip()[-400:]}")

    # 4. 2D SVG (Top + Bottom copper/silk/outline)
    svg_path = mfg_dir / f"{safe}_2d.svg"
    proc = _run_kicad_cli(
        [
            "pcb",
            "export",
            "svg",
            "--layers",
            "F.Cu,B.Cu,F.SilkS,Edge.Cuts",
            "--page-size-mode",
            "2",
            "--output",
            str(svg_path),
            str(pcb_path),
        ],
        cwd=proj_dir,
    )
    if proc.returncode == 0 and svg_path.is_file():
        artifacts["svg_2d"] = str(svg_path)
    else:
        errors.append(f"svg export failed: {proc.stderr.strip()[-400:]}")

    # 5. 3D STEP
    if include_step:
        step_path = mfg_dir / f"{safe}.step"
        proc = _run_kicad_cli(
            [
                "pcb",
                "export",
                "step",
                "--subst-models",
                "--output",
                str(step_path),
                str(pcb_path),
            ],
            cwd=proj_dir,
            timeout=180,
        )
        if proc.returncode == 0 and step_path.is_file():
            artifacts["step_3d"] = str(step_path)
        else:
            errors.append(f"step export failed: {proc.stderr.strip()[-400:]}")

    # 6. 3D PNG renders (Top & Bottom)
    if include_renders:
        for side in ("top", "bottom"):
            png_path = mfg_dir / f"{safe}_{side}.png"
            proc = _run_kicad_cli(
                [
                    "pcb",
                    "render",
                    "--side",
                    side,
                    "--width",
                    "1200",
                    "--height",
                    "800",
                    "--quality",
                    "basic",
                    "--output",
                    str(png_path),
                    str(pcb_path),
                ],
                cwd=proj_dir,
                timeout=180,
            )
            if proc.returncode == 0 and png_path.is_file():
                artifacts[f"render_{side}_png"] = str(png_path)
            else:
                errors.append(f"render {side} failed: {proc.stderr.strip()[-400:]}")

    return {
        "success": len(errors) == 0,
        "project_name": safe,
        "gerber_count": len(gerber_files),
        "artifacts": artifacts,
        "errors": errors,
    }


def inspect_pcb_renders(
    project_name: str,
    width: int = 1200,
    height: int = 800,
) -> dict[str, Any]:
    """Render fresh Top and Bottom 3D PNG views of the PCB and attach them for visual self-review.

    Call this after `route_pcb` passes DRC so you can visually inspect component spacing,
    connector alignment on board edges, silkscreen readability, trace cleanliness, mounting
    hole clearances, and bottom GND plane continuity.

    Args:
        project_name: Project identifier whose `.kicad_pcb` exists in `output/<project_name>/`.
        width: Image width in pixels (default 1200).
        height: Image height in pixels (default 800).

    Returns:
        Dict with `success`, `top_image_path`, `bottom_image_path`, and attached images
        delivered directly to the multimodal model.
    """
    settings = get_settings()
    safe = _sanitize_project_name(project_name)
    proj_dir = settings.output_dir / safe
    pcb_path = proj_dir / f"{safe}.kicad_pcb"

    if not pcb_path.is_file():
        return {
            "success": False,
            "error": f"PCB file not found at {pcb_path}. Run init_and_place_pcb and route_pcb first.",
        }

    preview_dir = proj_dir / "previews"
    preview_dir.mkdir(parents=True, exist_ok=True)
    image_paths: list[str] = []
    errors: list[str] = []
    paths_by_side: dict[str, str] = {}

    for side in ("top", "bottom"):
        png_path = preview_dir / f"{safe}_{side}.png"
        try:
            proc = _run_kicad_cli(
                [
                    "pcb",
                    "render",
                    "--side",
                    side,
                    "--width",
                    str(max(400, min(int(width), 2000))),
                    "--height",
                    str(max(300, min(int(height), 1600))),
                    "--quality",
                    "basic",
                    "--output",
                    str(png_path),
                    str(pcb_path),
                ],
                cwd=proj_dir,
                timeout=180,
            )
            if proc.returncode == 0 and png_path.is_file():
                image_paths.append(str(png_path))
                paths_by_side[side] = str(png_path)
            else:
                errors.append(f"render {side} failed: {proc.stderr.strip()[-400:]}")
        except Exception as exc:
            errors.append(f"render {side} exception: {type(exc).__name__}: {exc}")

    return {
        "success": len(image_paths) == 2 and len(errors) == 0,
        "project_name": safe,
        "top_image_path": paths_by_side.get("top", ""),
        "bottom_image_path": paths_by_side.get("bottom", ""),
        "errors": errors,
        "_image_paths": image_paths,
    }
