from datetime import timedelta
from math import ceil

from planner import DISTANCES, duration_minutes, number, parse_date


WEEK = timedelta(days=7)
VOLUME_GROWTH = {"gradual": 0.025, "steady": 0.035, "progressive": 0.05}
TAPER_FACTORS = {"5k": (0.50,), "10k": (0.75, 0.50), "half": (0.70, 0.45),
                 "marathon": (0.75, 0.60, 0.45)}
SPECIFIC_WEEKS = {"5k": 3, "10k": 3, "half": 4, "marathon": 5}
RACE_REPS = {"5k": ((5, 400), (4, 600), (4, 800)),
             "10k": ((4, 600), (4, 800), (4, 1000)),
             "half": ((2, 1500), (2, 2000), (2, 2500), (2, 3000))}
LONG_GROWTH_KM = {"5k": 1, "10k": 1, "half": 1.5, "marathon": 2}
BENCHMARK_AGE = timedelta(weeks=12)


def weeks_to_race(race, day):
    return ((race - day).days + day.weekday() - race.weekday()) // 7


def taper_factors(event, race):
    factors = TAPER_FACTORS[event]
    # For an early-week race, count the days before it as a partial week in addition to the taper.
    return (*factors, factors[-1]) if race.weekday() < 3 else factors


def specific_week(event, race, day):
    remaining = weeks_to_race(race, day)
    taper_weeks = len(TAPER_FACTORS[event])
    index = taper_weeks + SPECIFIC_WEEKS[event] - 1 - remaining
    return index if 0 <= index < SPECIFIC_WEEKS[event] else None


def training_phases(event, start, race, days=None):
    first = start - timedelta(days=start.weekday())
    count = weeks_to_race(race, start) + 1
    taper = min(count, len(taper_factors(event, race)))
    partial = start.weekday() > min(days or [0])
    opening = int(partial and count > taper)
    remaining = count - opening - taper
    base = min(2, max(0, remaining - 2))
    middle = ["easier" if index % 4 == 3 else "build" for index in range(remaining - base)]
    eligible = [index for index, phase in enumerate(middle) if phase == "build"][1:]
    if event == "marathon":
        eligible = [index for index in eligible if index >= len(middle) - SPECIFIC_WEEKS[event]]
    for index in eligible[-SPECIFIC_WEEKS[event]:]:
        middle[index] = "race-specific"
    weeks = ["base"] * (opening + base) + middle + ["taper"] * taper
    return {first + index * WEEK: phase for index, phase in enumerate(weeks)}


def canonical_distance(metres):
    return next((data[0] for data in DISTANCES.values() if abs(metres - data[0]) <= data[0] * .02), None)


def benchmark(values, today, activity=None):
    day = activity["date"] if activity else values.get("date")
    distance = values.get("distance")
    metres = canonical_distance(activity["metres"]) if activity else (
        DISTANCES[distance][0] if isinstance(distance, str) and distance in DISTANCES else None)
    if not metres or not today - BENCHMARK_AGE <= parse_date(day) <= today:
        raise ValueError("Choose a 5K, 10K, half marathon or marathon result from the past 12 weeks.")
    seconds = (activity["elapsedSeconds"] if activity
               else round(duration_minutes(values.get("minutes"), 8, 900, "finish time") * 60))
    number(seconds * 1000 / metres, 150, 1200, "result seconds per km")
    return {"date": day, "metres": metres, "seconds": seconds, "activityId": activity["id"] if activity else None}


def race_reference(event, result, weekly):
    distance = DISTANCES[event][0]
    metres, time = result["metres"], result["seconds"]
    if metres == distance:
        return ceil(time * 1000 / distance)
    if metres > distance:
        return None
    equivalent = time * (distance / metres) ** 1.07
    if event == "marathon":
        if metres < 10000 or not weekly:
            return None
        # Vickers and Vertosick, Model 1. Speeds are in m/s and mileage is in miles/week.
        speed = 0.16018617 + 0.83076202 * distance / equivalent + 0.06423826 * weekly / 16.09344
        return ceil(1000 / speed)
    return ceil(equivalent * 1000 / distance)


def original_pace(plan):
    seconds = plan["goal"] * 60 if plan.get("goal") else None
    return round(seconds * 1000 / DISTANCES[plan["event"]][0]) if seconds else None


def working_pace(plan):
    return plan.get("raceProgress", {}).get("workingPace") or original_pace(plan)


def practice_range(plan, supported):
    if supported is None:
        return None
    pace = max(working_pace(plan) or supported, supported)
    return [pace, pace + 10]
