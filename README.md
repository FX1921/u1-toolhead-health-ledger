# U1 Toolhead Health Ledger

**Which of your four nozzles dies first?** On a toolchanger, every head
ages at its own rate — different materials, different temperatures,
different duty cycles. Purge and cost tools tell you what one print
cost. This tool keeps the other ledger: cumulative wear per toolhead,
across every G-code file you slice, turned into a health score and a
maintenance plan for each of the U1's four heads.

In the included sample, T2 extruded the *least* filament of the three
main heads (5 g vs 15 g) yet accumulated **3.8× the wear of T0** —
because it ran abrasive PLA-CF at 265 °C. That is the failure mode
single-print cost reports cannot see, and the one that ruins a print
at hour six.

## What it does

- Parses `.gcode` and `.3mf` (extracts the plate G-code) with zero
  dependencies — Python 3.9+ standard library only.
- Per toolhead (T0–T3): pickups, filament metres/grams, abrasive grams,
  minutes at ≥260 °C, active time, retractions, peak setpoint, and a
  material breakdown read from slicer `filament_type` comments.
- **Cumulative ledger**: feed it every slice you print; a JSON ledger
  accumulates across runs and de-duplicates files by SHA-256, so
  re-running a folder never double-counts.
- **Wear model, public and adjustable**: 1 g plain filament = 1 wear
  unit; abrasive filament (CF/GF/glow/wood/metal) ×6; extrusion at
  ≥260 °C ×1.8; nozzle life 3000 units; cleaning reminder every
  500 units. Health % = remaining life; the report names the head to
  service first and the action (clean / inspect / replace).
- Warnings: >300 °C setpoints, abrasive-at-high-temperature,
  excessive tool changes, missing M73 time estimates, very hot beds.
- Outputs a terminal report and a self-contained dark-theme HTML
  report (no external assets) you can keep or share.
- **Forecast**: estimated prints remaining until cleaning / nozzle
  replacement per head, from your mean wear per file.
- **Exports**: per-head CSV, machine-readable JSON, and maintenance
  reminders as an importable `.ics` calendar.
- **Nozzle-swap reset**: `--reset-head N` archives a head's history
  in the ledger and zeroes it when you fit a fresh nozzle.
- Batch input: pass files or whole directories (recursive
  `.gcode`/`.3mf`); firmware retract G10/G11 and Orca/Prusa/Cura-style
  material comments are understood.

## Why U1 specifically

Single-nozzle printers have one wear curve. The U1 has four
independent ones, and they diverge fast when one head becomes the
"CF head" or the "hot head". Per-head accounting only makes sense on
a toolchanger — this is built for that structure, not ported from a
single-extruder tool.

## Demo (no printer needed)

```bash
python3 health_ledger.py sample.gcode --html sample-report.html
python3 health_ledger.py ~/slices/ --ledger ledger.json --html report.html --csv heads.csv --reminders maintenance.ics
python3 -m unittest discover -s tests   # 26 tests
```

Sample output (abridged):

```
T0  99.5%  wear 15   5.0 m / 15 g  PLA
T1  99.6%  wear 11   3.5 m / 11 g  PETG
T2  98.1%  wear 56   1.7 m /  5 g  PLA-CF   <- first to service
T3 100.0%  wear  1   0.3 m /  1 g  TPU
```

## Honesty box

Working prototype, verified against the included synthetic sample and
26 unit tests. I do not own a U1 yet, so it has not been validated on
real hardware — it is built on standard G-code conventions
(T0–T3 tool selection, M104/M109, M73, M82/M83, G92) as used by
Klipper/Moonraker-class firmware and common slicers. The wear model
is an engineering estimate with public, adjustable parameters — not a
measurement of your actual nozzle. Health percentages and the
prints-remaining forecasts are heuristic estimates derived from that
model and your mean wear per file, not measured nozzle condition;
treat them as maintenance reminders, not guarantees. Material detection relies on
slicer comments; without them PLA density is assumed and labelled as
such. It is read-only: it never connects to a printer and never
modifies G-code.

## License

MIT. Original work.
