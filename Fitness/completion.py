from collections import defaultdict


def matched_runs(state):
    plan = state["plan"]
    if not plan:
        return {}
    runs = state.get("activities", {})
    choices = state.get("manualLinks", {})
    sessions = [item for item in plan["workouts"] if not item["skipped"]]
    matches = {item["id"]: choices[item["id"]] for item in sessions
               if choices.get(item["id"]) in runs}
    linked_runs = set(matches.values())
    candidates_by_run = defaultdict(list)
    candidates_by_session = defaultdict(list)
    sessions_by_date = defaultdict(list)
    for item in sessions:
        if item["id"] not in choices:
            sessions_by_date[item["date"]].append(item)
    for run_id, run in runs.items():
        if run_id in linked_runs:
            continue
        for item in sessions_by_date[run["date"]]:
            if abs(run["metres"] - item["metres"]) <= item["metres"] * 0.20:
                candidates_by_run[run_id].append(item["id"])
                candidates_by_session[item["id"]].append(run_id)
    for item_id, candidates in candidates_by_session.items():
        if len(candidates) == 1 and len(candidates_by_run[candidates[0]]) == 1:
            matches[item_id] = candidates[0]
    return matches
