# PCBAIDesigner

**PCBAIDesigner** is a closed-loop, multimodal AI hardware engineering agent that turns natural-language circuit specifications into complete, verified **KiCad 10** projects—from Python **SKiDL** circuit synthesis and orthogonal **`.kicad_sch`** schematics to 2-layer routed **`.kicad_pcb`** layouts, native **ERC/DRC** checks, visual 3D self-review, and fabrication-ready manufacturing packs (Gerbers, Drill, BOM, CPL, and 3D STEP).

Built with the **Google Gemini API (`google-genai`)**, **SKiDL 3**, and **KiCad 10 CLI (`kicad-cli`)**.

---

## Showcase: Autonomous End-to-End Output

Below is a complete **ATtiny85 I2C sensor node** (`attiny85_sensor_node` — 15 components, `AMS1117-3.3` LDO, `ATtiny85-20S` SOIC-8 MCU, tactile reset switch, I2C pull-ups, status LED, 4× M3 mounting holes, 3 mm rounded corners, and a continuous `B.Cu` ground plane) designed, wired, routed, and verified autonomously by `PCBAIDesigner` with **0 KiCad ERC errors** and **0 KiCad DRC errors / 0 unconnected items**:

| 3D PCB Render — Top (`F.Cu`) | 3D PCB Render — Bottom (`B.Cu` GND Plane) |
| :---: | :---: |
| ![ATtiny85 PCB Top Render](docs/images/example_pcb_top.png) | ![ATtiny85 PCB Bottom Render](docs/images/example_pcb_bottom.png) |

<details>
<summary><strong>View Generated KiCad 10 Schematic (<code>attiny85_sensor_node.kicad_sch</code>)</strong></summary>

![ATtiny85 Generated Schematic](docs/images/example_schematic.svg)

</details>

---

## Key Features

- **Zero-Hallucination Library Grounding**: Indexes all local KiCad 10 symbol libraries (`.kicad_sym`) and footprint libraries (`.pretty/.kicad_mod`), and inspects exact pin numbers, names, and electrical types via SKiDL before writing any circuit code.
- **Isolated SKiDL Synthesis & ERC Self-Correction**: Executes generated SKiDL scripts in clean subprocesses to prevent global-state contamination, checks for missing footprints and ERC errors, and iteratively repairs issues until clean.
- **Native KiCad 10 Schematic Generation (`.kicad_sch`)**: Automatically flattens KiCad symbol inheritance (`extends`), places functional blocks left-to-right on a 2.54 mm grid, routes orthogonal Manhattan wires on a 1.27 mm grid with junctions, `power:GND`, `power:PWR_FLAG`, and `no_connect` markers, verifies with `kicad-cli sch erc`, and exports PDF/SVG.
- **2-Layer PCB Layout, Mechanical Features & A\* Routing (`.kicad_pcb`)**:
  - Embeds real KiCad 10 `.kicad_mod` footprints (including 3D model references and fresh UUIDs).
  - Supports automatic 4-corner **M2 / M2.5 / M3 mounting holes**, **rounded board corners**, and courtyard overlap / board-edge boundary verification.
  - Built-in 2-layer octilinear (45°/90°) A\* router with adaptive fine-pitch grid resolution, wider power rails, and automatic GND via stitching into a native `B.Cu` copper pour.
- **Real KiCad 10 DRC & Zone Refill**: Calls `kicad-cli pcb drc --refill-zones --save-board --format json` to fill copper zones natively and validate clearance, track, via, and connectivity rules.
- **Multimodal Visual Self-Review**: Renders Top & Bottom 3D PNG previews via `kicad-cli pcb render` and attaches the image bytes directly into Gemini's conversation context so the agent can visually inspect silkscreen, alignment, spacing, and ground-plane integrity.
- **One-Command Fabrication Pack**: Exports Gerber X2 layers, Excellon drill files (`.drl`), Pick & Place CSV (`_pos.csv`), BOM CSV (`_bom.csv`), 2D SVG, 3D STEP (`.step`), and Top/Bottom 3D PNG renders alongside a unified `.kicad_pro` project file.

