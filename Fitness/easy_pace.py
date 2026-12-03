from datetime import timedelta
from statistics import median

from run_review import felt_weak, garmin_check_in, resolved_effort


def easy_range(centre, tempo):
    if tempo:
        centre = max(centre, tempo[-1] + 30)
    return [centre - 15, centre + 15]


def activity_pace(run):
    return round(run["seconds"] * 1000 / run["metres"])


def eligible_runs(state, matches, today, excluded):
    first = (today - timedelta(days=27)).isoformat()
    linked = {activity: item for item in state["plan"]["workouts"] if (activity := matches.get(item["id"]))}
    result = []
    for run in state["activities"].values():
        activity = run["id"]
        workout = linked.get(activity)
        if (first <= run["date"] <= today.isoformat() and run["metres"] >= 3000 and run["seconds"] > 0
                and activity not in excluded and (not workout or workout["kind"] == "Easy run")
                and 150 <= activity_pace(run) <= 1200):
            result.append(run)
    return sorted(result, key=lambda run: (run["date"], run["id"]), reverse=True)


def starting_pace(state, matches, runs, tempo):
    marks = state.get("easyPaceMarks", {})
    easy_matches = {matches[item["id"]] for item in state["plan"]["workouts"]
                    if item["kind"] == "Easy run" and item["id"] in matches}
    confirmed = []
    for run in runs:
        activity = run["id"]
        mark = marks.get(activity)
        check_in = garmin_check_in(state, activity)
        effort = resolved_effort(check_in, state["runEfforts"].get(activity))
        if mark == "confirmed" or (activity in easy_matches and mark != "excluded" and effort == "easy"
                                   and not felt_weak(check_in)):
            confirmed.append(run)
    if len(confirmed) < 3:
        return None
    evidence = confirmed[:3]
    pace = round(median(activity_pace(run) for run in evidence))
    return {"range": easy_range(pace, tempo), "used": [run["id"] for run in evidence]}


def apply_easy_range(workouts, target, eligible=None):
    updated = []
    for item in workouts:
        if eligible is not None and item["id"] not in eligible:
            updated.append(item)
            continue
        changed = {key: value for key, value in item.items() if key != "easyPace"}
        if item["kind"] == "Easy run" and target:
            changed["easyPace"] = target
        updated.append(changed)
    return updated


def easy_pace_view(state, matches, today, excluded, tempo):
    plan = state["plan"]
    if not plan or plan["event"] != "marathon":
        return None
    guidance = plan.get("marathon", {}).get("easyGuidance", {})
    runs = eligible_runs(state, matches, today, excluded)
    marks = state.get("easyPaceMarks", {})
    candidates = {run["id"]: marks.get(run["id"]) for run in runs}
    initial = starting_pace(state, matches, runs, tempo) if not guidance else None
    return {"current": guidance.get("range"), "suggested": initial["range"] if initial else None,
            "candidates": candidates}


def weekly_easy_pace(state, matches, today, excluded, tempo, week):
    guidance = state["plan"].get("marathon", {}).get("easyGuidance")
    if not guidance:
        return None
    current = guidance["range"]
    used = set(guidance.get("used", []))
    marks = state.get("easyPaceMarks", {})
    planned = {matched: item.get("easyPace") for item in state["plan"]["workouts"]
               if (matched := matches.get(item["id"])) and item["kind"] == "Easy run"}
    evidence = []
    for run in eligible_runs(state, matches, today, excluded):
        activity = run["id"]
        check_in = garmin_check_in(state, activity)
        effort = resolved_effort(check_in, state["runEfforts"].get(activity))
        if (planned.get(activity) == current and activity not in used and marks.get(activity) != "excluded"
                and effort and run["date"] <= week["end"]):
            result = {"id": activity, "date": run["date"], "pace": activity_pace(run), "effort": effort}
            if check_in:
                result["garminCheckIn"] = check_in
            evidence.append(result)
        if len(evidence) == 3:
            break

    centre = (current[0] + current[-1]) // 2
    shift = 0
    reason = "Keep this range while you collect three new easy-run check-ins."
    if len(evidence) == 3:
        reason = "Your recent runs support keeping the same easy pace range."
        if sum(run["effort"] in ("moderate", "hard") and run["pace"] >= current[0] for run in evidence) >= 2:
            shift = 5
            reason = "Two recent runs felt harder than easy. Try a slightly slower range."
        elif week["recovery"] == "recovered" and all(run["effort"] == "easy" for run in evidence):
            drift = median(run["pace"] for run in evidence) - centre
            if drift <= -5 and any(felt_weak(run.get("garminCheckIn")) for run in evidence):
                reason = "Hold this pace while a recent run felt weak."
            elif abs(drift) >= 5:
                shift = 5 if drift > 0 else -5
                reason = "Your last three runs felt easy and support adjusting the range to your usual pace."
    suggested = easy_range(centre + shift, tempo)
    if shift and suggested == current:
        reason = "Keep this easy range separated from your tempo pace."
    return {"current": current, "range": suggested, "evidence": evidence, "reason": reason}
