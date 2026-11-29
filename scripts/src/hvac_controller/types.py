"""The house as the controller sees it. Plain data: no clock, no I/O, no entity ids."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Literal, Mapping, Optional, Union

FLOOR_F = 64.0

# A zone is a set of rooms that must stay comfortable; a circuit is one thing the app can switch,
# through exactly one thermostat. They differ: the heat pump warms three zones, and the West
# thermostat's valve feeds both wing floors.
Zone = Literal["EAST", "WEST", "FIRST", "BASEMENT"]
ZONES: tuple[Zone, ...] = ("EAST", "WEST", "FIRST", "BASEMENT")

Circuit = Literal["HP", "RAD_WEST", "RAD_FIRST", "RAD_BASEMENT"]
CIRCUITS: tuple[Circuit, ...] = ("HP", "RAD_WEST", "RAD_FIRST", "RAD_BASEMENT")
RADIANT: tuple[Circuit, ...] = ("RAD_WEST", "RAD_FIRST", "RAD_BASEMENT")

SERVES: Mapping[Circuit, tuple[Zone, ...]] = {
    "HP": ("EAST", "WEST", "FIRST"),
    "RAD_WEST": ("EAST", "WEST"),
    "RAD_FIRST": ("FIRST",),
    "RAD_BASEMENT": ("BASEMENT",),
}
# The zones the heat pump's comfort call follows. Its air barely reaches the West wing's north
# bedroom (an hour's run on 11-29 left it at 66.9 with East at 70.4), so chasing it overheats the
# rest; only the floor guard calls the heat pump for WEST.
HP_COMFORT: tuple[Zone, ...] = ("EAST", "FIRST")

TouBand = Literal["Off-peak", "Mid-peak", "On-peak"]

# What the mode helper asks for. "live" writes only when the add-on's dry_run option permits it.
Mode = Literal["off", "dry", "live"]


class Tier(str, Enum):
    ROOM = "room"              # eye-level templates and/or a settled Airthings
    THERMOSTAT = "thermostat"  # the thermostat's own reading, offset-corrected


@dataclass(frozen=True)
class Reading:
    """A zone's eye-level temperature. `value` steers comfort; `coldest` is the coldest credible
    room and is what the floor guard watches."""
    value: float
    coldest: float
    tier: Tier
    rooms: tuple[str, ...]
    coldest_room: Optional[str] = None   # which room `coldest` is, on the room tier


@dataclass(frozen=True)
class Blind:
    """No trustworthy temperature. The only handling is to leave the zone to its thermostat's hold."""
    reason: str


ZoneTemp = Union[Reading, Blind]


@dataclass(frozen=True)
class TstatObs:
    available: bool
    mode: Optional[str] = None
    setpoint: Optional[int] = None
    reading: Optional[float] = None
    action: Optional[str] = None


@dataclass(frozen=True)
class HeatPumpObs:
    """Fresh compressor evidence; None where the reading is missing or stale."""
    compressor: Optional[bool]
    power_w: Optional[float]


@dataclass(frozen=True)
class BoilerObs:
    power: Optional[bool]     # switch.boiler_power, observed only; None when unavailable
    ch_f: Optional[float]     # CH setpoint readback, None unless fresh
    burner: Optional[bool] = None   # flame proven (CH or DHW); None when unavailable


@dataclass(frozen=True)
class ErvObs:
    """The ERV as automation.erv_control leaves it, and the air facts its rules read."""
    mode: Optional[str] = None             # select.attic_erv_mode
    automation: Optional[bool] = None      # automation.erv_control on; off during the owner's CO2 tests
    radon_high: Optional[bool] = None      # binary_sensor.safety_high_radon_active
    exhaust_out_f: Optional[float] = None  # exhaust air leaving the core, fresh only: the frost probe


