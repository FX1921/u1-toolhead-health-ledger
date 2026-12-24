#!/usr/bin/env python3
"""U1 Toolhead Health Ledger.

Cumulative per-toolhead wear accounting for the Snapmaker U1's four
independent toolheads, built from the G-code you actually sliced.

Why this exists: purge/cost tools answer "what did this print cost?".
Nobody answers "which of my four nozzles is dying first?". On a
toolchanger each head ages at its own rate -- different materials,
different temperatures, different duty cycles. This tool keeps a
ledger across many G-code files and turns it into a maintenance plan.

Zero dependencies, Python 3.9+ standard library only. Read-only: it
never talks to a printer and never modifies G-code.

Usage:
    python3 health_ledger.py sample.gcode
    python3 health_ledger.py a.gcode b.gcode c.3mf --html report.html
    python3 health_ledger.py *.gcode --ledger ledger.json --html report.html

The ledger JSON accumulates across runs (files are de-duplicated by
SHA-256 of their extracted G-code), so you can feed it every slice
you print and watch each head's health score fall over time.
"""

import argparse
import csv
import datetime
import hashlib
import html
import json
import math
import os
import re
import sys
import tempfile
import zipfile
from dataclasses import dataclass, field

# ---------------------------------------------------------------- model
# Wear model parameters are public and adjustable (CLI flags). They are
# an engineering estimate, not a measurement: see README "Honesty box".
DEFAULTS = {
    "filament_diameter_mm": 1.75,
    "filament_density_g_cm3": 1.24,      # PLA; per-material override below
    "nozzle_life_wear_units": 3000.0,    # wear units at end of life
    "clean_interval_wear_units": 500.0,  # cleaning reminder interval
    "abrasive_factor": 6.0,              # CF/GF/glow vs plain filament
    "high_temp_threshold_c": 260.0,      # above this, wear accelerates
    "high_temp_factor": 1.8,
    "toolhead_count": 4,
}

MATERIAL_DENSITY = {  # g/cm^3, common values
    "PLA": 1.24, "PETG": 1.27, "ABS": 1.04, "ASA": 1.07, "TPU": 1.21,
    "PA": 1.14, "PC": 1.20, "PVA": 1.23, "HIPS": 1.04,
    "PET": 1.38, "PPS": 1.35, "PEI": 1.27, "BVOH": 1.30, "PP": 0.90,
    "PEEK": 1.30, "PVB": 1.08, "SBS": 1.01, "SEBS": 1.15,
}
ABRASIVE_KEYWORDS = ("CF", "GF", "CARBON", "GLASS", "GLOW", "WOOD",
                     "METAL", "MARBLE", "ABRASIVE", "PA-CF", "PET-CF")


@dataclass
class HeadStats:
    tool: int
    activations: int = 0          # times this head was picked up
    extrusion_mm: float = 0.0     # net filament pushed (retracts excluded)
    grams: float = 0.0
    abrasive_grams: float = 0.0
    high_temp_minutes: float = 0.0
    print_minutes: float = 0.0    # time this head was active & moving
    retractions: int = 0
    max_temp_c: float = 0.0
    wear_units: float = 0.0
    materials: dict = field(default_factory=dict)  # name -> grams

    def add(self, other):
        for k in ("activations", "extrusion_mm", "grams", "abrasive_grams",
                  "high_temp_minutes", "print_minutes", "retractions",
                  "wear_units"):
            setattr(self, k, getattr(self, k) + getattr(other, k))
        self.max_temp_c = max(self.max_temp_c, other.max_temp_c)
        for name, g in other.materials.items():
            self.materials[name] = self.materials.get(name, 0.0) + g


@dataclass
class FileReport:
    name: str
    sha256: str
    layers: int
    est_minutes: float
    tool_changes: int
    heads: dict                 # tool -> HeadStats (this file only)
    warnings: list