---

## Prerequisites & Installation

### Requirements

- **OS**: Windows (tested on Windows 10/11 with KiCad 10.0.8; paths are configurable for other OSes via environment variables)
- **Python**: `>=3.11, <3.15`
- **Package manager**: [`uv`](https://docs.astral.sh/uv/) (recommended) or `pip`
- **KiCad**: KiCad **10.0+** installed locally (including `kicad-cli`, standard symbol/footprint/3D libraries)
- **Google Gemini API Key**: Obtain one from [Google AI Studio](https://aistudio.google.com/apikey)

### Setup

1. **Clone the repository and sync dependencies with `uv`:**

   ```powershell
   git clone https://github.com/sechifrancesco/PCBAIDesigner.git
   cd PCBAIDesigner
   uv sync
   ```

2. **Configure your `.env` file:**

   ```powershell
   Copy-Item .env.example .env
   ```

   Edit `.env` and set your Gemini API key (and optionally override the model or KiCad paths):

   ```dotenv
   GEMINI_API_KEY=your-gemini-api-key-here

   # Optional overrides:
   # GEMINI_MODEL=gemini-3.5-flash-lite
   # KICAD_SHARE_DIR=C:\Program Files\KiCad\10.0\share\kicad
   # KICAD_CLI_PATH=C:\Program Files\KiCad\10.0\bin\kicad-cli.exe
   # PCBAI_OUTPUT_DIR=output
   ```

3. **Verify KiCad 10 paths in `.skidlcfg`:**

   `.skidlcfg` is pre-configured for KiCad 10 at `C:\Program Files\KiCad\10.0\share\kicad` and stores SKiDL caches inside the local `.skidl_cache/` directory. Adjust paths there if KiCad is installed in a custom location.

---

## Usage

Run the CLI via the virtual environment's Python module entrypoint:

```powershell
.\.venv\Scripts\python.exe -m pcbaidesigner --help
```

### CLI Options

| Flag | Default | Description |
| :--- | :--- | :--- |
| `prompt` | *(omitted)* | Optional single-shot circuit design prompt. Omit to start an interactive multi-turn session. |
| `--model MODEL` | `gemini-3.5-flash-lite` | Override the Gemini model (also configurable via `GEMINI_MODEL` in `.env`). |
| `--max-steps N` | `40` | Maximum tool-calling iterations per turn. |

### Interactive Mode

Start a conversational hardware design session where you can iterate on requirements, tweak placement, or request revisions:

```powershell
.\.venv\Scripts\python.exe -m pcbaidesigner
```

```text
PCBAIDesigner ready (model=gemini-3.5-flash-lite, tool=kicad10).
Describe the circuit you want to design, or type exit to quit.

You> Design a 5V to 3.3V LDO breakout board with status LED and 2-pin headers
```

### Single-Shot Examples

#### Example 1 — Simple 5V LED Indicator (Schematic + Netlist + BOM)

```powershell
.\.venv\Scripts\python.exe -m pcbaidesigner `
  "Design a simple circuit called led_5v_demo with a 0603 red SMD LED powered from 5V via a 2-pin 2.54mm header and a 0603 current-limiting resistor. Generate the KiCad schematic as well."
```

#### Example 2 — 5V → 3.3V LDO Regulator Board (Full Schematic + Routed PCB + Fab Pack)

```powershell
.\.venv\Scripts\python.exe -m pcbaidesigner `
  "Design a complete PCB project called ldo_5v_to_3v3 using an AMS1117-3.3 SOT-223 regulator, 2-pin 2.54mm input/output headers, 10uF+100nF 0805 input capacitors, 22uF+100nF 0805 output capacitors, and a green 0603 power LED on 3.3V. Lay out a 45x26 mm 2-layer board with a bottom GND pour, pass KiCad ERC and DRC, visually inspect the renders, and export all manufacturing files."
```

#### Example 3 — ATtiny85 I2C Sensor Node with Mounting Holes & Rounded Corners

```powershell
.\.venv\Scripts\python.exe -m pcbaidesigner `
  "Design attiny85_sensor_node from scratch: 5V header + AMS1117-3.3 LDO (10uF+100nF in, 22uF+100nF out, 0805), ATtiny85-20S SOIC-8 MCU with 100nF decoupling, 10k RESET pull-up and SMD tactile reset switch, green 0603 status LED on PB1, and a 4-pin 2.54mm I2C header (VCC, GND, PB0=SDA, PB2=SCL) with 4.7k pull-ups. Build a 56x38 mm PCB with 3 mm rounded corners, four M3 corner mounting holes, bottom GND pour, zero ERC/DRC errors, visual self-review, and full manufacturing export."
```

### Programmatic Python API

You can also invoke the agent or individual deterministic tools directly from Python:

```python
from pcbaidesigner.agent import PCBDesignAgent
from pcbaidesigner.tools import (
    generate_kicad_schematic,
    init_and_place_pcb,
    route_pcb,
    export_pcb_manufacturing,
)

# 1. Run the autonomous agent
agent = PCBDesignAgent(model="gemini-3.5-flash-lite", max_steps=40)
reply = agent.run_turn("Design a 5V to 3.3V LDO board called my_ldo_board")

# 2. Or drive deterministic tools directly on an existing verified netlist
sch_res = generate_kicad_schematic("my_ldo_board")
pcb_res = route_pcb("my_ldo_board", gnd_pour_bottom=True, run_drc=True)
mfg_res = export_pcb_manufacturing("my_ldo_board")
```

### Generated Output Structure

Every design is saved neatly under `output/<project_name>/`:

```text
output/<project_name>/
├── circuit.py                      # Modular Python SKiDL source generated by the agent
├── <project_name>.net              # KiCad S-expression netlist
├── <project_name>_bom.csv          # Grouped Bill of Materials (CSV)
├── <project_name>.kicad_pro        # Unified KiCad 10 project file (opens sch + pcb)
├── <project_name>.kicad_sch        # Routed KiCad 10 schematic
├── <project_name>_sch_erc.json     # Native KiCad 10 schematic ERC report
├── <project_name>_schematic.pdf    # Printable schematic PDF
├── schematic_svg/
│   └── <project_name>.svg          # Vector schematic SVG
├── <project_name>.kicad_pcb        # Routed & zone-filled 2-layer KiCad 10 PCB
├── <project_name>_drc.json         # Native KiCad 10 PCB DRC report
├── pcb_state.json                  # Persisted board geometry & placement state
├── previews/                       # Intermediate 3D renders inspected by Gemini
└── manufacturing/
    ├── gerbers/                    # Gerber X2 layers (.gtl, .gbl, .gts, .gm1, ...) + .drl
    ├── <project_name>_pos.csv      # Pick & Place (CPL) file
    ├── <project_name>_2d.svg       # 2D copper + silkscreen + outline SVG
    ├── <project_name>.step         # 3D CAD assembly model (STEP)
    ├── <project_name>_top.png      # Final 3D top render
    └── <project_name>_bottom.png   # Final 3D bottom render
```

---

## Software Architecture

![PCBAIDesigner Software Architecture](docs/images/architecture.png)

### Core Design Principles

1. **Closed-Loop Deterministic Verification**: LLMs excel at architecture, calculations, and iterative reasoning, but should never emit raw Gerber or S-expression board files by hand. `PCBAIDesigner` pairs Gemini with deterministic local engines (SKiDL, an S-expression KiCad builder, a 2-layer A\* router, and native `kicad-cli` ERC/DRC) so every generated artifact is checked against real electrical and geometric rules.
2. **Library Grounding First**: Before writing any SKiDL code, the system prompt mandates querying real local KiCad 10 `.kicad_sym` and `.pretty` libraries and inspecting exact pinouts via SKiDL. This eliminates hallucinated component names, invalid pin indices, and missing footprints.
3. **Subprocess Isolation**: SKiDL maintains module-level global circuit state (`default_circuit`). Running every `circuit.py` build inside a fresh subprocess (`_skidl_runner.py`) guarantees deterministic, clean retries with zero state leakage between self-correction loops.
4. **Multimodal Visual Feedback**: Passing `kicad-cli pcb render` PNGs directly back into Gemini's tool-response turn (`types.Part.from_bytes`) enables visual verification of silkscreen legibility, symmetry, connector edge alignment, and mounting-hole clearances—catching layout defects that pure numeric DRC cannot express.

### Module Breakdown

| Module | Responsibility |
| :--- | :--- |
| `src/pcbaidesigner/__init__.py`<br>`src/pcbaidesigner/__main__.py` | CLI argument parsing (`--model`, `--max-steps`), interactive REPL, and single-shot execution via `python -m pcbaidesigner`. |
| `src/pcbaidesigner/config.py` | Pure-Python `.env` loader, `.skidlcfg` discovery, KiCad 10 environment variable wiring (`KICAD10_SYMBOL_DIR`, `KICAD10_FOOTPRINT_DIR`, `KICAD10_3DMODEL_DIR`, `KICAD_CONFIG_HOME`), and automatic local caching of `fp-lib-table` & `sym-lib-table`. |
| `src/pcbaidesigner/prompts.py` | Engineering system prompt enforcing the 8-stage workflow: calculations → library grounding → modular SKiDL → ERC loop → `.kicad_sch` → PCB layout & routing → DRC loop → multimodal visual self-review → manufacturing export. |
| `src/pcbaidesigner/agent.py` | Explicit tool-calling orchestrator (`PCBDesignAgent`) built on `google-genai`. Streams live tool-call summaries with `rich`, caps iterations, catches tool errors gracefully, and extracts `_image_paths` from visual tools to attach PNG bytes into the model's conversation history. |
| `src/pcbaidesigner/tools/libraries.py` | Fast in-memory indexer for KiCad 10 `.kicad_sym` symbol files and `.pretty/*.kicad_mod` footprint directories, plus live SKiDL template pin inspection (`inspect_part_pins`). |
| `src/pcbaidesigner/tools/schematic.py`<br>`src/pcbaidesigner/tools/_skidl_runner.py` | Runs SKiDL scripts in an isolated subprocess, executes SKiDL ERC, checks for missing footprints, exports `.net` + `_bom.csv`, and orchestrates KiCad `.kicad_sch` generation + `kicad-cli sch erc` + PDF/SVG export. |
| `src/pcbaidesigner/tools/sch_builder.py` | Pure-Python KiCad 10 `.kicad_sch` generator: flattens symbol `(extends ...)` inheritance, classifies parts into left-to-right functional stages, computes non-overlapping Reference/Value offsets, routes orthogonal Manhattan wires on a 1.27 mm grid with junctions, and places `power:GND`, `power:PWR_FLAG`, and `no_connect` markers. |
| `src/pcbaidesigner/tools/pcb_builder.py`<br>`src/pcbaidesigner/tools/layout.py` | Quote-preserving KiCad S-expression parser/serializer, `.kicad_mod` footprint embedder (with UUID regeneration, pad-to-net binding, and world courtyard AABB computation), corner M2/M2.5/M3 mounting holes, rounded `Edge.Cuts` outlines, and a 2-layer octilinear A\* router (`GridRouter`) with adaptive fine-pitch grid sizing and SMD-to-`B.Cu` GND via stitching. |
| `src/pcbaidesigner/tools/manufacturing.py` | Native `kicad-cli` wrappers for `run_pcb_drc` (with `--refill-zones --save-board`), `inspect_pcb_renders` (Top/Bottom 3D PNGs), and `export_pcb_manufacturing` (Gerbers, Excellon drill, CPL, 2D SVG, 3D STEP, and final renders). |

### Agent Tool Reference

The orchestrator exposes **10 deterministic tools** to Gemini:

| # | Tool | Stage | Purpose |
| :---: | :--- | :--- | :--- |
| 1 | `search_symbols` | Grounding | Search local KiCad 10 `.kicad_sym` libraries by name, description, or keywords. |
| 2 | `inspect_part_pins` | Grounding | Query SKiDL for exact pin numbers, names, and electrical types of a symbol. |
| 3 | `search_footprints` | Grounding | Search local KiCad 10 `.pretty` footprint libraries for exact `"Library:Footprint"` IDs. |
| 4 | `build_and_check_circuit` | Schematic | Run SKiDL script in isolation, run SKiDL ERC, check footprints, and export `.net` + BOM CSV. |
| 5 | `generate_kicad_schematic` | Schematic | Build `.kicad_sch` + `.kicad_pro`, run native `kicad-cli sch erc`, and export PDF & SVG. |
| 6 | `init_and_place_pcb` | Layout | Build `.kicad_pcb` from `.net`, place footprints + mounting holes + rounded outline, check courtyards, and report pad coordinates. |
| 7 | `route_pcb` | Routing | Auto-route 2-layer traces + B.Cu GND stitching vias, refill copper zones, and run KiCad 10 DRC. |
| 8 | `run_pcb_drc` | Verification | Run `kicad-cli pcb drc --refill-zones --save-board --format json` and return structured violations. |
| 9 | `inspect_pcb_renders` | Visual Review | Render Top & Bottom 3D PNGs and attach them directly to Gemini's multimodal context. |
| 10 | `export_pcb_manufacturing` | Fabrication | Export Gerber X2, Excellon drill, CPL, 2D SVG, 3D STEP, and final 3D PNG renders. |

### Agent Execution Flow

```mermaid
sequenceDiagram
    participant U as User / CLI
    participant A as PCBDesignAgent
    participant G as Gemini API
    participant L as Local Tools (SKiDL / Builders)
    participant K as kicad-cli 10

    U->>A: Natural language circuit spec
    A->>G: Prompt + engineering system instructions
    loop Library Grounding
        G->>A: search_symbols / inspect_part_pins / search_footprints
        A->>L: Query local KiCad 10 libs
        L-->>A: Exact symbols, pinouts, footprints
        A-->>G: Tool results
    end
    loop Schematic & ERC Self-Correction
        G->>A: build_and_check_circuit(skidl_code)
        A->>L: Run isolated _skidl_runner subprocess
        L-->>A: ERC report + .net + BOM CSV
        A-->>G: Errors (retry) or PASS
    end
    G->>A: generate_kicad_schematic
    A->>L: Flatten symbols & route 1.27mm orthogonal wires
    L->>K: kicad-cli sch erc + export pdf/svg
    K-->>A: KiCad ERC PASS + .kicad_sch / PDF / SVG
    loop PCB Placement, Routing & DRC
        G->>A: init_and_place_pcb + route_pcb
        A->>L: Courtyard check + 2-layer A* routing + GND vias
        L->>K: kicad-cli pcb drc --refill-zones --save-board
        K-->>A: DRC JSON (retry placement if errors > 0)
        A-->>G: DRC PASS (0 errors, 0 unconnected)
    end
    G->>A: inspect_pcb_renders
    A->>K: kicad-cli pcb render (top & bottom PNG)
    K-->>A: PNG files
    A-->>G: Multimodal PNG bytes attached to context
    G->>A: export_pcb_manufacturing
    A->>K: Export Gerbers, Drill, CPL, SVG, STEP, PNGs
    A-->>U: Engineering summary & output artifact paths
```

---

## Current Scope & Future Extensions

`PCBAIDesigner` is currently optimized for **2-layer low-to-medium complexity PCBs** (power stages, sensor breakouts, MCU nodes, LED/relay drivers, I2C/SPI/UART boards). Potential next steps include:

- **FreeRouting / Specctra DSN bridge** for high-density fine-pitch BGA/QFN and 4-layer boards.
- **LCSC / JLCPCB / DigiKey BOM enrichment** for live part availability, pricing, and MPN/LCSC part numbers.
- **Analog SPICE pre-simulation (Ngspice)** to validate power rails, filters, and voltage dividers before layout.
- **Differential-pair & impedance-controlled routing** for high-speed USB/RF traces.
