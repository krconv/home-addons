"""One tick of the controller as a pure function: Snapshot + Mem -> wants, switches, Mem, status.

The policy decides once per circuit per slot; guards run every tick on measured temperatures and
outrank it, so wrong policy numbers cost money but cannot leave a zone cold. The forecast and
presence only choose the band and how early to chase it; a band can't go under 65 and the guards
read measured rooms, so neither can take a zone below the floor.

An ordinary absence keeps the comfort schedule. Three things lower the low: a trip (the away band
all day), an empty house during On-peak, and a mild On-peak with someone home (coast from the
pre-peak charge).
"""
from __future__ import annotations

import copy
from dataclasses import asdict, dataclass, replace
from datetime import datetime, time, timedelta
from typing import Mapping, Optional

from . import cost, equipment, erv, forecast, notify, presence
from .erv import ErvIntent
from .forecast import Forecast
from .site import Site, tuned
from .types import (CIRCUITS, HP_COMFORT, RADIANT, SERVES, Band, Blind, Circuit, Mem, Outlook, Policy, Presence, Reading,
                    Rule, Snapshot, Step, Switch, TouBand, Want)

Wants = Mapping[Circuit, Want]


@dataclass(frozen=True)
class Context:
    """This tick's read of the people, the air and the weather ahead."""
    presence: Presence
    evidence: dict
    outlook: Outlook
    low_f: Optional[float]     # coldest of now and the outlook hours within anticipation.low_window_h
    extra_h: float             # added to every recovery lead
    erv: ErvIntent
    now: datetime
    tou: Optional[TouBand]
    trip: Optional[str]          # since when a trip holds the away band
    back: Optional[str]          # why a return is under way
    peak_low_f: Optional[float]  # coldest of now and the outlook through the end of today's On-peak
    coast: bool                  # peak_low_f is over the policy's coast_above_f


def context(snap: Snapshot, mem: Mem, site: Site, fc: Optional[Forecast], events: list,
            policy: Policy = Policy()) -> Context:
    now, a = snap.now, site.anticipation
    if snap.outdoor_f is not None:
        mem.outdoor[forecast.hour_key(now)] = snap.outdoor_f
    cut = forecast.hour_key(now - timedelta(hours=26))
    mem.outdoor = {k: v for k, v in mem.outdoor.items() if k >= cut}
    p, mem_p, evidence = presence.decide(snap.presence, now, mem.presence, site.occupancy)
    p = before_peak(p, snap, site)
    if mem_p["rule"] != mem.presence.get("rule"):
        events.append({"t": now.isoformat(timespec="seconds"), "kind": "presence", "away": p.away, "rule": p.rule,
                       "why": p.why, "evidence": evidence})
    mem.presence = mem_p
    air, mem_erv = erv.decide(snap.erv, snap.presence.co2_ppm, snap.tou, p, mem.erv)
    key = [air.mode, air.rule, air.agreement]
    if key != mem.erv.get("key"):
        events.append({"t": now.isoformat(timespec="seconds"), "kind": "erv", **air.status()})
    mem.erv = {**mem_erv, "key": key}
    out = forecast.outlook(fc, now, mem.outdoor)
    if out.source != mem.outlook:
        events.append({"t": now.isoformat(timespec="seconds"), "kind": "forecast", "source": out.source,
                       "why": out.why})
    mem.outlook = out.source
    temps = [h.temp_f for h in out.hours if h.temp_f is not None and h.t <= now + timedelta(hours=a.low_window_h)]
    temps += [snap.outdoor_f] if snap.outdoor_f is not None else []   # a warm-biased forecast can't hide the cold now
    low = min(temps) if temps else None
    extra = round(0.0 if low is None else min(a.lead_max_h, max(0.0, (a.cold_ref_f - low) * a.lead_per_f)), 2)
    peak_end = datetime.combine(now.date(), time(site.tariff.peak_end_h))
    temps = [h.temp_f for h in out.hours if h.temp_f is not None and now - timedelta(hours=1) < h.t <= peak_end]
    temps += [snap.outdoor_f] if snap.outdoor_f is not None else []
    peak_low = min(temps) if temps else None
    back, tess = presence.returning(snap.presence, now, mem.trip.get("tess"), site.occupancy)
    since, mem_t, why = presence.trip(p, back, now, mem.trip, on_peak(now, now, snap.tou, site),
                                      policy.trip_recover_h + extra, site.occupancy,
                                      (site.limits.trip_decide, site.comfort.day_start), site.comfort.day_end)
    mem.trip = {**mem_t, "tess": tess}
    if why:
        events.append({"t": now.isoformat(timespec="seconds"), "kind": "presence", "away": p.away,
                       "rule": presence.TRIP if since else presence.TRIP_END, "why": why})
    return Context(p, evidence, out, low, extra, air, now, snap.tou, since, back, peak_low,
                   peak_low is not None and peak_low > policy.coast_above_f)


