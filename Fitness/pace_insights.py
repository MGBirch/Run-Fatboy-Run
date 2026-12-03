from datetime import timedelta
from hashlib import sha256
import json

from run_review import EFFORT_LABEL, felt_weak
from marathon_quality import EVIDENCE_DAYS, is_tempo_check


def future_tempo_workouts(plan, matches, today):
    return [workout for workout in plan["workouts"]
            if workout["date"] > today.isoformat() and not workout["skipped"] and workout["id"] not in matches
            and tempo_steps(workout)]


def tempo_steps(workout):
    return [step for step in workout["steps"] if step["label"] == EFFORT_LABEL]


def pace_insight(state, matches, reviews, today):
    plan = state["plan"]
    if not plan:
        return None
    all_upcoming = future_tempo_workouts(plan, matches, today)
    upcoming = [item for item in all_upcoming if not is_tempo_check(item)]
    if not upcoming:
        return {"status": "no_future"}
    current = tempo_steps(upcoming[0])[0]["pace"]
    if current is None or any(step["pace"] != current for item in upcoming for step in tempo_steps(item)):
        return {"status": "needs_target"}

    window = EVIDENCE_DAYS if "qualityLevels" in plan.get("marathon", {}) else 42
    cutoff = (today - timedelta(days=window - 1)).isoformat()
    recent = [(state["activities"][matches[item["id"]]]["date"], item) for item in plan["workouts"]
              if item["id"] in matches and not item["skipped"] and not is_tempo_check(item) and tempo_steps(item)
              and all(step["pace"] == current for step in tempo_steps(item))]
    recent = sorted(((day, item) for day, item in recent if cutoff <= day <= today.isoformat()),
                    key=lambda pair: (pair[0], pair[1]["date"], pair[1]["id"]), reverse=True)

    def structure(item):
        return [(step["label"], step["metres"]) for step in item["steps"]
                if step["label"] in {EFFORT_LABEL, "Easy jog"}]

    profile = structure(recent[0][1]) if recent else None
    sessions = [(day, item) for day, item in recent if structure(item) == profile][:3]
    evidence = []
    for day, item in sessions:
        result = reviews[item["id"]]
        reps = result.get("reps", [])
        effort = result.get("effort")
        if not effort or len(reps) != len(tempo_steps(item)) or any(
            rep["status"] not in {"in_range", "fast", "slow"} for rep in reps
        ):
            continue
        session = {"workoutId": item["id"], "activityId": matches[item["id"]], "date": day,
                   "effort": effort, "reps": len(reps),
                   "inRange": sum(rep["status"] == "in_range" for rep in reps),
                   "faster": sum(rep["status"] == "fast" for rep in reps),
                   "slower": sum(rep["status"] == "slow" for rep in reps)}
        if result.get("garminCheckIn"):
            session["garminCheckIn"] = result["garminCheckIn"]
        evidence.append(session)
    if len(evidence) < 3:
        return {"status": "waiting", "ready": len(evidence), "comparable": len(sessions)}

    if all(item["effort"] == "easy" and not felt_weak(item.get("garminCheckIn"))
           and 5 * (item["inRange"] + item["faster"]) >= 4 * item["reps"]
           for item in evidence):
        shift = -5
    elif all(item["effort"] == "hard" and 2 * item["slower"] >= item["reps"] for item in evidence):
        shift = 5
    else:
        return {"status": "steady"}
    proposed = [bound + shift for bound in current]
    if proposed[0] < 150 or proposed[-1] > 1200:
        return {"status": "steady"}
    identity = {"plan": plan["id"], "evidence": evidence, "current": current, "proposed": proposed}
    evidence_id = sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    if evidence_id in plan.get("dismissedPaceInsights", []):
        return {"status": "dismissed"}
    insight_id = sha256(json.dumps([evidence_id, [(item["id"], item["date"]) for item in all_upcoming]]).encode()).hexdigest()
    return {"status": "suggestion", "id": insight_id, "evidenceId": evidence_id, "current": current, "proposed": proposed,
            "evidence": evidence, "affectedCount": len(all_upcoming), "shift": shift}
