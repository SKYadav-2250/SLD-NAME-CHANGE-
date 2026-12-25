"""Offline SmartComm SLD screen generator and meter/tag updater.

Supports both a PyQt6 desktop GUI (default when launched with no arguments)
and a CLI mode for batch/scripted generation. Works 100% offline.
"""

from __future__ import annotations

import argparse
import math
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable


DEFAULT_SMARTCOMM_VERSION = "10.4.1.123"
TWO_NUM_PREFIX_RE = re.compile(r"^\d+_\d+_(.+)$")


@dataclass(frozen=True)
class FeederSlot:
    """Represents one feeder column (meter + label + motor) in a template."""

    meter_name: str
    label_name: str
    motor_name: str
    motor_x: int
    motor_y: int
    motor_width: int
    label_y: int
    gap_px: int

    @property
    def center_x(self) -> int:
        return self.motor_x + self.motor_width // 2


@dataclass(frozen=True)
class MainSlot:
    """Represents the top-left main incomer meter + label in a template."""

    meter_name: str
    label_name: str


@dataclass(frozen=True)
class TemplateLayout:
    """Parsed layout slots from a SmartComm .screen template."""

    main_slot: MainSlot | None
    top_slots: list[FeederSlot]
    bottom_slots: list[FeederSlot]
    top_bus_name: str | None
    top_bus_x: int
    bottom_bus_name: str | None
    bottom_bus_x: int


@dataclass
class BatchScreen:
    """Represents one grouped screen/folder and its ordered meter tags."""

    screen_name: str
    screen_id: str
    tags: list[str]


@dataclass(frozen=True)
class BatchResult:
    """Outcome of batch screen generation."""

    generated: list[tuple[BatchScreen, Path, list[Path]]]
    skipped: list[tuple[BatchScreen, str]]


def strip_two_number_prefix(tag: str) -> str:
    """Strip leading `<num>_<num>_` from a meter tag for label display."""
    match = TWO_NUM_PREFIX_RE.match(tag.strip())
    return match.group(1) if match else tag.strip()


def sanitize_identifier(name: str) -> str:
    """Convert a screen/panel name into a valid Python class & file stem."""
    cleaned = re.sub(r"[^A-Za-z0-9_]+", "_", name.strip())
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    if not cleaned:
        return "SLD_SCREEN"
    if cleaned[0].isdigit():
        cleaned = f"SLD_{cleaned}"
    return cleaned


def format_banner_title(title: str) -> str:
    """Format a screen heading in UPPERCASE with underscores replaced by spaces."""
    return re.sub(r"\s+", " ", title.replace("_", " ")).strip().upper()


def parse_rect(widget_el: ET.Element) -> tuple[int, int, int, int]:
    """Return (x, y, width, height) from a widget's geometry property."""
    rect = widget_el.find('property[@name="geometry"]/rect')
    if rect is None:
        return (0, 0, 0, 0)
    return (
        int(rect.find("x").text or 0),
        int(rect.find("y").text or 0),
        int(rect.find("width").text or 0),
        int(rect.find("height").text or 0),
    )