def on_peak(t: datetime, now: datetime, tou: Optional[TouBand], site: Site) -> bool:
    """The sensor says now; the schedule (with today's holiday) says later."""
    if t == now and tou is not None:
        return tou == "On-peak"
    return cost.band_ahead(t, now, tou, site.tariff) == "On-peak"


def before_peak(p: Presence, snap: Snapshot, site: Site) -> Presence:
    """A return inside On-peak is a return at that peak's start: a trip recovers at the cheaper
    rate and the house coasts through the peak, as on a day at home."""
    ret = p.return_at
    if ret is None or cost.band_ahead(ret, snap.now, snap.tou, site.tariff) != "On-peak":
        return p
    start = ret.replace(hour=site.tariff.peak_start_h, minute=0, second=0, microsecond=0)
    return replace(p, return_at=start, why=f"{p.why}; comfort from {start:%H:%M}, before On-peak")


def leads(policy: Policy, extra_h: float) -> Policy:
    """A colder night starts recovery earlier; never later than the policy's own lead."""
    return replace(policy, recover_h=policy.recover_h + extra_h)


def step(snap: Snapshot, mem: Mem, site: Site, live_allowed: bool = False, policy: Policy = Policy(),
         fc: Optional[Forecast] = None, push: bool = False) -> Step:
    """`live_allowed` is the add-on's dry_run option inverted: the hard gate. The mode helper
    chooses within it each tick, so Live with the gate shut runs exactly as Dry run. `push` (the
    notify option) sends notices to phones, only on ticks that write by rules."""
    mem = Mem.from_json(copy.deepcopy(mem.to_json()))
    site, settings = tuned(site, snap.settings)
    blocked, events = equipment.blocked(snap, mem, site)
    ctx = context(snap, mem, site, fc, events, policy)
    policy = leads(policy, ctx.extra_h)
    live = snap.mode == "live" and live_allowed
    if snap.mode == "off" or (mem.live and not live):
        # Only a controller that was writing has setpoints of its own to take back. Off hands back
        # and stays out; leaving Live for Dry run hands back once, and the next tick runs dry.
        hand_back = live_allowed and mem.live
        why = "mode Off" if snap.mode == "off" else "left Live"
        want = {c: Want(False, Rule.KILL, f"{why}: every thermostat to its hold") for c in CIRCUITS}
        switches = tuple(Switch(c, False) for c in CIRCUITS if snap.tstats[c].available) if hand_back else ()
        mem.latch, mem.intent, mem.live = {}, {}, False
        notices = notify.update(notify.conditions(snap, mem, site), snap.now, mem)
        return Step(want, switches, mem, status(snap, want, mem, site, not hand_back, policy,
                                                "off" if snap.mode == "off" else "hand-back", blocked, ctx,
                                                live_allowed, settings), events=tuple(events), notices=notices, live=hand_back)
    dry_run = not live
    mem.live = live
    slot = slot_key(snap.now, site)
    if any(mem.latch.get(c, {}).get("slot") != slot for c in CIRCUITS):
        latched = {c: (mem.latch.get(c, {}).get("on", False), mem.latch.get(c, {}).get("slots_on", 0))
                   for c in CIRCUITS}
        fresh = wants(policy, snap, latched, blocked, site, ctx)
        mem.latch = {c: {"on": w.on, "rule": w.rule.value, "why": w.why, "slot": slot,
                         "slots_on": latched[c][1] + 1 if w.on and latched[c][0] else int(w.on)}
                     for c, w in fresh.items()}
    policy_wants = {c: Want(l["on"], Rule(l["rule"]), l["why"]) for c, l in mem.latch.items()}
    hi = max(band_at(snap.now, site, ctx).hi, band_at(snap.now + timedelta(hours=policy.recover_h), site, ctx).hi)
    want = guards(policy_wants, snap, mem, blocked, site, hi)
    events += overrides(want, snap, mem, site, dry_run)
    switches = reconcile(want, snap, mem, site, dry_run)
    ch = equipment.ch_setpoint(snap, mem, site, dry_run)
    notices = notify.update(notify.conditions(snap, mem, site), snap.now, mem, live and push)
    return Step(want, switches, mem, status(snap, want, mem, site, dry_run, policy, "rules", blocked, ctx,
                                                    live_allowed, settings), ch, tuple(events), notices, live, live and push)


