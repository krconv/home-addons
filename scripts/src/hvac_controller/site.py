"""The house as data: entity ids, which sensors speak for each zone, the two setpoints of each
thermostat, the comfort schedule. The only module that names Home Assistant entities."""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import time
from typing import Mapping, Optional
from zoneinfo import ZoneInfo

from .types import CIRCUITS, FLOOR_F, ZONES, Band, Circuit, TouBand, Zone

# A thermostat holds within its 0.5 deg F hysteresis of a whole-degree setpoint.
HOLD_MARGIN_F = 1.0
# The lowest a coldest room may reach on thermostat holds alone, if the controller stops. Below
# the controller's floor on purpose: a hold high enough to keep the floor fires propane on its own.
# Every hold is only a safety net (Kodey 12-01/12-04): at or above its own setting a thermostat
# fires propane or runs the heat pump On-peak by itself. First's coldest room sits 3 under its
# thermostat, so its 62 hold allows about 58.
BACKSTOP_F = 58.0
MAX_CALL_F = 75


@dataclass(frozen=True)
class Thermostat:
    """What "off" and "on" mean on one thermostat, both in heat mode, whole degrees.

    hold_f is the backstop the thermostat keeps by itself if the app stops, set in the
    thermostat's own reading: hold_f - coldest_gap_f - HOLD_MARGIN_F >= BACKSTOP_F. The controller
    never reads the thermostats; their readings only matter to this backstop.
    call_f is a cap: a thermostat left calling heats to call_f and stops.
    """
    entity: str
    hold_f: int
    call_f: int
    coldest_gap_f: float   # thermostat reading minus its coldest room, worst case (night)

    def setpoint(self, on: bool) -> int:
        return self.call_f if on else self.hold_f


@dataclass(frozen=True)
class Room:
    name: str                       # as in input_select.airthings_location
    eye_level: Optional[str] = None  # template helper, when the room has one
    # The ceiling detector the template reads. The template rounds to 0.1 F, so in a steady room
    # it can sit unwritten past the freshness limit while the detector keeps reporting.
    detector: Optional[str] = None



def _room(name: str) -> Room:
    slug = name.lower().replace(" ", "_")
    return Room(name, f"sensor.{slug}_eye_level_temperature", f"sensor.{slug}_smoke_detector_temperature")

@dataclass(frozen=True)
class ZoneSensors:
    rooms: tuple[Room, ...]
    thermostat: Circuit             # whose own reading is the fallback


@dataclass(frozen=True)
class Comfort:
    day_start: time = time(5, 30)
    day_end: time = time(21, 0)
    day_lo: float = 68.0
    day_hi: float = 70.0
    night_lo: float = 65.0          # floor + 1: the app acts before the thermostat hold does
    basement_f: float = 65.0        # no heat pump down there: radiant holds this day and night, home or away
    peak_start: time = time(15, 0)  # weekday On-peak start; only "is it soon" is read from it
    coast_lo: float = 67.0          # the low while someone home coasts through a mild On-peak; 65 missed 6 h at -15 in the sim


@dataclass(frozen=True)
class Limits:
    floor_lead_f: float = 1.0       # floor guard engages at FLOOR_F + this (coldest room)
    floor_release_f: float = 1.0    # ... and releases this much higher
    backup_after_min: float = 60.0  # a floor zone the heat pump hasn't lifted in this long gets radiant too
    backup_gain_f: float = 0.3      # ... unless its coldest room has climbed this far off its low
    hi_stop_f: float = 1.0          # a circuit stops when a zone it serves reaches band hi + this
    margin_f: float = 0.3           # targets sit this far inside the band
    radiant_swing_f: float = 0.5
    min_run_slots: int = 2          # 30 minutes
    slot_min: int = 15              # one policy decision per circuit per slot
    room_max_age_min: float = 60.0
    airthings_settle_min: float = 90.0
    plausible_f: tuple[float, float] = (40.0, 95.0)
    confirm_min: float = 7.0        # live: don't resend a setpoint the thermostat hasn't polled yet
    max_sends_per_hour: int = 4
    co2_fresh_min: float = 15.0     # the Airthings reports every 5 minutes
    erv_probe_fresh_min: float = 15.0
    hp_fresh_min: float = 5.0       # compressor and power evidence older than this is unknown
    lockout_w: float = 500.0        # under this with a call and the compressor off is lockout evidence
    lockout_min: float = 10.0       # ... continuously, before the heat pump counts as locked out
    lockout_notify_min: float = 30.0   # minutes of that evidence before the lockout notice
    override_clear: time = time(4, 0)  # a manual override is honored until it reverts or this time
    trip_decide: time = time(2, 30)    # still away at the first tick from here to day start: trip mode


