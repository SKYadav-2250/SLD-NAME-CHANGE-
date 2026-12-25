# SLD_CHANGE — Offline SmartComm SLD Generator

Offline tool to generate new SmartComm SLD screens (`.screen`, `.xml`, `.py`, and `ui_*.py`) from a template `.screen` and a list of meter tag names.

## What It Automates
- Sets each meter's `tagName` to the exact full tag (e.g. `6_13_FLE_PANEL_3`).
- Strips the first two numbers (`6_13_FLE_PANEL_3` -> `FLE_PANEL_3`) for the display label text.
- Wraps long label names into 2 centered lines so adjacent labels do not overlap.
- Auto-places any `MAIN_IC` tag in the top-left Main Incomer slot (if present and enabled; removed automatically if absent).
- Lets you define **Above (top) line length** and **Below (bottom) line length** (e.g., `13` above and `12` below for 25 meters without Main IC), OR paste separate Above and Below meter lists.
- Automatically trims **both** top (`iecbus_3`) and bottom (`iecbus_4`) bus lines to match the number of meters on each line, and removes unused motor/meter/label slots and `<zorder>` entries.
- Splits long tag lists (e.g. 50 meters at 25 per screen) into `_A`, `_B`, ... with banner titles `(A)`, `(B)`.
- Formats all screen headings in **UPPERCASE without `_`** (replacing underscores with spaces, e.g. `lt_panel` -> `LT PANEL`).
- **Two clear GUI modes**: **Multiple Screens (Batch)** (one subfolder per screen from `FILE_NAME<tab>METER_NAME` rows, skipping screens below a minimum count, default `3`) and **Single Screen** (with custom **Above** and **Below** line lengths or separate Above/Below lists).
- Compiles `.screen` to `ui_*.py` offline using `PyQt6.uic.pyuic`.

## Option 1: GUI Mode (Double-Click)
Double-click `run_sld_changer.bat` (or run `python sld_changer.py` with no arguments):
1. Check/select the template `.screen` (`../MCC4SLD.screen` is auto-detected).
2. Choose **Generation Mode**:
   - **Multiple Screens (Batch)**: Paste 2-column `FILE_NAME  METER_NAME` rows from Excel (or load `.txt`/`.tsv`/`.csv`). Rows with the same `FILE_NAME` are grouped together even if non-adjacent. Set **Min Meters per Screen** (default `3`) to skip smaller groups, click **Preview Groups** to verify, then click **Generate Multiple SLD Screen Folders**.
   - **Single Screen**: Enter **Screen / File Name** (auto-fills **Screen Heading** in CAPITAL without `_`), then either:
     - **Single List + Above/Below Length**: Paste all tags and set **Above Line (Top) Length** and **Below Line (Bottom) Length** (`Auto`, `0`, or exact count), OR
     - **Separate Above & Below Lists**: Paste the exact meter names for the Above line and Below line independently (plus optional Main Incomer tag).
3. Click the Generate button.

## Option 2: CLI Mode
Batch multiple screens from a 2-column file (creates one subfolder per screen inside `OUTPUT`, skipping groups with fewer than 3 meters):
```bat
python sld_changer.py --batch screens_and_meters.txt --out OUTPUT --min-meters 3
```
Add `--dry-run` to preview grouped and skipped screens without writing files.

Single screen with custom line lengths (e.g., 25 meters with 13 above & 12 below, no Main IC):
```bat
python sld_changer.py --name MY_PANEL --tags tags_25.txt --top-count 13 --bottom-count 12 --out OUTPUT_PANEL
```

Separate Above & Below tag files:
```bat
python sld_changer.py --name MY_PANEL --top-tags above_13.txt --bottom-tags below_12.txt --out OUTPUT_PANEL
```

Split 50 meters into 25 per screen (`_A` and `_B`):
```bat
python sld_changer.py --name FLEXI_PANEL_MCC_4N --per-screen 25 --tags my_50_tags.txt --out OUTPUT_FLEXI
```