def regime(t: datetime, site: Site, ctx: Optional[Context] = None) -> tuple[Band, Optional[Rule], str]:
    """The band at t, and the rule and reason when something other than the comfort schedule set
    it. This tick's presence, trip and coast decisions are assumed to hold at t."""
    c, away = site.comfort, site.occupancy.away
    comfort = Band(c.day_lo if c.day_start <= t.time() < c.day_end else c.night_lo, c.day_hi)
    if ctx is None:
        return comfort, None, "comfort schedule"
    if ctx.trip:
        return away, Rule.TRIP, f"trip since {datetime.fromisoformat(ctx.trip):%a %H:%M}: away band"
    if on_peak(t, ctx.now, ctx.tou, site):
        if ctx.presence.away:
            return Band(min(away.lo, comfort.lo), comfort.hi), Rule.AWAY_PEAK, "empty house On-peak: floor only"
        if ctx.coast:
            return (Band(min(c.coast_lo, comfort.lo), comfort.hi), Rule.PEAK_COAST,
                    f"On-peak low {ctx.peak_low_f:.0f} F: coast from the pre-peak charge")
    return comfort, None, "comfort schedule"


def band_at(t: datetime, site: Site, ctx: Optional[Context] = None) -> Band:
    return regime(t, site, ctx)[0]


def slot_key(t: datetime, site: Site) -> str:
    m = site.limits.slot_min
    return t.replace(minute=t.minute - t.minute % m, second=0, microsecond=0).isoformat(timespec="minutes")


