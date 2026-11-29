from datetime import date, timedelta
from math import isfinite
from uuid import uuid4


DISTANCES = {
    "5k": (5000, 6, 8, 3, 22),
    "10k": (10000, 8, 12, 5, 32),
    "half": (21098, 10, 20, 8, 50),
    "marathon": (42195, 14, 30, 14, 65),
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


def weekday_distances(days, long_day, tempo_day, kilometres):
    hard_days = [long_day] if tempo_day is None else [long_day, tempo_day]
    easy_days = sorted((day for day in days if day not in hard_days),
                       key=lambda day: (min((day - hard) % 7 for hard in hard_days), day))
    weights = {day: 0.82 + 0.28 * rank / max(1, len(easy_days) - 1)
               for rank, day in enumerate(easy_days)}
    if tempo_day is not None:
        weights[tempo_day] = 1.18

    total_units = round(kilometres * 10)
    shares = {day: total_units * weight / sum(weights.values()) for day, weight in weights.items()}
    units = {day: int(share) for day, share in shares.items()}
    remainder_order = sorted(shares, key=lambda day: (units[day] - shares[day], day))
    for day in remainder_order[:total_units - sum(units.values())]:
        units[day] += 1
    return {day: count * 100 for day, count in units.items()}


def generate(settings, today):
    race = parse_date(settings.get("date"))
    event = settings.get("event")
    if not isinstance(event, str) or event not in DISTANCES:
        raise ValueError("Choose a road race distance.")
    race_metres, min_weeks, min_km, min_long, weekly_cap = DISTANCES[event]
    weeks = (race - today).days // 7
    if not min_weeks <= weeks <= 30:
        raise ValueError(f"Allow {min_weeks} to 30 weeks for this race distance.")
    weekly = number(settings.get("weekly"), min_km, 200, "recent weekly km")
    longest = number(settings.get("longest"), min_long, weekly, "recent longest run in km")
    days = settings.get("days")
    if (not isinstance(days, list) or not 3 <= len(days) <= 6
            or any(type(day) is not int or not 0 <= day <= 6 for day in days)
            or len(set(days)) != len(days)):
        raise ValueError("Choose three to six distinct running days.")
    long_day = settings.get("longDay")
    if type(long_day) is not int or long_day not in days:
        raise ValueError("The long-run day must also be a selected running day.")
    quality_days = [day for day in days if (day - long_day) % 7 in (2, 3, 4, 5)]
    quality_day = min(quality_days, key=lambda day: abs((day - long_day) % 7 - 3), default=None)
    name = settings.get("name", "")
    if not isinstance(name, str) or len(name) > 80:
        raise ValueError("Use a race name of 80 characters or fewer.")
    goal = settings.get("goal")
    if goal is not None:
        number(goal, 10, 900, "goal minutes")
    volume = settings.get("volume", "steady")
    difficulty = settings.get("difficulty", "balanced")
    progression_rates = {"gradual": 0.025, "steady": 0.035, "progressive": 0.04}
    if (not isinstance(volume, str) or volume not in progression_rates
            or difficulty not in ("comfortable", "balanced", "challenging")):
        raise ValueError("Choose a valid training volume and difficulty.")
    recent_km, recent_minutes = settings.get("recentKm"), settings.get("recentMinutes")
    tempo = None
    if recent_km is not None or recent_minutes is not None:
        tempo = tempo_pace(recent_km, recent_minutes)

    sessions = []
    first_monday = today - timedelta(days=today.weekday())
    race_monday = race - timedelta(days=race.weekday())
    blocks = (race_monday - first_monday).days // 7
    starting_km = min(weekly, weekly_cap)
    first_long = min(longest, starting_km * 0.42)
    long_cap = {"5k": 12, "10k": 17, "half": 23, "marathon": 32}[event]
    for index in range(blocks + 1):
        monday = first_monday + timedelta(weeks=index)
        until_race = blocks - index
        peak_index = min(max(0, index - 1), 12, max(0, blocks - 3))
        taper = (0.45 if until_race == 0 else 0.72 if until_race == 1 else
                 0.85 if event == "marathon" and until_race == 2 else 1)
        lighter_week = 0.80 if index > 0 and index % 4 == 3 and taper == 1 else 1
        progression = progression_rates[volume]
        target_km = min(starting_km * (1 + progression * peak_index), weekly_cap) * taper * lighter_week
        long_km = min(first_long + (0.6 * progression / 0.035) * peak_index,
                      target_km * 0.43, long_cap) * min(taper / 0.85, 1)
        quality_date = monday + timedelta(days=quality_day) if quality_day is not None else None
        tempo_day = None
        if (quality_date and quality_date >= today and index > 0 and (race - quality_date).days >= 10
                and (difficulty != "comfortable" or index % 2 == 1)):
            tempo_day = quality_day
        other_km = target_km - long_km
        distances = weekday_distances(days, long_day, tempo_day, other_km)
        if tempo_day is not None and distances[tempo_day] < 3500:
            tempo_day = None
            distances = weekday_distances(days, long_day, tempo_day, other_km)
        for weekday in sorted(days):
            day = monday + timedelta(days=weekday)
            if day < today or day >= race:
                continue
            remaining = (race - day).days
            if weekday == long_day:
                kind = "Long run" if remaining >= 6 else "Easy run"
                kilometres = long_km if remaining >= 6 else other_km / (len(days) - 1)
                sessions.append(workout(day, kind, [step("Conversational effort", round(kilometres * 10) * 100)]))
            elif weekday == tempo_day:
                metres = distances[weekday]
                rep_limit = {"comfortable": 3, "balanced": 5, "challenging": 6}[difficulty]
                reps = min(rep_limit, max(2, (metres - 2200) // 650))
                repeat_steps = [step("Controlled tempo", 400, tempo), step("Easy jog", 250)] * reps
                sessions.append(workout(day, "Tempo intervals", [step("Warm up", 1200), *repeat_steps,
                    step("Cool down", metres - 1200 - 650 * reps)]))
            else:
                sessions.append(workout(day, "Easy run", [step("Conversational effort", distances[weekday])]))
    sessions.append(workout(race, "Race day", [step("Race distance", race_metres)]))
    return {"id": uuid4().hex, "name": name.strip() or "Road race", "event": event,
            "date": race.isoformat(), "goal": goal, "volume": volume, "difficulty": difficulty,
            "workouts": sessions}
