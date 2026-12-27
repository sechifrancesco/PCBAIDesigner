"""KiCad 10 symbol, pin, and footprint lookup tools for grounding the AI agent."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pcbaidesigner.config import get_settings


@dataclass(frozen=True)
class SymbolEntry:
    library: str
    symbol: str
    description: str
    keywords: str
    footprint: str


@dataclass(frozen=True)
class FootprintEntry:
    library: str
    footprint: str

    @property
    def full_name(self) -> str:
        return f"{self.library}:{self.footprint}"


_SYMBOL_INDEX: list[SymbolEntry] | None = None
_FOOTPRINT_INDEX: list[FootprintEntry] | None = None

# Top-level symbol definitions in KiCad S-expression .kicad_sym files are indented with
# a single tab or 2 spaces, while sub-unit symbols contain "_0_1", "_1_1", etc.
_TOP_SYMBOL_RE = re.compile(r'^\s{1,2}\(symbol\s+"([^"]+)"', re.MULTILINE)
_SUB_UNIT_RE = re.compile(r"_\d+_\d+$")
_PROP_DESCR_RE = re.compile(r'\(property\s+"Description"\s+"([^"]*)"')
_PROP_KW_RE = re.compile(r'\(property\s+"ki_keywords"\s+"([^"]*)"')
_PROP_FP_RE = re.compile(r'\(property\s+"Footprint"\s+"([^"]*)"')


def _build_symbol_index() -> list[SymbolEntry]:
    settings = get_settings()
    entries: list[SymbolEntry] = []
    seen_files: set[Path] = set()

    for sym_dir in settings.symbol_dirs:
        if not sym_dir.is_dir():
            continue
        for sym_file in sorted(sym_dir.glob("*.kicad_sym")):
            resolved = sym_file.resolve()
            if resolved in seen_files:
                continue
            seen_files.add(resolved)
            lib_name = sym_file.stem
            try:
                text = sym_file.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue

            matches = [
                m
                for m in _TOP_SYMBOL_RE.finditer(text)
                if not _SUB_UNIT_RE.search(m.group(1))
            ]
            for idx, match in enumerate(matches):
                sym_name = match.group(1)
                start = match.start()
                end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
                # Metadata properties always appear near the start of each symbol block.
                header = text[start : min(end, start + 3000)]
                descr_m = _PROP_DESCR_RE.search(header)
                kw_m = _PROP_KW_RE.search(header)
                fp_m = _PROP_FP_RE.search(header)
                entries.append(
                    SymbolEntry(
                        library=lib_name,
                        symbol=sym_name,
                        description=descr_m.group(1) if descr_m else "",
                        keywords=kw_m.group(1) if kw_m else "",
                        footprint=fp_m.group(1) if fp_m else "",
                    )
                )

    return entries


def _get_symbol_index() -> list[SymbolEntry]:
    global _SYMBOL_INDEX
    if _SYMBOL_INDEX is None:
        _SYMBOL_INDEX = _build_symbol_index()
    return _SYMBOL_INDEX


def _build_footprint_index() -> list[FootprintEntry]:
    settings = get_settings()
    entries: list[FootprintEntry] = []
    fp_root = settings.footprint_dir
    if not fp_root.is_dir():
        return entries

    for pretty_dir in sorted(fp_root.glob("*.pretty")):
        if not pretty_dir.is_dir():
            continue
        lib_name = pretty_dir.stem
        try:
            with os.scandir(pretty_dir) as it:
                for entry in it:
                    if entry.is_file() and entry.name.lower().endswith(".kicad_mod"):
                        entries.append(
                            FootprintEntry(
                                library=lib_name,
                                footprint=entry.name[:-10],
                            )
                        )
        except OSError:
            continue

    entries.sort(key=lambda e: (e.library, e.footprint))
    return entries


def _get_footprint_index() -> list[FootprintEntry]:
    global _FOOTPRINT_INDEX
    if _FOOTPRINT_INDEX is None:
        _FOOTPRINT_INDEX = _build_footprint_index()
    return _FOOTPRINT_INDEX


def search_symbols(
    query: str,
    library: str = "",
    max_results: int = 20,
) -> dict[str, Any]:
    """Search local KiCad 10 schematic symbol libraries by name, description, or keywords.

    Args:
        query: Space-separated keywords (all must match, case-insensitive).
            Examples: "LED", "Conn_01x02", "resistor", "AMS1117", "LDO 3.3V".
        library: Optional library name filter (substring match, e.g. "Device",
            "Connector_Generic", "Regulator_Linear").
        max_results: Maximum number of matches to return (1 to 50).

    Returns:
        A dict with total_matches and a list of matching symbols containing
        library, symbol, description, keywords, and default_footprint.
    """
    max_results = max(1, min(int(max_results), 50))
    terms = [t.lower() for t in query.strip().split() if t.strip()]
    lib_filter = library.strip().lower()

    if not terms and not lib_filter:
        return {"error": "Provide a non-empty query or library filter.", "matches": []}

    scored: list[tuple[int, SymbolEntry]] = []
    for entry in _get_symbol_index():
        if lib_filter and lib_filter not in entry.library.lower():
            continue
        haystack = (
            f"{entry.library} {entry.symbol} {entry.description} {entry.keywords}"
        ).lower()
        if all(t in haystack for t in terms):
            # Rank exact symbol name matches highest, then prefix matches, then general matches.
            sym_l = entry.symbol.lower()
            if len(terms) == 1 and sym_l == terms[0]:
                score = 0
            elif any(sym_l == t for t in terms):
                score = 1
            elif any(sym_l.startswith(t) for t in terms):
                score = 2
            elif all(t in f"{entry.library.lower()} {sym_l}" for t in terms):
                score = 3
            else:
                score = 4
            scored.append((score, entry))

    scored.sort(key=lambda item: (item[0], len(item[1].symbol), item[1].library, item[1].symbol))
    top = scored[:max_results]
    return {
        "query": query,
        "library_filter": library,
        "total_matches": len(scored),
        "returned": len(top),
        "matches": [
            {
                "library": e.library,
                "symbol": e.symbol,
                "description": e.description,
                "keywords": e.keywords,
                "default_footprint": e.footprint,
            }
            for _, e in top
        ],
    }


def inspect_part_pins(library: str, part_name: str) -> dict[str, Any]:
    """Inspect the exact pins and metadata of a KiCad 10 symbol via SKiDL.

    Always call this before connecting a part in SKiDL code so pin numbers,
    pin names, and electrical types are 100% accurate.

    Args:
        library: Exact KiCad library name (e.g. "Device", "Connector_Generic").
        part_name: Exact symbol name inside that library (e.g. "R", "LED", "Conn_01x02").

    Returns:
        A dict containing ref_prefix, description, default_footprint, and pins
        (list of dicts with num, name, and type).
    """
    settings = get_settings()
    prev_cwd = os.getcwd()
    try:
        # Ensure SKiDL reads the project's .skidlcfg on first import.
        os.chdir(settings.project_root)
        import skidl
        from skidl import Part, TEMPLATE

        for attr in ("skidl_storage_dir", "pickle_dir", "part_search_db_dir"):
            val = getattr(skidl.config, attr, None)
            if val:
                abs_path = Path(val)
                if not abs_path.is_absolute():
                    abs_path = (settings.project_root / abs_path).resolve()
                abs_path.mkdir(parents=True, exist_ok=True)
                setattr(skidl.config, attr, str(abs_path))

        part = Part(
            library,
            part_name,
            tool=settings.skidl_tool,
            dest=TEMPLATE,
        )
        pins = [
            {
                "num": str(pin.num),
                "name": str(pin.name),
                "type": getattr(pin.func, "name", str(pin.func)),
            }
            for pin in part.pins
        ]
        # Sort numerically when possible.
        pins.sort(key=lambda p: (0, int(p["num"])) if p["num"].isdigit() else (1, p["num"]))
        return {
            "library": library,
            "part_name": part_name,
            "ref_prefix": getattr(part, "ref_prefix", ""),
            "description": getattr(part, "description", ""),
            "default_footprint": getattr(part, "footprint", ""),
            "pin_count": len(pins),
            "pins": pins,
        }
    except Exception as exc:
        return {
            "library": library,
            "part_name": part_name,
            "error": f"{type(exc).__name__}: {exc}",
        }
    finally:
        os.chdir(prev_cwd)


def search_footprints(
    query: str,
    library: str = "",
    max_results: int = 20,
) -> dict[str, Any]:
    """Search local KiCad 10 footprint libraries (.pretty/.kicad_mod).

    Args:
        query: Space-separated terms that must all appear in library or footprint name.
            Examples: "R_0603", "LED_0603", "PinHeader_1x02 2.54", "SOT-223".
        library: Optional footprint library filter (e.g. "Resistor_SMD", "LED_SMD").
        max_results: Maximum number of matches to return (1 to 50).

    Returns:
        A dict with total_matches and a list of exact "Library:Footprint" strings.
    """
    max_results = max(1, min(int(max_results), 50))
    terms = [t.lower() for t in query.strip().split() if t.strip()]
    lib_filter = library.strip().lower()

    if not terms and not lib_filter:
        return {"error": "Provide a non-empty query or library filter.", "matches": []}

    scored: list[tuple[int, FootprintEntry]] = []
    for entry in _get_footprint_index():
        if lib_filter and lib_filter not in entry.library.lower():
            continue
        haystack = f"{entry.library} {entry.footprint}".lower()
        if all(t in haystack for t in terms):
            fp_l = entry.footprint.lower()
            if len(terms) == 1 and fp_l == terms[0]:
                score = 0
            elif any(fp_l.startswith(t) for t in terms):
                score = 1
            else:
                score = 2
            scored.append((score, entry))

    scored.sort(key=lambda item: (item[0], len(item[1].footprint), item[1].library, item[1].footprint))
    top = scored[:max_results]
    return {
        "query": query,
        "library_filter": library,
        "total_matches": len(scored),
        "returned": len(top),
        "matches": [e.full_name for _, e in top],
    }