def wants(policy: Policy, snap: Snapshot, latch: Mapping[Circuit, tuple[bool, int]],
          blocked: Mapping[Circuit, str], site: Site, ctx: Context) -> dict[Circuit, Want]:
    """The control law for this slot. Zones without a Reading are skipped; the guards own them.
    The heat pump carries the zones it serves; their radiant only backs it up while it is unusable.
    The basement has no heat pump, so its radiant holds the basement setpoint."""
    lim, now = site.limits, snap.now
    usable = {c: c not in blocked for c in CIRCUITS}
    temps = {z: t.value for z, t in snap.temps.items() if isinstance(t, Reading)}
    band, held, why = regime(now, site, ctx)
    # On-peak holds look no further than now: nothing warms up at the peak rate for later.
    peak_hold = held in (Rule.AWAY_PEAK, Rule.PEAK_COAST)

    def lo_ahead(h: float) -> float:
        return band.lo if peak_hold else max(band.lo, band_at(now + timedelta(hours=h), site, ctx).lo)

    peak_start = datetime.combine(now.date(), site.comfort.peak_start)
    # Mid-peak only happens on non-holiday weekdays before On-peak, so the sensor alone says "soon".
    soon_peak = snap.tou == "Mid-peak" and now >= peak_start - timedelta(hours=policy.preheat_h) and not ctx.trip
    hp_down = blocked.get("HP")
    hp_target = (band_at(peak_start, site, ctx).hi - lim.margin_f if soon_peak
                 else lo_ahead(policy.recover_h) + lim.margin_f)

    hp = _hp(policy, temps, hp_target, soon_peak, hp_down, latch["HP"], lim.min_run_slots, peak_hold)
    if held and hp.rule is Rule.SATISFIED:
        hp = Want(False, held, f"{why}; {hp.why}")
    out: dict[Circuit, Want] = {"HP": hp}

    # The coast spends a heat-pump pre-peak charge; radiant backing up a downed heat pump had none.
    backup = (band_at(now, site, replace(ctx, coast=False)).lo if held is Rule.PEAK_COAST
              else lo_ahead(policy.recover_h)) + lim.margin_f
    targets = {c: backup for c in RADIANT if hp_down and set(SERVES[c]) & set(SERVES["HP"])}
    targets["RAD_BASEMENT"] = site.comfort.basement_f + lim.margin_f
    on_rule = {"RAD_WEST": Rule.BACKUP, "RAD_FIRST": Rule.BACKUP, "RAD_BASEMENT": Rule.CALL}
    short: dict[Circuit, tuple[float, str]] = {}
    for c in targets:
        gaps = [(targets[c] - temps[z], z) for z in SERVES[c] if z in temps]
        if gaps:
            short[c] = max(gaps)

    def keeps_running(c: Circuit) -> bool:
        on, n = latch[c]
        return on and usable[c] and c in short and (n < lim.min_run_slots or short[c][0] > -lim.radiant_swing_f)

    running = [c for c in RADIANT if keeps_running(c)]
    needy = sorted((c for c in RADIANT if usable[c] and c in short and short[c][0] > 0),
                   key=lambda c: -short[c][0])
    chosen = running[0] if running else (needy[0] if needy else None)
    for c in RADIANT:
        gap, z = short.get(c, (None, ""))
        if not usable[c]:
            out[c] = Want(False, Rule.UNUSABLE, blocked[c])
        elif c not in targets:
            out[c] = Want(False, Rule.HP_CARRIES, "the heat pump carries these zones; radiant is backup")
        elif gap is None:
            out[c] = Want(False, Rule.SATISFIED, "no zone reading")
        elif c == chosen and c in running and gap <= 0:
            rule = Rule.MIN_RUN if latch[c][1] < lim.min_run_slots else Rule.SWING
            out[c] = Want(True, rule, f"{z} {targets[c] - gap:.1f} toward {targets[c] + lim.radiant_swing_f:.1f}")
        elif c == chosen:
            out[c] = Want(True, on_rule[c], f"{z} {targets[c] - gap:.1f} under {targets[c]:.1f}")
        elif gap > 0:
            out[c] = Want(False, Rule.ONE_AT_A_TIME, f"{z} {targets[c] - gap:.1f} under {targets[c]:.1f}, waits for {chosen}")
        else:
            out[c] = Want(False, Rule.SATISFIED, f"{z} at or over {targets[c]:.1f}")
    return out


