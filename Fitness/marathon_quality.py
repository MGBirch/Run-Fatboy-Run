from datetime import timedelta
from math import ceil

from planner import parse_date, step
from race_profiles import RACE_REPS
from run_review import EFFORT_LABEL, INTERVAL_LABEL, RACE_PACE_LABEL, felt_weak, marathon_step


QUALITY_KINDS = {"Tempo intervals", "Faster intervals", "Race pace intervals"}
KINDS = {"tempo": "Tempo intervals", "intervals": "Faster intervals", "race": "Race pace intervals"}
LABELS = {"tempo": EFFORT_LABEL, "intervals": INTERVAL_LABEL, "race": RACE_PACE_LABEL}
TEMPLATES = {"tempo": ((3, 800), (3, 1000), (3, 1200), (2, 2000)),
             "intervals": ((4, 400), (5, 400), (5, 500))}
RECOVERY_METRES = {"tempo": 300, "intervals": 250, "race": 300}
LEVEL_LIMITS = {"comfortable": {"tempo": 1, "intervals": 1},
                "balanced": {"tempo": 2, "intervals": 2},
                "challenging": {"tempo": 3, "intervals": 2}}
EVIDENCE_DAYS = 84
WARMUP_METRES = 1500
COOLDOWN_METRES = 1200


def race_specific(race, day):
    return 28 <= (race - day).days <= 56


def max_level(plan, family):
    return LEVEL_LIMITS[plan.get("difficulty", "balanced")][family]


def interval_pace(plan, today, tempo):
    metadata = plan.get("marathon", {})
    benchmarks = [result for key in ("qualityBenchmark", "goalBenchmark")
                  if (result := metadata.get(key))
                  and today - timedelta(days=EVIDENCE_DAYS) <= parse_date(result["date"]) <= today]
    if not benchmarks:
        return None
    result = max(benchmarks, key=lambda result: (result["date"], result is metadata.get("goalBenchmark")))
    pace = ceil(result["seconds"] * (10000 / result["metres"]) ** 1.07 / 10)
    if pace < 150 or pace + 10 > 1200 or (tempo and pace >= tempo[0]):
        return None
    return [pace, pace + 10]


def quality_prescription(plan, family, today, tempo, reduced=False):
    approved = plan.get("marathon", {}).get("qualityLevels", {}).get(family, 0)
    level = 0 if reduced else min(approved, max_level(plan, family))
    target = tempo if family == "tempo" else interval_pace(plan, today, tempo)
    return {"family": family, "level": level, "pace": target}


def quality_workout(metres, prescription):
    check = prescription.get("check")
    tune_up = prescription.get("tuneUp")
    family = "tempo" if check else prescription["family"]
    event = prescription.get("event")
    if check or tune_up:
        templates = ((2, 400), (2, 600)) if check else ((2, 400),)
        warmup, cooldown = 1200, 1000
    else:
        templates = RACE_REPS[event] if family == "race" else TEMPLATES[family]
        warmup, cooldown = WARMUP_METRES, COOLDOWN_METRES
    recovery = RECOVERY_METRES[family]
    for level in range(1 if check else prescription["level"], -1, -1):
        count, rep = templates[level]
        total = warmup + count * rep + (count - 1) * recovery + cooldown
        if metres < total:
            continue
        steps = [step("Warm up", warmup)]
        for index in range(count):
            if index:
                steps.append(step("Easy jog", recovery))
            steps.append(step(LABELS[family], rep, prescription.get("pace")))
        steps.append(step("Cool down", cooldown))
        quality = {"family": family, "check": True} if check else {"family": family, "level": level}
        if tune_up:
            quality["tuneUp"] = True
        if event:
            quality["event"] = event
        return {"kind": KINDS[family], "steps": steps, "metres": total, "quality": quality}
    return None


def work_steps(item):
    return [step for step in item["steps"] if step["label"] in LABELS.values()]


def is_tempo_check(item):
    return item.get("quality", {}).get("check", False)


def is_tune_up(item):
    return item.get("quality", {}).get("tuneUp", False)


def workout_name(item):
    if is_tune_up(item):
        return "Race-pace tune-up"
    return "Short tempo check" if is_tempo_check(item) else item["kind"]


def weekly_pace_report(plan, week, reviews, synced):
    sessions = []
    for item in plan["workouts"]:
        if not week["start"] <= item["date"] <= week["end"]:
            continue
        block = marathon_step(item)
        reps = [block] if block else work_steps(item)
        if not reps:
            continue
        result = reviews.get(item["id"])
        recorded = []
        if item["skipped"]:
            status = "skipped"
        elif result:
            recorded = [result["marathonBlock"]] if block else result.get("reps", [])
            status = "recorded" if any(rep["status"] != "missing" for rep in recorded) else "pending"
        else:
            status = "missed" if synced else "sync"
        kind = "Marathon-pace practice" if block else workout_name(item)
        session = {"id": item["id"], "date": item["date"], "kind": kind, "status": status, "planned": reps,
                   "recorded": recorded, "effort": result.get("effort") if result else None}
        if result and result.get("garminCheckIn"):
            session["garminCheckIn"] = result["garminCheckIn"]
        sessions.append(session)
    return sessions


