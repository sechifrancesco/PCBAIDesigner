"""Isolated SKiDL circuit execution, ERC verification, and netlist/BOM export tool."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from pcbaidesigner.config import get_settings
from pcbaidesigner.tools.sch_builder import build_kicad_schematic


def _sanitize_project_name(name: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", name.strip()).strip("_").lower()
    return slug or "pcb_project"


def build_and_check_circuit(
    project_name: str,
    skidl_code: str,
) -> dict[str, Any]:
    """Save and execute a SKiDL circuit script in isolation, run ERC, and export netlist + BOM.

    Args:
        project_name: Short identifier for the project folder and output files
            (e.g. "led_5v_indicator").
        skidl_code: Complete Python script using SKiDL (`from skidl import *`) that
            instantiates all parts with valid KiCad 10 libraries/footprints and connects
            them via Nets. Do not worry about calling generate_netlist() manually —
            the runner automatically runs ERC, exports `<project_name>.net`, and writes
            `<project_name>_bom.csv`.

    Returns:
        Structured dict with `success`, `erc_errors`, `erc_warnings`, `erc_report`,
        `missing_footprints`, `parts`, `nets`, `artifacts`, `python_error`, and logs.
    """
    settings = get_settings()
    safe_name = _sanitize_project_name(project_name)
    project_dir: Path = settings.output_dir / safe_name
    project_dir.mkdir(parents=True, exist_ok=True)

    script_path = project_dir / "circuit.py"
    script_path.write_text(skidl_code.strip() + "\n", encoding="utf-8")

    result_path = project_dir / "_run_result.json"
    if result_path.exists():
        result_path.unlink()

    env = settings.build_skidl_env()
    # Ensure src/ is importable if running from editable or non-installed checkout.
    src_dir = str(settings.project_root / "src")
    existing_pypath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{src_dir}{';' if existing_pypath else ''}{existing_pypath}"

    try:
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "pcbaidesigner.tools._skidl_runner",
                str(settings.project_root),
                str(project_dir),
                safe_name,
                str(script_path),
            ],
            cwd=str(settings.project_root),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
    except subprocess.TimeoutExpired:
        return {
            "success": False,
            "project_name": safe_name,
            "python_error": "SKiDL script execution timed out after 60 seconds.",
        }

    if result_path.is_file():
        data = json.loads(result_path.read_text(encoding="utf-8"))
        result_path.unlink(missing_ok=True)
    else:
        data = {
            "success": False,
            "project_name": safe_name,
            "python_error": f"Runner exited with code {proc.returncode} without writing a result.",
        }

    # Include compact stdout/stderr for debugging (especially ERC messages printed to stdout).
    stdout = proc.stdout.strip()
    stderr = proc.stderr.strip()
    if stdout:
        data["stdout"] = stdout[-4000:]
    if stderr:
        data["stderr"] = stderr[-4000:]

    if data.get("missing_footprints"):
        data["note"] = (
            "One or more parts are missing footprints. Assign a valid KiCad 10 "
            "'Library:Footprint' string to every part and re-run."
        )

    return data


def _ensure_kicad_project_file(project_dir: Path, project_name: str) -> Path:
    pro_path = project_dir / f"{project_name}.kicad_pro"
    if not pro_path.exists():
        pro_data = {
            "meta": {"filename": f"{project_name}.kicad_pro", "version": 3},
            "board": {"design_settings": {}},
            "schematic": {},
        }
        pro_path.write_text(json.dumps(pro_data, indent=2), encoding="utf-8")
    return pro_path


def generate_kicad_schematic(
    project_name: str,
    run_kicad_erc: bool = True,
    export_pdf: bool = True,
    export_svg: bool = True,
) -> dict[str, Any]:
    """Generate a KiCad 10 .kicad_sch schematic from the project's verified SKiDL netlist.

    Embeds flattened KiCad 10 library symbols, places components left-to-right on a 2.54mm
    grid, routes orthogonal Manhattan wires with junctions and power symbols (GND + PWR_FLAG),
    adds no-connect markers on unused pins, creates a `.kicad_pro` project file, runs KiCad 10
    native `kicad-cli sch erc`, and exports PDF + SVG renderings.

    Args:
        project_name: Project identifier previously built with `build_and_check_circuit`.
        run_kicad_erc: If True (default), run `kicad-cli sch erc --format json` on the schematic.
        export_pdf: If True (default), export `<project_name>_schematic.pdf`.
        export_svg: If True (default), export `<project_name>_schematic.svg`.

    Returns:
        Dict with `success`, `schematic_path`, `project_file`, `stats`, `kicad_erc`, and `artifacts`.
    """
    settings = get_settings()
    safe_name = _sanitize_project_name(project_name)
    project_dir = settings.output_dir / safe_name
    netlist_path = project_dir / f"{safe_name}.net"
    sch_path = project_dir / f"{safe_name}.kicad_sch"

    if not netlist_path.is_file():
        return {
            "success": False,
            "error": f"Netlist not found at {netlist_path}. Run build_and_check_circuit first.",
        }

    try:
        sch_text, stats = build_kicad_schematic(
            project_name=safe_name,
            netlist_path=netlist_path,
            symbol_dirs=settings.symbol_dirs,
        )
        sch_path.write_text(sch_text, encoding="utf-8")
        pro_path = _ensure_kicad_project_file(project_dir, safe_name)
    except Exception as exc:
        return {"success": False, "error": f"{type(exc).__name__}: {exc}"}

    artifacts: dict[str, str] = {
        "kicad_sch": str(sch_path),
        "kicad_pro": str(pro_path),
    }
    env = settings.build_skidl_env()
    cli = settings.kicad_cli
    erc_summary: dict[str, Any] = {}
    export_errors: list[str] = []

    if run_kicad_erc and cli.is_file():
        erc_json_path = project_dir / f"{safe_name}_sch_erc.json"
        proc = subprocess.run(
            [
                str(cli),
                "sch",
                "erc",
                "--format",
                "json",
                "--units",
                "mm",
                "--severity-all",
                "--output",
                str(erc_json_path),
                str(sch_path),
            ],
            cwd=str(project_dir),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        if erc_json_path.is_file():
            report = json.loads(erc_json_path.read_text(encoding="utf-8"))
            all_viols: list[dict[str, Any]] = []
            for sheet in report.get("sheets", []):
                all_viols.extend(sheet.get("violations", []))
            errors = [
                {
                    "type": v.get("type", ""),
                    "description": v.get("description", ""),
                    "items": [it.get("description", "") for it in v.get("items", [])[:3]],
                }
                for v in all_viols
                if str(v.get("severity", "")).lower() == "error"
            ]
            warnings = [
                {
                    "type": v.get("type", ""),
                    "description": v.get("description", ""),
                    "items": [it.get("description", "") for it in v.get("items", [])[:3]],
                }
                for v in all_viols
                if str(v.get("severity", "")).lower() == "warning"
            ]
            erc_summary = {
                "passed": len(errors) == 0,
                "error_count": len(errors),
                "warning_count": len(warnings),
                "errors": errors[:20],
                "warnings": warnings[:15],
                "report_path": str(erc_json_path),
            }
            artifacts["sch_erc_json"] = str(erc_json_path)
        else:
            erc_summary = {
                "passed": False,
                "error": f"kicad-cli sch erc failed (code {proc.returncode}): {proc.stderr[-500:]}",
            }

    if export_pdf and cli.is_file():
        pdf_path = project_dir / f"{safe_name}_schematic.pdf"
        proc = subprocess.run(
            [str(cli), "sch", "export", "pdf", "--output", str(pdf_path), str(sch_path)],
            cwd=str(project_dir),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        if proc.returncode == 0 and pdf_path.is_file():
            artifacts["schematic_pdf"] = str(pdf_path)
        else:
            export_errors.append(f"pdf export failed: {proc.stderr[-300:]}")

    if export_svg and cli.is_file():
        svg_dir = project_dir / "schematic_svg"
        svg_dir.mkdir(parents=True, exist_ok=True)
        proc = subprocess.run(
            [str(cli), "sch", "export", "svg", "--output", str(svg_dir), str(sch_path)],
            cwd=str(project_dir),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        svgs = sorted(svg_dir.glob("*.svg"))
        if proc.returncode == 0 and svgs:
            artifacts["schematic_svg"] = str(svgs[0])
        else:
            export_errors.append(f"svg export failed: {proc.stderr[-300:]}")

    erc_ok = erc_summary.get("passed", True) if run_kicad_erc else True
    return {
        "success": erc_ok and not stats.get("unrouted_nets") and not export_errors,
        "project_name": safe_name,
        "schematic_path": str(sch_path),
        "stats": stats,
        "kicad_erc": erc_summary,
        "artifacts": artifacts,
        "export_errors": export_errors,
    }