def _hp(policy: Policy, temps: Mapping[str, float], target: float, soon_peak: bool, blocked: str | None,
        latch: tuple[bool, int], min_run: int, peak_hold: bool = False) -> Want:
    """Under an On-peak hold a run carried over from the pre-peak charge stops at the swing top
    instead of finishing its minimum run."""
    if blocked and blocked.startswith("heat pump locked out"):
        # Only a running compressor clears a lockout, and the East hold (64) is too low to call by
        # itself, so the controller keeps calling; a locked compressor draws nothing.
        return Want(True, Rule.UNUSABLE, f"{blocked}: calling so a recovery shows; radiant backs it up")
    if blocked:
        return Want(False, Rule.UNUSABLE, f"{blocked}: radiant backs it up")
    zs = {z: temps[z] for z in HP_COMFORT if z in temps}
    if not zs:
        return Want(False, Rule.SATISFIED, "no zone reading")
    z = min(zs, key=zs.get)
    if zs[z] < target:
        return Want(True, Rule.PREHEAT if soon_peak else Rule.CALL, f"{z} {zs[z]:.1f} under {target:.1f}")
    was_on, n = latch
    if was_on and n < min_run and not (peak_hold and zs[z] >= target + policy.hp_swing_f):
        return Want(True, Rule.MIN_RUN, f"run {n} of {min_run} slots")
    if was_on and zs[z] < target + policy.hp_swing_f:
        return Want(True, Rule.SWING, f"{z} {zs[z]:.1f} toward {target + policy.hp_swing_f:.1f}")
    return Want(False, Rule.SATISFIED, f"{z} {zs[z]:.1f} at or over {target:.1f}")


def guards(want: Wants, snap: Snapshot, mem: Mem, blocked: Mapping[Circuit, str], site: Site,
           band_hi: float) -> dict[Circuit, Want]:
    """Strongest first: blind (leave it to the thermostat), floor (coldest room near the floor calls the
    heat pump, or the radiant of a zone it doesn't serve; radiant joins the heat pump per
    `floor_backup`), unusable mid-slot, hi stop at the higher of the band's hi now and at the end
    of the recovery lead."""
    lim = site.limits
    engage, release = site.floor_f + lim.floor_lead_f, site.floor_f + lim.floor_lead_f + lim.floor_release_f
    floor = set(mem.floor)
    for z, t in snap.temps.items():
        if isinstance(t, Blind) or t.coldest >= release:
            floor.discard(z)
        elif t.coldest <= engage:
            floor.add(z)
    mem.floor = sorted(floor)
    mem.backup = floor_backup(snap, floor, mem.backup, "HP" in blocked, engage, lim.backup_after_min,
                              lim.backup_gain_f)
    hi = band_hi + lim.hi_stop_f
    out = dict(want)
    for c in CIRCUITS:
        temps = {z: snap.temps[z] for z in SERVES[c]}
        readings = {z: t for z, t in temps.items() if isinstance(t, Reading)}
        cold = [z for z in temps if z in floor and (c == "HP" or z not in mem.backup or mem.backup[z]["on"])]
        hot = [z for z, t in readings.items() if t.value >= hi]
        if not readings:
            out[c] = Want(False, Rule.BLIND, f"{'/'.join(temps)} blind: thermostat hold keeps the floor")
        elif cold and c not in blocked:
            out[c] = Want(True, Rule.FLOOR, f"{cold[0]} coldest room {readings[cold[0]].coldest:.1f}")
        elif c in blocked and out[c].on and out[c].rule is not Rule.UNUSABLE:   # a lockout probe stays
            out[c] = Want(False, Rule.UNUSABLE, blocked[c])
        elif hot and out[c].on:
            out[c] = Want(False, Rule.HI_STOP, f"{hot[0]} {readings[hot[0]].value:.1f} at or over {hi:.1f}")
    return out


def floor_backup(snap: Snapshot, floor: set, prev: dict, hp_blocked: bool, engage: float,
                 after_min: float, gain_f: float) -> dict:
    """Heat-pump zones in the floor guard. Radiant backs the heat pump up in one once the heat
    pump is unusable, or when, with the compressor running and the coldest room still at the
    engage point, `after_min` into the episode finds that room no higher than `gain_f` off its
    low, or twice `after_min` finds it there at all. It stays on until the zone releases. A
    compressor seen off isn't the heat pump failing to keep up: the lockout check owns that."""
    now, out = snap.now, {}
    for z in sorted(floor & set(SERVES["HP"])):
        cold = snap.temps[z].coldest
        b = prev.get(z) or {"since": now.isoformat(timespec="seconds"), "on": False}
        low = min(b.get("low", cold), cold)
        held = now - datetime.fromisoformat(b["since"])
        running = snap.hp.compressor is not False and cold <= engage
        stuck = running and (held >= timedelta(minutes=2 * after_min)
                             or (held >= timedelta(minutes=after_min) and cold < low + gain_f))
        out[z] = {"since": b["since"], "on": b["on"] or hp_blocked or stuck, "low": low}
    return out


