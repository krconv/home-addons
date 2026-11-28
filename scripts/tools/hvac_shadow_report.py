#!/usr/bin/env python3
"""A day of the hvac_controller journal as a markdown report. Stdlib only.

    python tools/hvac_shadow_report.py journal-2026-12-01.jsonl [more.jsonl ...] [--day 2026-12-01]
    ssh ha cat /share/hvac-controller/journal-2026-12-01.jsonl | python tools/hvac_shadow_report.py -

The journal is /data/hvac-controller/shadow/journal.jsonl inside the add-on, mirrored one file per
day to /share/hvac-controller/ (Samba `share` folder, or /share over the SSH add-on).

Minutes come from the per-minute "tick" lines; a journal written before those existed falls back
to the 15-minute "sample" lines, each counted for the minutes until the next one. Exit status is
1 when a dry-run journal shows a service call or a sent notice, else 0.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from typing import Iterable, Optional

CIRCUITS = ("HP", "RAD_WEST", "RAD_FIRST", "RAD_BASEMENT")
SOURCE = {"HP": "HP", "RAD_WEST": "RADIANT", "RAD_FIRST": "RADIANT", "RAD_BASEMENT": "RADIANT"}
# Nominal delivered output per running circuit, only to turn source hours into dollars. The heat
# pump's is measured (CONTEXT "Energy prices": 33-36k BTU/h on-cycle); radiant per zone is a guess.
NOMINAL_MMBTU_H = {"HP": 0.034, "RAD_WEST": 0.030, "RAD_FIRST": 0.030, "RAD_BASEMENT": 0.030}
GAP_MIN = 2.0
SAMPLE_MAX_MIN = 15.0


def load(lines: Iterable[str]) -> list[dict]:
    out = []
    for raw in lines:
        raw = raw.strip()
        if not raw:
            continue
        try:
            j = json.loads(raw)
        except ValueError:
            continue
        if isinstance(j, dict) and "t" in j and "kind" in j:
            j["_t"] = datetime.fromisoformat(j["t"])
            out.append(j)
    return sorted(out, key=lambda j: j["_t"])


def frames(journal: list[dict]) -> tuple[list[tuple[datetime, float, dict]], str]:
    """(t, minutes, tick-shaped dict) per tick, or per sample when there are no ticks."""
    ticks = [j for j in journal if j["kind"] == "tick"]
    if ticks:
        return [(j["_t"], 1.0, j) for j in ticks], "tick"
    samples = [j for j in journal if j["kind"] == "sample"]
    out = []
    for i, s in enumerate(samples):
        nxt = samples[i + 1]["_t"] if i + 1 < len(samples) else s["_t"] + timedelta(minutes=SAMPLE_MAX_MIN)
        out.append((s["_t"], min(SAMPLE_MAX_MIN, (nxt - s["_t"]) / timedelta(minutes=1)), _from_sample(s)))
    return out, "sample"


def _from_sample(s: dict) -> dict:
    erv = s.get("erv") or {}
    obs = s.get("observed") or {}
    return {
        "mode": None, "tou": s.get("tou"),
        "want": {c: [v.get("on"), v.get("setpoint"), v.get("rule")] for c, v in (s.get("circuits") or {}).items()},
        "obs": {c: [o.get("mode"), o.get("setpoint"), None] for c, o in obs.items()},
        "tier": {z: v.get("tier", "blind") for z, v in (s.get("zones") or {}).items()},
        "floor": s.get("floor_guard") or [], "presence": (s.get("presence") or {}).get("state"),
        "outlook": (s.get("outlook") or {}).get("source"),
        "erv": [erv.get("intended"), erv.get("actual"), erv.get("agreement")] if erv else None,
        "compressor": (s.get("heat_pump") or {}).get("compressor"), "burner": None,
        "boiler": (s.get("boiler") or {}).get("power"),
        "lockout": ((s.get("heat_pump") or {}).get("lockout") or {}).get("state")}


def _h(minutes: float) -> str:
    return f"{minutes:.0f} min" if minutes < 60 else f"{minutes / 60:.1f} h"


def _table(head: list[str], rows: list[list]) -> list[str]:
    out = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    return out + ["| " + " | ".join("" if v is None else str(v) for v in r) + " |" for r in rows]


def cost_table(journal: list[dict]) -> Optional[dict]:
    """$/MMBTU by band and source from the last sample that carries one."""
    for j in reversed(journal):
        t = (j.get("cost") or {}).get("usd_per_mmbtu") if j["kind"] == "sample" else None
        if t:
            return t
    return None


def baseline_on(c: str, f: dict) -> Optional[bool]:
    """Whether the circuit actually ran: the compressor for the heat pump when known, else the
    thermostat's own hvac_action."""
    if c == "HP" and f.get("compressor") is not None:
        return bool(f["compressor"])
    o = (f.get("obs") or {}).get(c)
    return None if not o or o[2] is None else o[2] == "heating"


