from datetime import timedelta
from math import ceil

from marathon import group_workouts, long_slot, monday, recent_runs, weekly_schedule
from marathon_quality import QUALITY_KINDS, as_easy, race_specific
from planner import DISTANCES, duration_minutes, number, parse_date, step
from race_profiles import specific_week
from run_review import MARATHON_PACE_LABEL, felt_weak, marathon_step


MARATHON_METRES = DISTANCES["marathon"][0]
BENCHMARK_METRES = {event: DISTANCES[event][0] for event in ("10k", "half", "marathon")}
BENCHMARK_AGE = timedelta(weeks=12)
PRACTICE_INTERVAL = timedelta(weeks=2)
PRACTICE_CUTOFF = timedelta(weeks=4)


def goal_details(plan):
    if not plan or plan["event"] != "marathon" or not plan.get("goal"):
        return None
    seconds = round(plan["goal"] * 60)
    return {"seconds": seconds, "pace": round(seconds * 1000 / MARATHON_METRES)}


def recent_benchmark(day, today):
    return today - BENCHMARK_AGE <= parse_date(day) <= today


def benchmark_distance(metres):
    return next((distance for distance in BENCHMARK_METRES.values()
                 if abs(metres - distance) <= distance * 0.02), None)


def make_benchmark(values, today, activity=None):
    if activity:
        date = activity["date"]
        metres = benchmark_distance(activity["metres"])
        seconds = activity["elapsedSeconds"]
    else:
        date = values.get("date")
        distance = values.get("distance")
        metres = BENCHMARK_METRES.get(distance) if isinstance(distance, str) else None
        seconds = round(duration_minutes(values.get("minutes"), 8, 900, "finish time") * 60)
    if not metres:
        raise ValueError("Choose a 10K, half marathon or marathon result.")
    if not recent_benchmark(date, today):
        raise ValueError("Choose a result from the past 12 weeks.")
    number(seconds * 1000 / metres, 150, 1200, "result seconds per km")
    return {"date": date, "metres": metres, "seconds": seconds, "activityId": activity["id"] if activity else None}


def supported_pace(goal, benchmark):
    metres, seconds = benchmark["metres"], benchmark["seconds"]
    if metres == MARATHON_METRES:
        reference = round(seconds * 1000 / metres)
    else:
        reference = ceil(seconds * (MARATHON_METRES / metres) ** 1.07 * 1000 / MARATHON_METRES + 10)
    return max(goal["pace"], reference)


def practice_window(plan, day):
    race = parse_date(plan["date"])
    metadata = plan.get("marathon", {})
    phase = metadata.get("phases", {}).get(monday(day).isoformat())
    if plan.get("raceProgress", {}).get("trainingStart"):
        return phase == "race-specific" and (race - day).days >= 21
    in_window = (specific_week("marathon", race, day) is not None
                 if plan.get("raceProgress", {}).get("benchmarks") else
                 race_specific(race, day) if "qualityLevels" in metadata else race - day >= PRACTICE_CUTOFF)
    return in_window and phase == "build"