@dataclass(frozen=True)
class Prices:
    """Electric rates by band (a band is absent when its helper is missing) and propane $/gal."""
    kwh: Mapping[TouBand, float]
    propane_gal: float
    propane_default: bool     # the propane helper is missing: propane_gal is the configured default


@dataclass(frozen=True)
class PresenceObs:
    """Occupancy evidence. A person is "home", "not_home" (any zone that isn't home), or None when
    unknown or unavailable. CO2 is None unless fresh."""
    persons: Mapping[str, Optional[str]]
    co2_ppm: Optional[float] = None
    co2_room: Optional[str] = None
    erv_mode: Optional[str] = None
    return_at: Optional[datetime] = None   # an explicit return time, when one is set and ahead
    tess_eta: Optional[datetime] = None    # the car's navigation ETA, wherever it is going
    tess_km: Optional[float] = None        # the car's distance from home
    nearest_km: Optional[float] = None     # the nearest person's distance from home
    nearest_dir: Optional[str] = None      # ... and their direction of travel: "towards", "away_from", ...


@dataclass(frozen=True)
class Presence:
    """Who the band is for. Away only when every person is credibly away long enough and nothing
    contradicts it; `return_at` is when a trip's recovery aims to be done."""
    away: bool
    rule: str
    why: str
    return_at: Optional[datetime] = None


@dataclass(frozen=True)
class HourAhead:
    t: datetime              # local, on the hour
    temp_f: Optional[float]
    sun_wm2: float           # shortwave, mean over the hour ending at t


@dataclass(frozen=True)
class Outlook:
    """The next 24 hours of weather as the policy sees them: Open-Meteo when fresh, otherwise the
    last 24 hours of outdoor temperature repeated with no sun."""
    source: Literal["forecast", "no_forecast"]
    why: str
    hours: tuple[HourAhead, ...]


@dataclass(frozen=True)
class Snapshot:
    """Everything one decision needs, already validated by sense.read."""
    now: datetime
    mode: Mode
    temps: Mapping[Zone, ZoneTemp]
    tstats: Mapping[Circuit, TstatObs]
    tou: Optional[TouBand]
    hp: HeatPumpObs
    boiler: BoilerObs
    prices: Prices
    outdoor_f: Optional[float] = None
    presence: PresenceObs = field(default_factory=lambda: PresenceObs({}))
    erv: ErvObs = field(default_factory=ErvObs)
    settings: Mapping[str, float] = field(default_factory=dict)   # helper settings, finite numbers only


@dataclass(frozen=True)
class Band:
    lo: float
    hi: float

    def __post_init__(self) -> None:
        if self.lo < FLOOR_F + 1.0:
            raise ValueError(f"band lo {self.lo} is under {FLOOR_F + 1.0}")
        if self.hi < self.lo + 1.0:
            raise ValueError(f"band {self.lo}..{self.hi} is narrower than 1 deg F")


@dataclass(frozen=True)
class Policy:
    """The numbers of the control law. The defaults are RULES mode."""
    preheat_h: float = 1.0           # heat-pump zones ride at band hi this long before On-peak
    recover_h: float = 1.5           # the heat pump (or radiant backing it up) starts toward a band step-up this early
    hp_swing_f: float = 1.0          # once on, the heat pump runs to target + swing
    coast_above_f: float = 15.0      # with someone home, On-peak coasts from the pre-peak charge above this outdoor low
    trip_recover_h: float = 3.0      # a trip's recovery starts this long (plus the cold-night extra) before the return


class Rule(str, Enum):
    """Stable names of the rule that won a circuit's decision; the journal and status carry them."""
    CALL = "policy.call"
    PREHEAT = "policy.preheat"
    MIN_RUN = "policy.min_run"
    SWING = "policy.swing"
    SATISFIED = "policy.satisfied"
    AWAY_PEAK = "policy.away_peak"
    PEAK_COAST = "policy.peak_coast"
    TRIP = "policy.trip"
    HP_CARRIES = "policy.heat_pump_carries"
    BACKUP = "policy.radiant_backup"
    ONE_AT_A_TIME = "policy.one_radiant_at_a_time"
    UNUSABLE = "policy.unusable"
    FLOOR = "guard.floor"
    HI_STOP = "guard.hi_stop"
    BLIND = "guard.blind"
    KILL = "mode.off"


