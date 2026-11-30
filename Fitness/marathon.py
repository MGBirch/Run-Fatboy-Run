from collections import defaultdict
from datetime import datetime, timedelta
from math import floor
from statistics import median

from marathon_quality import QUALITY_KINDS, is_tempo_check, interval_pace, quality_prescription, quality_workout, work_steps
from planner import number, parse_date, step, weekday_distances, workout
from race_profiles import phase_prescription, practice_range, race_reference, specific_week
from run_review import EFFORT_LABEL, marathon_step


WEEK = timedelta(days=7)
VOLUME_GROWTH = {"gradual": 0.05, "steady": 0.07, "progressive": 0.09}
WEEKLY_LIMIT = 65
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
                and state["runEfforts"].get(activity_id) == "easy" and run["metres"] >= 5000 and run["seconds"] > 0):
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


def training_target(items, weekly_km, long_km, long_run, quality_run, prescription=None, *, tempo=None):
    days = {parse_date(item["date"]).weekday(): item for item in items}
    long_day = parse_date(long_run["date"]).weekday() if long_run else None
    quality_day = parse_date(quality_run["date"]).weekday() if quality_run else None
    long_metres = rounded_metres(long_km) if long_run else 0
    short_days = [day for day in days if day != long_day]
    short_metres = max(0, rounded_metres(weekly_km) - long_metres)
    structured = None
    if quality_day is not None:
        if not prescription:
            existing_target = next((entry["pace"] for entry in quality_run["steps"]
                                    if entry["label"] == EFFORT_LABEL and entry["pace"]), None)
            prescription = {"family": "tempo", "level": 0, "pace": existing_target or tempo}
        budget = short_metres - 1000 * (len(short_days) - 1)
        structured = quality_workout(budget, prescription)
        if structured is None and not prescription.get("check"):
            check_pace = prescription["pace"] if prescription["family"] == "tempo" else tempo
            structured = quality_workout(budget, {"check": True, "pace": check_pace})
    easy_days = [day for day in short_days if not structured or day != quality_day]
    remaining = short_metres - (structured["metres"] if structured else 0)
    # Preserve the long run as the longest easy run. A tight week can finish below its ceiling.
    distances = weekday_distances(easy_days, long_day, None, remaining / 1000, unit=10)
    if long_run:
        distances = {day: min(metres, long_metres) for day, metres in distances.items()}
    result = []
    for day, item in days.items():
        if day == quality_day and structured:
            row = {key: value for key, value in item.items() if key != "easyPace"}
            result.append({**row, **structured})
            continue
        metres = long_metres if day == long_day else distances[day]
        if not metres:
            if "id" not in item:
                continue
            result.append(item)
            continue
        kind = "Long run" if day == long_day and metres else "Easy run"
        row = {key: value for key, value in item.items() if key != "quality"}
        row.update(kind=kind, metres=metres, steps=[step("Conversational effort", metres)])
        result.append(row)
    return result


def next_build(weekly, longest, baseline, rate):
    weekly = rounded_metres(min(weekly * (1 + rate), WEEKLY_LIMIT)) / 1000
    longest = capped_long(longest + min(longest * 0.1, 2), weekly, baseline)
    return weekly, rounded_metres(longest) / 1000


