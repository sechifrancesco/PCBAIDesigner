"""Isolated subprocess runner for executing SKiDL scripts, running ERC, and exporting netlist/BOM."""

from __future__ import annotations

import builtins
import csv
import json
import os
import runpy
import sys
import traceback
from pathlib import Path


def _collect_circuit_summary(circuit) -> tuple[list[dict], list[dict], list[str]]:
    parts_summary: list[dict] = []
    missing_footprints: list[str] = []

    for part in circuit.parts:
        ref = str(getattr(part, "ref", ""))
        name = str(getattr(part, "name", ""))
        value = str(getattr(part, "value", ""))
        footprint = str(getattr(part, "footprint", "") or "")
        parts_summary.append(
            {
                "ref": ref,
                "name": name,
                "value": value,
                "footprint": footprint,
            }
        )
        if not footprint.strip():
            missing_footprints.append(ref or name)

    nets_summary: list[dict] = []
    for net in circuit.nets:
        pins = [
            f"{pin.part.ref}.{pin.num}" + (f"({pin.name})" if pin.name else "")
            for pin in net.pins
        ]
        if pins:
            nets_summary.append({"name": str(net.name), "pins": pins})

    return parts_summary, nets_summary, missing_footprints


def _write_bom_csv(bom_path: Path, parts_summary: list[dict]) -> None:
    grouped: dict[tuple[str, str, str], list[str]] = {}
    for p in parts_summary:
        key = (p["name"], p["value"], p["footprint"])
        grouped.setdefault(key, []).append(p["ref"])

    with bom_path.open("w", encoding="utf-8", newline="") as fp:
        writer = csv.writer(fp)
        writer.writerow(["Refs", "Qty", "Symbol", "Value", "Footprint"])
        for (symbol, value, footprint), refs in sorted(grouped.items()):
            writer.writerow([", ".join(sorted(refs)), len(refs), symbol, value, footprint])


def main() -> int:
    if len(sys.argv) != 5:
        print(
            json.dumps(
                {
                    "success": False,
                    "python_error": "Usage: _skidl_runner <project_root> <project_dir> <project_name> <script_path>",
                }
            )
        )
        return 2

    project_root = Path(sys.argv[1]).resolve()
    project_dir = Path(sys.argv[2]).resolve()
    project_name = sys.argv[3]
    script_path = Path(sys.argv[4]).resolve()
    result_path = project_dir / "_run_result.json"

    result: dict = {
        "success": False,
        "project_name": project_name,
        "python_error": "",
        "erc_errors": 0,
        "erc_warnings": 0,
        "erc_report": "",
        "missing_footprints": [],
        "parts": [],
        "nets": [],
        "artifacts": {
            "script": str(script_path),
            "netlist": "",
            "bom_csv": "",
            "erc_log": "",
        },
    }

    try:
        # Import SKiDL from project_root so .skidlcfg and .skidl_cache are picked up.
        os.chdir(project_root)
        import skidl
        from skidl import ERC, erc_logger, generate_netlist

        # Convert relative cache paths from .skidlcfg into absolute paths before chdir.
        for attr in ("skidl_storage_dir", "pickle_dir", "part_search_db_dir"):
            val = getattr(skidl.config, attr, None)
            if val:
                abs_path = Path(val)
                if not abs_path.is_absolute():
                    abs_path = (project_root / abs_path).resolve()
                abs_path.mkdir(parents=True, exist_ok=True)
                setattr(skidl.config, attr, str(abs_path))

        # Switch to project_dir so .erc and generated files stay neatly inside output/<project>.
        os.chdir(project_dir)

        # Execute the agent's SKiDL script.
        runpy.run_path(str(script_path), run_name="__main__")

        circuit = builtins.default_circuit
        parts_summary, nets_summary, missing_footprints = _collect_circuit_summary(circuit)
        result["parts"] = parts_summary
        result["nets"] = nets_summary
        result["missing_footprints"] = missing_footprints

        if not parts_summary:
            result["python_error"] = (
                "The SKiDL script executed without errors, but no Part instances were created in the circuit."
            )
            result_path.write_text(json.dumps(result, indent=2), encoding="utf-8")
            return 1

        # Run a clean single-pass ERC.
        erc_logger.error.count = 0
        erc_logger.warning.count = 0
        ERC()

        erc_errors = int(erc_logger.error.count)
        erc_warnings = int(erc_logger.warning.count)
        result["erc_errors"] = erc_errors
        result["erc_warnings"] = erc_warnings

        # Read the generated .erc log file if present.
        erc_files = sorted(
            project_dir.glob("*.erc"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if erc_files:
            erc_log_path = erc_files[0]
            result["artifacts"]["erc_log"] = str(erc_log_path)
            result["erc_report"] = erc_log_path.read_text(encoding="utf-8", errors="ignore").strip()

        # Always write BOM so the agent/user can inspect parts.
        bom_path = project_dir / f"{project_name}_bom.csv"
        _write_bom_csv(bom_path, parts_summary)
        result["artifacts"]["bom_csv"] = str(bom_path)

        # Generate KiCad netlist when ERC has zero errors.
        if erc_errors == 0:
            netlist_path = project_dir / f"{project_name}.net"
            generate_netlist(file_=str(netlist_path), do_backup=False)
            result["artifacts"]["netlist"] = str(netlist_path)
            result["success"] = len(missing_footprints) == 0
        else:
            result["success"] = False

    except BaseException:
        result["python_error"] = traceback.format_exc()
        result["success"] = False

    result_path.write_text(json.dumps(result, indent=2), encoding="utf-8")
    return 0 if result["success"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