# ---------------------------------------------------------------- parsing
_WORD = re.compile(r"([A-Za-z])(-?\d+(?:\.\d+)?)")


def extract_gcode(path):
    """Return G-code text from a .gcode file or a .3mf container."""
    if path.lower().endswith(".3mf"):
        with zipfile.ZipFile(path) as z:
            names = [n for n in z.namelist()
                     if n.lower().endswith(".gcode")]
            if not names:
                raise ValueError(f"no .gcode part inside {path}")
            # largest gcode part is the plate payload
            names.sort(key=lambda n: z.getinfo(n).file_size, reverse=True)
            return z.read(names[0]).decode("utf-8", "replace")
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        return f.read()


def _filament_area_mm2(diameter):
    return math.pi * (diameter / 2.0) ** 2


def _parse_material_values(comment):
    sep = "=" if "=" in comment else ":"
    vals = comment.split(sep, 1)[1].strip().strip(";")
    parts = [p.strip().strip('"').upper()
             for p in re.split(r"[;,]", vals) if p.strip()]
    # drop slicer profile suffixes like "PLA @U1"
    parts = [p.split("@")[0].strip() for p in parts]
    if parts and all(len(p) <= 24 for p in parts):
        return parts
    return None


def _detect_material(comment, current):
    """Slicers annotate filament type in comments, e.g.
    '; filament_type = PLA;PETG-CF;PLA;TPU' (per tool) or
    '; filament: PLA-CF'. Returns list per tool or None."""
    c = comment.lower()
    # bare '; filament: PLA-CF' / '; filament = PLA-CF' (anchored, so
    # '; filament used [g] = ...' style stats lines do not match)
    if re.match(r";\s*filament\s*[:=]", c):
        return _parse_material_values(comment) or current
    for key in ("filament_type", "filament_settings_id", "material"):
        if key in c and ("=" in c or ":" in c):
            parts = _parse_material_values(comment)
            if parts:
                return parts
    return current