def discover_template_layout(template_path: Path) -> TemplateLayout:
    """Inspect a .screen XML template and discover main, top, and bottom slots."""
    tree = ET.parse(template_path)
    main_widget = tree.getroot().find("widget")
    if main_widget is None:
        raise ValueError(f"Invalid .screen file (missing root <widget>): {template_path}")

    meters: list[tuple[str, tuple[int, int, int, int]]] = []
    motors: list[tuple[str, tuple[int, int, int, int]]] = []
    labels: list[tuple[str, tuple[int, int, int, int]]] = []
    top_bus_name: str | None = None
    top_bus_x = 54
    bottom_bus_name: str | None = None
    bottom_bus_x = 62
    buses: list[tuple[str, tuple[int, int, int, int]]] = []

    for child in main_widget.findall("widget"):
        cls = child.attrib.get("class", "")
        name = child.attrib.get("name", "")
        rect = parse_rect(child)
        if cls == "MFM5010":
            meters.append((name, rect))
        elif cls == "IECMotorLoad":
            motors.append((name, rect))
        elif cls == "LTLabel" and name != "label":
            labels.append((name, rect))
        elif cls == "IECBus":
            buses.append((name, rect))

    if buses:
        buses.sort(key=lambda b: b[1][1])
        if len(buses) >= 2:
            top_bus_name, top_bus_rect = buses[0]
            top_bus_x = top_bus_rect[0]
        bottom_bus_name, bus_rect = buses[-1]
        bottom_bus_x = bus_rect[0]

    # Identify main incomer meter (y < 100) and its nearest label
    main_slot: MainSlot | None = None
    feeder_meters: list[tuple[str, tuple[int, int, int, int]]] = []
    for m_name, m_rect in meters:
        if m_rect[1] < 100 and main_slot is None:
            best_lbl = min(
                labels,
                key=lambda l: abs(l[1][0] - m_rect[0]) + abs(l[1][1] - (m_rect[1] + 20)),
                default=None,
            )
            if best_lbl is not None:
                main_slot = MainSlot(meter_name=m_name, label_name=best_lbl[0])
        else:
            feeder_meters.append((m_name, m_rect))

    def pair_row(
        row_motors: list[tuple[str, tuple[int, int, int, int]]],
        y_min: int,
        y_max: int,
    ) -> list[FeederSlot]:
        row_motors_sorted = sorted(row_motors, key=lambda item: item[1][0])
        row_meters = [m for m in feeder_meters if y_min <= m[1][1] < y_max]
        row_labels = [l for l in labels if y_min <= l[1][1] < y_max]

        used_meters: set[str] = set()
        used_labels: set[str] = set()
        slots: list[FeederSlot] = []

        for idx, (mot_name, mot_rect) in enumerate(row_motors_sorted):
            mot_cx = mot_rect[0] + mot_rect[2] // 2
            # Pair closest unused meter horizontally
            avail_meters = [m for m in row_meters if m[0] not in used_meters]
            if not avail_meters:
                break
            meter_name, _ = min(
                avail_meters,
                key=lambda m: abs((m[1][0] + m[1][2] // 2) - mot_cx) + abs(m[1][0] - mot_rect[0]),
            )
            used_meters.add(meter_name)

            # Pair closest unused label near the bottom of the motor
            avail_labels = [l for l in row_labels if l[0] not in used_labels]
            if not avail_labels:
                break
            label_name, lbl_rect = min(
                avail_labels,
                key=lambda l: abs((l[1][0] + l[1][2] // 2) - mot_cx),
            )
            used_labels.add(label_name)

            # Compute horizontal spacing budget to neighbors
            left_gap = (
                (mot_rect[0] - row_motors_sorted[idx - 1][1][0])
                if idx > 0
                else 140
            )
            right_gap = (
                (row_motors_sorted[idx + 1][1][0] - mot_rect[0])
                if idx + 1 < len(row_motors_sorted)
                else 150
            )
            gap_px = min(left_gap, right_gap)

            slots.append(
                FeederSlot(
                    meter_name=meter_name,
                    label_name=label_name,
                    motor_name=mot_name,
                    motor_x=mot_rect[0],
                    motor_y=mot_rect[1],
                    motor_width=mot_rect[2],
                    label_y=lbl_rect[1],
                    gap_px=gap_px,
                )
            )
        return slots

    top_motors = [m for m in motors if m[1][1] < 450]
    bot_motors = [m for m in motors if m[1][1] >= 450]
    top_slots = pair_row(top_motors, 100, 450)
    bottom_slots = pair_row(bot_motors, 450, 1000)

    return TemplateLayout(
        main_slot=main_slot,
        top_slots=top_slots,
        bottom_slots=bottom_slots,
        top_bus_name=top_bus_name,
        top_bus_x=top_bus_x,
        bottom_bus_name=bottom_bus_name,
        bottom_bus_x=bottom_bus_x,
    )


def wrap_label_lines(text: str, gap_px: int) -> tuple[list[str], int]:
    """Wrap long feeder labels into 1 or 2 centered lines that fit the column gap."""
    max_width = max(56, gap_px - 6)
    est_single_px = len(text) * 8 + 10
    if est_single_px <= max_width or "_" not in text:
        width = min(max_width, max(50, est_single_px))
        return ([text], width)

    parts = text.split("_")
    best_split = (text, "")
    best_score = math.inf
    for i in range(1, len(parts)):
        line1 = "_".join(parts[:i])
        line2 = "_".join(parts[i:])
        score = max(len(line1), len(line2)) * 10 + abs(len(line1) - len(line2))
        if score < best_score:
            best_score = score
            best_split = (line1, line2)

    longest = max(len(best_split[0]), len(best_split[1]))
    width = min(max_width, max(60, longest * 8 + 12))
    return ([best_split[0], best_split[1]], width)


def parse_tags(raw_text: str) -> list[str]:
    """Extract clean non-empty meter tag names from multiline text."""
    tags: list[str] = []
    for line in raw_text.replace(",", "\n").splitlines():
        cleaned = line.strip()
        if cleaned and not cleaned.startswith("#"):
            tags.append(cleaned)
    return tags


def parse_batch_mapping(raw_text: str) -> list[BatchScreen]:
    """Parse multiline ``FILE_NAME<sep>METER_NAME`` pairs grouped by screen name.

    Supports tab-separated (Excel paste), comma-separated (CSV), or
    whitespace-separated rows. Preserves first-seen group and meter order.
    """
    groups: dict[str, BatchScreen] = {}
    for line_no, raw_line in enumerate(raw_text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue

        if "\t" in raw_line:
            parts = [p.strip() for p in raw_line.split("\t") if p.strip()]
        elif "," in line:
            parts = [p.strip() for p in line.split(",", 1)]
        else:
            parts = [p.strip() for p in line.split(None, 1)]

        if len(parts) < 2 or not parts[0] or not parts[1]:
            raise ValueError(
                f"Line {line_no} must contain both FILE_NAME and METER_NAME: {raw_line!r}"
            )

        screen_name, meter_name = parts[0], parts[1]
        screen_id = sanitize_identifier(screen_name)
        key = screen_id.upper()
        if key not in groups:
            groups[key] = BatchScreen(
                screen_name=screen_name,
                screen_id=screen_id,
                tags=[],
            )
        groups[key].tags.append(meter_name)

    return list(groups.values())


def split_batch_screens(
    screens: list[BatchScreen],
    min_meters: int = 3,
) -> tuple[list[BatchScreen], list[tuple[BatchScreen, str]]]:
    """Split grouped screens into (included, skipped) using a minimum meter threshold."""
    if min_meters < 1:
        raise ValueError("min_meters must be at least 1.")
    included: list[BatchScreen] = []
    skipped: list[tuple[BatchScreen, str]] = []
    for screen in screens:
        count = len(screen.tags)
        if count < min_meters:
            skipped.append((screen, f"{count} meter(s) < minimum {min_meters}"))
        else:
            included.append(screen)
    return included, skipped


def chunk_tags(
    tags: list[str],
    per_screen: int | None,
    template_capacity: int,
) -> list[list[str]]:
    """Split tags across 1 or more screens based on per_screen limit."""
    if not tags:
        raise ValueError("No meter/tag names provided.")
    limit = per_screen if per_screen and per_screen > 0 else template_capacity
    if limit > template_capacity:
        raise ValueError(
            f"Meters per screen ({limit}) exceeds template capacity ({template_capacity})."
        )
    if len(tags) <= limit:
        return [tags]
    return [tags[i : i + limit] for i in range(0, len(tags), limit)]


def run_pyuic6(screen_path: Path, ui_py_path: Path) -> None:
    """Compile a .screen UI XML file to ui_*.py using offline PyQt6 tools."""
    commands = [
        [sys.executable, "-m", "PyQt6.uic.pyuic", str(screen_path), "-o", str(ui_py_path)],
        ["pyuic6", str(screen_path), "-o", str(ui_py_path)],
    ]
    last_err = ""
    for cmd in commands:
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode == 0 and ui_py_path.exists():
                return
            last_err = proc.stderr or proc.stdout or f"exit code {proc.returncode}"
        except FileNotFoundError as exc:
            last_err = str(exc)
    raise RuntimeError(f"Failed to run pyuic6 on {screen_path.name}: {last_err}")


def resolve_row_tags(
    feeder_tags: list[str],
    max_top: int,
    max_bottom: int,
    top_count: int | None = None,
    bottom_count: int | None = None,
) -> tuple[list[str], list[str]]:
    """Split feeder tags into (top_tags, bottom_tags) respecting optional row counts."""
    top_limit = top_count if (top_count is not None and top_count > 0) else None
    bot_limit = bottom_count if (bottom_count is not None and bottom_count > 0) else None

    if top_limit is not None and top_limit > max_top:
        raise ValueError(f"Above (top) line count {top_limit} exceeds template max ({max_top}).")
    if bot_limit is not None and bot_limit > max_bottom:
        raise ValueError(f"Below (bottom) line count {bot_limit} exceeds template max ({max_bottom}).")

    # Explicit 0 means user deliberately wants 0 on that row
    if top_count == 0 and bottom_count == 0:
        if feeder_tags:
            raise ValueError("Both above and below line counts cannot be 0 when feeders exist.")
        return ([], [])
    if top_count == 0:
        if len(feeder_tags) > (bot_limit if bot_limit is not None else max_bottom):
            raise ValueError("Too many feeders for below line alone.")
        return ([], list(feeder_tags))
    if bottom_count == 0:
        if len(feeder_tags) > (top_limit if top_limit is not None else max_top):
            raise ValueError("Too many feeders for above line alone.")
        return (list(feeder_tags), [])

    if top_limit is not None and bot_limit is not None:
        if len(feeder_tags) > top_limit + bot_limit:
            raise ValueError(
                f"Screen has {len(feeder_tags)} feeder meters, which exceeds "
                f"Above ({top_limit}) + Below ({bot_limit}) = {top_limit + bot_limit}."
            )
        return (feeder_tags[:top_limit], feeder_tags[top_limit:])

    if top_limit is not None:
        top_tags = feeder_tags[:top_limit]
        bot_tags = feeder_tags[top_limit:]
        if len(bot_tags) > max_bottom:
            raise ValueError(
                f"Remaining {len(bot_tags)} meters for below line exceed template max ({max_bottom})."
            )
        return (top_tags, bot_tags)

    if bot_limit is not None:
        top_take = max(0, len(feeder_tags) - bot_limit)
        if top_take > max_top:
            raise ValueError(
                f"Remaining {top_take} meters for above line exceed template max ({max_top})."
            )
        return (feeder_tags[:top_take], feeder_tags[top_take:])

    # Default Auto: fill top line first, overflow to bottom line
    if len(feeder_tags) > max_top + max_bottom:
        raise ValueError(
            f"Need {len(feeder_tags)} feeder slots, but template only has {max_top + max_bottom}."
        )
    return (feeder_tags[:max_top], feeder_tags[max_top:])


def generate_single_screen(
    template_path: Path,
    layout: TemplateLayout,
    output_dir: Path,
    class_name: str,
    banner_title: str,
    tags: list[str],
    auto_main_ic: bool = True,
    top_count: int | None = None,
    bottom_count: int | None = None,
    explicit_top_tags: list[str] | None = None,
    explicit_bottom_tags: list[str] | None = None,
    explicit_main_tag: str | None = None,
) -> list[Path]:
    """Generate .screen, .xml, .py, and ui_*.py for one screen."""
    tree = ET.parse(template_path)
    root = tree.getroot()
    class_el = root.find("class")
    if class_el is not None:
        class_el.text = class_name
    main_widget = root.find("widget")
    if main_widget is None:
        raise ValueError("Template missing root <widget>.")
    main_widget.attrib["name"] = class_name
    banner_title = format_banner_title(banner_title) or format_banner_title(class_name)

    # Decide main incomer tag vs top/bottom feeder tags
    main_tag: str | None = explicit_main_tag.strip() if explicit_main_tag else None
    if explicit_top_tags is not None or explicit_bottom_tags is not None:
        top_tags = list(explicit_top_tags or [])
        bot_tags = list(explicit_bottom_tags or [])
        if len(top_tags) > len(layout.top_slots):
            raise ValueError(
                f"Above (top) line has {len(top_tags)} meters, max is {len(layout.top_slots)}."
            )
        if len(bot_tags) > len(layout.bottom_slots):
            raise ValueError(
                f"Below (bottom) line has {len(bot_tags)} meters, max is {len(layout.bottom_slots)}."
            )
    else:
        feeder_tags = list(tags)
        if main_tag is None and auto_main_ic and layout.main_slot is not None:
            for idx, t in enumerate(feeder_tags):
                if "MAIN_IC" in t.upper():
                    main_tag = feeder_tags.pop(idx)
                    break
        top_tags, bot_tags = resolve_row_tags(
            feeder_tags=feeder_tags,
            max_top=len(layout.top_slots),
            max_bottom=len(layout.bottom_slots),
            top_count=top_count,
            bottom_count=bottom_count,
        )

    meter_updates: dict[str, str] = {}
    label_updates: dict[str, tuple[list[str], int, int | None]] = {}
    remove_names: set[str] = set()

    if layout.main_slot is not None:
        if main_tag is not None:
            meter_updates[layout.main_slot.meter_name] = main_tag
            main_txt = strip_two_number_prefix(main_tag)
            main_w = max(101, len(main_txt) * 8 + 15)
            label_updates[layout.main_slot.label_name] = ([main_txt], main_w, None)
        else:
            remove_names.update([layout.main_slot.meter_name, layout.main_slot.label_name])

    def apply_row(slots: list[FeederSlot], row_tags: list[str]) -> list[FeederSlot]:
        used: list[FeederSlot] = []
        for idx, slot in enumerate(slots):
            if idx < len(row_tags):
                tag = row_tags[idx]
                meter_updates[slot.meter_name] = tag
                short_txt = strip_two_number_prefix(tag)
                lines, width = wrap_label_lines(short_txt, slot.gap_px)
                label_updates[slot.label_name] = (lines, width, slot.center_x)
                used.append(slot)
            else:
                remove_names.update([slot.meter_name, slot.label_name, slot.motor_name])
        return used

    used_top_slots = apply_row(layout.top_slots, top_tags)
    used_bottom_slots = apply_row(layout.bottom_slots, bot_tags)

    top_bus_width: int | None = None
    if layout.top_bus_name:
        if used_top_slots:
            top_bus_width = (used_top_slots[-1].center_x + 12) - layout.top_bus_x
        else:
            remove_names.add(layout.top_bus_name)

    bus4_width: int | None = None
    if layout.bottom_bus_name:
        if used_bottom_slots:
            bus4_width = (used_bottom_slots[-1].center_x + 9) - layout.bottom_bus_x
        else:
            remove_names.add(layout.bottom_bus_name)

    for child in list(main_widget):
        if child.tag == "widget":
            wname = child.attrib.get("name", "")
            if wname in remove_names:
                main_widget.remove(child)
                continue
            if wname == "label":
                rect = child.find('property[@name="geometry"]/rect')
                if rect is not None:
                    est_banner_w = max(351, len(banner_title) * 14 + 60)
                    rect.find("x").text = str(max(200, 885 - est_banner_w // 2))
                    rect.find("width").text = str(est_banner_w)
                txt_str = child.find('property[@name="text"]/string')
                if txt_str is not None:
                    pad = " " * max(2, (32 - len(banner_title)) // 2)
                    txt_str.text = f"{pad}{banner_title}"
            elif wname == layout.top_bus_name and top_bus_width is not None:
                w_el = child.find('property[@name="geometry"]/rect/width')
                if w_el is not None:
                    w_el.text = str(top_bus_width)
            elif wname == layout.bottom_bus_name and bus4_width is not None:
                w_el = child.find('property[@name="geometry"]/rect/width')
                if w_el is not None:
                    w_el.text = str(bus4_width)
            elif wname in meter_updates:
                s_el = child.find('property[@name="tagName"]/string')
                if s_el is not None:
                    s_el.text = meter_updates[wname]
            elif wname in label_updates:
                lines, width, center_x = label_updates[wname]
                rect = child.find('property[@name="geometry"]/rect')
                if rect is not None:
                    rect.find("width").text = str(width)
                    if center_x is not None:
                        rect.find("x").text = str(center_x - width // 2)
                        rect.find("height").text = "30" if len(lines) > 1 else "21"
                s_el = child.find('property[@name="text"]/string')
                if s_el is not None:
                    if len(lines) == 1:
                        if center_x is None:
                            s_el.text = (
                                f'<html><head/><body><p><span style=" font-weight:700;">'
                                f"{lines[0]}</span></p></body></html>"
                            )
                        else:
                            s_el.text = (
                                '<html><head/><body><p align="center" '
                                'style="margin:0px; line-height:100%; font-weight:700;">'
                                f"{lines[0]}</p></body></html>"
                            )
                    else:
                        ps = "\n".join(
                            '<p align="center" style="margin:0px; line-height:100%; '
                            f'font-weight:700;">{ln}</p>'
                            for ln in lines
                        )
                        s_el.text = f"<html>\n<head/>\n<body>\n{ps}\n</body>\n</html>"
        elif child.tag == "zorder":
            if (child.text or "") in remove_names:
                main_widget.remove(child)

    output_dir.mkdir(parents=True, exist_ok=True)
    ET.indent(tree, space=" ")
    xml_bytes = ET.tostring(root, encoding="UTF-8", xml_declaration=True)
    xml_bytes = xml_bytes.replace(
        b"<?xml version='1.0' encoding='UTF-8'?>",
        b'<?xml version="1.0" encoding="UTF-8"?>',
        1,
    )

    screen_path = output_dir / f"{class_name}.screen"
    screen_path.write_bytes(xml_bytes)

    xml_path = output_dir / f"{class_name}.xml"
    xml_path.write_text(
        f'<?xml version="1.0" encoding="UTF-8"?>\n'
        f"<Script>\n"
        f'   <SmartComm version="{DEFAULT_SMARTCOMM_VERSION}"/>\n'
        f"   <GlobalScript><![CDATA[]]></GlobalScript>\n"
        f"    <SystemPaths>\n"
        f"        <SystemPath></SystemPath>\n"
        f"        <SystemPath></SystemPath>\n"
        f"    </SystemPaths>\n"
        f"</Script>",
        encoding="utf-8",
    )

    py_path = output_dir / f"{class_name}.py"
    py_path.write_text(
        f"from Widget import *\n"
        f"import ui_{class_name}\n"
        f"reload(ui_{class_name})\n"
        f"from ui_{class_name} import Ui_{class_name}\n\n"
        f"class {class_name}(Widget):\n"
        f"\tdef __init__(self, parent=None):\n"
        f"\t\tsuper({class_name}, self).__init__(parent)\n"
        f"\t\tself.ui=Ui_{class_name}();\n"
        f"\t\tself.ui.setupUi(self)\n\n\n"
        f"if __name__ == '__main__':\n"
        f"\tapp = LTApplication(sys.argv);\n"
        f"\tex = {class_name}();\n"
        f"\tex.show();\n"
        f"\tsys.exit(app.exec())",
        encoding="utf-8",
    )

    ui_py_path = output_dir / f"ui_{class_name}.py"
    run_pyuic6(screen_path, ui_py_path)
    return [screen_path, xml_path, py_path, ui_py_path]


def generate_screens(
    template_path: Path,
    output_dir: Path,
    base_name: str,
    banner_base: str | None,
    tags: list[str],
    per_screen: int | None = None,
    auto_main_ic: bool = True,
    top_count: int | None = None,
    bottom_count: int | None = None,
    explicit_top_tags: list[str] | None = None,
    explicit_bottom_tags: list[str] | None = None,
    explicit_main_tag: str | None = None,
) -> list[Path]:
    """Generate one or multiple SLD screens from a tag list or explicit row lists."""
    layout = discover_template_layout(template_path)
    base_id = sanitize_identifier(base_name)
    banner_stem = format_banner_title((banner_base or base_name).strip()) or format_banner_title(base_id)

    if explicit_top_tags is not None or explicit_bottom_tags is not None:
        return generate_single_screen(
            template_path=template_path,
            layout=layout,
            output_dir=output_dir,
            class_name=base_id,
            banner_title=banner_stem,
            tags=[],
            auto_main_ic=auto_main_ic,
            explicit_top_tags=explicit_top_tags,
            explicit_bottom_tags=explicit_bottom_tags,
            explicit_main_tag=explicit_main_tag,
        )

    feeder_count = len(layout.top_slots) + len(layout.bottom_slots)
    has_main_tag = auto_main_ic and layout.main_slot is not None and any(
        "MAIN_IC" in t.upper() for t in tags
    )
    max_cap = feeder_count + (1 if layout.main_slot is not None else 0)

    # Determine effective chunk size
    if per_screen is not None:
        effective_limit = per_screen
    elif top_count is not None and top_count > 0 and bottom_count is not None and bottom_count > 0:
        row_cap = top_count + bottom_count
        effective_limit = row_cap + (1 if has_main_tag else 0)
    else:
        effective_limit = feeder_count + (1 if has_main_tag else 0)

    chunks = chunk_tags(tags, effective_limit, max_cap)

    created: list[Path] = []
    if len(chunks) == 1:
        created.extend(
            generate_single_screen(
                template_path=template_path,
                layout=layout,
                output_dir=output_dir,
                class_name=base_id,
                banner_title=banner_stem,
                tags=chunks[0],
                auto_main_ic=auto_main_ic,
                top_count=top_count,
                bottom_count=bottom_count,
            )
        )
    else:
        for idx, chunk in enumerate(chunks):
            suffix = chr(ord("A") + idx) if idx < 26 else str(idx + 1)
            cls_name = f"{base_id}_{suffix}"
            banner = f"{banner_stem}({suffix})"
            created.extend(
                generate_single_screen(
                    template_path=template_path,
                    layout=layout,
                    output_dir=output_dir,
                    class_name=cls_name,
                    banner_title=banner,
                    tags=chunk,
                    auto_main_ic=auto_main_ic,
                    top_count=top_count,
                    bottom_count=bottom_count,
                )
            )
    return created


def generate_batch_screens(
    template_path: Path,
    output_dir: Path,
    screens: list[BatchScreen],
    min_meters: int = 3,
    per_screen: int | None = None,
    auto_main_ic: bool = True,
    top_count: int | None = None,
    bottom_count: int | None = None,
) -> BatchResult:
    """Generate one subfolder per screen/file name for all groups meeting min_meters."""
    if not screens:
        raise ValueError("No screen/meter entries provided.")

    included, skipped = split_batch_screens(screens, min_meters=min_meters)
    generated: list[tuple[BatchScreen, Path, list[Path]]] = []
    for screen in included:
        screen_dir = output_dir / screen.screen_id
        files = generate_screens(
            template_path=template_path,
            output_dir=screen_dir,
            base_name=screen.screen_id,
            banner_base=screen.screen_name,
            tags=screen.tags,
            per_screen=per_screen,
            auto_main_ic=auto_main_ic,
            top_count=top_count,
            bottom_count=bottom_count,
        )
        generated.append((screen, screen_dir, files))

    return BatchResult(generated=generated, skipped=skipped)


def default_template_path() -> Path:
    """Locate MCC4SLD.screen automatically in parent or current directory."""
    here = Path(__file__).resolve().parent
    candidates = [
        here.parent / "MCC4SLD.screen",
        here / "MCC4SLD.screen",
    ]
    for cand in candidates:
        if cand.exists():
            return cand
    return candidates[0]


def launch_gui() -> int:
    """Start the offline PyQt6 desktop tool."""
    from PyQt6.QtWidgets import (
        QApplication,
        QButtonGroup,
        QCheckBox,
        QComboBox,
        QFileDialog,
        QFormLayout,
        QHBoxLayout,
        QLabel,
        QLineEdit,
        QMessageBox,
        QPlainTextEdit,
        QPushButton,
        QRadioButton,
        QSpinBox,
        QStackedWidget,
        QTabWidget,
        QVBoxLayout,
        QWidget,
    )

    class SldChangerWindow(QWidget):
        def __init__(self) -> None:
            super().__init__()
            self.setWindowTitle("SLD Meter & Screen Generator (Offline)")
            self.resize(860, 760)
            self.max_top = 16
            self.max_bot = 12

            root_layout = QVBoxLayout(self)
            form = QFormLayout()

            # Template picker
            tpl_row = QHBoxLayout()
            self.tpl_edit = QLineEdit(str(default_template_path()))
            self.tpl_edit.textChanged.connect(self._refresh_template_limits)
            tpl_btn = QPushButton("Browse...")
            tpl_btn.clicked.connect(self._browse_template)
            tpl_row.addWidget(self.tpl_edit)
            tpl_row.addWidget(tpl_btn)
            form.addRow("Template .screen:", tpl_row)

            # Output folder picker
            out_row = QHBoxLayout()
            default_out = str(Path(__file__).resolve().parent / "OUTPUT")
            self.out_edit = QLineEdit(default_out)
            out_btn = QPushButton("Browse...")
            out_btn.clicked.connect(self._browse_output)
            out_row.addWidget(self.out_edit)
            out_row.addWidget(out_btn)
            form.addRow("Output Folder:", out_row)

            # Meters per screen & MAIN_IC option
            opts_row = QHBoxLayout()
            self.split_combo = QComboBox()
            self.split_combo.addItem("Auto (Single screen up to template max)", None)
            self.split_combo.addItem("25 meters per screen (A, B, ...)", 25)
            self.split_combo.addItem("28 meters per screen (A, B, ...)", 28)
            self.main_ic_chk = QCheckBox("Auto-place MAIN_IC tag at top-left")
            self.main_ic_chk.setChecked(True)
            self.main_ic_chk.stateChanged.connect(self._update_count)
            opts_row.addWidget(self.split_combo)
            opts_row.addWidget(self.main_ic_chk)
            form.addRow("Layout Mode:", opts_row)

            # Two top-level modes: Multiple Screens vs Single Screen
            mode_row = QHBoxLayout()
            self.mode_multi_radio = QRadioButton("Multiple Screens (Batch: File Name + Meter)")
            self.mode_single_radio = QRadioButton("Single Screen (Custom Above / Below Length)")
            self.mode_multi_radio.setChecked(True)
            self.mode_group = QButtonGroup(self)
            self.mode_group.addButton(self.mode_multi_radio, 0)
            self.mode_group.addButton(self.mode_single_radio, 1)
            self.mode_group.idToggled.connect(self._on_mode_changed)
            mode_row.addWidget(self.mode_multi_radio)
            mode_row.addSpacing(16)
            mode_row.addWidget(self.mode_single_radio)
            mode_row.addStretch()
            form.addRow("Generation Mode:", mode_row)

            root_layout.addLayout(form)

            # Stacked pages for Multiple Screens (0) vs Single Screen (1)
            self.mode_stack = QStackedWidget()

            # --- Mode Page 0: Multiple Screens (Batch) ---
            multi_page = QWidget()
            multi_layout = QVBoxLayout(multi_page)
            multi_layout.setContentsMargins(0, 4, 0, 0)

            batch_opts = QHBoxLayout()
            batch_opts.addWidget(QLabel("Min Meters per Screen:"))
            self.min_meters_spin = QSpinBox()
            self.min_meters_spin.setRange(1, 28)
            self.min_meters_spin.setValue(3)
            self.min_meters_spin.setToolTip(
                "Screens with fewer than this many meters are skipped (default: 3)."
            )
            self.min_meters_spin.valueChanged.connect(self._update_batch_summary)
            batch_opts.addWidget(self.min_meters_spin)
            batch_opts.addStretch()

            batch_load_btn = QPushButton("Load .txt/.tsv/.csv...")
            batch_load_btn.clicked.connect(self._load_batch_file)
            batch_preview_btn = QPushButton("Preview Groups")
            batch_preview_btn.clicked.connect(self._preview_batch_groups)
            batch_clear_btn = QPushButton("Clear")
            batch_clear_btn.clicked.connect(lambda: self.batch_edit.clear())
            batch_opts.addWidget(batch_load_btn)
            batch_opts.addWidget(batch_preview_btn)
            batch_opts.addWidget(batch_clear_btn)
            multi_layout.addLayout(batch_opts)

            self.batch_summary_lbl = QLabel(
                "Paste FILE_NAME and METER_NAME rows (tab/comma/space separated) — 0 screens"
            )
            multi_layout.addWidget(self.batch_summary_lbl)

            self.batch_edit = QPlainTextEdit()
            self.batch_edit.setPlaceholderText(
                "Paste directly from Excel (2 columns: FILE_NAME  METER_NAME), e.g.:\n"
                "MCC\tLPG_COMPRESSOR_1\n"
                "LT_PANEL\tCAPACITOR_PANEL_METERING\n"
                "LT_PANEL\tMSEB_IC_LT\n"
                "LT_PANEL\tMCC_PANEL\n"
                "LT_PANEL\tDG_1_500_KVA\n"
                "MCC\tAIR_COMP_2\n\n"
                "Each unique FILE_NAME is grouped together (even if rows are separated) and\n"
                "generated into its own subfolder inside Output Folder.\n"
                "Headings are formatted in CAPITAL without '_' (e.g. LT_PANEL -> LT PANEL).\n"
                "Screens with fewer than 'Min Meters per Screen' (default 3) are skipped."
            )
            self.batch_edit.textChanged.connect(self._update_batch_summary)
            multi_layout.addWidget(self.batch_edit)
            self.mode_stack.addWidget(multi_page)

            # --- Mode Page 1: Single Screen ---
            single_page = QWidget()
            single_layout = QVBoxLayout(single_page)
            single_layout.setContentsMargins(0, 4, 0, 0)

            single_form = QFormLayout()
            self.name_edit = QLineEdit("NEW_SLD_PANEL")
            self.banner_edit = QLineEdit("NEW SLD PANEL")
            self.banner_edit.setToolTip("Screen heading is always saved in CAPITAL without '_' (spaces instead).")
            self.name_edit.textChanged.connect(self._sync_banner_hint)
            single_form.addRow("Screen / File Name:", self.name_edit)
            single_form.addRow("Screen Heading (Auto CAPS, no _):", self.banner_edit)
            single_layout.addLayout(single_form)

            self.single_tabs = QTabWidget()

            # Sub-tab 1: Single List + Above/Below Line Lengths
            tab1 = QWidget()
            tab1_layout = QVBoxLayout(tab1)

            len_row = QHBoxLayout()
            len_row.addWidget(QLabel("Above Line (Top) Length:"))
            self.top_spin = QSpinBox()
            self.top_spin.setRange(-1, self.max_top)
            self.top_spin.setValue(-1)
            self.top_spin.setSpecialValueText("Auto")
            self.top_spin.valueChanged.connect(self._update_count)
            len_row.addWidget(self.top_spin)

            len_row.addSpacing(16)
            len_row.addWidget(QLabel("Below Line (Bottom) Length:"))
            self.bot_spin = QSpinBox()
            self.bot_spin.setRange(-1, self.max_bot)
            self.bot_spin.setValue(-1)
            self.bot_spin.setSpecialValueText("Auto")
            self.bot_spin.valueChanged.connect(self._update_count)
            len_row.addWidget(self.bot_spin)

            reset_len_btn = QPushButton("Reset Auto")
            reset_len_btn.clicked.connect(self._reset_line_lengths)
            len_row.addWidget(reset_len_btn)
            len_row.addStretch()
            tab1_layout.addLayout(len_row)

            tags_hdr = QHBoxLayout()
            self.count_label = QLabel("Meter / Tag Names (one per line) — 0 tags")
            load_btn = QPushButton("Load from .txt...")
            load_btn.clicked.connect(lambda: self._load_tags_into(self.tags_edit))
            clear_btn = QPushButton("Clear")
            clear_btn.clicked.connect(lambda: self.tags_edit.clear())
            tags_hdr.addWidget(self.count_label)
            tags_hdr.addStretch()
            tags_hdr.addWidget(load_btn)
            tags_hdr.addWidget(clear_btn)
            tab1_layout.addLayout(tags_hdr)

            self.tags_edit = QPlainTextEdit()
            self.tags_edit.setPlaceholderText(
                "Paste meter tag names here, one per line, e.g.:\n"
                "5_1_CYCLINDER_ROTATE_2\n"
                "5_4_MAIN_IC_MCC_6\n"
                "6_13_FLE_PANEL_3\n\n"
                "Tip: To put 13 meters on Above line and 12 on Below line (without Main IC),\n"
                "set Above Line = 13 and Below Line = 12 above."
            )
            self.tags_edit.textChanged.connect(self._update_count)
            tab1_layout.addWidget(self.tags_edit)
            self.single_tabs.addTab(tab1, "Single List + Above/Below Length")

            # Sub-tab 2: Separate Above & Below Meter Lists
            tab2 = QWidget()
            tab2_layout = QVBoxLayout(tab2)

            main_row = QHBoxLayout()
            main_row.addWidget(QLabel("Main Incomer Tag (optional):"))
            self.explicit_main_edit = QLineEdit()
            self.explicit_main_edit.setPlaceholderText("Leave empty if no MAIN_IC meter (e.g. 5_4_MAIN_IC_MCC_6)")
            main_row.addWidget(self.explicit_main_edit)
            tab2_layout.addLayout(main_row)

            split_boxes = QHBoxLayout()

            # Above list
            above_col = QVBoxLayout()
            above_hdr = QHBoxLayout()
            self.above_count_lbl = QLabel(f"Above Line (Top) — 0 / {self.max_top}")
            above_load = QPushButton("Load .txt...")
            above_load.clicked.connect(lambda: self._load_tags_into(self.above_tags_edit))
            above_hdr.addWidget(self.above_count_lbl)
            above_hdr.addStretch()
            above_hdr.addWidget(above_load)
            above_col.addLayout(above_hdr)
            self.above_tags_edit = QPlainTextEdit()
            self.above_tags_edit.setPlaceholderText("Paste meters for the ABOVE (top) bus line here...")
            self.above_tags_edit.textChanged.connect(self._update_separate_counts)
            above_col.addWidget(self.above_tags_edit)
            split_boxes.addLayout(above_col)

            # Below list
            below_col = QVBoxLayout()
            below_hdr = QHBoxLayout()
            self.below_count_lbl = QLabel(f"Below Line (Bottom) — 0 / {self.max_bot}")
            below_load = QPushButton("Load .txt...")
            below_load.clicked.connect(lambda: self._load_tags_into(self.below_tags_edit))
            below_hdr.addWidget(self.below_count_lbl)
            below_hdr.addStretch()
            below_hdr.addWidget(below_load)
            below_col.addLayout(below_hdr)
            self.below_tags_edit = QPlainTextEdit()
            self.below_tags_edit.setPlaceholderText("Paste meters for the BELOW (bottom) bus line here...")
            self.below_tags_edit.textChanged.connect(self._update_separate_counts)
            below_col.addWidget(self.below_tags_edit)
            split_boxes.addLayout(below_col)

            tab2_layout.addLayout(split_boxes)
            self.single_tabs.addTab(tab2, "Separate Above & Below Lists")

            single_layout.addWidget(self.single_tabs)
            self.mode_stack.addWidget(single_page)

            root_layout.addWidget(self.mode_stack, stretch=2)

            self.gen_btn = QPushButton("Generate Multiple SLD Screen Folders")
            self.gen_btn.setMinimumHeight(40)
            self.gen_btn.clicked.connect(self._on_generate)
            root_layout.addWidget(self.gen_btn)

            self.log_box = QPlainTextEdit()
            self.log_box.setReadOnly(True)
            self.log_box.setPlaceholderText("Generation output will appear here...")
            root_layout.addWidget(self.log_box, stretch=1)

            self._refresh_template_limits()
            self._on_mode_changed(0, True)

        def _on_mode_changed(self, mode_id: int, checked: bool) -> None:
            if not checked:
                return
            self.mode_stack.setCurrentIndex(mode_id)
            if mode_id == 0:
                self.gen_btn.setText("Generate Multiple SLD Screen Folders")
            else:
                self.gen_btn.setText("Generate Single SLD Screen")

        def _sync_banner_hint(self, text: str) -> None:
            if not self.banner_edit.isModified():
                self.banner_edit.setText(format_banner_title(text))

        def _reset_line_lengths(self) -> None:
            self.top_spin.setValue(-1)
            self.bot_spin.setValue(-1)

        def _refresh_template_limits(self) -> None:
            tpl = Path(self.tpl_edit.text().strip())
            if tpl.exists():
                try:
                    layout = discover_template_layout(tpl)
                    self.max_top = len(layout.top_slots)
                    self.max_bot = len(layout.bottom_slots)
                    self.top_spin.setMaximum(self.max_top)
                    self.bot_spin.setMaximum(self.max_bot)
                except Exception:
                    pass
            self._update_count()
            self._update_separate_counts()

        def _update_count(self) -> None:
            tags = parse_tags(self.tags_edit.toPlainText())
            has_main = self.main_ic_chk.isChecked() and any("MAIN_IC" in t.upper() for t in tags)
            feeders = len(tags) - (1 if has_main else 0)
            top_v = self.top_spin.value()
            bot_v = self.bot_spin.value()
            top_txt = str(top_v) if top_v >= 0 else "Auto"
            bot_txt = str(bot_v) if bot_v >= 0 else "Auto"
            ic_txt = "Main IC + " if has_main else "No Main IC | "
            self.count_label.setText(
                f"Meter / Tag Names — {len(tags)} tags ({ic_txt}{feeders} feeders | "
                f"Above: {top_txt}/{self.max_top}, Below: {bot_txt}/{self.max_bot})"
            )

        def _update_separate_counts(self) -> None:
            above_n = len(parse_tags(self.above_tags_edit.toPlainText()))
            below_n = len(parse_tags(self.below_tags_edit.toPlainText()))
            self.above_count_lbl.setText(f"Above Line (Top) — {above_n} / {self.max_top}")
            self.below_count_lbl.setText(f"Below Line (Bottom) — {below_n} / {self.max_bot}")

        def _browse_template(self) -> None:
            path, _ = QFileDialog.getOpenFileName(
                self, "Select Template .screen", self.tpl_edit.text(), "Screen Files (*.screen)"
            )
            if path:
                self.tpl_edit.setText(path)

        def _browse_output(self) -> None:
            path = QFileDialog.getExistingDirectory(self, "Select Output Folder", self.out_edit.text())
            if path:
                self.out_edit.setText(path)

        def _load_tags_into(self, target_edit: QPlainTextEdit) -> None:
            path, _ = QFileDialog.getOpenFileName(
                self, "Load Tag List", str(Path(__file__).resolve().parent), "Text Files (*.txt);;All Files (*)"
            )
            if path:
                target_edit.setPlainText(Path(path).read_text(encoding="utf-8"))

        def _load_batch_file(self) -> None:
            path, _ = QFileDialog.getOpenFileName(
                self,
                "Load Batch Screen/Meter File",
                str(Path(__file__).resolve().parent),
                "Text/CSV/TSV Files (*.txt *.tsv *.csv);;All Files (*)",
            )
            if path:
                self.batch_edit.setPlainText(Path(path).read_text(encoding="utf-8"))

        def _update_batch_summary(self) -> None:
            raw = self.batch_edit.toPlainText()
            if not raw.strip():
                self.batch_summary_lbl.setText(
                    "Paste FILE_NAME and METER_NAME rows (tab/comma/space separated) — 0 screens"
                )
                return
            try:
                screens = parse_batch_mapping(raw)
                included, skipped = split_batch_screens(
                    screens, min_meters=self.min_meters_spin.value()
                )
                self.batch_summary_lbl.setText(
                    f"Detected {len(screens)} screen(s): "
                    f"{len(included)} will be generated (>= {self.min_meters_spin.value()} meters), "
                    f"{len(skipped)} will be skipped."
                )
            except ValueError as exc:
                self.batch_summary_lbl.setText(f"Input issue: {exc}")

        def _preview_batch_groups(self) -> None:
            raw = self.batch_edit.toPlainText()
            if not raw.strip():
                QMessageBox.information(self, "Batch Preview", "Paste FILE_NAME and METER_NAME rows first.")
                return
            try:
                screens = parse_batch_mapping(raw)
                included, skipped = split_batch_screens(
                    screens, min_meters=self.min_meters_spin.value()
                )
            except Exception as exc:
                QMessageBox.critical(self, "Parse Error", str(exc))
                return

            lines = [f"BATCH PREVIEW (min {self.min_meters_spin.value()} meters per screen):"]
            lines.append(f"\nGENERATE ({len(included)} folder(s)):")
            for sc in included:
                lines.append(f"  + {sc.screen_id}/ ({len(sc.tags)} meters): {', '.join(sc.tags)}")
            if skipped:
                lines.append(f"\nSKIP ({len(skipped)} group(s)):")
                for sc, reason in skipped:
                    lines.append(f"  - {sc.screen_id} ({reason}): {', '.join(sc.tags)}")
            self.log_box.setPlainText("\n".join(lines))

        def _on_generate(self) -> None:
            tpl = Path(self.tpl_edit.text().strip())
            out = Path(self.out_edit.text().strip())
            per_screen = self.split_combo.currentData()
            auto_main = self.main_ic_chk.isChecked()
            is_single_mode = self.mode_stack.currentIndex() == 1

            if not tpl.exists():
                QMessageBox.warning(self, "Missing Template", f"Template not found:\n{tpl}")
                return

            if not is_single_mode:
                raw = self.batch_edit.toPlainText()
                if not raw.strip():
                    QMessageBox.warning(
                        self,
                        "No Batch Data",
                        "Please paste FILE_NAME and METER_NAME rows first.",
                    )
                    return
                min_meters = self.min_meters_spin.value()
                try:
                    screens = parse_batch_mapping(raw)
                    result = generate_batch_screens(
                        template_path=tpl,
                        output_dir=out,
                        screens=screens,
                        min_meters=min_meters,
                        per_screen=per_screen,
                        auto_main_ic=auto_main,
                    )
                except Exception as exc:
                    QMessageBox.critical(self, "Error", str(exc))
                    self.log_box.appendPlainText(f"ERROR: {exc}")
                    return

                self.log_box.clear()
                total_files = sum(len(files) for _, _, files in result.generated)
                self.log_box.appendPlainText(
                    f"SUCCESS: Generated {len(result.generated)} screen folder(s) "
                    f"({total_files} file(s)) in {out}:"
                )
                for sc, sc_dir, files in result.generated:
                    self.log_box.appendPlainText(
                        f"  + {sc_dir.name}/ ({len(sc.tags)} meters, {len(files)} files)"
                    )
                if result.skipped:
                    self.log_box.appendPlainText(
                        f"\nSKIPPED {len(result.skipped)} group(s) (< {min_meters} meters):"
                    )
                    for sc, reason in result.skipped:
                        self.log_box.appendPlainText(
                            f"  - {sc.screen_id}: {reason} ({', '.join(sc.tags)})"
                        )
                QMessageBox.information(
                    self,
                    "Done",
                    f"Generated {len(result.generated)} folder(s) ({total_files} files) in:\n{out}\n"
                    f"Skipped {len(result.skipped)} group(s) with < {min_meters} meters.",
                )
                return

            name = self.name_edit.text().strip()
            banner = self.banner_edit.text().strip() or name
            if not name:
                QMessageBox.warning(self, "Missing Name", "Please enter a Screen / File Name.")
                return

            try:
                if self.single_tabs.currentIndex() == 1:
                    above_tags = parse_tags(self.above_tags_edit.toPlainText())
                    below_tags = parse_tags(self.below_tags_edit.toPlainText())
                    main_tag = self.explicit_main_edit.text().strip() or None
                    if not above_tags and not below_tags and not main_tag:
                        QMessageBox.warning(self, "No Tags", "Please enter at least one meter tag name.")
                        return
                    files = generate_screens(
                        template_path=tpl,
                        output_dir=out,
                        base_name=name,
                        banner_base=banner,
                        tags=[],
                        auto_main_ic=auto_main,
                        explicit_top_tags=above_tags,
                        explicit_bottom_tags=below_tags,
                        explicit_main_tag=main_tag,
                    )
                else:
                    tags = parse_tags(self.tags_edit.toPlainText())
                    if not tags:
                        QMessageBox.warning(self, "No Tags", "Please paste at least one meter tag name.")
                        return
                    top_count = self.top_spin.value() if self.top_spin.value() >= 0 else None
                    bot_count = self.bot_spin.value() if self.bot_spin.value() >= 0 else None
                    files = generate_screens(
                        template_path=tpl,
                        output_dir=out,
                        base_name=name,
                        banner_base=banner,
                        tags=tags,
                        per_screen=per_screen,
                        auto_main_ic=auto_main,
                        top_count=top_count,
                        bottom_count=bot_count,
                    )
            except Exception as exc:
                QMessageBox.critical(self, "Error", str(exc))
                self.log_box.appendPlainText(f"ERROR: {exc}")
                return

            self.log_box.clear()
            self.log_box.appendPlainText(f"SUCCESS: Generated {len(files)} file(s) in {out}:")
            for f in files:
                self.log_box.appendPlainText(f"  - {f.name}")
            QMessageBox.information(self, "Done", f"Generated {len(files)} files in:\n{out}")

    app = QApplication(sys.argv)
    win = SldChangerWindow()
    win.show()
    return app.exec()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Offline SmartComm SLD screen & meter tag generator."
    )
    parser.add_argument("--template", type=Path, default=default_template_path(), help="Path to template .screen file")
    parser.add_argument("--out", type=Path, default=None, help="Output folder path")
    parser.add_argument("--name", type=str, default=None, help="Base screen/file name (e.g. MCC6SLD or FLEXI_PANEL_MCC_4N)")
    parser.add_argument("--title", type=str, default=None, help="Banner title text (defaults to --name)")
    parser.add_argument("--tags", type=Path, default=None, help="Path to .txt file containing one tag name per line")
    parser.add_argument("--tags-list", nargs="+", default=None, help="Meter tag names directly on command line")
    parser.add_argument("--top-tags", type=Path, default=None, help="Path to .txt file with Above (top) line meter tags")
    parser.add_argument("--bottom-tags", type=Path, default=None, help="Path to .txt file with Below (bottom) line meter tags")
    parser.add_argument("--main-ic", type=str, default=None, help="Optional Main Incomer tag (used with --top-tags/--bottom-tags)")
    parser.add_argument("--top-count", type=int, default=None, help="Number of meters on the Above (top) line (e.g. 13)")
    parser.add_argument("--bottom-count", type=int, default=None, help="Number of meters on the Below (bottom) line (e.g. 12)")
    parser.add_argument("--per-screen", type=int, default=None, help="Max meters per screen when splitting (e.g. 25)")
    parser.add_argument("--no-main-ic", action="store_true", help="Do not auto-place MAIN_IC tag in top-left incomer slot")
    parser.add_argument("--batch", type=Path, default=None, help="Path to .txt/.tsv/.csv file with FILE_NAME and METER_NAME pairs (creates one subfolder per screen)")
    parser.add_argument("--min-meters", type=int, default=3, help="Minimum meters per screen in --batch mode (default: 3)")
    parser.add_argument("--dry-run", action="store_true", help="In --batch mode, print grouped/skipped screens without writing files")

    args = parser.parse_args(argv)

    # Launch GUI if no CLI generation arguments were supplied
    if (
        args.name is None
        and args.tags is None
        and args.tags_list is None
        and args.top_tags is None
        and args.bottom_tags is None
        and args.batch is None
    ):
        return launch_gui()

    if args.batch is not None:
        screens = parse_batch_mapping(args.batch.read_text(encoding="utf-8"))
        if args.dry_run:
            included, skipped = split_batch_screens(screens, min_meters=args.min_meters)
            print(f"Batch preview (min {args.min_meters} meters per screen):")
            print(f"  GENERATE ({len(included)} folder(s)):")
            for sc in included:
                print(f"    + {sc.screen_id}/ ({len(sc.tags)} meters): {', '.join(sc.tags)}")
            if skipped:
                print(f"  SKIP ({len(skipped)} group(s)):")
                for sc, reason in skipped:
                    print(f"    - {sc.screen_id}: {reason} ({', '.join(sc.tags)})")
            return 0

        out_dir = args.out or (Path(__file__).resolve().parent / "OUTPUT")
        result = generate_batch_screens(
            template_path=args.template,
            output_dir=out_dir,
            screens=screens,
            min_meters=args.min_meters,
            per_screen=args.per_screen,
            auto_main_ic=not args.no_main_ic,
            top_count=args.top_count,
            bottom_count=args.bottom_count,
        )
        total_files = sum(len(files) for _, _, files in result.generated)
        print(f"Generated {len(result.generated)} screen folder(s) ({total_files} files) in {out_dir}:")
        for sc, sc_dir, files in result.generated:
            print(f"  + {sc_dir} ({len(sc.tags)} meters, {len(files)} files)")
        if result.skipped:
            print(f"Skipped {len(result.skipped)} group(s) (< {args.min_meters} meters):")
            for sc, reason in result.skipped:
                print(f"  - {sc.screen_id}: {reason} ({', '.join(sc.tags)})")
        return 0

    if not args.name:
        parser.error("--name is required in CLI mode.")

    out_dir = args.out or (Path(__file__).resolve().parent / sanitize_identifier(args.name))

    if args.top_tags is not None or args.bottom_tags is not None:
        explicit_top = parse_tags(args.top_tags.read_text(encoding="utf-8")) if args.top_tags else []
        explicit_bot = parse_tags(args.bottom_tags.read_text(encoding="utf-8")) if args.bottom_tags else []
        created = generate_screens(
            template_path=args.template,
            output_dir=out_dir,
            base_name=args.name,
            banner_base=args.title,
            tags=[],
            auto_main_ic=not args.no_main_ic,
            explicit_top_tags=explicit_top,
            explicit_bottom_tags=explicit_bot,
            explicit_main_tag=args.main_ic,
        )
    else:
        tags: list[str] = []
        if args.tags is not None:
            tags.extend(parse_tags(args.tags.read_text(encoding="utf-8")))
        if args.tags_list is not None:
            tags.extend(args.tags_list)
        if not tags:
            parser.error("Provide meter tags via --tags <file.txt>, --tags-list ..., or --top-tags/--bottom-tags.")

        created = generate_screens(
            template_path=args.template,
            output_dir=out_dir,
            base_name=args.name,
            banner_base=args.title,
            tags=tags,
            per_screen=args.per_screen,
            auto_main_ic=not args.no_main_ic,
            top_count=args.top_count,
            bottom_count=args.bottom_count,
        )

    print(f"Generated {len(created)} files in {out_dir}:")
    for p in created:
        print(f"  {p}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