def progressive_schedule(plan, items, baseline, tempo, today):
    race = parse_date(plan["date"])
    race_week = monday(race)
    weeks = group_workouts(items)
    long_runs = {week: long_slot(slots, race_week) for week, slots in weeks.items()}
    last_peak_week = max((week for week, item in long_runs.items() if item
                          and parse_date(item["date"]) <= race - timedelta(days=21)), default=None)
    long_dates = [parse_date(item["date"]) for item in long_runs.values() if item]
    build_km = rounded_metres(min(baseline["weekly"], WEEKLY_LIMIT)) / 1000
    build_long = rounded_metres(capped_long(baseline["longest"], build_km, baseline)) / 1000
    rate = VOLUME_GROWTH[plan.get("volume", "steady")]
    difficulty = plan.get("difficulty", "balanced")
    easier_weeks = set()
    if last_peak_week:
        for index, week in enumerate(weeks):
            if week < last_peak_week and (index % 4 == 3 or len(weeks[week]) < 3):
                easier_weeks.add(week)
        if list(weeks).index(last_peak_week) % 4 == 3:
            easier_weeks.add(last_peak_week - WEEK)
    total_build_weeks = sum(last_peak_week is not None and week <= last_peak_week and week not in easier_weeks
                            for week in weeks)
    peak_km, peak_long = build_km, build_long
    for _ in range(total_build_weeks - 1):
        peak_km, peak_long = next_build(peak_km, peak_long, baseline, rate)
    if total_build_weeks > 1 and build_long == peak_long:
        build_long = rounded_metres(build_long * 0.95) / 1000
    phases, sessions = {}, []
    build_count = 0
    eligible_count = 0
    rotation = 0
    benchmark = next(iter(plan.get("raceProgress", {}).get("benchmarks", [])), None)
    supported = race_reference("marathon", benchmark, baseline["weekly"]) if benchmark else None
    target_pace = practice_range(plan, supported)
    practice_day = None
    for week, slots in weeks.items():
        long_run = long_runs[week]
        if last_peak_week is None or week > last_peak_week:
            phase = "taper"
            factor = 0.35 if week == race_week else 0.50 if week == race_week - WEEK else (
                0.60 if week == race_week - 2 * WEEK and last_peak_week
                and last_peak_week < race_week - 3 * WEEK else 0.75)
            weekly_km, long_km = build_km * factor, build_long * factor * 0.8
            if week == race_week:
                weekly_km *= (race - week).days / 7
        elif week in easier_weeks:
            phase = "easier"
            weekly_km, long_km = build_km * 0.8, build_long * 0.8
        else:
            if build_count:
                build_km, possible_long = next_build(build_km, build_long, baseline, rate)
                remaining = total_build_weeks - build_count
                toward_peak = build_long + (peak_long - build_long) / remaining
                build_long = min(possible_long, rounded_metres(toward_peak) / 1000)
            phase = "build" if build_km >= 30 and build_long >= 14 else "base"
            weekly_km, long_km = build_km, build_long
            build_count += 1
        phases[week.isoformat()] = phase
        weekly_km *= min(1, len(slots) / 3) if week != race_week else 1
        long_km = capped_long(long_km, weekly_km, baseline)
        prescription = None
        early = False
        quality = None
        if phase != "taper":
            eligible = [item for item in slots if all(abs((parse_date(item["date"]) - day).days) >= 2
                                                     for day in long_dates)]
            preferred = parse_date(long_run["date"]) - timedelta(days=4) if long_run else week
            quality = min(eligible, key=lambda item: (item["kind"] not in QUALITY_KINDS,
                          abs((parse_date(item["date"]) - preferred).days)), default=None)
        practice = (phase == "build" and long_run and long_km >= 14 and baseline["longest"] >= 14 and target_pace
                    and specific_week("marathon", race, week) is not None
                    and (practice_day is None or week - practice_day >= 2 * WEEK))
        if practice:
            quality = None
        if quality:
            regular = phase == "build" and (difficulty != "comfortable" or eligible_count % 2 == 0)
            if phase == "build":
                eligible_count += 1
            if regular:
                reference = parse_date((long_run or quality)["date"])
                early = specific_week("marathon", race, reference) is None
                prescription = phase_prescription(plan, reference, phase, rotation, tempo, None,
                                                  interval_pace(plan, today, tempo))
                family = prescription["family"]
                approved = plan.get("marathon", {}).get("qualityLevels", {}).get(family, 0)
                prescription["level"] = max(approved, prescription["level"])
                if (race - reference).days < 28:
                    prescription["level"] = 0
            else:
                prescription = {"check": True, "pace": tempo}
        scheduled = training_target(slots, weekly_km, long_km, long_run, quality, prescription, tempo=tempo)
        if practice:
            from marathon_goal import practice_steps

            row = next(item for item in scheduled if item["date"] == long_run["date"])
            row["steps"] = practice_steps(row["metres"], 2000, target_pace)
            practice_day = week
        if early and any(item.get("quality") and not is_tempo_check(item) for item in scheduled):
            rotation += 1
        sessions.extend(scheduled)
    return sessions, phases


def new_schedule(plan, today, days, long_day, baseline, tempo, benchmark):
    race = parse_date(plan["date"])
    slots = []
    week = full_week(today)
    while week <= race:
        for weekday in sorted(days):
            day = week + timedelta(days=weekday)
            if day < race:
                kind = "Long run" if weekday == long_day else "Easy run"
                slots.append({"date": day.isoformat(), "kind": kind})
        week += WEEK
    metadata = {"baseline": baseline, "tempoPace": tempo, "qualityLevels": {},
                "scheduleFrom": full_week(today).isoformat(), "checkIns": {}}
    if benchmark:
        metadata["qualityBenchmark"] = benchmark
    sessions, metadata["phases"] = progressive_schedule({**plan, "marathon": metadata}, slots, baseline, tempo, today)
    workouts = []
    for item in sessions:
        saved = workout(parse_date(item["date"]), item["kind"], item["steps"])
        if "quality" in item:
            saved["quality"] = item["quality"]
        workouts.append(saved)
    return workouts, metadata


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
                      "Short tempo check" if quality and is_tempo_check(quality) else
                      quality["kind"] if quality else None})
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
    sessions, phases = progressive_schedule({**plan, "marathon": metadata}, eligible, baseline, tempo, today)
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
            if phases.get(last_build.isoformat()) in ("base", "build"):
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
    long_run = long_slot(items)
    longest = max((run["metres"] for run in recent_runs(state, today, 30)), default=0) / 1000
    long_limit = longest + min(longest * 0.10, 2) if decision == "build" else longest * factor
    long_km = min(long_run["metres"] / 1000, long_limit) if long_run else 0
    long_km = capped_long(long_km, target / 1000, metadata.get("baseline", {}))
    quality = next((item for item in items if item["kind"] in QUALITY_KINDS), None) if decision != "ease" else None
    tempo = current_tempo(plan)
    prescription = None
    if quality and is_tempo_check(quality):
        prescription = {"check": True, "pace": work_steps(quality)[0]["pace"] or tempo}
    elif quality and quality.get("quality"):
        reduced = (parse_date(plan["date"]) - parse_date(quality["date"])).days < 28
        prescription = quality_prescription(plan, quality["quality"]["family"], today, tempo, reduced)
        if decision == "hold":
            # Keep the approved pace on an existing session when the runner needs a hold week.
            prescription["pace"] = work_steps(quality)[0]["pace"] or prescription["pace"]
    proposed = training_target(items, target / 1000, long_km, long_run, quality, prescription, tempo=tempo)
    block = marathon_step(long_run) if long_run else None
    if block and decision != "ease" and long_km >= 14:
        from marathon_goal import practice_steps

        row = next(item for item in proposed if item["id"] == long_run["id"])
        row["steps"] = practice_steps(row["metres"], block["metres"], block["pace"])
    return proposed, {**check_in, "decision": decision, "reason": reason}
