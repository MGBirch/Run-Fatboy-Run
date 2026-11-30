from datetime import timedelta
from math import ceil

from planner import DISTANCES, number, parse_date


SPECIFIC_WEEKS = {"5k": 2, "10k": 3, "half": 4, "marathon": 5}
RACE_REPS = {"5k": ((5, 400), (4, 600), (4, 800)),
             "10k": ((4, 600), (4, 800), (4, 1000)),
             "half": ((2, 1500), (2, 2000), (2, 2500))}
BENCHMARK_AGE = timedelta(weeks=12)


def weeks_to_race(race, day):
    return ((race - day).days + day.weekday() - race.weekday()) // 7


def specific_week(event, race, day):
    remaining = weeks_to_race(race, day)
    taper_weeks = 3 if event == "marathon" else 2
    index = taper_weeks + SPECIFIC_WEEKS[event] - 1 - remaining
    return index if 0 <= index < SPECIFIC_WEEKS[event] else None


def canonical_distance(metres):
    return next((data[0] for data in DISTANCES.values() if abs(metres - data[0]) <= data[0] * .02), None)


def benchmark(values, today, activity=None):
    day = activity["date"] if activity else values.get("date")
    distance = values.get("distance")
    metres = canonical_distance(activity["metres"]) if activity else (
        DISTANCES[distance][0] if isinstance(distance, str) and distance in DISTANCES else None)
    if not metres or not today - BENCHMARK_AGE <= parse_date(day) <= today:
        raise ValueError("Choose a 5K, 10K, half marathon or marathon result from the past 12 weeks.")
    seconds = activity["elapsedSeconds"] if activity else round(number(values.get("minutes"), 8, 900, "result minutes") * 60)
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


def phase_prescription(plan, day, phase, index, tempo, race_pace, faster):
    if phase == "taper":
        return None
    if phase in ("base", "easier"):
        return {"check": True, "pace": tempo}
    event = plan["event"]
    specific = specific_week(event, parse_date(plan["date"]), day)
    limit = {"comfortable": 1, "balanced": 2, "challenging": 3}[plan.get("difficulty", "balanced")]
    remaining = weeks_to_race(parse_date(plan["date"]), day)
    if event == "5k" and 2 <= remaining <= 4:
        return {"family": "race", "event": event, "level": min(4 - remaining, limit), "pace": race_pace}
    if specific is not None and event in RACE_REPS:
        level = max(0, specific - 1) if event == "half" else specific
        return {"family": "race", "event": event, "level": min(level, limit, 2), "pace": race_pace}
    family = "intervals" if specific is None and index % 3 == 2 else "tempo"
    level = max(0, index // 3 - 1)
    if specific is not None:
        level = min(level, 1)
    return {"family": family, "level": min(level, limit, 2),
            "pace": tempo if family == "tempo" else faster}
