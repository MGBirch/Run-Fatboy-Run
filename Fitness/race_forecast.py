from datetime import datetime, timedelta
from math import ceil

from marathon import current_tempo, group_workouts, long_slot, monday, training_target
from marathon_goal import practice_steps
from marathon_quality import QUALITY_KINDS, as_easy, is_tempo_check, quality_workout, signature, work_steps
from planner import DISTANCES, parse_date, tempo_pace
from race_profiles import (BENCHMARK_AGE, canonical_distance, original_pace, phase_prescription,
                           practice_range, race_reference, specific_week, weeks_to_race, working_pace)
from run_review import marathon_step


def phases(plan):
    shared = plan.get("raceProgress", {}).get("phases", {})
    return {**shared, **plan.get("marathon", {}).get("phases", {})}


def phase_for(plan, week):
    named = phases(plan).get(week.isoformat())
    if named:
        return named
    remaining = weeks_to_race(parse_date(plan["date"]), week)
    return "taper" if remaining < (3 if plan["event"] == "marathon" else 2) else "build"


def recent_weekly(state, today, zone):
    first = (today - timedelta(days=27)).isoformat()
    last = state.get("lastGarminSync")
    synced = datetime.fromisoformat(last).astimezone(zone).date() if last else None
    coverage = state.get("garminHistoryFrom")
    if synced and today - synced <= timedelta(days=7) and coverage and coverage <= first:
        mileage = sum(run["metres"] for run in state["activities"].values()
                      if first <= run["date"] <= today.isoformat())
        if mileage:
            return mileage / 4000, "Garmin"
    plan = state["plan"]
    confirmed = plan.get("raceProgress", {}).get("weekly") or plan.get("marathon", {}).get("baseline", {}).get("weekly")
    return confirmed, "Entered" if confirmed else None


def result_references(state, today, zone, excluded):
    plan = state["plan"]
    results = plan.get("raceProgress", {}).get("benchmarks", [])
    legacy = plan.get("marathon", {}).get("goalBenchmark")
    if legacy:
        results = [*results, legacy]
    weekly, source = recent_weekly(state, today, zone)
    usable = {}
    for result in results:
        if (result.get("activityId") in excluded or not today - BENCHMARK_AGE <= parse_date(result["date"]) <= today):
            continue
        supported = race_reference(plan["event"], result, weekly)
        if supported:
            key = (result["date"], result["metres"])
            usable[key] = (result, supported)
    same = DISTANCES[plan["event"]][0]
    references = sorted(usable.values(), key=lambda pair: (pair[0]["metres"] == same, pair[0]["date"],
                                                           pair[0]["metres"]), reverse=True)
    return references, weekly, source


def session_work(item):
    block = marathon_step(item)
    return [block] if block else work_steps(item)


def session_family(item):
    if marathon_step(item):
        return "marathon"
    return item.get("quality", {}).get("family")


def session_target(item):
    work = session_work(item)
    return work[0]["pace"] if work else None


def session_evidence(state, today, matches, reviews):
    plan = state["plan"]
    rows = []
    for item in plan["workouts"]:
        activity_id = matches.get(item["id"])
        run = state["activities"].get(activity_id)
        family = session_family(item)
        if not run or not family or item["skipped"] or is_tempo_check(item):
            continue
        if not today - BENCHMARK_AGE <= parse_date(run["date"]) <= today:
            continue
        target = session_target(item)
        result = reviews.get(item["id"], {})
        splits = [result.get("marathonBlock", {})] if family == "marathon" else result.get("reps", [])
        complete = len(splits) == len(session_work(item)) and all(split.get("status") not in
                                                                (None, "missing") for split in splits)
        effort = result.get("effort")
        status, behind = "pending", False
        if complete and target:
            short_or_slow = sum(split["status"] == "short" or split["pace"] > target[1] + 5 for split in splits)
            near = sum(split["status"] != "short" and target[0] - 5 <= split["pace"] <= target[1] + 5
                       for split in splits)
            behind = short_or_slow * 5 > len(splits)
            if effort == "hard" or behind:
                status = "miss"
            elif near * 5 < len(splits) * 4:
                status = "uneven"
            elif effort in ("easy", "moderate"):
                status = "good"
            else:
                status = "effort"
        elif complete:
            status = "target"
        rows.append({"date": run["date"], "activityId": activity_id, "workout": item, "family": family,
                     "target": target, "status": status, "effort": effort, "behind": behind})
    return sorted(rows, key=lambda row: (row["date"], row["workout"]["date"], row["activityId"]), reverse=True)