@dataclass(frozen=True)
class Boiler:
    """One commissioned CH setpoint, no outdoor reset (CONTEXT "Radiant control direction"). The
    board boots at 99.5 F after a power loss and works in 0.5 C steps, so 110.3 F is 43.5 C."""
    ch_f: float = 110.3
    tolerance_f: float = 1.0
    reassert_min: float = 10.0


@dataclass(frozen=True)
class Economics:
    """Cost per delivered MMBTU (CONTEXT "Energy prices and heat pump COP")."""
    cop: float = 3.7                     # delivered, pooled; 10-90% 2.7-4.8
    propane_default_gal: float = 3.83    # 10/15 and 10/22 fills, until input_number.propane_price exists
    propane_btu_gal: float = 91_500.0
    boiler_eff: float = 0.92
    boiler_kwh_mmbtu: float = 16.0       # board and circulators at low fire: ~$3/MMBTU at off-peak rates


@dataclass(frozen=True)
class Tariff:
    """Unitil's TOU schedule, only to project bands ahead; the current band always comes from the
    sensor. Weekdays Mid-peak 06-15, On-peak 15-20, else Off-peak; weekends and holidays Off-peak."""
    mid_start_h: int = 6
    peak_start_h: int = 15
    peak_end_h: int = 20


@dataclass(frozen=True)
class Anticipation:
    """How the outlook moves the policy. Forecasts only start heat earlier; guards run on measured
    temperatures after them."""
    cold_ref_f: float = 35.0       # recovery leads are the policy's at or above this overnight low
    lead_per_f: float = 0.05       # ... and grow 0.5 h per 10 F colder
    lead_max_h: float = 1.5
    low_window_h: float = 12.0     # the low is the coldest forecast hour this far ahead


@dataclass(frozen=True)
class Occupancy:
    away_after_min: float = 30.0   # every person credibly away this long
    co2_window_min: float = 60.0
    co2_min_span_min: float = 45.0  # the slope needs samples spanning this much of the window
    co2_rise_ppm_h: float = 15.0   # a sustained rise this steep vetoes away; a person adds ~20
    # Kodey hasn't picked an away band; the app shows this one as a default until he does.
    away: Band = Band(65.0, 67.0)
    away_default: bool = True
    trip_return_beyond_h: float = 12.0   # a return time further off than this doesn't stop a trip
    eta_within_h: float = 2.0            # a car ETA this close, with the car closing in, is a return under way
    towards_within_km: float = 60.0      # ... as is the nearest person heading home from inside this
    tess_move_km: float = 0.2            # car moves smaller than this don't change its direction