def parse_gcode(text, name, cfg):
    heads = {i: HeadStats(i) for i in range(cfg["toolhead_count"])}
    warnings = []
    tool = 0
    heads[0].activations = 1
    tool_changes = 0
    layers = 0
    max_z = 0.0
    layer_height_seen = set()

    x = y = z = e = 0.0
    feed = 1500.0            # mm/min fallback
    abs_xyz = True
    abs_e = True
    e_factor = 1.0           # M221 flow override is ignored for wear
    temp = {}                # tool -> current setpoint
    bed_temp = 0.0
    # Pre-scan comments for material annotations: some slicers put the
    # config block (incl. filament_type) at the END of the file, after
    # all extrusion. Seeding from the last annotation means early
    # extrusion is not mislabelled as the default material; annotations
    # met during the main pass still override from that point on.
    materials = None         # per-tool list from slicer comments
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith(";"):
            materials = _detect_material(line, materials)
    est_seconds = 0.0
    m73_minutes = None
    comment_minutes = None
    first_layer_temp = None
    retract_pending = False

    area = _filament_area_mm2(cfg["filament_diameter_mm"])

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith(";"):
            materials = _detect_material(line, materials)
            low = line.lower()
            if "layer" in low and ("change" in low or "z=" in low
                                   or low.startswith(";layer")):
                layers += 1
            m = re.search(r"(?:estimated printing time|print time)"
                          r"[^=]*=\s*(\d+)h\s*(\d+)m", low)
            if m:
                comment_minutes = int(m.group(1)) * 60 + int(m.group(2))
            continue
        # strip inline comment
        code = line.split(";", 1)[0].strip()
        if not code:
            continue
        words = {k.upper(): float(v) for k, v in _WORD.findall(code)}
        cmd_match = re.match(r"([GMT]\d+)", code.upper())
        if not cmd_match:
            continue
        cmd = cmd_match.group(1)

        if cmd in ("G0", "G1", "G2", "G3"):
            if "F" in words:
                feed = words["F"]
            nx = words.get("X", x if abs_xyz else 0.0)
            ny = words.get("Y", y if abs_xyz else 0.0)
            nz = words.get("Z", z if abs_xyz else 0.0)
            if not abs_xyz:
                nx, ny, nz = x + words.get("X", 0.0), \
                    y + words.get("Y", 0.0), z + words.get("Z", 0.0)
            dist = math.dist((x, y, z), (nx, ny, nz))
            dt = dist / feed * 60.0 if feed > 0 else 0.0
            est_seconds += dt
            hs = heads.setdefault(tool, HeadStats(tool))
            hs.print_minutes += dt / 60.0
            cur_temp = temp.get(tool, 0.0)
            if cur_temp >= cfg["high_temp_threshold_c"]:
                hs.high_temp_minutes += dt / 60.0
            if nz > max_z + 1e-6:
                max_z = nz
                layer_height_seen.add(round(nz, 3))
            x, y, z = nx, ny, nz

            if "E" in words:
                ne = words["E"]
                de = ne - e if abs_e else ne
                e = ne if abs_e else e + ne
                if de < -0.05:
                    hs.retractions += 1
                    retract_pending = True
                elif de > 0:
                    if retract_pending and de < 2.0:
                        # un-retract: not new filament through the nozzle
                        retract_pending = False
                    else:
                        retract_pending = False
                        hs.extrusion_mm += de
                        mat = _material_for(materials, tool)
                        density = _density_for(mat, cfg)
                        grams = de * area / 1000.0 * density
                        hs.grams += grams
                        hs.materials[mat] = hs.materials.get(mat, 0.0) + grams
                        abrasive = _is_abrasive(mat)
                        if abrasive:
                            hs.abrasive_grams += grams
                        wear = grams
                        if abrasive:
                            wear *= cfg["abrasive_factor"]
                        if cur_temp >= cfg["high_temp_threshold_c"]:
                            wear *= cfg["high_temp_factor"]
                        hs.wear_units += wear
        elif cmd == "G10":
            heads.setdefault(tool, HeadStats(tool)).retractions += 1
            retract_pending = True
        elif cmd == "G11":
            retract_pending = False
        elif cmd == "G90":
            abs_xyz = True
        elif cmd == "G91":
            abs_xyz = False
        elif cmd == "M82":
            abs_e = True
        elif cmd == "M83":
            abs_e = False
        elif cmd == "G92":
            if "E" in words:
                e = words["E"]
            if "X" in words:
                x = words["X"]
            if "Y" in words:
                y = words["Y"]
            if "Z" in words:
                z = words["Z"]
        elif re.fullmatch(r"T\d+", cmd):
            new_tool = int(cmd[1:])
            if new_tool != tool:
                tool_changes += 1
                tool = new_tool
                heads.setdefault(tool, HeadStats(tool)).activations += 1
                retract_pending = False
        elif cmd in ("M104", "M109"):
            t = int(words.get("T", tool))
            if "S" in words:
                temp[t] = words["S"]
                hs = heads.setdefault(t, HeadStats(t))
                hs.max_temp_c = max(hs.max_temp_c, words["S"])
                if first_layer_temp is None and words["S"] > 0:
                    first_layer_temp = words["S"]
        elif cmd in ("M140", "M190"):
            if "S" in words:
                bed_temp = words["S"]
        elif cmd == "M73":
            if "R" in words:      # remaining minutes
                m73_minutes = max(m73_minutes or 0, words["R"])
            if "P" in words and words["P"] == 0 and "R" in words:
                m73_minutes = words["R"]

    if layers == 0:
        layers = len(layer_height_seen)
    est_minutes = m73_minutes or comment_minutes or est_seconds / 60.0

    # ---------------------------------------------------------- warnings
    for t, hs in sorted(heads.items()):
        if hs.max_temp_c > 300:
            warnings.append(f"T{t} setpoint {hs.max_temp_c:.0f}C exceeds "
                            "300C -- check material profile / PTFE limits.")
        if hs.abrasive_grams > 0 and hs.max_temp_c >= 280:
            warnings.append(f"T{t} ran abrasive filament at "
                            f"{hs.max_temp_c:.0f}C -- fastest nozzle wear "
                            "combination; hardened nozzle recommended.")
    if tool_changes > 400:
        warnings.append(f"{tool_changes} tool changes in one file -- "
                        "consider grouping colours per layer to cut "
                        "docking wear.")
    if first_layer_temp is not None and first_layer_temp < 170:
        warnings.append(f"First nozzle setpoint only "
                        f"{first_layer_temp:.0f}C -- unusually low, "
                        "check first-layer profile.")
    if m73_minutes is None and comment_minutes is None:
        warnings.append("No M73 / slicer time estimate found -- duration "
                        "estimated from feedrates only (rough).")
    if bed_temp > 120:
        warnings.append(f"Bed setpoint {bed_temp:.0f}C is very high -- "
                        "verify chamber/bed limits.")

    return FileReport(
        name=name,
        sha256=hashlib.sha256(text.encode("utf-8", "replace")).hexdigest(),
        layers=layers, est_minutes=float(est_minutes),
        tool_changes=tool_changes, heads=heads, warnings=warnings)