def report(journal: list[dict], day: Optional[date] = None) -> tuple[str, bool]:
    """(markdown, whether the dry-run zero-write check passed)."""
    if day is not None:
        journal = [j for j in journal if j["_t"].date() == day]
    fr, basis = frames(journal)
    md = [f"# hvac_controller shadow report{f' for {day}' if day else ''}", ""]
    if not journal:
        return "\n".join(md + ["No journal lines."]), True
    first, last = journal[0]["_t"], journal[-1]["_t"]
    md += [f"Journal {first:%Y-%m-%d %H:%M} to {last:%Y-%m-%d %H:%M}, {len(journal)} lines; minutes from {basis} lines.", ""]

    md += ["## Liveness", ""]
    if basis == "tick":
        span = (fr[-1][0] - fr[0][0]) / timedelta(minutes=1) + 1
        gaps = [(a[0], b[0], (b[0] - a[0]) / timedelta(minutes=1)) for a, b in zip(fr, fr[1:])
                if (b[0] - a[0]) / timedelta(minutes=1) > GAP_MIN]
        md.append(f"{len(fr)} ticks over {span:.0f} min ({100 * len(fr) / span:.1f}%); {len(gaps)} gaps over {GAP_MIN:.0f} min.")
        for a, b, m in sorted(gaps, key=lambda g: -g[2])[:5]:
            md.append(f"- {a:%H:%M} to {b:%H:%M}, {m:.0f} min")
    else:
        md.append(f"No tick lines (journal predates them); {len(fr)} samples.")
    calls = [j for j in journal if j["kind"] == "call"]
    sent = [j for j in journal if j["kind"] == "notify" and j.get("sent")]
    live = [j for j in journal if j.get("dry_run") is False]
    zero_ok = bool(live) or not (calls or sent)
    if live:
        md.append(f"Live journal: {len(live)} live lines, {len(calls)} service calls, {len(sent)} notices sent.")
    else:
        verdict = "PASS" if not calls and not sent else "FAIL"
        md.append(f"Zero service calls (dry run): {verdict}, {len(calls)} calls, {len(sent)} notices sent.")
    md.append("")

    def mins(key) -> Counter:
        return _count(fr, key)

    md += ["## Mode, band and sensors", ""]
    md.append("Mode: " + ", ".join(f"{k} {_h(v)}" for k, v in mins(lambda f: f.get("mode") or "unknown").most_common()))
    md.append("TOU band: " + ", ".join(f"{k} {_h(v)}" for k, v in mins(lambda f: f.get("tou") or "unknown").most_common()))
    zones = sorted({z for _, _, f in fr for z in (f.get("tier") or {})})
    tiers = sorted({t for _, _, f in fr for t in (f.get("tier") or {}).values()})
    md += [""] + _table(["Zone", *tiers], [[z, *(_h(sum(m for _, m, f in fr if (f.get("tier") or {}).get(z) == t)) for t in tiers)]
                                           for z in zones])
    md += ["", "## Circuits: controller wants vs what the baseline did", ""]
    rows = []
    for c in CIRCUITS:
        want_on = sum(m for _, m, f in fr if (f["want"].get(c) or [None])[0])
        base_on = sum(m for _, m, f in fr if baseline_on(c, f))
        div_sp = sum(m for _, m, f in fr if _setpoint_diverges(c, f))
        div_on = sum(m for _, m, f in fr if (b := baseline_on(c, f)) is not None
                     and bool((f["want"].get(c) or [None])[0]) != b)
        rows.append([c, _h(want_on), _h(base_on), f"{div_sp:.0f}", f"{div_on:.0f}"])
    md += _table(["Circuit", "Wants on", "Baseline ran", "Setpoint differs (min)", "On/off differs (min)"], rows)
    md += ["", "Winning rule, minutes:", ""]
    rules = sorted({(f["want"].get(c) or [None, None, None])[2] or "?" for _, _, f in fr for c in CIRCUITS})
    md += _table(["Rule", *CIRCUITS], [[r, *(f"{sum(m for _, m, f in fr if ((f['want'].get(c) or [None]*3)[2] or '?') == r):.0f}"
                                            for c in CIRCUITS)] for r in rules])

    md += ["", "## Floor guard", ""]
    eps = _episodes(fr, lambda f: f.get("floor") or [])
    md += [f"- {z}: {a:%H:%M} to {b:%H:%M} ({m:.0f} min)" for z, a, b, m in eps] or ["No floor-guard minutes."]

    md += ["", "## Presence", ""]
    md.append("Minutes: " + ", ".join(f"{k} {_h(v)}" for k, v in mins(lambda f: f.get("presence") or "unknown").most_common()))
    md += [f"- {j['_t']:%H:%M} {j.get('rule')}: {j.get('why')}" for j in journal if j["kind"] == "presence"]

    md += ["", "## Forecast", ""]
    md.append("Outlook source: " + ", ".join(f"{k} {_h(v)}" for k, v in mins(lambda f: f.get("outlook") or "unknown").most_common()))
    md += [f"- {j['_t']:%H:%M} {j.get('source')}: {j.get('why')}" for j in journal if j["kind"] == "forecast"]

    md += ["", "## ERV: intended vs actual", ""]
    erv = [(m, f["erv"]) for _, m, f in fr if f.get("erv")]
    if erv:
        pairs = Counter()
        agree = Counter()
        for m, (i, a, g) in erv:
            pairs[(i, a)] += m
            agree[g] += m
        md.append("Agreement: " + ", ".join(f"{k} {_h(v)}" for k, v in agree.most_common()))
        md += [""] + _table(["Intended", "Actual", "Minutes"], [[i, a, f"{v:.0f}"] for (i, a), v in pairs.most_common()])
    else:
        md.append("No ERV intents in this journal.")

    md += ["", "## Notices", ""]
    md += [f"- {j['_t']:%H:%M} {j['key']}: {j.get('message')} (to {', '.join(j.get('to') or [])}; "
           f"{'sent' if j.get('sent') else 'journal only'})" for j in journal if j["kind"] == "notify"] or ["None."]

    md += ["", "## Cost estimate", ""]
    md += _cost(fr, cost_table(journal))
    return "\n".join(md) + "\n", zero_ok


