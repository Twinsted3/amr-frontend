"""Reference SOC fractions, seconds and DC kW. No physical charger protocol."""
from dataclasses import dataclass
import math


@dataclass(frozen=True)
class EnergyModel:
    capacity_kwh: float = 25.6 * 212 / 1000
    power_kw: float = 1.89952
    taper_soc: float = .8
    taper_ratio: float = .45
    empty_per_m: float = .00010
    loaded_per_m: float = .00015
    maneuver_per_m: float = .00004
    idle_kw: float = .05
    lift_kwh: float = .002
    reserve: float = .05
    dock_s: float = 12.
    clear_s: float = 15.

    def __post_init__(self):
        if any(type(v) not in (int, float) or not math.isfinite(v) or v <= 0 for v in vars(self).values()):
            raise ValueError('energy parameters must be finite and positive')
        if not .05 <= self.reserve < .2 or not 0 < self.taper_soc < 1 or self.taper_ratio > 1:
            raise ValueError('invalid arrival reserve or charge curve')

    def burn(self, empty=0., loaded=0., maneuver=0., waiting=0., lifts=0, escape=0.):
        return ((empty+escape)*self.empty_per_m + loaded*self.loaded_per_m + maneuver*self.maneuver_per_m
                + (waiting*self.idle_kw/3600 + lifts*self.lift_kwh)/self.capacity_kwh)

    def duration(self, start, target, power=None):
        fast = max(0., min(target, self.taper_soc)-start)
        slow = max(0., target-max(start, self.taper_soc))
        return (fast + slow/self.taper_ratio)*self.capacity_kwh*3600/min(power or self.power_kw, self.power_kw)

    def target(self, business_burn, spare, queued):
        # Only optional top-ups can be shortened. Preserve the normal mandatory release target.
        return min(.8, max(.55, self.reserve+business_burn+.20)) if spare and queued else .8


def joint_slots(names, service, ready, critical, age, pressure, *, wait_first=True):
    """Bounded nonpreemptive list scheduling. Only the first free slot is executable."""
    times = dict(ready)
    order = sorted(names, key=lambda n: (n not in critical,
                   -age[n] if n in critical else 0, len(service[n]),
                   min((s+c for s,c in service[n].values()), default=math.inf)
                   / (1+min(4, pressure.get(n,0))) - .5*age[n], n))
    chosen = {}
    for n in order:
        slots = [(times[b]+duration+clear, times[b], b)
                 for b,(duration,clear) in service[n].items() if b in times]
        if not slots:
            continue
        free = [x for x in slots if x[1] == 0]
        # A forecast can prefer a busy fast connector even when a slow free one
        # would start immediately. Reserve the latter for low-slack cohorts first.
        finish, start, bay = min((free if wait_first or n in critical else []) or slots)
        if start == 0:
            chosen[n] = bay
        times[bay] = max(finish, 1e-9)
    return chosen
