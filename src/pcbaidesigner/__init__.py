"""CLI entrypoint for PCBAIDesigner."""

from __future__ import annotations

import argparse
import sys

from rich.console import Console

from pcbaidesigner.agent import PCBDesignAgent
from pcbaidesigner.config import get_settings


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pcbaidesigner",
        description="AI agent for designing KiCad 10 circuits and PCBs via SKiDL + Gemini.",
    )
    parser.add_argument(
        "prompt",
        nargs="*",
        help="Single-shot circuit design request. Omit to start an interactive session.",
    )
    parser.add_argument(
        "--model",
        default=None,
        help="Override the Gemini model (default: GEMINI_MODEL env or gemini-3.5-flash-lite).",
    )
    parser.add_argument(
        "--max-steps",
        type=int,
        default=40,
        help="Maximum tool-calling iterations per turn (default: 40).",
    )
    return parser


def main(argv: list[str] | None = None) -> None:
    parser = _build_parser()
    args = parser.parse_args(argv)
    console = Console()

    settings = get_settings()
    try:
        agent = PCBDesignAgent(
            settings=settings,
            model=args.model,
            max_steps=args.max_steps,
            console=console,
        )
    except ValueError as exc:
        console.print(f"[bold red]Configuration error:[/bold red] {exc}")
        raise SystemExit(1)

    single_prompt = " ".join(args.prompt).strip()
    if single_prompt:
        agent.run_turn(single_prompt, verbose=True)
        return

    console.print(
        f"[bold cyan]PCBAIDesigner[/bold cyan] ready "
        f"(model=[bold]{agent.model}[/bold], tool=[bold]{settings.skidl_tool}[/bold]).\n"
        "Describe the circuit you want to design, or type [bold]exit[/bold] to quit.\n"
    )
    while True:
        try:
            user_input = console.input("[bold green]You>[/bold green] ").strip()
        except (EOFError, KeyboardInterrupt):
            console.print("\nBye!")
            break
        if not user_input:
            continue
        if user_input.lower() in ("exit", "quit", "q"):
            break
        agent.run_turn(user_input, verbose=True)


if __name__ == "__main__":
    main(sys.argv[1:])
