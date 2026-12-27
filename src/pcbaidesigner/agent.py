"""Gemini-powered PCB design agent with deterministic KiCad 10 / SKiDL tool calling."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

from google import genai
from google.genai import types
from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel

from pcbaidesigner.config import Settings, get_settings
from pcbaidesigner.prompts import SYSTEM_PROMPT
from pcbaidesigner.tools import (
    build_and_check_circuit,
    export_pcb_manufacturing,
    generate_kicad_schematic,
    init_and_place_pcb,
    inspect_part_pins,
    inspect_pcb_renders,
    route_pcb,
    run_pcb_drc,
    search_footprints,
    search_symbols,
)


ToolFunc = Callable[..., dict[str, Any]]

DEFAULT_TOOLS: list[ToolFunc] = [
    search_symbols,
    inspect_part_pins,
    search_footprints,
    build_and_check_circuit,
    generate_kicad_schematic,
    init_and_place_pcb,
    route_pcb,
    run_pcb_drc,
    inspect_pcb_renders,
    export_pcb_manufacturing,
]


def _summarize_tool_args(name: str, args: dict[str, Any]) -> str:
    if name == "build_and_check_circuit":
        proj = args.get("project_name", "?")
        lines = len(str(args.get("skidl_code", "")).splitlines())
        return f"project_name={proj!r}, skidl_code=<{lines} lines>"
    if name == "generate_kicad_schematic":
        ok = result.get("success", False)
        stats = result.get("stats") or {}
        erc = result.get("kicad_erc") or {}
        tag = "[green]PASS[/green]" if ok else "[yellow]ISSUES[/yellow]"
        return (
            f"{tag} | parts={stats.get('component_count', 0)}, wires={stats.get('wire_count', 0)}, "
            f"kicad_erc_errors={erc.get('error_count', '?')}, warnings={erc.get('warning_count', '?')}"
        )
    if name == "init_and_place_pcb":
        proj = args.get("project_name", "?")
        w = args.get("board_width_mm", "?")
        h = args.get("board_height_mm", "?")
        n = len(args.get("placements") or [])
        mh = args.get("mounting_hole_size", "none")
        cr = args.get("corner_radius_mm", 0)
        extra = f", holes={mh}" if mh and mh != "none" else ""
        extra += f", r={cr}mm" if cr else ""
        return f"project_name={proj!r}, size={w}x{h}mm, placements={n}{extra}"
    return ", ".join(f"{k}={v!r}" for k, v in args.items())


def _summarize_tool_result(name: str, result: dict[str, Any]) -> str:
    if "error" in result and result["error"]:
        return f"[red]error:[/red] {result['error']}"
    if name in ("search_symbols", "search_footprints"):
        return (
            f"returned {result.get('returned', 0)} / {result.get('total_matches', 0)} matches"
        )
    if name == "inspect_part_pins":
        return f"{result.get('pin_count', 0)} pins ({result.get('ref_prefix', '')})"
    if name == "build_and_check_circuit":
        ok = result.get("success", False)
        errs = result.get("erc_errors", 0)
        warns = result.get("erc_warnings", 0)
        parts = len(result.get("parts", []))
        if ok:
            return (
                f"[green]PASS[/green] | parts={parts}, erc_errors={errs}, erc_warnings={warns}"
            )
        if result.get("python_error"):
            first_line = str(result["python_error"]).strip().splitlines()[-1]
            return f"[red]FAIL (Python)[/red] | {first_line}"
        return (
            f"[yellow]FAIL[/yellow] | parts={parts}, erc_errors={errs}, "
            f"erc_warnings={warns}, missing_fp={len(result.get('missing_footprints', []))}"
        )
    if name == "generate_kicad_schematic":
        ok = result.get("success", False)
        stats = result.get("stats") or {}
        erc = result.get("kicad_erc") or {}
        tag = "[green]PASS[/green]" if ok else "[yellow]ISSUES[/yellow]"
        return (
            f"{tag} | parts={stats.get('component_count', 0)}, wires={stats.get('wire_count', 0)}, "
            f"kicad_erc_errors={erc.get('error_count', '?')}, warnings={erc.get('warning_count', '?')}"
        )
    if name == "init_and_place_pcb":
        ok = result.get("success", False)
        ov = len(result.get("courtyard_overlaps", []))
        oob = len(result.get("out_of_bounds", []))
        comps = len(result.get("components", []))
        tag = "[green]OK[/green]" if ok else "[yellow]ISSUES[/yellow]"
        return f"{tag} | components={comps}, overlaps={ov}, out_of_bounds={oob}"
    if name == "route_pcb":
        ok = result.get("success", False)
        segs = result.get("segment_count", 0)
        vias = result.get("via_count", 0)
        failed = len(result.get("failed_connections", []))
        drc = result.get("drc") or {}
        drc_err = drc.get("error_count", "?")
        drc_unc = drc.get("unconnected_count", "?")
        tag = "[green]PASS[/green]" if ok else "[yellow]FAIL[/yellow]"
        return (
            f"{tag} | segs={segs}, vias={vias}, route_fail={failed}, "
            f"drc_errors={drc_err}, unconnected={drc_unc}"
        )
    if name == "run_pcb_drc":
        passed = result.get("passed", False)
        tag = "[green]PASS[/green]" if passed else "[yellow]FAIL[/yellow]"
        return (
            f"{tag} | errors={result.get('error_count', 0)}, "
            f"warnings={result.get('warning_count', 0)}, "
            f"unconnected={result.get('unconnected_count', 0)}"
        )
    if name == "inspect_pcb_renders":
        ok = result.get("success", False)
        tag = "[green]RENDERED[/green]" if ok else "[yellow]PARTIAL[/yellow]"
        return f"{tag} | attached Top & Bottom 3D PNGs to visual context"
    if name == "export_pcb_manufacturing":
        ok = result.get("success", False)
        tag = "[green]OK[/green]" if ok else "[yellow]PARTIAL[/yellow]"
        return f"{tag} | gerbers={result.get('gerber_count', 0)}, errors={len(result.get('errors', []))}"
    return json.dumps(result)[:160]


class PCBDesignAgent:
    """Interactive and single-shot AI agent for designing circuits with SKiDL + KiCad 10."""

    def __init__(
        self,
        settings: Settings | None = None,
        model: str | None = None,
        max_steps: int = 40,
        console: Console | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        if not self.settings.gemini_api_key:
            raise ValueError(
                "GEMINI_API_KEY is not set. Add it to .env or your environment variables."
            )
        self.model = model or self.settings.gemini_model
        self.max_steps = max_steps
        self.console = console or Console()
        self.client = genai.Client(api_key=self.settings.gemini_api_key)

        self.tools: list[ToolFunc] = list(DEFAULT_TOOLS)
        self._tool_map: dict[str, ToolFunc] = {fn.__name__: fn for fn in self.tools}
        self.history: list[types.Content] = []

    def _build_config(self) -> types.GenerateContentConfig:
        return types.GenerateContentConfig(
            system_instruction=SYSTEM_PROMPT,
            tools=self.tools,
            temperature=0.2,
            automatic_function_calling=types.AutomaticFunctionCallingConfig(
                disable=True
            ),
        )

    def _execute_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        fn = self._tool_map.get(name)
        if fn is None:
            return {"error": f"Unknown tool: {name}"}
        try:
            return fn(**args)
        except Exception as exc:
            return {"error": f"{type(exc).__name__}: {exc}"}

    def run_turn(self, user_prompt: str, verbose: bool = True) -> str:
        """Send a user prompt and run tool-calling iterations until a final answer."""
        self.history.append(
            types.Content(
                role="user",
                parts=[types.Part.from_text(text=user_prompt)],
            )
        )

        config = self._build_config()

        for step in range(1, self.max_steps + 1):
            response = self.client.models.generate_content(
                model=self.model,
                contents=self.history,
                config=config,
            )

            candidates = response.candidates or []
            if not candidates or not candidates[0].content:
                return "No response received from the model."

            model_content = candidates[0].content
            self.history.append(model_content)

            function_calls = [
                part.function_call
                for part in (model_content.parts or [])
                if part.function_call is not None
            ]

            if not function_calls:
                final_text = response.text or ""
                if verbose and final_text:
                    self.console.print(
                        Panel(
                            Markdown(final_text),
                            title=f"[bold cyan]PCBAIDesigner ({self.model})[/bold cyan]",
                            border_style="cyan",
                        )
                    )
                return final_text

            response_parts: list[types.Part] = []
            for fc in function_calls:
                tool_name = fc.name or ""
                tool_args = dict(fc.args) if fc.args else {}
                if verbose:
                    self.console.print(
                        f"  [dim]step {step}[/dim] [bold blue]→ {tool_name}[/bold blue]"
                        f"({_summarize_tool_args(tool_name, tool_args)})"
                    )

                tool_result = self._execute_tool(tool_name, tool_args)
                attached_images: list[str] = []
                if isinstance(tool_result, dict) and "_image_paths" in tool_result:
                    raw_imgs = tool_result.pop("_image_paths")
                    if isinstance(raw_imgs, list):
                        attached_images = [str(p) for p in raw_imgs if p]

                if verbose:
                    self.console.print(
                        f"         [dim]←[/dim] {_summarize_tool_result(tool_name, tool_result)}"
                    )

                part_kwargs: dict[str, Any] = {
                    "name": tool_name,
                    "response": tool_result,
                }
                if getattr(fc, "id", None):
                    part_kwargs["id"] = fc.id
                response_parts.append(types.Part.from_function_response(**part_kwargs))

                for img_path_str in attached_images:
                    img_path = Path(img_path_str)
                    if img_path.is_file():
                        response_parts.append(
                            types.Part.from_text(
                                text=f"Visual render attached ({img_path.name}):"
                            )
                        )
                        response_parts.append(
                            types.Part.from_bytes(
                                data=img_path.read_bytes(),
                                mime_type="image/png",
                            )
                        )

            self.history.append(types.Content(role="user", parts=response_parts))

        msg = f"Reached maximum tool-calling steps ({self.max_steps}) without a final response."
        if verbose:
            self.console.print(f"[yellow]{msg}[/yellow]")
        return msg
