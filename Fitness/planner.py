from datetime import date
from math import isfinite
import re
from uuid import uuid4


DISTANCES = {
    "5k": (5000, 6, 8, 3, 22),
    "10k": (10000, 8, 12, 5, 32),
    "half": (21098, 10, 20, 8, 50),
    "marathon": (42195, 14, 1, 1, 65),
}


def parse_date(value):
    if not isinstance(value, str):
        raise ValueError("Enter a valid date.")
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError("Enter a date in YYYY-MM-DD format.")
    return parsed


def number(value, minimum, maximum, label):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"Enter a number for {label}.")
    if not isfinite(value) or not minimum <= value <= maximum:
        raise ValueError(f"{label.capitalize()} must be between {minimum} and {maximum}.")
    return value


def duration_minutes(value, minimum, maximum, label):
    if isinstance(value, str):
        text = value.strip()
        if not re.fullmatch(r"[0-9]{1,3}:[0-5][0-9](?::[0-5][0-9])?", text):
            raise ValueError(f"Enter {label} as m:ss or h:mm:ss.")
        seconds = 0
        for part in text.split(":"):
            seconds = seconds * 60 + int(part)
        value = seconds / 60
    return number(value, minimum, maximum, f"{label} in minutes")


def step(label, metres, pace=None):
    return {"label": label, "metres": metres, "pace": pace}


def workout(day, kind, steps):
    return {
        "id": uuid4().hex, "date": day.isoformat(), "kind": kind,
        "steps": steps, "metres": sum(item["metres"] for item in steps), "skipped": False,
    }


def tempo_pace(kilometres, minutes):
    kilometres = number(kilometres, 3, 42.2, "recent race kilometres")
    minutes = number(minutes, 8, 900, "recent race minutes")
    pace = number(minutes * 60 / kilometres, 150, 1200, "recent seconds per km")
    equivalent = pace * (10 / kilometres) ** 0.06
    return [round(equivalent + 10), round(equivalent + 25)]


def weekday_distances(days, long_day, tempo_day, kilometres, unit=100):
    if not days:
        return {}
    hard_days = [day for day in (long_day, tempo_day) if day is not None]
    easy_days = sorted((day for day in days if day not in hard_days),
                       key=lambda day: (min(((day - hard) % 7 for hard in hard_days), default=0), day))
    weights = {day: 0.82 + 0.28 * rank / max(1, len(easy_days) - 1)
               for rank, day in enumerate(easy_days)}
    if tempo_day is not None:
        weights[tempo_day] = 1.18

    total_units = round(kilometres * 1000 / unit)
    shares = {day: total_units * weight / sum(weights.values()) for day, weight in weights.items()}
    units = {day: int(share) for day, share in shares.items()}
    remainder_order = sorted(shares, key=lambda day: (units[day] - shares[day], day))
    for day in remainder_order[:total_units - sum(units.values())]:
        units[day] += 1
    return {day: count * unit for day, count in units.items()}


def generate(settings, today, marathon_baseline=None):
    race = parse_date(settings.get("date"))
    event = settings.get("event")
    if not isinstance(event, str) or event not in DISTANCES:
        raise ValueError("Choose a road race distance.")
    race_metres, min_weeks, min_km, min_long, _ = DISTANCES[event]
    weeks = (race - today).days // 7
    if not min_weeks <= weeks <= 30:
        raise ValueError(f"Allow {min_weeks} to 30 weeks for this race distance.")
    weekly = number(settings.get("weekly"), min_km, 200, "recent weekly km")
    longest = number(settings.get("longest"), min_long, 200 if event == "marathon" else weekly,
                     "recent longest run in km")
    days = settings.get("days")
    if (not isinstance(days, list) or not 3 <= len(days) <= 6
            or any(type(day) is not int or not 0 <= day <= 6 for day in days)
            or len(set(days)) != len(days)):
        raise ValueError("Choose three to six distinct running days.")
    long_day = settings.get("longDay")
    if type(long_day) is not int or long_day not in days:
        raise ValueError("The long-run day must also be a selected running day.")
    name = settings.get("name", "")
    if not isinstance(name, str) or len(name) > 80:
        raise ValueError("Use a race name of 80 characters or fewer.")
    goal = settings.get("goal")
    if goal is not None:
        goal = duration_minutes(goal, 10, 900, "goal time")
    volume = settings.get("volume", "steady")
    difficulty = settings.get("difficulty", "balanced")
    from race_profiles import VOLUME_GROWTH, benchmark, canonical_distance

    if (not isinstance(volume, str) or volume not in VOLUME_GROWTH
            or difficulty not in ("comfortable", "balanced", "challenging")):
        raise ValueError("Choose a valid training volume and difficulty.")
    recent_km, recent_minutes = settings.get("recentKm"), settings.get("recentMinutes")
    tempo = None
    if recent_km is not None or recent_minutes is not None:
        recent_minutes = duration_minutes(recent_minutes, 8, 900, "recent race time")
        tempo = tempo_pace(recent_km, recent_minutes)

    plan = {"id": uuid4().hex, "name": name.strip() or "Road race", "event": event,
            "date": race.isoformat(), "goal": goal, "volume": volume, "difficulty": difficulty}

    result = None
    if settings.get("recentDate") or settings.get("recentDistance"):
        distance = canonical_distance(recent_km * 1000) if tempo else None
        event_key = next((key for key, data in DISTANCES.items() if data[0] == distance), None)
        result = benchmark({"date": settings.get("recentDate"), "distance": event_key,
                            "minutes": recent_minutes}, today)
    plan["raceProgress"] = {"version": 1, "trainingStart": today.isoformat(), "runningDays": sorted(days),
                            "weekly": weekly, "longest": longest, "benchmarks": [result] if result else []}
    from marathon import scheduled_workouts

    baseline = {**(marathon_baseline or {}), "weekly": weekly, "longest": longest}
    sessions, phases = scheduled_workouts(plan, today, days, long_day, baseline, tempo)
    plan["raceProgress"]["phases"] = phases
    if event == "marathon":
        plan["marathon"] = {"baseline": baseline, "tempoPace": tempo, "qualityLevels": {},
                            "scheduleFrom": today.isoformat(), "checkIns": {}, "phases": phases}
        if tempo:
            plan["marathon"]["qualityBenchmark"] = {
                "date": result["date"] if result else today.isoformat(), "metres": round(recent_km * 1000),
                "seconds": round(recent_minutes * 60),
            }
    plan["workouts"] = [*sessions, workout(race, "Race day", [step("Race distance", race_metres)])]
    return plan