@dataclass(frozen=True)
class Site:
    thermostats: Mapping[Circuit, Thermostat]
    zones: Mapping[Zone, ZoneSensors]
    mode: str                       # input_select: "Off", "Dry run", "Live"
    status: str
    tou_band: str
    airthings_temp: str
    airthings_location: str
    outdoor: str
    hp_compressor: str
    hp_power: str
    boiler_power: str
    boiler_ch: str
    rates: Mapping[TouBand, str]
    propane_price: str
    persons: tuple[str, ...] = ()
    co2: str = ""
    erv_mode: str = ""
    return_time: str = ""          # optional input_datetime; absent means no prewarm
    erv_automation: str = ""
    radon_flag: str = ""
    erv_exhaust_out: str = ""
    boiler_burner: str = ""
    tess_eta: str = ""
    tess_tracker: str = ""
    nearest_distance: str = ""     # feet
    nearest_direction: str = ""
    phones: Mapping[str, str] = field(default_factory=dict)   # person -> notify service, for live notices
    helpers: Mapping[str, str] = field(default_factory=dict)  # setting -> input_number; see `tuned`
    floor_f: float = FLOOR_F       # what the floor guard protects; `tuned` raises it from a helper
    sensors: str = "sensor.hvac_controller_"   # prefix of the flat sensors for the dashboard
    # zone.home; a site constant so a forecast never needs Home Assistant to answer first.
    location: tuple[float, float] = (43.2012, -71.6099)
    # What the live baseline (the hvac app) writes: heat at these setpoints, and East off on-peak
    # while West/First take East's target + 1. Anything else seen in dry run is someone else's.
    baseline_setpoints: frozenset[int] = frozenset({64, 65, 66, 68, 69, 70})
    baseline_off: frozenset[Circuit] = frozenset({"HP"})
    tz: ZoneInfo = ZoneInfo("America/New_York")
    comfort: Comfort = Comfort()
    limits: Limits = field(default_factory=Limits)
    boiler: Boiler = Boiler()
    economics: Economics = Economics()
    tariff: Tariff = Tariff()
    anticipation: Anticipation = Anticipation()
    occupancy: Occupancy = Occupancy()

    def validate(self) -> None:
        if set(self.thermostats) != set(CIRCUITS) or set(self.zones) != set(ZONES):
            raise ValueError("every circuit needs a thermostat and every zone sensors")
        for c, t in self.thermostats.items():
            if t.hold_f - t.coldest_gap_f - HOLD_MARGIN_F < BACKSTOP_F:
                raise ValueError(f"{c} hold {t.hold_f} leaves its coldest room under {BACKSTOP_F}")
            if not t.hold_f + 2 <= t.call_f <= MAX_CALL_F:
                raise ValueError(f"{c} call {t.call_f} must be in {t.hold_f + 2}..{MAX_CALL_F}")
        if min(self.comfort.day_lo, self.comfort.night_lo, self.comfort.basement_f) < FLOOR_F + 1:
            raise ValueError("comfort lows must be at least floor + 1")

    def read_list(self) -> frozenset[str]:
        rooms = {e for z in self.zones.values() for r in z.rooms for e in (r.eye_level, r.detector) if e}
        return frozenset({t.entity for t in self.thermostats.values()} | rooms | {
            self.mode, self.tou_band, self.airthings_temp, self.airthings_location, self.outdoor,
            self.hp_compressor, self.hp_power, self.boiler_power, self.boiler_ch, self.propane_price,
            *self.rates.values(), *self.persons, self.co2, self.erv_mode, self.return_time, self.erv_automation,
            self.radon_flag, self.erv_exhaust_out, self.boiler_burner, self.tess_eta, self.tess_tracker,
            self.nearest_distance, self.nearest_direction, *self.helpers.values()} - {""})