@dataclass(frozen=True)
class Want:
    on: bool
    rule: Rule
    why: str


@dataclass(frozen=True)
class Switch:
    """The only heating command. The app maps it to heat mode plus the circuit's hold or call
    setpoint, so whenever the app stops each thermostat is in one of two known, bounded states."""
    source: Circuit
    on: bool


@dataclass
class Mem:
    """The controller's only state, JSON-plain. A lost file starts fresh: policy fields re-derive
    within a slot, a lockout is re-detected in its debounce, an override is forgotten until our
    next confirmed setpoint (every write is also a journal `call` line), and a trip ends: the
    comfort schedule comes back until the next morning decision."""
    latch: dict = field(default_factory=dict)      # circuit -> {"on", "rule", "why", "slot", "slots_on"}
    floor: list = field(default_factory=list)      # zones held by the floor guard
    backup: dict = field(default_factory=dict)     # heat-pump floor zones -> {"since", "on", "low"}: radiant backing it up
    intent: dict = field(default_factory=dict)     # circuit -> {"on", "rule"}: last journaled intent
    sent: dict = field(default_factory=dict)       # circuit -> [iso times of sends in the last hour]
    live: bool = False                             # the last tick wrote to the thermostats
    lockout: dict = field(default_factory=dict)    # {"state": suspect|locked, "since", "seen"}; empty is normal
    boiler_down: Optional[str] = None              # since when the boiler power switch isn't on
    ch_at: Optional[str] = None                    # last CH setpoint reassert (live) or intent (dry)
    confirmed: list = field(default_factory=list)  # circuits seen at our wanted setpoint since the last clear
    override: dict = field(default_factory=dict)   # circuit -> {"since", "mode", "setpoint"}: hands off
    foreign: dict = field(default_factory=dict)    # dry: circuit -> {"mode", "setpoint"} no known writer uses
    outdoor: dict = field(default_factory=dict)    # local hour iso -> outdoor F, the last 26 hours
    presence: dict = field(default_factory=dict)   # {"away_since", "co2": [[iso, ppm]], "co2_key", "rule"}
    outlook: Optional[str] = None                  # last outlook source, to journal transitions
    erv: dict = field(default_factory=dict)        # {"co2_high", "frost", "key"}: ERV hysteresis and last journaled intent
    notify: dict = field(default_factory=dict)     # episode key -> {"since", "sent", "clear"}
    trip: dict = field(default_factory=dict)       # {"since", "decided": date of the last morning decision, "tess": [km, falling]}

    def to_json(self) -> dict:
        return dict(self.__dict__)

    @staticmethod
    def from_json(d: dict) -> "Mem":
        return Mem(**{k: v for k, v in d.items() if k in Mem.__dataclass_fields__})


@dataclass(frozen=True)
class Notice:
    """One notification episode crossing its debounce: sent at most once (live), journaled always."""
    key: str
    title: str
    message: str


@dataclass(frozen=True)
class Step:
    wants: Mapping[Circuit, Want]
    switches: tuple[Switch, ...]   # live: what to send; dry: the intents to journal
    mem: Mem
    status: tuple[str, Mapping[str, object]]
    ch: Optional[float] = None      # live: reassert the boiler CH setpoint; dry: the intent to journal
    events: tuple[dict, ...] = ()   # journal lines: lockout, override and foreign-setpoint transitions
    notices: tuple[Notice, ...] = ()
    live: bool = False              # switches and ch go to Home Assistant this tick
    push: bool = False              # ... and notices to the phones