def _setpoint_diverges(c: str, f: dict) -> bool:
    w, o = f["want"].get(c), (f.get("obs") or {}).get(c)
    return bool(w and o) and (o[0] != "heat" or o[1] != w[1])


def _count(fr, key) -> Counter:
    c = Counter()
    for _, m, f in fr:
        c[key(f)] += m
    return c


def _episodes(fr, members) -> list[tuple[str, datetime, datetime, float]]:
    open_, out = {}, []
    for t, m, f in fr:
        now = set(members(f))
        for z in now - set(open_):
            open_[z] = [t, t, 0.0]
        for z in list(open_):
            if z in now:
                open_[z][1], open_[z][2] = t, open_[z][2] + m
            else:
                out.append((z, *open_.pop(z)))
    out += [(z, *v) for z, v in open_.items()]
    return sorted(out, key=lambda e: e[1])


def _cost(fr, table: Optional[dict]) -> list[str]:
    if not table:
        return ["No cost table in the journal's samples."]
    hours = defaultdict(lambda: [0.0, 0.0])   # (source, band) -> [controller h, baseline h]
    usd = [0.0, 0.0]
    unknown = 0.0
    for _, m, f in fr:
        band = f.get("tou")
        for c in CIRCUITS:
            ran = (bool((f["want"].get(c) or [None])[0]), bool(baseline_on(c, f)))
            price = (table.get(band) or {}).get(SOURCE[c]) if band else None
            if price is None:
                unknown += m * any(ran)
                continue
            for k in (0, 1):
                if ran[k]:
                    hours[(SOURCE[c], band)][k] += m / 60
                    usd[k] += m / 60 * NOMINAL_MMBTU_H[c] * price
    rows = [[s, b, (table.get(b) or {}).get(s), f"{v[0]:.1f}", f"{v[1]:.1f}"] for (s, b), v in sorted(hours.items())]
    out = _table(["Source", "Band", "$/MMBTU", "Controller h", "Baseline h"], rows)
    out += ["", f"At nominal output (heat pump 34k BTU/h, each radiant circuit 30k, a guess): controller "
                f"${usd[0]:.2f}, baseline ${usd[1]:.2f}. Controller hours are calls it would make, not "
                f"measured runtime."]
    if unknown:
        out.append(f"{unknown:.0f} circuit-minutes had no band or rate and are left out.")
    return out


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("journal", nargs="*", default=["-"], help="journal JSONL files, or - for stdin")
    ap.add_argument("--day", type=date.fromisoformat, help="only this local day")
    a = ap.parse_args(argv)
    lines: list[str] = []
    for path in a.journal:
        if path == "-":
            lines += sys.stdin.readlines()
        else:
            with open(path) as f:
                lines += f.readlines()
    md, ok = report(load(lines), a.day)
    sys.stdout.write(md)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