def reconcile(want: Wants, snap: Snapshot, mem: Mem, site: Site, dry_run: bool) -> tuple[Switch, ...]:
    """Dry run: one intent each time a circuit's (on, rule) changes. Live: a Switch where the
    thermostat doesn't show the wanted setpoint, not before it could have polled the last one,
    and at most max_sends_per_hour per thermostat unless the floor guard asks."""
    lim, now, out = site.limits, snap.now, []
    for c in CIRCUITS:
        w = want[c]
        cur = {"on": w.on, "rule": w.rule.value}
        if dry_run:
            if mem.intent.get(c) != cur:
                out.append(Switch(c, w.on))
            mem.intent[c] = cur
            continue
        t = snap.tstats[c]
        if not t.available or c in mem.override or (t.mode == "heat" and t.setpoint == site.thermostats[c].setpoint(w.on)):
            continue
        sent = [s for s in mem.sent.get(c, []) if now - datetime.fromisoformat(s) < timedelta(hours=1)]
        recent = sent and now - datetime.fromisoformat(sent[-1]) < timedelta(minutes=lim.confirm_min)
        capped = len(sent) >= lim.max_sends_per_hour and w.rule is not Rule.FLOOR
        if not recent and not capped:
            out.append(Switch(c, w.on))
            sent.append(now.isoformat(timespec="seconds"))
        mem.sent[c] = sent
        mem.intent[c] = cur
    return tuple(out)


def overrides(want: Wants, snap: Snapshot, mem: Mem, site: Site, dry_run: bool) -> list[dict]:
    """Live: once a thermostat has shown our wanted setpoint, a mode or setpoint outside both of
    ours is a person's override; reconcile leaves that circuit alone until it shows one of ours
    again or override_clear passes. Dry run can't tell its own writes from the live baseline's, so
    it records only values no known writer uses."""
    now, out = snap.now, []
    for c in CIRCUITS:
        t, spec = snap.tstats[c], site.thermostats[c]
        if not t.available or (t.mode == "heat" and t.setpoint is None):
            continue  # unknown, e.g. attributes dropped across an HA restart
        seen = {"mode": t.mode, "setpoint": t.setpoint}
        ours = t.mode == "heat" and t.setpoint in (spec.hold_f, spec.call_f)
        if dry_run:
            known = ours or (t.mode == "heat" and t.setpoint in site.baseline_setpoints) or (
                t.mode == "off" and c in site.baseline_off)
            if not known and mem.foreign.get(c) != seen:
                out.append(_event(now, "foreign", c, f"{spec.entity} {t.mode} {t.setpoint}: no known writer"))
                mem.foreign[c] = seen
            elif known and c in mem.foreign:
                del mem.foreign[c]
            continue
        o = mem.override.get(c)
        if o and (ours or datetime.fromisoformat(o["since"]) < _last(site.limits.override_clear, now)):
            del mem.override[c]
            mem.confirmed = [x for x in mem.confirmed if x != c]
            out.append(_event(now, "override", c, "ended: back to ours" if ours else "ended: daily clear"))
        elif o or (not ours and c not in mem.confirmed):
            continue
        elif not ours:
            mem.override[c] = {"since": now.isoformat(timespec="seconds"), **seen}
            mem.confirmed = [x for x in mem.confirmed if x != c]
            out.append(_event(now, "override", c, f"{spec.entity} {t.mode} {t.setpoint}: hands off"))
        elif t.setpoint == spec.setpoint(want[c].on) and c not in mem.confirmed:
            mem.confirmed = sorted({*mem.confirmed, c})
    return out


def _last(t, now: datetime) -> datetime:
    at = datetime.combine(now.date(), t)
    return at if at <= now else at - timedelta(days=1)