def as_easy(item):
    easy = {key: value for key, value in item.items() if key != "quality"}
    return {**easy, "kind": "Easy run", "steps": [step("Conversational effort", item["metres"])]}


def signature(item):
    return [(step["label"], step["metres"], step["pace"]) for step in item["steps"]
            if step["label"] in {*LABELS.values(), "Easy jog"}]


def quality_evidence(state, today, matches, reviews, week, workout):
    profile = signature(workout)
    reps = work_steps(workout)
    check_ins = state["plan"].get("marathon", {}).get("checkIns", {})
    first = (today - timedelta(days=EVIDENCE_DAYS - 1)).isoformat()
    sessions = []
    for item in state["plan"]["workouts"]:
        if item["skipped"] or item.get("quality") != workout["quality"] or signature(item) != profile:
            continue
        activity_id = matches.get(item["id"])
        run = state["activities"].get(activity_id)
        day = run["date"] if run else item["date"]
        if not first <= day <= week["end"]:
            continue
        day_parsed = parse_date(day)
        monday = (day_parsed - timedelta(days=day_parsed.weekday())).isoformat()
        recovery = week if monday == week["start"] else check_ins.get(monday, {})
        result = reviews.get(item["id"], {})
        splits = result.get("reps", [])
        scored = [(planned["pace"], actual["pace"]) for planned, actual in zip(reps, splits)
                  if actual["status"] in ("in_range", "fast", "slow", "recorded")]
        near = sum(bool(target and target[0] - 5 <= pace <= target[-1] + 5) for target, pace in scored)
        splits_pace = [pace for _, pace in scored]
        effort = result.get("effort")
        check_in = result.get("garminCheckIn")
        recovered = recovery.get("recovery") == "recovered"
        success = (len(scored) == len(reps) and near * 5 >= len(reps) * 4 and recovered
                   and effort in ("easy", "moderate") and not felt_weak(check_in))
        session = {"date": day, "workoutId": item["id"], "reps": len(reps), "completed": len(scored),
                   "nearTarget": near, "paceSpread": max(splits_pace) - min(splits_pace) if splits_pace else None,
                   "effort": effort, "recovered": recovered, "success": success}
        if check_in:
            session["garminCheckIn"] = check_in
        sessions.append(session)
    return sorted(sessions, key=lambda item: (item["date"], item["workoutId"]), reverse=True)


def progress_quality(state, today, matches, reviews, week, proposed, tempo_insight):
    workout = next((item for item in proposed if item.get("quality") and not is_tempo_check(item)), None)
    if not workout or workout["quality"]["family"] == "race":
        return proposed, None
    plan = state["plan"]
    family = workout["quality"]["family"]
    level = workout["quality"]["level"]
    pace = work_steps(workout)[0]["pace"]
    required = 3 if family == "tempo" else 2
    evidence = quality_evidence(state, today, matches, reviews, week, workout)[:required]
    result = {"family": family, "required": required, "evidence": evidence,
              "ready": sum(item["success"] for item in evidence)}
    if week["decision"] != "build":
        reason = "Hold the current workout level until a completed build week supports progressing."
    elif parse_date(plan["date"]) - parse_date(workout["date"]) < timedelta(weeks=4):
        reason = "Keep this session shorter as the taper approaches."
    elif not pace:
        reason = "A pace target and complete Garmin reps are needed to confirm progression."
    elif level >= min(2, max_level(plan, family)):
        reason = "Keep this workout at the highest level for your selected difficulty."
    elif family == "tempo" and tempo_insight == "suggestion":
        reason = "Pace Insights has a pace change to review. Keep the rep distance steady for now."
    elif result["ready"] < required:
        reason = f"Repeat this level until {required} comparable sessions are in range with good effort and recovery."
    else:
        easy = max((item for item in proposed if item["kind"] == "Easy run"), key=lambda item: item["metres"], default=None)
        budget = workout["metres"] + (max(0, easy["metres"] - 1000) if easy else 0)
        alternative = quality_workout(budget, {"family": family, "level": level + 1, "pace": pace})
        if alternative and alternative["quality"]["level"] > level:
            result["level"] = level + 1
            reason = "Your recent reps and recovery support longer reps at the same pace."
            distance = alternative["metres"] - workout["metres"]
            if distance > 0 and easy:
                reduced = as_easy({**easy, "metres": easy["metres"] - distance})
                proposed = [reduced if item["id"] == easy["id"] else item for item in proposed]
            proposed = [{**item, **alternative} if item["id"] == workout["id"] else item for item in proposed]
        else:
            reason = "Repeat this workout within the distance planned for next week."
    return proposed, {**result, "reason": reason}