def tuned(site: Site, raw: Mapping[str, float]) -> tuple[Site, dict]:
    """The site with this tick's helper settings applied, and where each value came from. A
    missing helper keeps the site's default. Values are clamped, never rejected: every low at
    least the floor + 1 (the app acts before a thermostat hold does, and no Band can fail), the
    away band at least 1 wide, the floor never under FLOOR_F."""
    c, occ = site.comfort, site.occupancy
    shown: dict[str, dict] = {}

    def pick(key: str, default: float, least: float) -> float:
        v = raw.get(key)
        got = default if v is None else v
        shown[key] = {"value": max(got, least), "source": "default" if v is None else "helper", "clamped": got < least}
        return max(got, least)

    floor = pick("floor", site.floor_f, FLOOR_F)
    day, night = pick("comfort", c.day_lo, floor + 1), pick("night", c.night_lo, floor + 1)
    basement = pick("basement", c.basement_f, floor + 1)
    away_lo = pick("away_lo", occ.away.lo, floor + 1)
    away_hi = pick("away_hi", occ.away.hi, away_lo + 1)
    # One hi serves day and night, so a night low set over the day band lifts it.
    comfort = replace(c, day_lo=day, day_hi=max(day + c.day_hi - c.day_lo, night + 1), night_lo=night,
                      basement_f=basement, coast_lo=max(c.coast_lo, floor + 1))
    from_helper = "away_lo" in raw or "away_hi" in raw
    occ = replace(occ, away=Band(away_lo, away_hi), away_default=occ.away_default and not from_helper)
    return replace(site, floor_f=floor, comfort=comfort, occupancy=occ), shown


SITE = Site(
    # Gaps from CONTEXT "Sensor offsets": main bedroom ~3 under East at night, dining ~3 under First.
    thermostats={
        "HP": Thermostat("climate.east_wing", hold_f=64, call_f=74, coldest_gap_f=3.0),
        "RAD_WEST": Thermostat("climate.west_wing", hold_f=62, call_f=72, coldest_gap_f=1.0),
        "RAD_FIRST": Thermostat("climate.first_floor", hold_f=62, call_f=72, coldest_gap_f=3.0),
        "RAD_BASEMENT": Thermostat("climate.basement", hold_f=62, call_f=72, coldest_gap_f=1.0),
    },
    zones={
        "EAST": ZoneSensors((_room("Main bedroom"), _room("South bedroom")), "HP"),
        "WEST": ZoneSensors((_room("North bedroom"),), "RAD_WEST"),
        "FIRST": ZoneSensors((_room("Living room"), _room("Nook"),
                              Room("Dining room"), Room("Mudroom")), "RAD_FIRST"),
        "BASEMENT": ZoneSensors((_room("Basement"),), "RAD_BASEMENT"),
    },
    mode="input_select.hvac_controller_mode",
    status="sensor.hvac_controller_status",
    tou_band="sensor.unitil_time_of_use_band",
    airthings_temp="sensor.dining_room_temperature",
    airthings_location="input_select.airthings_location",
    outdoor="sensor.weather_station_temperature",
    hp_compressor="binary_sensor.heat_pump_compressor",
    hp_power="sensor.home_power_monitor_heat_pump_power",
    boiler_power="switch.boiler_power",
    boiler_ch="number.boiler_heating_setpoint",
    rates={"Off-peak": "input_number.unitil_off_peak_rate", "Mid-peak": "input_number.unitil_mid_peak_rate",
           "On-peak": "input_number.unitil_on_peak_rate"},
    propane_price="input_number.propane_price",
    persons=("person.kodey_converse", "person.maddy_converse"),
    co2="sensor.dining_room_carbon_dioxide",
    erv_mode="select.attic_erv_mode",
    return_time="input_datetime.hvac_return_time",
    erv_automation="automation.erv_control",
    radon_flag="binary_sensor.safety_high_radon_active",
    erv_exhaust_out="sensor.attic_erv_exhaust_output_temperature",
    boiler_burner="binary_sensor.boiler_burner",
    tess_eta="sensor.tess_arrival_time",
    tess_tracker="device_tracker.tess_location_tracker",
    nearest_distance="sensor.home_nearest_distance",
    nearest_direction="sensor.home_nearest_direction_of_travel",
    phones={"person.kodey_converse": "notify.mobile_app_kodeys_iphone",
            "person.maddy_converse": "notify.mobile_app_madelyns_iphone"},
    helpers={"comfort": "input_number.hvac_comfort_temperature", "night": "input_number.hvac_night_temperature",
             "basement": "input_number.hvac_basement_temperature", "floor": "input_number.hvac_floor_minimum",
             "away_lo": "input_number.hvac_away_low", "away_hi": "input_number.hvac_away_high"},
)
