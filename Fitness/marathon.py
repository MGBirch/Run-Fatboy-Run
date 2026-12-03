from collections import Counter, defaultdict
from datetime import datetime, timedelta
from math import floor
from statistics import median

from marathon_quality import (QUALITY_KINDS, is_tempo_check, is_tune_up, max_level, quality_prescription,
                              quality_workout, work_steps, workout_name)
from planner import DISTANCES, number, parse_date, step, weekday_distances, workout
from race_profiles import (BENCHMARK_AGE, LONG_GROWTH_KM, RACE_REPS, VOLUME_GROWTH, WEEK,
                           practice_range, race_reference, taper_factors, training_phases, weeks_to_race)
from run_review import EFFORT_LABEL, felt_weak, garmin_check_in, marathon_step, resolved_effort


RECOVERY_OPTIONS = ("recovered", "extra_recovery")


def monday(day):
    return day - timedelta(days=day.weekday())


def full_week(day):
    return day if day.weekday() == 0 else monday(day) + WEEK


def synced_date(state, zone):
    last = state.get("lastGarminSync")
    return datetime.fromisoformat(last).astimezone(zone).date() if last else None


def recent_runs(state, end, days):
    first = (end - timedelta(days=days - 1)).isoformat()
    last = end.isoformat()
    return [run for run in state["activities"].values() if first <= run["date"] <= last]


def garmin_baseline(state, today, zone):
    four_weeks = recent_runs(state, today, 28)
    month = recent_runs(state, today, 30)
    last = synced_date(state, zone)
    return {
        "weekly": round(sum(run["metres"] for run in four_weeks) / 4000, 1),
        "longest": round(max((run["metres"] for run in month), default=0) / 1000, 1),
        "count": len(four_weeks),
        "weeklyFrom": (today - timedelta(days=27)).isoformat(),
        "longestFrom": (today - timedelta(days=29)).isoformat(),
        "through": today.isoformat(),
        "available": bool(four_weeks and last),
        "stale": last is None or today - last > WEEK,
    }


def confirmed_baseline(state, matches, values, today, zone):
    weekly = number(values.get("weekly"), 1, 200, "recent weekly km")
    longest = number(values.get("longest"), 1, 200, "recent longest run in km")
    garmin = garmin_baseline(state, today, zone)
    use_garmin = values.get("useGarmin") is True and garmin["available"] and not garmin["stale"]
    source = "Garmin" if use_garmin and (weekly, longest) == (garmin["weekly"], garmin["longest"]) else "Entered"
    plan = state["plan"]
    recent = {run["id"]: run for run in recent_runs(state, today, 60)}
    comfortable_paces = []
    for item in plan["workouts"] if plan else []:
        activity_id = matches.get(item["id"])
        run = recent.get(activity_id)
        if (run and item["kind"] in ("Easy run", "Long run") and not marathon_step(item)
                and run["metres"] >= 5000 and run["seconds"] > 0):
            check_in = garmin_check_in(state, activity_id)
            if (resolved_effort(check_in, state["runEfforts"].get(activity_id)) == "easy"
                    and not felt_weak(check_in)):
                comfortable_paces.append(1000 * run["seconds"] / run["metres"])
    easy_pace = round(median(comfortable_paces)) if len(comfortable_paces) >= 2 else None
    return {"weekly": weekly, "longest": longest, "source": source,
            "asOf": today.isoformat(), "easyPace": easy_pace}


def rounded_metres(km):
    return floor(km * 100 + 1e-7) * 10


def capped_long(km, weekly_km, baseline):
    pace = baseline.get("easyPace")
    distance_limit = min(32, 10800 / pace) if pace else 30
    return min(km, weekly_km / 2, distance_limit)


def group_workouts(items):
    weeks = defaultdict(list)
    for item in items:
        weeks[monday(parse_date(item["date"]))].append(item)
    return dict(sorted(weeks.items()))


def long_slot(items, race_week=None):
    longs = [item for item in items if item["kind"] == "Long run"
             and monday(parse_date(item["date"])) != race_week]
    return max(longs, key=lambda item: (item.get("metres", 0), item["date"]), default=None)


