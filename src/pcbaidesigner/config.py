"""Project configuration and environment setup for PCBAIDesigner."""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path


DEFAULT_KICAD_ROOT = Path(r"C:\Program Files\KiCad\10.0")
DEFAULT_KICAD_SHARE_DIR = DEFAULT_KICAD_ROOT / "share" / "kicad"
DEFAULT_KICAD_CLI = DEFAULT_KICAD_ROOT / "bin" / "kicad-cli.exe"
DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"


def find_project_root(start: Path | None = None) -> Path:
    """Locate the repository root containing pyproject.toml or .skidlcfg."""
    current = (start or Path.cwd()).resolve()
    for candidate in (current, *current.parents):
        if (candidate / "pyproject.toml").exists() or (candidate / ".skidlcfg").exists():
            return candidate
    return current


def load_dotenv_file(env_path: Path) -> None:
    """Load KEY=VALUE pairs from a .env file without overriding existing env vars."""
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


def _load_skidlcfg(project_root: Path) -> dict:
    cfg_path = project_root / ".skidlcfg"
    if not cfg_path.is_file():
        return {}
    try:
        return json.loads(cfg_path.read_text(encoding="utf-8"))
    except Exception:
        return {}


@dataclass
class Settings:
    """Runtime settings for PCBAIDesigner."""

    project_root: Path
    output_dir: Path
    skidl_cache_dir: Path
    skidl_tool: str
    symbol_dirs: list[Path] = field(default_factory=list)
    footprint_dir: Path = DEFAULT_KICAD_SHARE_DIR / "footprints"
    footprint_table_dir: Path = DEFAULT_KICAD_SHARE_DIR / "template"
    kicad_3dmodel_dir: Path = DEFAULT_KICAD_SHARE_DIR / "3dmodels"
    kicad_cli: Path = DEFAULT_KICAD_CLI
    gemini_api_key: str = ""
    gemini_model: str = DEFAULT_GEMINI_MODEL

    def ensure_dirs(self) -> None:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.skidl_cache_dir.mkdir(parents=True, exist_ok=True)
        (self.skidl_cache_dir / "lib_pickle_dir").mkdir(parents=True, exist_ok=True)
        kicad_cfg_v10 = self.skidl_cache_dir / "kicad_cfg" / "10.0"
        kicad_cfg_v10.mkdir(parents=True, exist_ok=True)
        for tbl_name in ("fp-lib-table", "sym-lib-table"):
            dst_tbl = kicad_cfg_v10 / tbl_name
            src_tbl = self.footprint_table_dir / tbl_name
            if not dst_tbl.exists() and src_tbl.is_file():
                shutil.copy2(src_tbl, dst_tbl)

    def build_skidl_env(self) -> dict[str, str]:
        """Return environment variables configured for KiCad 10 and local SKiDL cache."""
        env = os.environ.copy()
        if self.symbol_dirs:
            for d in self.symbol_dirs:
                if d.is_dir() and any(d.glob("*.kicad_sym")):
                    env.setdefault("KICAD10_SYMBOL_DIR", str(d))
                    break
        if self.footprint_dir.is_dir():
            env.setdefault("KICAD10_FOOTPRINT_DIR", str(self.footprint_dir))
        if self.kicad_3dmodel_dir.is_dir():
            env.setdefault("KICAD10_3DMODEL_DIR", str(self.kicad_3dmodel_dir))
        env["KICAD_CONFIG_HOME"] = str(self.skidl_cache_dir / "kicad_cfg")
        env["PYTHONUTF8"] = "1"
        return env


_SETTINGS: Settings | None = None


def get_settings(project_root: Path | None = None) -> Settings:
    """Return cached Settings instance, loading .env and .skidlcfg on first call."""
    global _SETTINGS
    if _SETTINGS is not None and project_root is None:
        return _SETTINGS

    root = find_project_root(project_root)
    load_dotenv_file(root / ".env")
    skidlcfg = _load_skidlcfg(root)

    tool = skidlcfg.get("tool", "kicad10")
    raw_sym_dirs = skidlcfg.get("lib_search_paths", {}).get(tool, [])
    symbol_dirs: list[Path] = []
    for entry in raw_sym_dirs:
        p = Path(entry)
        if not p.is_absolute():
            p = (root / p).resolve()
        if p.is_dir() and p not in symbol_dirs:
            symbol_dirs.append(p)

    kicad_share = Path(os.environ.get("KICAD_SHARE_DIR", str(DEFAULT_KICAD_SHARE_DIR)))
    default_sym = kicad_share / "symbols"
    if default_sym.is_dir() and default_sym not in symbol_dirs:
        symbol_dirs.append(default_sym)

    footprint_dir = Path(
        os.environ.get("KICAD10_FOOTPRINT_DIR", str(kicad_share / "footprints"))
    )
    footprint_table_dir = kicad_share / "template"
    raw_fp_dirs = skidlcfg.get("footprint_search_paths", {}).get(tool, [])
    for entry in raw_fp_dirs:
        if entry:
            p = Path(entry)
            if p.is_dir():
                footprint_table_dir = p
                break

    kicad_3dmodel_dir = Path(
        os.environ.get("KICAD10_3DMODEL_DIR", str(kicad_share / "3dmodels"))
    )
    kicad_cli = Path(os.environ.get("KICAD_CLI_PATH", str(DEFAULT_KICAD_CLI)))

    settings = Settings(
        project_root=root,
        output_dir=Path(os.environ.get("PCBAI_OUTPUT_DIR", str(root / "output"))),
        skidl_cache_dir=root / ".skidl_cache",
        skidl_tool=tool,
        symbol_dirs=symbol_dirs,
        footprint_dir=footprint_dir,
        footprint_table_dir=footprint_table_dir,
        kicad_3dmodel_dir=kicad_3dmodel_dir,
        kicad_cli=kicad_cli,
        gemini_api_key=os.environ.get("GEMINI_API_KEY", "").strip(),
        gemini_model=os.environ.get("GEMINI_MODEL", DEFAULT_GEMINI_MODEL).strip()
        or DEFAULT_GEMINI_MODEL,
    )
    settings.ensure_dirs()

    # Populate KiCad env vars in current process as well for in-process SKiDL calls.
    for k, v in settings.build_skidl_env().items():
        if k.startswith("KICAD"):
            os.environ.setdefault(k, v)

    if project_root is None:
        _SETTINGS = settings
    return settings