def _material_for(materials, tool):
    if materials and tool < len(materials):
        return materials[tool]
    return "PLA (assumed)"


def _density_for(mat, cfg):
    base = re.split(r"[-_ ]", mat.upper())[0]
    return MATERIAL_DENSITY.get(base, cfg["filament_density_g_cm3"])


def _is_abrasive(mat):
    m = mat.upper()
    return any(k in m for k in ABRASIVE_KEYWORDS)


# ---------------------------------------------------------------- ledger
def load_ledger(path, cfg):
    if path and os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data
    return {"version": 1, "files": {}, "heads": {}}


def merge_into_ledger(ledger, reports):
    """Add new file reports; skip files already in the ledger."""
    added, skipped = [], []
    for r in reports:
        if r.sha256 in ledger["files"]:
            skipped.append(r.name)
            continue
        ledger["files"][r.sha256] = {
            "name": r.name, "layers": r.layers,
            "est_minutes": round(r.est_minutes, 1),
            "tool_changes": r.tool_changes}
        for t, hs in r.heads.items():
            slot = ledger["heads"].setdefault(str(t), _empty_head_dict())
            _add_head_dict(slot, hs)
        added.append(r.name)
    return added, skipped


def _empty_head_dict():
    return {"activations": 0, "extrusion_mm": 0.0, "grams": 0.0,
            "abrasive_grams": 0.0, "high_temp_minutes": 0.0,
            "print_minutes": 0.0, "retractions": 0, "max_temp_c": 0.0,
            "wear_units": 0.0, "materials": {},
            # ledger file count when this head was last reset; the
            # forecast averages wear over files since then only
            "files_at_reset": 0}


def _add_head_dict(slot, hs):
    for k in ("activations", "extrusion_mm", "grams", "abrasive_grams",
              "high_temp_minutes", "print_minutes", "retractions",
              "wear_units"):
        slot[k] = slot.get(k, 0) + getattr(hs, k)
    slot["max_temp_c"] = max(slot.get("max_temp_c", 0.0), hs.max_temp_c)
    for name, g in hs.materials.items():
        slot["materials"][name] = slot["materials"].get(name, 0.0) + g