def practice_steps(long_metres, practice_metres, pace):
    easy = long_metres - practice_metres
    warm_up = (easy // 20) * 10
    return [step("Easy warm up", warm_up), step(MARATHON_PACE_LABEL, practice_metres, pace),
            step("Easy finish", easy - warm_up)]


def latest_long_metres(state, today):
    return max((run["metres"] for run in recent_runs(state, today, 30)), default=0)


def session_day(state, matches, item):
    activity = state["activities"].get(matches.get(item["id"]))
    return parse_date(activity["date"] if activity else item["date"])


def practice_history(state, today, matches, reviews, current_week=None):
    plan = state["plan"]
    check_ins = plan.get("marathon", {}).get("checkIns", {})
    history = []
    for item in plan["workouts"]:
        block = marathon_step(item)
        if not block or item["skipped"]:
            continue
        day = session_day(state, matches, item)
        if not today - timedelta(weeks=6) <= day <= today:
            continue
        week = monday(day).isoformat()
        completed_week = current_week if current_week and week == current_week["start"] else check_ins.get(week, {})
        result = reviews.get(item["id"], {})
        good = (result.get("marathonBlock", {}).get("status") == "in_range"
                and completed_week.get("recovery") == "recovered" and not felt_weak(result.get("garminCheckIn")))
        history.append({"date": day, "block": block, "good": good})
    return sorted(history, key=lambda item: item["date"], reverse=True)


def practice_recommendation(state, today, matches, reviews, proposed, week):
    plan = state["plan"]
    goal = goal_details(plan)
    if not goal:
        return None
    if week["decision"] == "ease":
        return {"reason": "Keep the long run easy while you recover."}
    benchmark = plan.get("marathon", {}).get("goalBenchmark")
    if not benchmark or not recent_benchmark(benchmark["date"], today):
        return {"reason": "Add a recent race or time-trial result to set your practice pace."}
    if week["decision"] != "build":
        return {"reason": "Keep building consistency and recovering well before adding a pace block."}
    longest = latest_long_metres(state, today)
    if longest < 14000:
        return {"reason": "Complete a 14 km long run before adding marathon-pace practice."}
    if not plan.get("marathon", {}).get("phases"):
        return {"reason": "Use Preview marathon upgrade in Manage plan to identify your build weeks."}
    long_run = long_slot(proposed)
    if not long_run or long_run["metres"] < 14000:
        return {"reason": "Wait for a week with a long run of at least 14 km."}
    day = parse_date(long_run["date"])
    if not practice_window(plan, day):
        if "qualityLevels" in plan.get("marathon", {}) and parse_date(plan["date"]) - day > timedelta(weeks=8):
            return {"reason": "Marathon-pace practice starts in the race-specific build, eight weeks before race day."}
        return {"reason": "Pace blocks fit in build weeks with at least four weeks to race day."}
    if any(abs(session_day(state, matches, item) - day) < PRACTICE_INTERVAL for item in plan["workouts"]
           if item["id"] != long_run["id"] and not item["skipped"] and marathon_step(item)):
        return {"reason": "Space marathon-pace practice at least two weeks apart."}

    long_metres = min(long_run["metres"], (longest // 10) * 10)
    limit = min(6000, (long_metres // 30) * 10)
    reference = supported_pace(goal, benchmark)
    metres = 2000
    pace = reference
    reason = "Start with a short block at your current practice pace."
    history = practice_history(state, today, matches, reviews, week)
    if history:
        last = history[0]
        metres, pace = last["block"]["metres"], last["block"]["pace"][0]
        successes = sum(item["good"] and item["block"]["pace"][0] == pace for item in history)
        if reference > pace:
            metres, pace = 2000, reference
            reason = "Use a shorter block at the pace supported by your current benchmark."
        elif not last["good"]:
            reason = "Repeat the block until Garmin records it in range and you recover well."
        elif limit < metres:
            reason = "Shorten this block to fit the planned long run."
        elif reference < pace and successes >= 2:
            pace = max(reference, pace - 5)
            reason = "Your benchmark and recent blocks support practising a little closer to goal pace."
        elif limit == metres:
            reason = "Repeat this block within the practice distance limit for the long run."
        else:
            metres += 1000
            reason = "Extend the block at the same pace after completing it in range and recovering well."
    return {"reason": reason, "workoutId": long_run["id"], "date": long_run["date"], "longMetres": long_metres,
            "metres": min(metres, limit), "pace": [pace, pace + 10]}


def apply_practice(items, workout_id, long_metres, practice_metres, pace):
    updated = []
    for item in items:
        if item["id"] == workout_id:
            item = {**item, "metres": long_metres, "steps": practice_steps(long_metres, practice_metres, pace)}
        elif item["kind"] in QUALITY_KINDS:
            item = as_easy(item)
        updated.append(item)
    return updated


def practice_schedule(state, today, matches, reviews, proposed, week):
    recommendation = practice_recommendation(state, today, matches, reviews, proposed, week)
    if not recommendation or "metres" not in recommendation:
        return proposed, recommendation
    updated = apply_practice(proposed, recommendation["workoutId"], recommendation["longMetres"],
                             recommendation["metres"], recommendation["pace"])
    return updated, recommendation


def retain_practice_on_upgrade(state, today, proposed, metadata):
    plan = state["plan"]
    approved = {item["id"]: block for item in plan["workouts"] if (block := marathon_step(item))}
    if not approved:
        return proposed
    updated_plan = {**plan, "marathon": metadata}
    longest = latest_long_metres(state, today)
    updated = []
    for items in group_workouts(proposed).values():
        long_run = long_slot(items)
        if long_run and (block := approved.get(long_run["id"])) and practice_window(updated_plan, parse_date(long_run["date"])):
            metres = min(long_run["metres"], (longest // 10) * 10)
            if metres >= max(14000, 3 * block["metres"]):
                items = apply_practice(items, long_run["id"], metres, block["metres"], block["pace"])
        updated.extend(items)
    return updated


def goal_progress(state, today, zone, matches, reviews, weekly_review, excluded):
    plan = state["plan"]
    goal = goal_details(plan)
    if not goal:
        return None
    benchmark = plan.get("marathon", {}).get("goalBenchmark")
    current = bool(benchmark and recent_benchmark(benchmark["date"], today))
    activity_ids = [run["id"] for run in state["activities"].values()
                    if run["id"] not in excluded and recent_benchmark(run["date"], today)
                    and benchmark_distance(run["metres"])]
    pace = None
    if not current:
        reason = "Add a recent result to set a practice pace. Keep your base runs conversational."
    elif latest_long_metres(state, today) < 14000:
        reason = "Build toward a completed 14 km long run before adding a pace block."
    elif not plan.get("marathon", {}).get("phases"):
        reason = "Use Preview marathon upgrade in Manage plan to identify your build weeks."
    else:
        reason = "Use Weekly review to see when your next long run is ready for a pace block."
    if current:
        reference = supported_pace(goal, benchmark)
        history = practice_history(state, today, matches, reviews)
        upcoming = next((marathon_step(item) for item in plan["workouts"] if not item["skipped"]
                         and item["date"] >= today.isoformat() and item["id"] not in matches and marathon_step(item)), None)
        start = reference
        if upcoming:
            start = upcoming["pace"][0]
        elif history:
            start = max(reference, history[0]["block"]["pace"][0])
        pace = [start, start + 10]
        if weekly_review and weekly_review["status"] == "ready":
            proposed, week = weekly_schedule(state, today, zone, matches, "recovered")
            reason = practice_recommendation(state, today, matches, reviews, proposed, week)["reason"]
    return {**goal, "practicePace": pace, "benchmark": benchmark, "benchmarkCurrent": current,
            "activityIds": activity_ids, "reason": reason}