def _event(now: datetime, kind: str, circuit: str, what: str) -> dict:
    return {"t": now.isoformat(timespec="seconds"), "kind": kind, "circuit": circuit, "what": what}


def status(snap: Snapshot, want: Wants, mem: Mem, site: Site, dry_run: bool, policy: Policy, mode: str,
           blocked: Mapping[Circuit, str], ctx: Context, live_allowed: bool = False,
           settings: Optional[dict] = None) -> tuple[str, dict]:
    (band, held, why), who, occ = regime(snap.now, site, ctx), ctx.presence, site.occupancy
    zones = {z: ({"temp": round(t.value, 1), "coldest": round(t.coldest, 1), "coldest_room": t.coldest_room,
                  "tier": t.tier.value}
                 if isinstance(t, Reading) else {"blind": t.reason}) for z, t in snap.temps.items()}
    circuits = {c: {"on": w.on, "setpoint": site.thermostats[c].setpoint(w.on), "rule": w.rule.value, "why": w.why}
                | ({"override": mem.override[c]} if c in mem.override else {})
                | ({"foreign": mem.foreign[c]} if c in mem.foreign else {})
                for c, w in want.items()}
    p, econ, b = snap.prices, site.economics, snap.boiler
    if mode == "rules" and dry_run:
        mode = "rules (dry, live not allowed)" if snap.mode == "live" else "rules (dry)"
    return mode, {
        "control": {"mode": snap.mode, "live_allowed": live_allowed, "writing": not dry_run},
        "settings": settings or {},
        "band": {"lo": band.lo, "hi": band.hi, "rule": held.value if held else "comfort", "why": why}, "tou": snap.tou, "zones": zones, "circuits": circuits,
        "unusable": dict(blocked),
        "cost": {"usd_per_mmbtu": cost.table(p, econ), "cop": econ.cop, "boiler_eff": econ.boiler_eff,
                 "propane_gal": p.propane_gal,
                 "propane_source": f"default: {site.propane_price} missing" if p.propane_default else site.propane_price,
                 "missing_rates": sorted(set(site.rates) - set(p.kwh))},
        "boiler": {"power": {True: "on", False: "off", None: "unavailable"}[b.power], "burner": b.burner,
                   "ch_f": b.ch_f, "ch_plan_f": site.boiler.ch_f, "ch_reasserted": mem.ch_at,
                   "on_plan": None if b.ch_f is None else abs(b.ch_f - site.boiler.ch_f) <= site.boiler.tolerance_f},
        "heat_pump": {"compressor": snap.hp.compressor, "power_w": snap.hp.power_w,
                      "lockout": mem.lockout or {"state": "normal"}},
        "floor_guard": list(mem.floor), "radiant_backup": dict(mem.backup), "policy": asdict(policy), "outdoor": snap.outdoor_f,
        "erv": ctx.erv.status(),
        "notify": {k: {"since": e["since"], "sent": e["sent"]}
                   | ({"title": e.get("title"), "message": e.get("message"), "pushed": bool(e.get("pushed"))}
                      if e["sent"] else {})
                   for k, e in mem.notify.items()},
        "presence": {"state": "away" if who.away else "home", "rule": who.rule, "why": who.why,
                     "away_since": mem.presence.get("away_since"),
                     "return_at": who.return_at.isoformat(timespec="minutes") if who.return_at else None,
                     "away_band": {"lo": occ.away.lo, "hi": occ.away.hi, "default": occ.away_default},
                     "trip": {"on": ctx.trip is not None, "since": ctx.trip, "decided": mem.trip.get("decided"),
                              "returning": ctx.back},
                     **ctx.evidence},
        "outlook": {"source": ctx.outlook.source, "why": ctx.outlook.why, "low_f": ctx.low_f,
                    "lead_extra_h": ctx.extra_h, "peak_low_f": ctx.peak_low_f, "coast": ctx.coast,
                    "hours": cost.hourly(p, econ, ctx.outlook, snap.now, snap.tou, site.tariff)}}