def save_ledger(path, ledger):
    """Write via a temp file in the same directory + atomic replace,
    so a crash mid-write never truncates the existing ledger."""
    directory = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".ledger-",
                               suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(ledger, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------- health
def health_view(ledger, cfg):
    """Per-head health score + maintenance plan from the ledger."""
    rows = []
    for t in range(cfg["toolhead_count"]):
        slot = ledger["heads"].get(str(t), _empty_head_dict())
        wear = slot["wear_units"]
        life = cfg["nozzle_life_wear_units"]
        health = max(0.0, 100.0 * (1.0 - wear / life)) if life else 0.0
        cleans_due = int(wear // cfg["clean_interval_wear_units"])
        next_clean_at = (cleans_due + 1) * cfg["clean_interval_wear_units"]
        if health <= 15:
            action = "Replace nozzle now"
        elif health <= 35:
            action = "Order a spare nozzle; inspect tip"
        elif wear >= cfg["clean_interval_wear_units"]:
            action = "Clean nozzle / cold-pull due"
        else:
            action = "Healthy -- no action"
        rows.append({
            "tool": t, "health": round(health, 1), "wear": round(wear, 1),
            "grams": round(slot["grams"], 1),
            "metres": round(slot["extrusion_mm"] / 1000.0, 1),
            "abrasive_grams": round(slot["abrasive_grams"], 1),
            "activations": slot["activations"],
            "high_temp_minutes": round(slot["high_temp_minutes"], 1),
            "print_hours": round(slot["print_minutes"] / 60.0, 2),
            "retractions": slot["retractions"],
            "max_temp_c": slot["max_temp_c"],
            "materials": {k: round(v, 1)
                          for k, v in sorted(slot["materials"].items(),
                                             key=lambda kv: -kv[1])},
            "cleans_due": cleans_due,
            "est_prints_to_clean": _forecast(
                ledger, wear, next_clean_at - wear,
                slot.get("files_at_reset", 0)),
            "est_prints_to_replace": _forecast(
                ledger, wear, max(0.0, life - wear),
                slot.get("files_at_reset", 0)),
            "wear_to_next_clean": round(next_clean_at - wear, 1),
            "action": action,
        })
    return rows


def _forecast(ledger, wear, remaining, files_at_reset=0):
    """Estimate prints until a wear threshold, from mean wear/file.

    After a nozzle-swap reset the head's wear only covers files added
    since the reset, so average over those files only -- dividing by
    the whole ledger history would understate wear/file and overstate
    the prints remaining."""
    n = max(1, len(ledger.get("files", {})) - (files_at_reset or 0))
    per_file = wear / n
    if per_file <= 0:
        return None
    return round(remaining / per_file, 1)


def reset_head(ledger, tool, note="nozzle replaced"):
    """Archive a head's history and zero it (after nozzle swap)."""
    slot = ledger["heads"].get(str(tool), _empty_head_dict())
    ledger.setdefault("history", []).append({
        "tool": tool, "note": note,
        "date": datetime.date.today().isoformat(),
        "archived_wear_units": round(slot.get("wear_units", 0.0), 1),
        "archived_grams": round(slot.get("grams", 0.0), 1)})
    fresh = _empty_head_dict()
    fresh["files_at_reset"] = len(ledger.get("files", {}))
    ledger["heads"][str(tool)] = fresh
    return ledger


def csv_report(ledger, cfg):
    rows = health_view(ledger, cfg)
    import io
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["tool", "health_pct", "wear_units", "grams", "metres",
                "abrasive_grams", "activations", "high_temp_minutes",
                "print_hours", "retractions", "max_temp_c", "materials",
                "est_prints_to_clean", "est_prints_to_replace", "action"])
    for r in rows:
        w.writerow([r["tool"], r["health"], r["wear"], r["grams"],
                    r["metres"], r["abrasive_grams"], r["activations"],
                    r["high_temp_minutes"], r["print_hours"],
                    r["retractions"], r["max_temp_c"],
                    ";".join(f"{k}:{v}g" for k, v in r["materials"].items()),
                    r["est_prints_to_clean"], r["est_prints_to_replace"],
                    r["action"]])
    return buf.getvalue()


def reminders_ics(ledger, cfg):
    """Maintenance reminders as an .ics calendar (import anywhere)."""
    rows = health_view(ledger, cfg)
    today = datetime.date.today()
    # DTSTAMP is mandatory in RFC 5545 VEVENTs; some calendar apps
    # reject events without it
    dtstamp = datetime.datetime.now(datetime.timezone.utc).strftime(
        "%Y%m%dT%H%M%SZ")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0",
             "PRODID:-//U1 Toolhead Health Ledger//EN"]
    for r in rows:
        if r["action"].startswith("Healthy"):
            continue
        lines += ["BEGIN:VEVENT",
                  f"UID:u1-head-t{r['tool']}-{today.isoformat()}@health-ledger",
                  f"DTSTAMP:{dtstamp}",
                  f"DTSTART;VALUE=DATE:{today.strftime('%Y%m%d')}",
                  f"SUMMARY:U1 T{r['tool']} maintenance: {r['action']}",
                  f"DESCRIPTION:Health {r['health']}% wear {r['wear']} units. "
                  f"Est. prints to clean: {r['est_prints_to_clean']}, "
                  f"to replace: {r['est_prints_to_replace']}.",
                  "END:VEVENT"]
    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"