def easy_distances(days, metres, long_day, limit):
    distances = weekday_distances(days, long_day, None, metres / 1000, unit=10)
    return {day: min(distance, limit) for day, distance in distances.items()} if limit is not None else distances


def training_target(items, weekly_km, long_km, long_run, quality_run, prescription=None, *, tempo=None, legacy=False,
                    easy_limit=None):
    days = {parse_date(item["date"]).weekday(): item for item in items}
    long_day = parse_date(long_run["date"]).weekday() if long_run else None
    quality_day = parse_date(quality_run["date"]).weekday() if quality_run else None
    long_metres = rounded_metres(long_km) if long_run else 0
    limit = long_metres if long_run else easy_limit
    short_days = [day for day in days if day != long_day]
    short_metres = max(0, rounded_metres(weekly_km) - long_metres)
    structured = None
    if quality_day is not None:
        if not prescription and legacy:
            existing_target = next((entry["pace"] for entry in quality_run["steps"]
                                    if entry["label"] == EFFORT_LABEL and entry["pace"]), None)
            prescription = {"family": "tempo", "level": 0, "pace": existing_target or tempo}
        if prescription:
            ordinary = easy_distances(short_days, short_metres, long_day, limit)
            reserve = sum(max(1000, distance // 20 * 10) for day, distance in ordinary.items()
                          if day != quality_day)
            if legacy:
                reserve = 1000 * (len(short_days) - 1)
            budget = short_metres - reserve
            structured = quality_workout(budget, prescription)
            if structured is None and legacy and not prescription.get("check"):
                check_pace = prescription["pace"] if prescription["family"] == "tempo" else tempo
                structured = quality_workout(budget, {"check": True, "pace": check_pace})
    easy_days = [day for day in short_days if not structured or day != quality_day]
    remaining = short_metres - (structured["metres"] if structured else 0)
    distances = easy_distances(easy_days, remaining, long_day, limit)
    result = []
    for day, item in days.items():
        if day == quality_day and structured:
            row = {key: value for key, value in item.items() if key != "easyPace"}
            result.append({**row, **structured})
            continue
        metres = long_metres if day == long_day else distances[day]
        if not metres and "id" not in item:
            continue
        kind = "Long run" if day == long_day else "Easy run"
        row = {key: value for key, value in item.items() if key != "quality"}
        row.update(kind=kind, metres=metres, steps=[step("Conversational effort", metres)])
        result.append(row)
    return result


def long_limit(event, km, weekly_km, baseline):
    if event == "marathon":
        return capped_long(km, weekly_km, baseline)
    return min(km, weekly_km * 0.43, {"5k": 12, "10k": 17, "half": 23}[event])


def next_long(event, longest, weekly_km, baseline):
    return long_limit(event, longest + min(longest * 0.1, LONG_GROWTH_KM[event]), weekly_km, baseline)


def build_prescription(plan, counts, tempo, faster):
    event = plan["event"]
    index = sum(counts.values())
    family = "intervals" if event in ("5k", "10k") and index % 3 == 2 else "tempo"
    limit = min(2, max_level(plan, family))
    level = next((tier for tier in range(limit) if counts[family, tier] < 2), limit)
    return {"family": family, "level": level, "pace": tempo if family == "tempo" else faster}


def progressive_schedule(plan, items, baseline, tempo, today, *, editable=None, start=None, benchmark=None):
    event, race = plan["event"], parse_date(plan["date"])
    race_week = monday(race)
    metadata = plan.get("raceProgress", {})
    first = start or parse_date(metadata.get("trainingStart") or min(item["date"] for item in items))
    days = metadata.get("runningDays")
    calendar = training_phases(event, first, race, days)
    phases = {week.isoformat(): phase for week, phase in calendar.items()}
    weeks = group_workouts(items)
    if not weeks:
        return [], phases
    frequency = len(days) if days else max(len(slots) for slots in weeks.values())
    taper_volumes = taper_factors(event, race)
    specific_levels = {week: index for index, week in enumerate(
        week for week, phase in calendar.items() if phase == "race-specific")}
    first_taper = race_week - (len(taper_volumes) - 1) * WEEK
    long_runs = {week: long_slot(slots, race_week) for week, slots in weeks.items()}
    def can_edit(item):
        return editable is None or item["id"] in editable

    hard_dates = {race, *(parse_date(item["date"]) for item in long_runs.values() if item)}
    retained = [item for item in items if not can_edit(item)]
    hard_dates.update(parse_date(item["date"]) for item in retained if item["kind"] in QUALITY_KINDS
                      or item["kind"] == "Long run")
    practice_dates = {parse_date(item["date"]) for item in retained if marathon_step(item)}
    benchmark = benchmark or next((result for result in metadata.get("benchmarks", [])
                                   if today - BENCHMARK_AGE <= parse_date(result["date"]) <= today), None)
    supported = race_reference(event, benchmark, baseline["weekly"]) if benchmark else None
    race_pace = practice_range(plan, supported)
    faster_pace = race_reference("5k", benchmark, baseline["weekly"]) if benchmark else None
    faster = [faster_pace, faster_pace + 10] if faster_pace else None
    weekly_cap = DISTANCES[event][-1]
    build_km = min(baseline["weekly"], weekly_cap)
    build_long = long_limit(event, baseline["longest"], build_km, baseline)
    rate = VOLUME_GROWTH[plan.get("volume", "steady")]
    build_weeks = sum(phase in ("build", "race-specific") for phase in calendar.values())
    peak_long, peak_km = build_long, build_km
    for _ in range(build_weeks):
        peak_km = min(peak_km * (1 + rate), weekly_cap)
        peak_long = next_long(event, peak_long, peak_km, baseline)
    counts = Counter()
    sessions = []
    for week, phase in calendar.items():
        if phase in ("build", "race-specific"):
            build_km = min(build_km * (1 + rate), weekly_cap)
            toward_peak = build_long + (peak_long - build_long) / build_weeks
            build_long = min(toward_peak, next_long(event, build_long, build_km, baseline))
            build_weeks -= 1
        slots = weeks.get(week, [])
        available = [item for item in slots if can_edit(item)]
        locked = [item for item in slots if not can_edit(item)]
        locked_quality = any(item["kind"] in QUALITY_KINDS or marathon_step(item) for item in locked)
        build_quality = phase == "build" or (phase == "race-specific" and event == "marathon")
        if not available:
            if build_quality:
                count_build_workouts(counts, locked)
            continue
        remaining = weeks_to_race(race, week)
        factor = taper_volumes[-1 - remaining] if phase == "taper" else 0.8 if phase == "easier" else 1
        weekly_km = build_km * factor * min(1, len(slots) / frequency)
        longest = long_runs[week]
        long_run = longest if longest in available else None
        if long_run and (race - parse_date(long_run["date"])).days < 2:
            long_run = None
        if editable is not None:
            planned = sum(item["metres"] for item in slots)
            fixed = sum(item["metres"] for item in locked)
            available_metres = min(planned - fixed, max(10 * len(available), rounded_metres(weekly_km) - fixed))
            weekly_km = available_metres / 1000
        long_km = long_limit(event, build_long * factor, weekly_km, baseline)
        if long_run and editable is not None:
            long_km = min(long_km, long_run["metres"] / 1000)
        if long_run and long_km < 0.01:
            long_run = None
        practice = (event == "marathon" and phase == "race-specific" and long_run and race_pace
                    and long_km >= 14 and baseline["longest"] >= 14 and not locked_quality
                    and all(abs((parse_date(long_run["date"]) - day).days) >= 14 for day in practice_dates))
        prescription = None
        if not practice and not locked_quality:
            if build_quality:
                prescription = build_prescription(plan, counts, tempo, faster)
            elif phase == "race-specific":
                limit = 1 if plan.get("difficulty") == "comfortable" else len(RACE_REPS[event]) - 1
                prescription = {"family": "race", "event": event, "level": min(specific_levels[week], limit),
                                "pace": race_pace}
            elif week == first_taper:
                prescription = {"family": "race", "event": event, "level": 0, "tuneUp": True, "pace": race_pace}
        quality = None
        if prescription:
            eligible = [item for item in available if item is not long_run
                        and all(abs((parse_date(item["date"]) - day).days) >= 2 for day in hard_dates)
                        and (phase != "taper" or (race - parse_date(item["date"])).days >= 3)]
            preferred = parse_date(longest["date"]) - timedelta(days=4) if longest else week + timedelta(days=2)
            quality = min(eligible, key=lambda item: (item["kind"] not in QUALITY_KINDS,
                          abs((parse_date(item["date"]) - preferred).days), item["date"]), default=None)
            if quality and quality.get("quality", {}).get("family") == prescription["family"]:
                saved = next((entry["pace"] for entry in work_steps(quality) if entry["pace"]), None)
                if saved and (not prescription["pace"] or saved[0] > prescription["pace"][0]):
                    prescription["pace"] = saved
        # Keep the easy-run cap when the long run falls outside the available dates.
        easy_limit = max(10, rounded_metres(build_long * factor))
        scheduled = training_target(available, weekly_km, long_km, long_run, quality, prescription, easy_limit=easy_limit)
        if practice:
            from marathon_goal import practice_steps

            practice_day = parse_date(long_run["date"])
            exposure = sum(day < practice_day and calendar.get(monday(day)) == "race-specific"
                           for day in practice_dates)
            row = next(item for item in scheduled if item["date"] == long_run["date"])
            row["steps"] = practice_steps(row["metres"], min(4000, 2000 + 1000 * exposure), race_pace)
            practice_dates.add(practice_day)
        if build_quality:
            count_build_workouts(counts, [*locked, *scheduled])
        hard_dates.update(parse_date(item["date"]) for item in scheduled if item["kind"] in QUALITY_KINDS)
        sessions.extend(scheduled)
    return sessions, phases


def count_build_workouts(counts, items):
    for item in items:
        quality = item.get("quality", {})
        if quality.get("family") in ("tempo", "intervals") and isinstance(quality.get("level"), int):
            counts[quality["family"], quality["level"]] += 1


def scheduled_workouts(plan, today, days, long_day, baseline, tempo):
    race = parse_date(plan["date"])
    slots = [{"date": (today + timedelta(days=offset)).isoformat(),
              "kind": "Long run" if (today.weekday() + offset) % 7 == long_day else "Easy run"}
             for offset in range((race - today).days) if (today.weekday() + offset) % 7 in days]
    sessions, phases = progressive_schedule(plan, slots, baseline, tempo, today, start=today)
    workouts = []
    for item in sessions:
        saved = workout(parse_date(item["date"]), item["kind"], item["steps"])
        if "quality" in item:
            saved["quality"] = item["quality"]
        workouts.append(saved)
    return workouts, phases


def marathon_summary(workouts, metadata):
    phases = metadata["phases"]
    active = [item for item in workouts if not item["skipped"] and item["kind"] != "Race day"]
    weeks = []
    for week, items in group_workouts(active).items():
        start = week.isoformat()
        longest = long_slot(items)
        quality = next((item for item in items if item["kind"] in QUALITY_KINDS or marathon_step(item)), None)
        weeks.append({"start": start, "phase": phases.get(start), "metres": sum(r["metres"] for r in items),
                      "longMetres": longest["metres"] if longest else 0,
                      "quality": "Marathon-pace practice" if quality and marathon_step(quality) else
                      workout_name(quality) if quality else None})
    scheduled_peak = max((item for item in active if item["kind"] == "Long run"
                          and item["date"] >= metadata.get("scheduleFrom", "")),
                         key=lambda item: (item["metres"], item["date"]), default=None)
    peak = None
    if scheduled_peak:
        peak = {key: scheduled_peak[key] for key in ("date", "metres")}
        if metadata["baseline"].get("easyPace"):
            peak["seconds"] = round(peak["metres"] * metadata["baseline"]["easyPace"] / 1000)
    baseline = metadata["baseline"]
    pace = baseline.get("easyPace")
    ceiling = min(32, 10800 / pace) if pace else 30
    if not peak or peak["metres"] < ceiling * 1000 - 10:
        reason = "Your starting mileage, available build weeks and scheduled running days set this peak."
    elif pace and ceiling < 32:
        reason = "Your recent easy pace sets a peak of about three hours on feet."
    elif not pace:
        reason = "Without comparable easy-run pace data, the planner caps the peak at 30 km."
    else:
        reason = "Your build reaches the marathon planner’s 32 km limit."
    if not peak or peak["metres"] < 24000:
        reason += " A longer build may give you more time to develop marathon endurance."
    return {"baseline": baseline, "weeks": weeks, "peak": peak, "reason": reason}


def current_tempo(plan):
    if pace := plan.get("marathon", {}).get("tempoPace"):
        return pace
    return next((entry["pace"] for item in reversed(plan["workouts"]) for entry in item["steps"]
                 if entry["label"] == EFFORT_LABEL and entry.get("pace")), None)


def upgrade_schedule(plan, matches, today, baseline):
    eligible = [item for item in plan["workouts"] if item["date"] > today.isoformat()
                and not item["skipped"] and item["id"] not in matches and item["kind"] != "Race day"]
    if not eligible:
        raise ValueError("There are no upcoming marathon workouts to rebuild.")
    tempo = current_tempo(plan)
    first = full_week(today + timedelta(days=1))
    eligible = [item for item in eligible if item["date"] >= first.isoformat()]
    if not eligible:
        raise ValueError("There are no full training weeks left to rebuild.")
    metadata = {"qualityLevels": {}, **plan.get("marathon", {})}
    sessions, phases = progressive_schedule(plan, eligible, baseline, tempo, today, start=first)
    past = {week: phase for week, phase in metadata.get("phases", {}).items() if week < first.isoformat()}
    return sessions, {**metadata, "baseline": baseline, "tempoPace": tempo,
                      "phases": {**past, **phases}, "scheduleFrom": first.isoformat(),
                      "checkIns": metadata.get("checkIns", {})}


def review_week(state, today, zone, matches):
    plan = state["plan"]
    if not plan or plan["event"] != "marathon" or plan["date"] < today.isoformat():
        return None
    start = monday(today) - WEEK
    end = start + timedelta(days=6)
    runs = recent_runs(state, end, 7)
    active = [item for item in plan["workouts"] if not item["skipped"] and item["kind"] != "Race day"]
    planned = [item for item in active if start.isoformat() <= item["date"] <= end.isoformat()]
    target_start = full_week(today)
    if target_start == today and recent_runs(state, today, 1):
        target_start += WEEK
    next_week = target_start + WEEK
    eligible = [item for item in active if target_start.isoformat() <= item["date"] < next_week.isoformat()
                and item["id"] not in matches]
    if monday(parse_date(plan["date"])) <= target_start:
        eligible = []
    last_sync = synced_date(state, zone)
    check_in = plan.get("marathon", {}).get("checkIns", {}).get(start.isoformat())
    if check_in:
        status = "reviewed"
    elif not planned or not eligible:
        status = "upcoming" if not planned else "taper"
    elif not last_sync or last_sync <= end or today - last_sync > WEEK:
        status = "sync"
    elif not runs:
        status = "no_runs"
    elif sum(run["metres"] for run in runs) < 1000:
        status = "insufficient"
    else:
        status = "ready"
    summary = {"start": start.isoformat(), "end": end.isoformat(), "targetStart": target_start.isoformat(),
               "plannedMetres": sum(item["metres"] for item in planned),
               "completedMetres": sum(run["metres"] for run in runs),
               "longestMetres": max((run["metres"] for run in runs), default=0),
               "runCount": len(runs), "status": status, "checkIn": check_in}
    return summary, eligible


def weekly_schedule(state, today, zone, matches, recovery, missed_reason=None):
    if recovery not in RECOVERY_OPTIONS:
        raise ValueError("Choose how you recovered last week.")
    if missed_reason not in (None, "schedule", "other"):
        raise ValueError("Choose why you missed training.")
    reviewed = review_week(state, today, zone, matches)
    if not reviewed or reviewed[0]["status"] not in ("ready", "no_runs"):
        raise ValueError("A weekly adjustment is unavailable. Check the latest weekly review.")
    summary, items = reviewed
    check_in = {key: summary[key] for key in ("start", "end", "targetStart")}
    check_in.update(recovery=recovery, missedReason=missed_reason)
    if summary["status"] == "no_runs":
        return [], {**check_in, "decision": "ease" if recovery == "extra_recovery" else "hold",
                    "reason": "Resume with easy running and review after you have new runs on Garmin."}
    plan = state["plan"]
    metadata = plan.get("marathon", {})
    phases = metadata.get("phases", {})
    phase = phases.get(summary["targetStart"])
    completed = summary["completedMetres"]
    if recovery == "extra_recovery":
        decision = "ease"
        factor = 0.8
        reason = "You needed more recovery. Cut back on distance and keep the week easy."
    elif missed_reason == "schedule":
        decision = "hold"
        factor = 1
        reason = "Keep your workout level steady after a scheduling conflict and use the planned mileage as a ceiling."
    elif completed < 0.85 * summary["plannedMetres"]:
        decision = "hold"
        factor = 1
        reason = "Hold around the distance you completed last week before building again."
    elif phase in ("easier", "taper"):
        decision = "hold"
        factor = 1
        reason = "Keep the planned lighter week to allow time for recovery."
    else:
        decision = "build"
        factor = 1 + VOLUME_GROWTH[plan.get("volume", "steady")]
        reason = "You completed most of your mileage and recovered well. Build within the planned progression."
        if phases.get(summary["start"]) == "easier":
            last_build = parse_date(summary["start"]) - WEEK
            while phases.get(last_build.isoformat()) == "easier":
                last_build -= WEEK
            if phases.get(last_build.isoformat()) in ("base", "build", "race-specific"):
                end = last_build + timedelta(days=6)
                previous = sum(run["metres"] for run in recent_runs(state, end, 7))
                expected = sum(item["metres"] for item in plan["workouts"] if not item["skipped"]
                               and last_build.isoformat() <= item["date"] <= end.isoformat())
                previous_check = metadata.get("checkIns", {}).get(last_build.isoformat(), {})
                if expected and previous >= 0.85 * expected and previous_check.get("recovery") != "extra_recovery":
                    completed = max(completed, min(previous, expected))
                    reason = "You completed the easier week and recovered well. Resume from your last build week."
    planned = sum(item["metres"] for item in items)
    target = min(completed * factor, planned * (0.8 if decision == "ease" else 1))
    if decision == "build" and planned - target <= 10:
        target = planned
    long_run = long_slot(items)
    longest = max((run["metres"] for run in recent_runs(state, today, 30)), default=0) / 1000
    long_limit = longest + min(longest * 0.10, 2) if decision == "build" else longest * factor
    long_km = min(long_run["metres"] / 1000, long_limit) if long_run else 0
    long_km = capped_long(long_km, target / 1000, metadata.get("baseline", {}))
    quality = next((item for item in items if item["kind"] in QUALITY_KINDS), None) if decision != "ease" else None
    tempo = current_tempo(plan)
    legacy = not plan.get("raceProgress", {}).get("trainingStart")
    prescription = None
    if quality and is_tempo_check(quality):
        prescription = {"check": True, "pace": work_steps(quality)[0]["pace"] or tempo}
    elif quality and quality.get("quality", {}).get("family") in ("tempo", "intervals"):
        reduced = (parse_date(plan["date"]) - parse_date(quality["date"])).days < 28
        prescription = quality_prescription(plan, quality["quality"]["family"], today, tempo, reduced)
        if not legacy:
            prescription["level"] = quality["quality"]["level"]
        if not legacy or decision == "hold":
            prescription["pace"] = work_steps(quality)[0]["pace"] or prescription["pace"]
    if quality and is_tune_up(quality):
        prescription = {"family": "race", "event": "marathon", "level": 0, "tuneUp": True,
                        "pace": work_steps(quality)[0]["pace"]}
    proposed = training_target(items, target / 1000, long_km, long_run, quality, prescription,
                               tempo=tempo, legacy=legacy)
    block = marathon_step(long_run) if long_run else None
    if block and decision != "ease" and long_km >= 14:
        from marathon_goal import practice_steps

        row = next(item for item in proposed if item["id"] == long_run["id"])
        row["steps"] = practice_steps(row["metres"], block["metres"], block["pace"])
    return proposed, {**check_in, "decision": decision, "reason": reason}