def profile(item):
    return (session_family(item), session_target(item),
            [(item["metres"], item["pace"]) for item in session_work(item)] if marathon_step(item)
            else signature(item))


def forecast_weeks(plan, today, matches, supported):
    race = parse_date(plan["date"])
    event = plan["event"]
    target = working_pace(plan)
    future = [item for item in plan["workouts"] if item["date"] >= today.isoformat()
              and not item["skipped"] and item["id"] not in matches]
    road = []
    exposures = 0
    practice_days = [parse_date(item["date"]) for item in plan["workouts"] if marathon_step(item)
                     and not item["skipped"]]
    for week, items in group_workouts(future).items():
        phase = phase_for(plan, week)
        window = phase == "build" and specific_week(event, race, week) is not None
        quality = next((item for item in items if session_work(item)), None)
        race_item = quality and session_family(quality) in ("race", "marathon")
        long_run = long_slot(items) if event == "marathon" and window and not race_item else None
        conditional_block = (long_run and long_run["metres"] >= 14000 and
                             all(abs((parse_date(long_run["date"]) - day).days) >= 14 for day in practice_days))
        if conditional_block:
            practice_days.append(parse_date(long_run["date"]))
        work = session_work(quality) if quality else []
        metres = sum(rep["metres"] for rep in work)
        projected_pace, projected_metres, conditional_kind = None, None, None
        if window and (race_item or conditional_block):
            exposures += 1
            if event == "marathon":
                block_index = (exposures - 1) // 2
                projected_metres = min(6000, max(metres if race_item else 0, 2000 + block_index * 1000))
                conditional_kind = "Marathon-pace practice" if conditional_block else None
            else:
                projected_metres = metres
            if supported is not None:
                # Model up to five seconds after two confirmations and a supporting new benchmark.
                projected_pace = max(target or supported, supported - 5 * ((exposures - 1) // 2))
        scheduled_long = long_slot(items)
        road.append({"start": week.isoformat(), "phase": "race-specific" if window else phase,
                     "metres": sum(item["metres"] for item in items if item["kind"] != "Race day"),
                     "longMetres": scheduled_long["metres"] if scheduled_long else 0,
                     "kind": quality["kind"] if quality else None,
                     "check": bool(quality and is_tempo_check(quality)), "workMetres": metres,
                     "workPace": work[0]["pace"] if work else None, "conditionalKind": conditional_kind,
                     "conditionalPace": projected_pace, "conditionalMetres": projected_metres,
                     "raceDay": any(item["kind"] == "Race day" for item in items)})
    return road, exposures


def goal_status(plan, references, evidence, exposures):
    target = working_pace(plan)
    if not references:
        return "benchmark", None
    supported = references[0][1]
    if target is None:
        return "reference", None
    if supported <= target:
        return "supported", None
    gap = supported - target
    if gap < 10 or exposures // 2 * 5 >= gap:
        return "stretch", None

    benchmark, _ = references[0]
    same_distance = benchmark["metres"] == DISTANCES[plan["event"]][0]
    corroborated = [result for result, estimate in references[1:]
                    if estimate >= target + 10 and result["date"] != benchmark["date"]]
    misses = [row for row in evidence if row["family"] in ("race", "marathon")
              and row["behind"] and row["target"][0] <= supported + 5]
    comparable = [row for row in misses[1:] if profile(row["workout"]) == profile(misses[0]["workout"])] if misses else []
    if not (same_distance or corroborated or comparable):
        return "stretch", None
    pace = ceil(supported / 5) * 5
    identity = "|".join(map(str, (target, pace, benchmark["date"], benchmark["metres"], benchmark["seconds"])))
    return "unreachable", {"pace": pace, "key": identity,
                           "seconds": round(pace * DISTANCES[plan["event"]][0] / 1000),
                           "dismissed": plan.get("raceProgress", {}).get("dismissed") == identity}


def eligible(plan, matches, today):
    return [item for item in plan["workouts"] if item["date"] > today.isoformat()
            and item["id"] not in matches and not item["skipped"] and item["kind"] != "Race day"]


def conflicts_with_hard_day(plan, item, replacing=None):
    day = parse_date(item["date"])
    return any(other["id"] not in (item["id"], replacing) and not other["skipped"]
               and (other["kind"] in ("Long run", "Race day")
                    or other["kind"] in QUALITY_KINDS and monday(parse_date(other["date"])) != monday(day))
               and abs((parse_date(other["date"]) - day).days) < 2 for other in plan["workouts"])


def training_bound(plan, result, weekly, family):
    if not result:
        return None
    if family in ("race", "marathon"):
        supported = race_reference(plan["event"], result, weekly)
        return max(working_pace(plan) or supported, supported) if supported is not None else None
    equivalent = result["seconds"] * (10000 / result["metres"]) ** 1.07 / 10
    return ceil(equivalent) + (10 if family == "tempo" else 0)


def quality_candidate(plan, future, original, latest, level, target, easy_swap):
    family = session_family(latest)
    if family == "marathon":
        return [{**original, "steps": practice_steps(original["metres"], level, target)}] if original["metres"] >= 14000 else []
    week = monday(parse_date(original["date"]))
    easy = sorted((item for item in future if item["kind"] == "Easy run"
                   and monday(parse_date(item["date"])) == week), key=lambda item: -item["metres"])
    # A workout moved to a different weekday trades content with an existing easy slot.
    alternate = next((item for item in easy if not conflicts_with_hard_day(plan, item, original["id"])), None) if easy_swap else None
    if easy_swap and not alternate:
        return []
    if alternate:
        easy.remove(alternate)
    distance = original["metres"] + sum(max(0, item["metres"] - 1000) for item in easy)
    updated = quality_workout(distance, {"family": family, "level": level, "pace": target, "event": plan["event"]
                                         if family == "race" else None})
    if not updated or updated["quality"]["level"] != level:
        return []
    slot = alternate or original
    proposed = [{key: value for key, value in slot.items() if key != "easyPace"} | updated]
    if alternate:
        back = as_easy({**original, "metres": alternate["metres"]})
        if alternate.get("easyPace"):
            back["easyPace"] = alternate["easyPace"]
        proposed.append(back)
    remaining = updated["metres"] - original["metres"]
    longest = long_slot([item for item in plan["workouts"] if monday(parse_date(item["date"])) == week
                         and not item["skipped"]])
    for item in easy:
        if remaining == 0:
            break
        if remaining > 0:
            moved = min(remaining, max(0, item["metres"] - 1000))
        else:
            allowance = max(0, longest["metres"] - item["metres"]) if longest else 0
            moved = max(remaining, -allowance)
        if moved:
            proposed.append(as_easy({**item, "metres": item["metres"] - moved}))
            remaining -= moved
    return proposed


def adjustment(state, today, matches, evidence, result, weekly):
    plan = state["plan"]
    future = eligible(plan, matches, today)
    if not evidence or not plan.get("raceProgress", {}).get("version"):
        return None, []
    latest = evidence[0]
    used = plan["raceProgress"].get("used", [])
    comparable = [row for row in evidence if profile(row["workout"]) == profile(latest["workout"])
                  and row["activityId"] not in used][:2]
    result_view = {"status": "hold", "kind": latest["workout"]["kind"], "date": latest["date"],
                   "evidence": [{key: row[key] for key in ("date", "status", "effort", "activityId")}
                                for row in comparable]}
    if latest["activityId"] in used:
        return {**result_view, "reason": "The latest session has already informed an approved change."}, []
    if latest["status"] in ("pending", "effort", "target"):
        reason = {"pending": "Waiting for the Garmin workout splits.",
                  "effort": "Rate the workout effort to complete this review.",
                  "target": "Add a pace target to compare future workout splits."}[latest["status"]]
        return {**result_view, "status": latest["status"], "reason": reason}, []
    family = latest["family"]
    candidate = next((item for item in future if session_family(item) == family and not is_tempo_check(item)
                      and phase_for(plan, monday(parse_date(item["date"]))) == "build"), None)
    if not candidate:
        return {**result_view, "reason": "There is no comparable build session left to adjust."}, []
    prior = latest["workout"]
    level = marathon_step(prior)["metres"] if family == "marathon" else prior["quality"]["level"]
    candidate_level = marathon_step(candidate)["metres"] if family == "marathon" else candidate["quality"]["level"]
    pace = session_target(prior)
    bound = training_bound(plan, result, weekly, family)
    step_size = 1000 if family == "marathon" else 1
    level_limit = 6000 if family == "marathon" else 2
    if family != "marathon" and plan.get("difficulty") == "comfortable":
        level_limit = 1
    if family == "tempo" and plan.get("difficulty") == "challenging":
        level_limit = 3
    statuses = [row["status"] for row in comparable]
    completed_week = monday(parse_date(latest["date"])).isoformat()
    check_in = plan.get("marathon", {}).get("checkIns", {}).get(completed_week, {})
    if check_in.get("recovery") == "extra_recovery":
        latest = {**latest, "effort": "hard"}
    if latest["effort"] == "hard" or statuses == ["miss", "miss"]:
        if level > (2000 if family == "marathon" else 0):
            level -= step_size
        else:
            pace = [min(1200, value + 5) for value in pace]
        decision = "ease"
        reason = "Recent effort or repeated split misses support easing the next comparable session."
    elif statuses == ["good", "good"]:
        decision = "progress"
        if level < level_limit:
            level += step_size
            reason = "Two comparable sessions support more work at the same pace."
        elif bound is not None and pace[0] > bound:
            increment = min(5, pace[0] - bound)
            pace = [value - increment for value in pace]
            reason = "Two comparable sessions and your benchmark support a small pace increase."
        else:
            return {**result_view, "reason": "Your splits support holding this workload and pace for now."}, []
    else:
        decision = "hold"
        reason = "Repeat this workload until two comparable Garmin sessions support progressing."
        if candidate_level <= level and (not session_target(candidate) or session_target(candidate)[0] >= pace[0]):
            return {**result_view, "reason": reason}, []
    proposed = quality_candidate(plan, future, candidate, prior, level, pace,
                                 family != "marathon" and conflicts_with_hard_day(plan, candidate))
    original = {item["id"]: item for item in future}
    proposed = [item for item in proposed if item != original[item["id"]]]
    return {**result_view, "status": decision if proposed else "hold", "reason": reason if proposed else
            "The next session already fits this review or the available weekly mileage.",
            "workoutDate": candidate["date"], "available": bool(proposed)}, proposed


def race_outlook(state, today, zone, matches, reviews, excluded):
    plan = state["plan"]
    if not plan:
        return None, []
    references, weekly, source = result_references(state, today, zone, excluded)
    result, supported = references[0] if references else (None, None)
    weeks, exposures = forecast_weeks(plan, today, matches, supported)
    evidence = session_evidence(state, today, matches, reviews)
    status, alert = goal_status(plan, references, evidence, exposures)
    if today > parse_date(plan["date"]):
        status, alert = "finished", None
    recommendation, proposed = adjustment(state, today, matches, evidence, result, weekly)
    activity_ids = [run["id"] for run in state["activities"].values() if run["id"] not in excluded
                    and today - BENCHMARK_AGE <= parse_date(run["date"]) <= today and canonical_distance(run["metres"])]
    return {"originalPace": original_pace(plan), "originalSeconds": round(plan["goal"] * 60) if plan.get("goal") else None,
            "workingPace": working_pace(plan),
            "workingSeconds": round(plan["raceProgress"]["workingPace"] * DISTANCES[plan["event"]][0] / 1000)
            if plan.get("raceProgress", {}).get("workingPace") else round(plan["goal"] * 60) if plan.get("goal") else None,
            "supportedPace": supported, "benchmark": result,
            "weeklyKm": weekly, "weeklySource": source, "status": status, "alert": alert, "weeks": weeks,
            "raceSessions": exposures,
            "gap": max(0, supported - working_pace(plan)) if supported is not None and working_pace(plan) else None,
            "improvementBudget": exposures // 2 * 5,
            "recommendation": recommendation, "activityIds": activity_ids,
            "formatCurrent": bool(plan.get("raceProgress", {}).get("version"))}, proposed


def revised_schedule(state, today, matches, outlook):
    plan = state["plan"]
    race = parse_date(plan["date"])
    upcoming = eligible(plan, matches, today)
    if not upcoming:
        raise ValueError("There are no upcoming sessions to refresh.")
    result = outlook["benchmark"]
    supported = outlook["supportedPace"]
    faster = race_reference("10k", result, outlook["weeklyKm"]) if result else None
    tempo = current_tempo(plan)
    if result and not tempo:
        tempo = tempo_pace(result["metres"] / 1000, result["seconds"] / 60)
    range_ = practice_range(plan, supported)
    previous_blocks = [parse_date(item["date"]) for item in plan["workouts"] if marathon_step(item)
                       and not item["skipped"] and (item["id"] in matches or item["date"] <= today.isoformat())]
    recent_peak = max((run["metres"] for run in state["activities"].values()
                      if today - timedelta(days=29) <= parse_date(run["date"]) <= today), default=0)
    confirmed_long = plan.get("marathon", {}).get("baseline", {}).get("longest", 0) * 1000
    proposed, new_phases = [], {}
    for index, (week, slots) in enumerate(group_workouts(upcoming).items()):
        first, last = week.isoformat(), (week + timedelta(days=6)).isoformat()
        locked = [item for item in plan["workouts"] if first <= item["date"] <= last and item not in slots
                  and not item["skipped"] and item["kind"] != "Race day"]
        already_hard = any(item["kind"] in QUALITY_KINDS or marathon_step(item) for item in locked)
        phase = phase_for(plan, week)
        new_phases[first] = phase
        longest = long_slot(slots)
        replace_block = (plan["event"] == "marathon" and range_ and longest and longest["metres"] >= 14000
                         and max(recent_peak, confirmed_long) >= 14000
                         and not already_hard and phase == "build" and specific_week("marathon", race, week) is not None
                         and all(abs((parse_date(longest["date"]) - day).days) >= 14 for day in previous_blocks))
        quality = None if already_hard or replace_block or phase == "taper" else min(
            (item for item in slots if item is not longest and not conflicts_with_hard_day(plan, item)),
            key=lambda item: (item["kind"] not in QUALITY_KINDS, item["date"]), default=None)
        prescription = phase_prescription(plan, parse_date(quality["date"]), phase, index, tempo, range_,
                                          [faster, faster + 10] if faster else None) if quality else None
        if quality and prescription:
            saved = session_target(quality)
            pace = prescription["pace"]
            family = "tempo" if prescription.get("check") else prescription["family"]
            if saved and session_family(quality) == family and (not pace or pace[0] < saved[0]):
                prescription["pace"] = saved
        scheduled = training_target(slots, sum(item["metres"] for item in slots) / 1000,
                                    longest["metres"] / 1000 if longest else 0, longest, quality, prescription, tempo=tempo)
        if replace_block:
            row = next(item for item in scheduled if item["id"] == longest["id"])
            block = marathon_step(longest)
            pace = block["pace"] if block and block["pace"][0] > range_[0] else range_
            row["steps"] = practice_steps(row["metres"], block["metres"] if block else 2000, pace)
            previous_blocks.append(parse_date(row["date"]))
        proposed.extend(scheduled)
    return proposed, new_phases


def retarget_race_sessions(plan, today, matches, supported):
    target = practice_range(plan, supported)
    changed = []
    for item in eligible(plan, matches, today):
        if session_family(item) not in ("race", "marathon"):
            continue
        current = session_target(item)
        if current is None or current[0] < target[0]:
            work = session_work(item)
            changed.append({**item, "steps": [{**entry, "pace": target} if entry in work else entry
                                              for entry in item["steps"]]})
    return changed