def expand_inputs(paths):
    """Files and/or directories (recursive .gcode/.3mf)."""
    out = []
    for p in paths:
        if os.path.isdir(p):
            for root, _dirs, files in os.walk(p):
                for f in sorted(files):
                    if f.lower().endswith((".gcode", ".3mf")):
                        out.append(os.path.join(root, f))
        else:
            out.append(p)
    return out


# ---------------------------------------------------------------- output
def text_report(ledger, reports, cfg, added, skipped):
    rows = health_view(ledger, cfg)
    out = []
    out.append("U1 Toolhead Health Ledger")
    out.append("=" * 64)
    out.append(f"Files in ledger: {len(ledger['files'])}"
               f"  (added now: {len(added)}, already known: {len(skipped)})")
    for r in reports:
        out.append(f"  {r.name}: {r.layers} layers, "
                   f"~{r.est_minutes:.0f} min, {r.tool_changes} tool changes")
        for w in r.warnings:
            out.append(f"    ! {w}")
    out.append("")
    out.append(f"{'Head':<6}{'Health':>8}{'Wear':>9}{'Filament':>16}"
               f"{'Abrasive':>10}{'Pickups':>9}{'Hot min':>9}  Action")
    for row in rows:
        out.append(
            f"T{row['tool']:<5}{row['health']:>7.1f}%{row['wear']:>9.0f}"
            f"{row['metres']:>9.1f} m/{row['grams']:.0f} g"
            f"{row['abrasive_grams']:>8.0f} g{row['activations']:>9}"
            f"{row['high_temp_minutes']:>9.0f}  {row['action']}")
        if row["materials"]:
            mats = ", ".join(f"{k} {v:.0f} g"
                             for k, v in row["materials"].items())
            out.append(f"       materials: {mats}")
    worst = max(rows, key=lambda r: r["wear"])
    out.append("")
    out.append(f"First to service: T{worst['tool']} "
               f"(health {worst['health']:.1f}%). "
               f"Wear model: 1 g plain filament = 1 unit, abrasive x"
               f"{cfg['abrasive_factor']:.0f}, >="
               f"{cfg['high_temp_threshold_c']:.0f}C x"
               f"{cfg['high_temp_factor']}, nozzle life "
               f"{cfg['nozzle_life_wear_units']:.0f} units (all adjustable).")
    return "\n".join(out)


def _bar(pct, color):
    pct = max(0.0, min(100.0, pct))
    return (f'<div class="bar"><div class="fill" '
            f'style="width:{pct:.1f}%;background:{color}"></div></div>')


def html_report(ledger, reports, cfg):
    rows = health_view(ledger, cfg)
    colors = ["#38bdf8", "#f472b6", "#facc15", "#4ade80"]
    cards = []
    for row in rows:
        h = row["health"]
        color = "#4ade80" if h > 60 else "#facc15" if h > 35 else "#f87171"
        mats = "".join(
            f'<div class="mat"><span>{html.escape(k)}</span>'
            f'<span>{v:.0f} g</span></div>'
            for k, v in row["materials"].items()) or \
            '<div class="mat"><span>no filament yet</span><span>-</span></div>'
        cards.append(f"""
        <section class="card">
          <header><span class="dot" style="background:{colors[row['tool'] % 4]}"></span>
            <h2>Toolhead T{row['tool']}</h2>
            <span class="health" style="color:{color}">{h:.1f}%</span></header>
          {_bar(h, color)}
          <div class="grid">
            <div><b>{row['metres']:.1f} m</b><label>filament</label></div>
            <div><b>{row['grams']:.0f} g</b><label>extruded</label></div>
            <div><b>{row['abrasive_grams']:.0f} g</b><label>abrasive</label></div>
            <div><b>{row['activations']}</b><label>pickups</label></div>
            <div><b>{row['high_temp_minutes']:.0f} min</b><label>&ge;{cfg['high_temp_threshold_c']:.0f}&deg;C</label></div>
            <div><b>{row['print_hours']:.1f} h</b><label>active time</label></div>
          </div>
          {mats}
          <p class="action">{html.escape(row['action'])}
            <span>wear {row['wear']:.0f} / {cfg['nozzle_life_wear_units']:.0f} units
            &middot; next clean in {row['wear_to_next_clean']:.0f} units</span></p>
        </section>""")
    files = "".join(
        f"<li><b>{html.escape(r.name)}</b> -- {r.layers} layers, "
        f"~{r.est_minutes:.0f} min, {r.tool_changes} tool changes"
        + "".join(f'<div class="warn">! {html.escape(w)}</div>'
                  for w in r.warnings) + "</li>"
        for r in reports)
    worst = max(rows, key=lambda r: r["wear"])
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<title>U1 Toolhead Health Ledger</title>
<style>
 body{{background:#0b1120;color:#e2e8f0;font-family:system-ui,-apple-system,
   'Segoe UI',sans-serif;margin:0;padding:32px}}
 h1{{font-size:28px;margin:0 0 4px}} .sub{{color:#94a3b8;margin-bottom:24px}}
 .cards{{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));
   gap:16px}}
 .card{{background:#111827;border:1px solid #1f2937;border-radius:14px;
   padding:18px}}
 .card header{{display:flex;align-items:center;gap:10px}}
 .card h2{{font-size:18px;margin:0;flex:1}}
 .dot{{width:14px;height:14px;border-radius:50%}}
 .health{{font-size:24px;font-weight:700}}
 .bar{{height:10px;background:#1f2937;border-radius:5px;margin:14px 0;
   overflow:hidden}} .fill{{height:100%;border-radius:5px}}
 .grid{{display:grid;grid-template-columns:repeat(3,1fr);gap:10px;
   margin-bottom:12px}}
 .grid b{{display:block;font-size:16px}} .grid label{{color:#94a3b8;
   font-size:11px;text-transform:uppercase;letter-spacing:.05em}}
 .mat{{display:flex;justify-content:space-between;color:#cbd5e1;
   font-size:13px;padding:3px 0;border-top:1px dashed #1f2937}}
 .action{{margin:14px 0 0;font-weight:600}} .action span{{display:block;
   color:#94a3b8;font-weight:400;font-size:12px;margin-top:2px}}
 .warn{{color:#fbbf24;font-size:13px;margin-top:4px}}
 footer{{color:#64748b;font-size:12px;margin-top:28px;line-height:1.6}}
</style></head><body>
<h1>U1 Toolhead Health Ledger</h1>
<div class="sub">{len(ledger['files'])} file(s) in ledger &middot;
 first to service: <b>T{worst['tool']}</b> at {worst['health']:.1f}% health</div>
<div class="cards">{''.join(cards)}</div>
<h2 style="margin-top:28px">Files analysed this run</h2>
<ul>{files or '<li>none (ledger only)</li>'}</ul>
<footer>Wear model (public, adjustable): 1 g plain filament = 1 wear unit;
 abrasive filament (CF/GF/glow/wood/metal) x{cfg['abrasive_factor']:.0f};
 extrusion at &ge;{cfg['high_temp_threshold_c']:.0f}&deg;C
 x{cfg['high_temp_factor']}; nozzle life
 {cfg['nozzle_life_wear_units']:.0f} units; cleaning every
 {cfg['clean_interval_wear_units']:.0f} units. Estimate from G-code only --
 not a measurement of your actual nozzle. Generated by U1 Toolhead
 Health Ledger (MIT).</footer>
</body></html>"""


# ---------------------------------------------------------------- main
def main(argv=None):
    p = argparse.ArgumentParser(
        description="Cumulative per-toolhead wear ledger for Snapmaker U1")
    p.add_argument("files", nargs="*", help=".gcode / .3mf files")
    p.add_argument("--ledger", help="ledger JSON to accumulate into")
    p.add_argument("--html", help="write self-contained HTML report here")
    p.add_argument("--nozzle-life", type=float,
                   help="wear units at end of nozzle life")
    p.add_argument("--clean-interval", type=float,
                   help="wear units between cleaning reminders")
    p.add_argument("--abrasive-factor", type=float)
    p.add_argument("--high-temp", type=float,
                   help="high-temperature threshold in C")
    p.add_argument("--csv", help="write per-head CSV report here")
    p.add_argument("--reminders", help="write maintenance .ics here")
    p.add_argument("--json-report", help="write machine-readable JSON here")
    p.add_argument("--reset-head", type=int, metavar="N",
                   help="archive+zero head N in the ledger (nozzle swap)")
    args = p.parse_args(argv)

    cfg = dict(DEFAULTS)
    if args.nozzle_life:
        cfg["nozzle_life_wear_units"] = args.nozzle_life
    if args.clean_interval:
        cfg["clean_interval_wear_units"] = args.clean_interval
    if args.abrasive_factor:
        cfg["abrasive_factor"] = args.abrasive_factor
    if args.high_temp:
        cfg["high_temp_threshold_c"] = args.high_temp

    reports = []
    for path in expand_inputs(args.files):
        text = extract_gcode(path)
        reports.append(parse_gcode(text, os.path.basename(path), cfg))

    ledger = load_ledger(args.ledger, cfg)
    if args.reset_head is not None:
        if not args.ledger:
            p.error("--reset-head requires --ledger")
        reset_head(ledger, args.reset_head)
        print(f"T{args.reset_head} archived and reset in ledger.")
    added, skipped = merge_into_ledger(ledger, reports)
    if args.ledger:
        save_ledger(args.ledger, ledger)

    print(text_report(ledger, reports, cfg, added, skipped))
    if args.csv:
        with open(args.csv, "w", encoding="utf-8", newline="") as f:
            f.write(csv_report(ledger, cfg))
        print(f"CSV report: {args.csv}")
    if args.reminders:
        with open(args.reminders, "w", encoding="utf-8", newline="") as f:
            f.write(reminders_ics(ledger, cfg))
        print(f"Reminders: {args.reminders}")
    if args.json_report:
        with open(args.json_report, "w", encoding="utf-8") as f:
            json.dump({"heads": health_view(ledger, cfg),
                       "files_in_ledger": len(ledger["files"])},
                      f, indent=2, ensure_ascii=False)
        print(f"JSON report: {args.json_report}")
    if args.html:
        with open(args.html, "w", encoding="utf-8") as f:
            f.write(html_report(ledger, reports, cfg))
        print(f"\nHTML report: {args.html}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
