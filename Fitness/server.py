import argparse
from base64 import b64decode
from binascii import Error as Base64Error
from contextlib import closing
from datetime import datetime, time, timedelta
from hashlib import sha256
from hmac import compare_digest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
from threading import Event, Lock, Thread
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from completion import matched_runs
from easy_pace import (apply_easy_range, easy_pace_view, easy_range, eligible_runs, starting_pace,
                       weekly_easy_pace)
from garmin import Garmin, GarminError
from intervals import Intervals, PublishError, event_payload
from marathon import (confirmed_baseline, current_tempo, garmin_baseline, marathon_summary, monday, recent_runs,
                      review_week, synced_date, upgrade_schedule, weekly_schedule)
from marathon_goal import (PRACTICE_INTERVAL, goal_details, goal_progress, make_benchmark, practice_schedule,
                           practice_window, retain_practice_on_upgrade)
from marathon_quality import QUALITY_KINDS, is_tempo_check, is_tune_up, progress_quality, weekly_pace_report, work_steps, workout_name
from pace_insights import future_tempo_workouts, pace_insight, tempo_steps
from planner import duration_minutes, generate, number, parse_date, tempo_pace
from race_forecast import phase_for, race_outlook, refresh_week_changes, retarget_race_sessions, revised_schedule, session_work
from race_profiles import BENCHMARK_AGE, benchmark, specific_week, taper_factors, weeks_to_race
from run_review import PACE_STEP_LABELS, garmin_check_in, marathon_step, resolved_effort, review


ROOT = Path(__file__).resolve().parent
ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
    "/icon.png": ("icon.png", "image/png"),
    "/iphone-widget.js": ("iphone-widget.js", "text/plain; charset=utf-8"),
}
INTERVAL_TITLE = re.compile(r"\b(?:intervals?|reps?|repeats?)\b|\b\d+\s*[x×]\s*\d", re.IGNORECASE)
EFFORT_KINDS = {"Easy run", "Long run"} | QUALITY_KINDS
DEMANDING_KINDS = {"Long run", "Race day"} | QUALITY_KINDS
CALENDAR_FIELDS = ("remoteId", "sentDate", "sentFingerprint", "attempted", "publishUnconfirmed")


def workout_fingerprint(item):
    payload = json.dumps(event_payload(item), sort_keys=True, ensure_ascii=False)
    return sha256(payload.encode()).hexdigest()


def needs_publish(item, fingerprint):
    return item.get("publishUnconfirmed") or item.get("sentFingerprint") != fingerprint


def calendar_attempted(item):
    return (item.get("attempted") or item.get("remoteId") is not None
            or item.get("sentDate") or item.get("publishUnconfirmed"))


def queue_week_operation(item):
    operation = None
    if item["skipped"]:
        if calendar_attempted(item):
            operation = "remove"
    elif needs_publish(item, workout_fingerprint(item)):
        operation = "update"
    if operation is None:
        item.pop("pendingWeekPublish", None)
    elif item.get("pendingWeekPublish", {}).get("operation") != operation:
        item["pendingWeekPublish"] = {"operation": operation}


def record_week_publish_error(items, message):
    pending = [item["pendingWeekPublish"] for item in items if "pendingWeekPublish" in item]
    for operation in pending:
        operation["error"] = message
    return bool(pending)


def preview_token(*parts):
    return sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def manual_pace_seconds(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,2}:[0-5][0-9]", value.strip()):
        raise ValueError("Enter a pace as minutes:seconds per km, for example 4:30.")
    minutes, seconds = map(int, value.strip().split(":"))
    pace = minutes * 60 + seconds
    if not 150 <= pace <= 1200:
        raise ValueError("Enter a pace between 2:30 and 20:00 per km.")
    return pace


def daily_schedule(plan, today, matches, activities, *, include_ids=False):
    date = today.isoformat()
    result = {"date": date, "status": "no_plan", "workout": None, "nextWorkout": None}
    if not plan:
        return result

    def summary(item):
        workout = {"date": item["date"], "kind": workout_name(item),
                   "metres": item["metres"], "completed": item["id"] in matches}
        if workout["completed"]:
            workout["actualMetres"] = activities[matches[item["id"]]]["metres"]
        if include_ids:
            workout["id"] = item["id"]
        return workout

    workouts = [item for item in plan["workouts"] if not item["skipped"]]
    scheduled = next((item for item in workouts if item["date"] == date), None)
    if scheduled:
        result.update(status="workout", workout=summary(scheduled))
        return result

    upcoming = min((item for item in workouts if item["date"] > date and item["id"] not in matches),
                   key=lambda item: item["date"], default=None)
    result["status"] = "finished" if date > plan["date"] and not upcoming else "rest"
    if upcoming:
        result["nextWorkout"] = summary(upcoming)
    return result


class FitnessServer(ThreadingHTTPServer):
    def __init__(self, address, database, timezone, password, intervals, garmin=None, *, widget_token=""):
        self.database = database
        self.timezone = timezone
        self.password = password
        self.widget_token = widget_token
        self.intervals = intervals
        self.garmin = garmin
        self.garmin_lock = Lock()
        self.lock = Lock()
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS planner (id INTEGER PRIMARY KEY, state TEXT NOT NULL)")
        super().__init__(address, Handler)

    def today(self):
        return datetime.now(self.timezone).date()

    def widget_today(self):
        state = self.load()
        today = self.today()
        midnight = datetime.combine(today + timedelta(days=1), time.min, self.timezone)
        summary = daily_schedule(state["plan"], today, matched_runs(state), state["activities"])
        return {**summary, "nextMidnight": midnight.isoformat()}

    def load(self):
        with closing(sqlite3.connect(self.database)) as db:
            row = db.execute("SELECT state FROM planner WHERE id = 1").fetchone()
        state = json.loads(row[0]) if row else {"plan": None, "retired": []}
        state.setdefault("activities", {})
        state.setdefault("manualLinks", {})
        state.setdefault("workoutSplits", {})
        state.setdefault("benchmarkChecks", {})
        state.setdefault("garminCheckIns", {})
        state.setdefault("runEfforts", {})
        state.setdefault("tempoEfforts", {})
        state.setdefault("easyPaceMarks", {})
        if state["plan"]:
            for item in state["plan"]["workouts"]:
                if item.get("sentDate") and "sentFingerprint" not in item:
                    # Legacy plans only tracked date. Keep already acknowledged workouts stable.
                    item["sentFingerprint"] = workout_fingerprint({**item, "date": item["sentDate"]})
        return state

    def save(self, state):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("INSERT OR REPLACE INTO planner (id, state) VALUES (1, ?)", (json.dumps(state),))

    def run_reviews(self, state, matches):
        plan = state["plan"]
        reviews = {item["id"]: review(item, state["activities"][matches[item["id"]]],
                                      state["workoutSplits"].get(matches[item["id"]], {}).get("evidence"))
                   for item in plan["workouts"] if item["id"] in matches} if plan else {}
        if plan:
            previous = {}
            completed = sorted((item for item in plan["workouts"] if item["id"] in matches),
                               key=lambda item: state["activities"][matches[item["id"]]]["date"])
            for item in completed:
                activity_id = matches[item["id"]]
                result = reviews[item["id"]]
                if item["kind"] == "Easy run" and item.get("easyPace"):
                    result["easyPace"] = item["easyPace"]
                check_in = garmin_check_in(state, activity_id)
                if check_in:
                    result["garminCheckIn"] = check_in
                if item["kind"] not in EFFORT_KINDS:
                    continue
                quality = item["kind"] in QUALITY_KINDS
                structured = quality or bool(marathon_step(item))
                ratings = state["tempoEfforts"] if quality else state["runEfforts"]
                effort = resolved_effort(check_in, ratings.get(activity_id), structured=structured)
                if not effort:
                    continue
                result["effort"] = effort
                if plan["event"] == "marathon" and not structured:
                    run = state["activities"][activity_id]
                    earlier = previous.setdefault((item["kind"], effort), [])
                    result["comparableRuns"] = list(reversed(earlier[-3:]))
                    earlier.append({"date": run["date"], "metres": run["metres"], "averagePace": result["averagePace"]})
        return reviews

    def view(self, state):
        plan = state["plan"]
        matches = matched_runs(state)
        today = self.today()
        reviews = self.run_reviews(state, matches)
        training_review = review_week(state, today, self.timezone, matches)
        intervals = self.interval_activities(state, matches)
        week = training_review[0] if training_review else None
        if week:
            synced = synced_date(state, self.timezone)
            week["paceSessions"] = weekly_pace_report(plan, week, reviews, bool(synced and synced.isoformat() > week["end"]))
        outlook, _ = race_outlook(state, today, self.timezone, matches, reviews, intervals)
        pending = [item["id"] for item in plan["workouts"]
                   if needs_publish(item, workout_fingerprint(item))] if plan else []
        week_pending = [{"id": item["id"], "date": item["date"], "name": workout_name(item),
                         **item["pendingWeekPublish"]} for item in (plan["workouts"] if plan else [])
                        if "pendingWeekPublish" in item]
        return {"plan": state["plan"], "cleanupPending": len(state["retired"]),
                "connected": self.intervals is not None, "today": today.isoformat(),
                "daily": daily_schedule(plan, today, matches, state["activities"], include_ids=True),
                "pendingWorkouts": pending, "pendingWeekChanges": week_pending,
                "garminBaseline": garmin_baseline(state, today, self.timezone),
                "marathonSummary": marathon_summary(plan["workouts"], plan["marathon"])
                if plan and plan.get("marathon", {}).get("baseline") else None,
                "weeklyReview": week, "raceOutlook": outlook,
                "easyPace": easy_pace_view(state, matches, today, intervals, current_tempo(plan) if week else None),
                "goalProgress": goal_progress(state, today, self.timezone, matches, reviews,
                                              week, intervals),
                "paceInsight": pace_insight(state, matches, reviews, today),
                "garminConfigured": self.garmin is not None,
                "lastGarminSync": state.get("lastGarminSync"), "matches": matches, "reviews": reviews,
                "intervalActivities": sorted(intervals),
                "activities": sorted(state["activities"].values(), key=lambda run: (run["date"], run["id"]), reverse=True)}

    def make_plan(self, state, values):
        old = state["plan"]
        if old and values.get("replaceId") != old["id"]:
            raise ValueError("Confirm replacement of the current plan.")
        today = self.today()
        is_marathon = values.get("event") == "marathon"
        baseline = confirmed_baseline(state, matched_runs(state), values, today, self.timezone) if is_marathon else None
        plan = generate(values, today, baseline)
        action = values.get("action")
        if is_marathon or action is not None:
            summary = marathon_summary(plan["workouts"], plan["marathon"]) if is_marathon else {}
            summary["raceDate"] = plan["date"]
            summary["goal"] = goal_details(plan)
            draft = {**state, "plan": plan}
            outlook, _ = race_outlook(draft, today, self.timezone, {}, {}, self.interval_activities(state, matched_runs(state)))
            stable_plan = {key: value for key, value in plan.items() if key not in ("id", "workouts")}
            sessions = [{key: value for key, value in item.items() if key != "id"} for item in plan["workouts"]]
            evidence = sorted(recent_runs(state, today, 30), key=lambda run: run["id"]) if values.get("useGarmin") else []
            token = preview_token(old["id"] if old else None, stable_plan, sessions, evidence,
                                  outlook["supportedPace"], outlook["weeklyKm"])
            if action == "preview":
                return {**summary, "mode": "new", "token": token, "outlook": outlook, "event": plan["event"]}
            if action != "apply" or values.get("token") != token:
                raise ValueError("Preview the latest race plan before saving it.")
        state["plan"] = plan
        state["plan"]["published"] = False
        state["manualLinks"].clear()
        if old:
            self.retire_workouts(state, old)
        self.save(state)
        return None

    def race_change(self, state, values):
        plan = self.active_plan(state, values)
        today = self.today()
        matches = matched_runs(state)
        excluded = self.interval_activities(state, matches)
        reviews = self.run_reviews(state, matches)
        outlook, proposed = race_outlook(state, today, self.timezone, matches, reviews, excluded)
        metadata = dict(plan.get("raceProgress", {}))
        mode, action = values.get("mode"), values.get("action")
        if mode == "benchmark" and action == "save":
            activity = None
            if values.get("activityId") is not None:
                activity = self.benchmark_run(state, values, matches)
                if self.garmin is not None and state["benchmarkChecks"].get(activity["id"]) is not False:
                    raise ValueError("Check the Garmin run before using it as your benchmark.")
            result = benchmark(values, today, activity)
            results = [saved for saved in metadata.get("benchmarks", [])
                       if (saved["date"], saved["metres"]) != (result["date"], result["metres"])
                       and parse_date(saved["date"]) >= today - BENCHMARK_AGE]
            if values.get("weekly") is not None:
                metadata["weekly"] = number(values["weekly"], 1, 200, "recent weekly km")
            metadata["benchmarks"] = [result, *results]
            plan["raceProgress"] = metadata
            self.save(state)
            return None
        alert = outlook["alert"]
        if mode == "ack" and action == "save":
            if not alert or values.get("key") != alert["key"]:
                raise ValueError("The race forecast changed. Reload it and try again.")
            plan["raceProgress"] = {**metadata, "dismissed": alert["key"]}
            self.save(state)
            return None
        if mode == "upgrade":
            proposed, progression = revised_schedule(state, today, matches, outlook)
            metadata.update(version=1, **progression)
            proposed = apply_easy_range(proposed, plan.get("marathon", {}).get("easyGuidance", {}).get("range"))
            reason = "Refresh your upcoming workouts using the race phases and current benchmark."
        elif mode == "adjust":
            recommendation = outlook["recommendation"]
            if not proposed:
                raise ValueError("There is no current workout adjustment to approve.")
            used = [row["activityId"] for row in recommendation["evidence"]]
            # Mixed reviews can inform a hold without consuming a successful session.
            if recommendation["status"] != "hold":
                metadata["used"] = list(dict.fromkeys([*metadata.get("used", []), *used]))
            reason = recommendation["reason"]
        elif mode == "goal":
            if not alert:
                raise ValueError("The current forecast has no revised race target to adopt.")
            metadata.update(workingPace=alert["pace"], dismissed=None)
            proposed = retarget_race_sessions({**plan, "raceProgress": metadata}, today, matches, outlook["supportedPace"])
            reason = "Set the suggested working race target and update upcoming race-pace workouts."
        else:
            raise ValueError("Choose a race-plan action.")

        original = {item["id"]: item for item in plan["workouts"]}
        changed = {item["id"]: item for item in proposed if item != original[item["id"]]}
        remote = {key for key, item in changed.items() if workout_fingerprint(item) != workout_fingerprint(original[key])}
        updated = {**plan, "raceProgress": metadata,
                   "workouts": [changed.get(item["id"], item) for item in plan["workouts"]]}
        if mode == "upgrade" and plan.get("marathon"):
            updated["marathon"] = {**plan["marathon"], "phases": metadata["phases"]}
        after, _ = race_outlook({**state, "plan": updated}, today, self.timezone, matches, reviews, excluded)
        token = preview_token(plan, mode, today.isoformat(), outlook, updated)
        if action == "preview":
            changes = [{"date": item["date"], "kind": workout_name(item), "metres": item["metres"],
                        "beforeKind": workout_name(original[key]), "beforeMetres": original[key]["metres"],
                        "beforeWork": session_work(original[key]), "work": session_work(item),
                        "beforePractice": marathon_step(original[key]), "practice": marathon_step(item)}
                       for key, item in changed.items()]
            if mode == "upgrade":
                for summary, (key, item) in zip(changes, changed.items()):
                    summary.update(beforeSteps=original[key]["steps"], steps=item["steps"])
            return {"mode": mode, "token": token, "reason": reason, "event": plan["event"],
                    "outlook": after, "changes": changes, "willPublish": bool(plan.get("published") and remote),
                    "weekChanges": refresh_week_changes(plan, updated, today) if mode == "upgrade" else []}
        if action != "apply" or values.get("token") != token:
            raise ValueError("The plan or Garmin evidence changed. Open an updated preview.")
        state["plan"] = updated
        self.save(state)
        if plan.get("published") and remote:
            try:
                self.publish(state, workout_ids=remote)
            except PublishError as error:
                raise PublishError(f"Training changes saved. Publishing is pending. {error}") from error
        return None

    def marathon_change(self, state, values):
        plan = self.active_plan(state, values)
        if plan["event"] != "marathon":
            raise ValueError("Choose an active marathon plan.")
        today = self.today()
        matches = matched_runs(state)
        mode = values.get("mode")
        if mode == "easyPace":
            self.easy_pace_change(state, plan, matches, today, values)
            return None
        if mode == "benchmark":
            if not goal_details(plan) or values.get("action") != "save":
                raise ValueError("Choose an active marathon plan with a finish-time goal.")
            activity = None
            if values.get("activityId") is not None:
                activity = self.benchmark_run(state, values, matches)
                if self.garmin is not None and state["benchmarkChecks"].get(activity["id"]) is not False:
                    raise ValueError("Check the Garmin run before using it as your benchmark.")
            plan.setdefault("marathon", {})["goalBenchmark"] = make_benchmark(values, today, activity)
            self.save(state)
            return None
        if mode == "upgrade":
            baseline = confirmed_baseline(state, matches, values, today, self.timezone)
            proposed, metadata = upgrade_schedule(plan, matches, today, baseline)
            proposed = retain_practice_on_upgrade(state, today, proposed, metadata)
            proposed = apply_easy_range(proposed, metadata.get("easyGuidance", {}).get("range"))
            summary = marathon_summary(proposed, metadata)
        elif mode == "weekly":
            proposed, summary = weekly_schedule(state, today, self.timezone, matches, values.get("recovery"),
                                                values.get("missedReason"))
            metadata = plan.get("marathon", {})
            if proposed:
                reviews = self.run_reviews(state, matches)
                if not plan.get("raceProgress", {}).get("benchmarks"):
                    proposed, practice = practice_schedule(state, today, matches, reviews, proposed, summary)
                    if practice:
                        summary["practice"] = practice
                    insight = pace_insight(state, matches, reviews, today)
                    proposed, progression = progress_quality(state, today, matches, reviews, summary, proposed,
                                                             insight["status"] if insight else None)
                    if progression:
                        summary["quality"] = progression
                if any(item["kind"] == "Easy run" for item in proposed):
                    easy = weekly_easy_pace(state, matches, today, self.interval_activities(state, matches),
                                            current_tempo(plan), summary)
                    if easy:
                        summary["easyPace"] = easy
                        proposed = apply_easy_range(proposed, easy["range"])
        else:
            raise ValueError("Choose a marathon upgrade or weekly review.")

        original = {item["id"]: item for item in plan["workouts"]}
        remote_changes = {item["id"] for item in proposed
                          if workout_fingerprint(item) != workout_fingerprint(original[item["id"]])}
        changed = {item["id"]: item for item in proposed if item["id"] in remote_changes
                   or any(item.get(key) != original[item["id"]].get(key) for key in ("quality", "easyPace"))}
        changes = [{"date": item["date"], "beforeKind": original[item["id"]]["kind"],
                    "beforeMetres": original[item["id"]]["metres"],
                    "kind": item["kind"], "metres": item["metres"],
                    "beforeReps": len(work_steps(original[item["id"]])), "reps": len(work_steps(item)),
                    "beforeWork": work_steps(original[item["id"]]), "work": work_steps(item),
                    "beforeEasyPace": original[item["id"]].get("easyPace"), "easyPace": item.get("easyPace"),
                    "beforePractice": marathon_step(original[item["id"]]), "practice": marathon_step(item)}
                   for item in changed.values()]
        evidence = sorted(recent_runs(state, today, 30), key=lambda run: run["id"])
        token = preview_token(plan["id"], plan.get("goal"), mode, today.isoformat(), plan["workouts"], metadata,
                              evidence, summary, proposed)
        if values.get("action") == "preview":
            return {**summary, "mode": mode, "changes": changes, "published": plan["published"],
                    "willPublish": bool(plan["published"] and remote_changes), "token": token}
        if values.get("action") != "apply" or values.get("token") != token:
            raise ValueError("The plan or Garmin evidence changed. Open an updated preview.")
        if mode == "weekly":
            week = summary["start"]
            metadata = {**metadata, "checkIns": {**metadata.get("checkIns", {}),
                                               week: {**summary, "changes": len(changes)}}}
            progression = summary.get("quality", {})
            if "level" in progression:
                metadata["qualityLevels"] = {**metadata.get("qualityLevels", {}),
                                             progression["family"]: progression["level"]}
            easy = summary.get("easyPace")
            if easy and easy["range"] != easy["current"]:
                used = metadata["easyGuidance"].get("used", [])
                metadata["easyGuidance"] = {"range": easy["range"],
                                            "used": [*used, *(run["id"] for run in easy["evidence"])]}
        plan["marathon"] = metadata
        plan["workouts"] = [changed.get(item["id"], item) for item in plan["workouts"]]
        self.save(state)
        if plan["published"] and remote_changes:
            try:
                self.publish(state, workout_ids=remote_changes)
            except PublishError as error:
                raise PublishError(f"Training changes saved. Publishing is pending. {error}") from error
        return None

    def easy_pace_change(self, state, plan, matches, today, values):
        runs = eligible_runs(state, matches, today, self.interval_activities(state, matches))
        action = values.get("action")
        if action == "mark":
            activity = values.get("activityId")
            mark = values.get("mark")
            if mark not in ("confirmed", "excluded", None) or not any(run["id"] == activity for run in runs):
                raise ValueError("Choose an eligible recent easy run.")
            if mark:
                state["easyPaceMarks"][activity] = mark
            else:
                state["easyPaceMarks"].pop(activity, None)
        elif action == "start":
            metadata = plan.setdefault("marathon", {})
            if metadata.get("easyGuidance"):
                raise ValueError("Review later easy-pace changes in Weekly review.")
            tempo = current_tempo(plan)
            manual = values.get("pace")
            guidance = ({"range": easy_range(manual_pace_seconds(manual), tempo), "used": []}
                        if manual else starting_pace(state, matches, runs, tempo))
            if guidance is None:
                raise ValueError("Confirm three recent easy runs or enter a starting pace.")
            metadata["easyGuidance"] = guidance
            eligible = {item["id"] for item in plan["workouts"]
                        if item["date"] >= today.isoformat() and item["id"] not in matches}
            plan["workouts"] = apply_easy_range(plan["workouts"], guidance["range"], eligible)
        else:
            raise ValueError("Choose an easy-pace action.")
        self.save(state)

    def retire_workouts(self, state, plan):
        today = self.today().isoformat()
        state["retired"].extend(
            item for item in plan["workouts"]
            if calendar_attempted(item)
            and (item["skipped"] or item.get("publishUnconfirmed") or item["date"] >= today
                 or item.get("sentDate", "") >= today)
        )

    def clear_retired_workouts(self, state):
        pending = state["retired"]
        if pending and self.intervals is None:
            raise PublishError("Set INTERVALS_API_KEY on the server to remove the old workouts.")
        while pending:
            batch = pending[:25]
            self.intervals.remove(batch)
            del pending[:len(batch)]
            self.save(state)

    def cancel_plan(self, state, values):
        plan = self.active_plan(state, values)
        self.retire_workouts(state, plan)
        state["plan"] = None
        state["manualLinks"].clear()
        # Persist the cancellation and its cleanup queue before touching the remote calendar.
        self.save(state)
        try:
            self.clear_retired_workouts(state)
        except PublishError as error:
            raise PublishError(f"Plan cancelled. Calendar cleanup is pending. {error}") from error

    def active_plan(self, state, values):
        plan = state["plan"]
        if not plan or values.get("planId") != plan["id"]:
            raise ValueError("The active plan changed. Reload it and try again.")
        return plan

    def editable_workout(self, state, values, today):
        plan = self.active_plan(state, values)
        item = next((item for item in plan["workouts"] if item["id"] == values.get("id")), None)
        if not item or item["kind"] == "Race day" or item["date"] < today.isoformat():
            raise ValueError("Only upcoming training sessions can be edited.")
        if item["id"] in matched_runs(state):
            raise ValueError("Unlink the completed run before editing this session.")
        return plan, item

    def validate_schedule_change(self, plan, item, destination, skipped, today):
        if type(skipped) is not bool or not today <= destination < parse_date(plan["date"]):
            raise ValueError("Choose a training date between today and race day.")
        if not skipped:
            race = parse_date(plan["date"])
            phase = phase_for(plan, monday(destination))
            modern = plan.get("raceProgress", {}).get("trainingStart")
            tune_up = is_tune_up(item)
            early_5k = plan["event"] == "5k" and weeks_to_race(race, destination) == 4
            in_specific = phase == "race-specific" if modern else early_5k or specific_week(plan["event"], race, destination) is not None
            if tune_up and (phase != "taper" or weeks_to_race(race, destination) != len(taper_factors(plan["event"], race)) - 1
                            or (race - destination).days < 3):
                raise ValueError("Choose a day in the first taper week at least three days before race day.")
            if item["kind"] == "Race pace intervals" and not tune_up and not in_specific:
                raise ValueError("Choose a race-specific build week for this workout.")
            practice = marathon_step(item)
            metadata = plan.get("marathon", {})
            if ("qualityLevels" in metadata or plan.get("raceProgress", {}).get("version")) and item["kind"] in QUALITY_KINDS and not tune_up:
                allowed_phases = ("base", "build", "easier") if is_tempo_check(item) else ("build", "race-specific")
                if phase not in allowed_phases:
                    if is_tempo_check(item):
                        raise ValueError("Choose a pre-taper week for the short tempo check.")
                    raise ValueError("Choose a build week for this harder workout.")
                if item["kind"] == "Faster intervals" and in_specific:
                    raise ValueError("Keep faster intervals in the early build.")
            if practice and not practice_window(plan, destination):
                if modern:
                    raise ValueError("Choose a race-specific week before the taper.")
                raise ValueError("Choose a build-week date at least four weeks before the marathon.")
            for other in plan["workouts"]:
                if other is item or other["skipped"]:
                    continue
                self.validate_schedule_spacing(plan, item, destination, other)

    def validate_schedule_spacing(self, plan, item, destination, other):
        other_date = parse_date(other["date"])
        gap = abs((other_date - destination).days)
        if gap == 0:
            raise ValueError("There is already a run on that date.")
        if gap == 1 and item["kind"] in DEMANDING_KINDS and other["kind"] in DEMANDING_KINDS:
            raise ValueError("Leave a day between demanding sessions.")
        if gap >= PRACTICE_INTERVAL.days:
            return
        practice, other_practice = marathon_step(item), marathon_step(other)
        if practice and other_practice:
            raise ValueError("Leave two weeks between marathon-pace blocks.")
        if monday(other_date) == monday(destination):
            if ((practice and other["kind"] in QUALITY_KINDS)
                    or (other_practice and item["kind"] in QUALITY_KINDS)):
                raise ValueError("Choose separate weeks for a harder workout and marathon-pace practice.")
            if ((plan.get("raceProgress", {}).get("version") or "qualityLevels" in plan.get("marathon", {}))
                    and item["kind"] in QUALITY_KINDS and other["kind"] in QUALITY_KINDS):
                raise ValueError("Choose a build week without another harder workout.")

    def propose_week_changes(self, plan, editable, available, today):
        items = [item for item in editable.values() if not item["skipped"]]
        if all(parse_date(item["date"]) in available for item in items):
            return []
        moving = {item["id"] for item in items}
        fixed = {**plan, "workouts": [item for item in plan["workouts"] if item["id"] not in moving]}
        options = {}
        for item in items:
            source = parse_date(item["date"])
            choices = []
            for day in sorted(available, key=lambda day: (abs(day - source), day)):
                try:
                    self.validate_schedule_change(fixed, item, day, False, today)
                except ValueError:
                    continue
                choices.append(day)
            options[item["id"]] = choices

        placed = {}
        best = {}
        best_score = (0, 0, 0, 0)

        def place(index, kept, demanding, moves, distance):
            nonlocal best, best_score
            if kept + len(items) - index < best_score[0]:
                return
            if index == len(items):
                score = (kept, demanding, -moves, -distance)
                if score > best_score:
                    best_score = score
                    best = {key: item["date"] for key, item in placed.items()}
                return
            item = items[index]
            key, source = item["id"], parse_date(item["date"])
            for day in options[key]:
                try:
                    for other in placed.values():
                        self.validate_schedule_spacing(plan, item, day, other)
                except ValueError:
                    continue
                placed[key] = {**item, "date": day.isoformat()}
                place(index + 1, kept + 1, demanding + (item["kind"] in DEMANDING_KINDS),
                      moves + (day != source), distance + abs((day - source).days))
                del placed[key]
            place(index + 1, kept, demanding, moves, distance)

        place(0, 0, 0, 0, 0)
        return [{"id": item["id"], "date": best.get(item["id"], item["date"]), "skipped": item["id"] not in best}
                for item in items if best.get(item["id"]) != item["date"]]

    def week_schedule(self, state, values):
        plan = self.active_plan(state, values)
        action = values.get("action")
        if action == "retry":
            item = next((item for item in plan["workouts"] if item["id"] == values.get("id")), None)
            if item is None:
                raise ValueError("Choose a workout from the active plan.")
            if item.get("pendingWeekPublish"):
                queue_week_operation(item)
                self.save(state)
                if item.get("pendingWeekPublish"):
                    self.publish_week_operations(state, [item])
                    if item.get("pendingWeekPublish"):
                        raise PublishError(item["pendingWeekPublish"]["error"])
            return None
        if action not in ("propose", "preview", "apply"):
            raise ValueError("Choose a week adjustment action.")
        today = self.today()
        start = parse_date(values.get("weekStart"))
        race = parse_date(plan["date"])
        if start.weekday() != 0 or not monday(today) <= start <= monday(race):
            raise ValueError("Choose an upcoming week starting on Monday.")
        end = start + timedelta(days=6)
        days = {start + timedelta(days=index) for index in range(7)}
        available = {day for day in days if today <= day < race}
        dates = values.get("unavailableDates", [])
        if not isinstance(dates, list) or len(dates) > 7:
            raise ValueError("Choose unavailable days in this week.")
        unavailable = {parse_date(value) for value in dates}
        if not unavailable <= available:
            raise ValueError("Choose unavailable days in this week before race day.")
        available -= unavailable

        first, last = start.isoformat(), end.isoformat()
        matches = matched_runs(state)
        week = [item for item in plan["workouts"] if first <= item["date"] <= last]
        editable = {item["id"]: item for item in week if today.isoformat() <= item["date"] < plan["date"]
                    and item["kind"] != "Race day" and item["id"] not in matches}
        changes = self.propose_week_changes(plan, editable, available, today) if action == "propose" else values.get("changes")
        if not isinstance(changes, list) or len(changes) > 7:
            raise ValueError("Choose workouts to adjust in this week.")
        requested = {}
        for change in changes:
            if (not isinstance(change, dict) or not isinstance(change.get("id"), str)
                    or change["id"] in requested or type(change.get("skipped")) is not bool):
                raise ValueError("Enter one move or skip for each workout.")
            day = parse_date(change.get("date"))
            requested[change["id"]] = {"id": change["id"], "date": day.isoformat(), "skipped": change["skipped"]}
        schedule = [{key: value for key, value in item.items() if key not in (*CALENDAR_FIELDS, "pendingWeekPublish")}
                    for item in plan["workouts"]]
        token = preview_token({**plan, "workouts": schedule}, matches, today.isoformat(), first,
                              sorted(day.isoformat() for day in unavailable), requested)
        if action == "apply" and values.get("token") != token:
            raise ValueError("The schedule changed. Preview the week again.")

        changed = {}
        for key, change in requested.items():
            item = editable.get(key)
            if item is None:
                raise ValueError("Only upcoming, uncompleted workouts in this week can be adjusted.")
            if change["skipped"]:
                if change["date"] != item["date"]:
                    raise ValueError("Skip the workout on its original date.")
            elif parse_date(change["date"]) not in available:
                raise ValueError("Choose an available day in this week for each moved workout.")
            if (change["date"], change["skipped"]) != (item["date"], item["skipped"]):
                changed[key] = {**item, **change}
        workouts = sorted((changed.get(item["id"], item) for item in plan["workouts"]), key=lambda item: item["date"])
        candidate = {**plan, "workouts": workouts}
        for key, original in editable.items():
            item = changed.get(key, original)
            day = parse_date(item["date"])
            if not item["skipped"] and day in unavailable:
                raise ValueError("Move or skip each workout on an unavailable day.")
            if key in changed:
                self.validate_schedule_change(candidate, item, day, item["skipped"], today)

        if action != "apply":
            def summary(items):
                return {"metres": sum(item["metres"] for item in items if not item["skipped"]),
                        "sessions": [{"id": item["id"], "date": item["date"], "name": workout_name(item),
                                      "metres": item["metres"], "skipped": item["skipped"]} for item in items]}
            return {"weekStart": first, "changes": list(requested.values()), "token": token,
                    "before": summary(week),
                    "after": summary([item for item in workouts if first <= item["date"] <= last])}
        if changed:
            pending = []
            if plan["published"]:
                for item in changed.values():
                    queue_week_operation(item)
                    if "pendingWeekPublish" in item:
                        pending.append(item)
            state["plan"] = candidate
            # The updated calendar and all delivery operations must be durable before contacting Intervals.icu.
            self.save(state)
            self.publish_week_operations(state, pending)
        return None

    def schedule_preview(self, plan, item, destination, skipped):
        source = parse_date(item["date"])
        weeks = sorted({day - timedelta(days=day.weekday()) for day in (source, destination)})
        changed = {**item, "date": destination.isoformat(), "skipped": skipped}
        calendar = sorted((changed if session is item else session for session in plan["workouts"]),
                          key=lambda session: session["date"])
        preview = {"date": changed["date"], "fromDate": item["date"], "skip": skipped, "weeks": []}
        for start in weeks:
            first, last = start.isoformat(), (start + timedelta(days=6)).isoformat()
            sessions = [{key: session[key] for key in ("id", "date", "kind", "metres", "skipped")}
                        for session in calendar if first <= session["date"] <= last]
            preview["weeks"].append({"start": first, "sessions": sessions})
        snapshot = {"plan": plan["id"], "id": item["id"], "wasSkipped": item["skipped"], **preview}
        preview["token"] = sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()
        return preview

    def edit(self, state, values):
        today = self.today()
        plan, item = self.editable_workout(state, values, today)
        action = values.get("action")
        if action == "options":
            options = []
            start = max(today, parse_date(item["date"]) - timedelta(days=3))
            for offset in range(14):
                destination = start + timedelta(days=offset)
                if destination.isoformat() == item["date"] or destination >= parse_date(plan["date"]):
                    continue
                try:
                    self.validate_schedule_change(plan, item, destination, False, today)
                except ValueError:
                    continue
                options.append(destination.isoformat())
            return {"dates": options}
        destination = parse_date(values.get("date"))
        skipped = values.get("skipped")
        self.validate_schedule_change(plan, item, destination, skipped, today)
        if action is not None:
            if skipped and destination.isoformat() != item["date"]:
                raise ValueError("The workout moved. Reopen it before skipping.")
            preview = self.schedule_preview(plan, item, destination, skipped)
            if action == "preview":
                return preview
            if action != "apply" or values.get("token") != preview["token"]:
                raise ValueError("The schedule changed. Preview the move or skip again.")
        item["date"], item["skipped"] = destination.isoformat(), skipped
        if "pendingWeekPublish" in item:
            queue_week_operation(item)
        plan["workouts"].sort(key=lambda item: item["date"])
        self.save(state)
        if plan["published"]:
            try:
                self.publish(state)
            except PublishError as error:
                raise PublishError(f"Schedule saved. Publishing is pending. {error}") from error
        return None

    def sync_garmin(self, automatic):
        if self.garmin is None:
            raise GarminError("Set GARMIN_PERSONAL_API_KEY on the server to sync completed runs.")
        with self.garmin_lock:
            state = self.load()
            now = datetime.now(self.timezone)
            last_sync = state.get("lastGarminSync")
            if not automatic or not last_sync or now - datetime.fromisoformat(last_sync) >= timedelta(minutes=5):
                last = now.date()
                first = last - timedelta(days=90)
                if state["plan"]:
                    first = min(first, parse_date(state["plan"]["workouts"][0]["date"]))
                if automatic and last_sync:
                    first = max(first, datetime.fromisoformat(last_sync).date() - timedelta(days=2))
                activities = self.garmin.runs(first, last, self.timezone)
                # Re-read after network calls to preserve changes made by another request.
                with self.lock:
                    state = self.load()
                    state["activities"].update(activities)
                    coverage = state.get("garminHistoryFrom")
                    if coverage or not automatic or not last_sync:
                        state["garminHistoryFrom"] = min(coverage or first.isoformat(), first.isoformat())
                    state["lastGarminSync"] = datetime.now(self.timezone).isoformat(timespec="seconds")
                    self.save(state)
            state = self.refresh_workout_splits(state, now)
            return self.refresh_garmin_check_ins(state, now, automatic)

    def refresh_garmin_check_ins(self, state, now, automatic):
        cached_check_ins = state["garminCheckIns"]
        timestamp = now.timestamp()
        checked_before = (now - timedelta(days=1)).timestamp()
        recent_from = (now.date() - timedelta(days=6)).isoformat()
        runs = sorted((state["activities"][activity_id] for activity_id in matched_runs(state).values()),
                      key=lambda run: (run["date"], run["id"]), reverse=True)
        due, manual_refresh = [], []
        for run in runs:
            activity_id = run["id"]
            cached = cached_check_ins.get(activity_id, {})
            if cached.get("retryAt", 0) > timestamp:
                continue
            checked_at = cached.get("checkedAt")
            recent = run["date"] >= recent_from
            if checked_at is None or "retryAt" in cached or (recent and checked_at <= checked_before):
                due.append(activity_id)
            elif not automatic and recent:
                manual_refresh.append(activity_id)

        updates = {}
        # Keep first imports and scheduled retries moving even if manual syncs are frequent.
        for activity_id in (due + manual_refresh)[:4]:
            try:
                check_in = self.garmin.activity_check_in(activity_id)
            except GarminError:
                updates[activity_id] = {**cached_check_ins.get(activity_id, {}),
                                        "retryAt": timestamp + timedelta(hours=1).total_seconds()}
            else:
                updates[activity_id] = {"checkIn": check_in, "checkedAt": timestamp}
        if updates:
            with self.lock:
                state = self.load()
                state["garminCheckIns"].update(updates)
                self.save(state)
        return state

    def refresh_workout_splits(self, state, now):
        plan = state["plan"]
        if not plan:
            return state
        matches = matched_runs(state)
        pending = []
        for item in reversed(plan["workouts"]):
            activity_id = matches.get(item["id"])
            if not activity_id or not any(step["label"] in PACE_STEP_LABELS for step in item["steps"]):
                continue
            cached = state["workoutSplits"].get(activity_id)
            if cached is None or (cached.get("retryAt") and cached["retryAt"] <= now.timestamp()):
                pending.append(activity_id)
        updates = {}
        for activity_id in pending[:4]:
            try:
                evidence = self.garmin.workout_splits(activity_id)
                if evidence is not None:
                    updates[activity_id] = {"evidence": evidence}
                    continue
            except GarminError:
                pass  # A delayed or unavailable file must not block the whole-run summary.
            recent = parse_date(state["activities"][activity_id]["date"]) >= now.date() - timedelta(days=2)
            delay = timedelta(hours=1) if recent else timedelta(days=7)
            updates[activity_id] = {"retryAt": (now + delay).timestamp()}
        if updates:
            with self.lock:
                state = self.load()
                state["workoutSplits"].update(updates)
                self.save(state)
        return state

    def background_sync(self, stop, minutes):
        while not stop.is_set():
            try:
                self.sync_garmin(automatic=True)
            except GarminError as error:
                logging.warning("Garmin sync: %s", error)
            stop.wait(minutes * 60)

    def link_activity(self, state, values):
        plan = self.active_plan(state, values)
        item = next((item for item in plan["workouts"] if item["id"] == values.get("id")), None)
        if not item or item["skipped"] or item["date"] > self.today().isoformat():
            raise ValueError("Choose a scheduled session from today or earlier.")
        if "activityId" not in values:
            raise ValueError("Choose a Garmin run or unlink this session.")
        activity_id = values["activityId"]
        if activity_id is not None:
            if not isinstance(activity_id, str) or activity_id not in state["activities"]:
                raise ValueError("The Garmin run is unavailable. Try syncing again.")
            if any(run_id == activity_id and item_id != item["id"]
                   for item_id, run_id in matched_runs(state).items()):
                raise ValueError("Unlink this run from its other session first.")
        state["manualLinks"][item["id"]] = activity_id
        self.save(state)

    def record_effort(self, state, values):
        plan = self.active_plan(state, values)
        item = next((item for item in plan["workouts"] if item["id"] == values.get("id")), None)
        if not item or item["kind"] not in EFFORT_KINDS:
            raise ValueError("Choose a completed training run.")
        activity_id = matched_runs(state).get(item["id"])
        if activity_id is None or activity_id != values.get("activityId"):
            raise ValueError("The matched run changed. Reopen the workout and try again.")
        effort = values.get("effort")
        if "effort" not in values or effort not in (None, "easy", "moderate", "hard"):
            raise ValueError("Choose an effort rating.")
        ratings = state["tempoEfforts"] if item["kind"] in QUALITY_KINDS else state["runEfforts"]
        if effort is None:
            ratings.pop(activity_id, None)
        else:
            ratings[activity_id] = effort
        self.save(state)

    def interval_activities(self, state, matches):
        intervals = {activity_id for activity_id, has_intervals in state["benchmarkChecks"].items() if has_intervals}
        intervals.update(activity_id for activity_id, entry in state["workoutSplits"].items() if entry.get("evidence"))
        intervals.update(run["id"] for run in state["activities"].values() if INTERVAL_TITLE.search(run["name"]))
        if state["plan"]:
            intervals.update(matches[item["id"]] for item in state["plan"]["workouts"] if item["id"] in matches
                             and any(step["label"] in PACE_STEP_LABELS for step in item["steps"]))
        return intervals

    def benchmark_run(self, state, values, matches):
        activity_id = values.get("activityId")
        run = state["activities"].get(activity_id) if isinstance(activity_id, str) else None
        if run is None:
            raise ValueError("Choose an imported race or time trial.")
        if activity_id in self.interval_activities(state, matches):
            raise ValueError("This activity contains intervals. Choose a continuous race or time trial, or enter its result manually.")
        if values.get("continuous") is not True:
            raise ValueError("Confirm that this activity is one continuous race or time trial.")
        return run

    def check_garmin_benchmark(self, values):
        if self.garmin is None:
            return
        with self.garmin_lock:
            state = self.load()
            plan = self.active_plan(state, values)
            run = self.benchmark_run(state, values, matched_runs(state))
            if values.get("mode") == "benchmark" and values.get("raceForecast"):
                benchmark(values, self.today(), run)
            elif values.get("mode") == "benchmark":
                if not goal_details(plan):
                    raise ValueError("Choose an active marathon plan with a finish-time goal.")
                make_benchmark(values, self.today(), run)
            if run["id"] in state["benchmarkChecks"]:
                return
            try:
                has_intervals = self.garmin.activity_has_intervals(run["id"])
            except GarminError as error:
                raise GarminError("Could not check this activity for intervals. Try again or enter a continuous race result manually.") from error
            with self.lock:
                state = self.load()
                state["benchmarkChecks"][run["id"]] = has_intervals
                self.save(state)

    def pace_change(self, state, values):
        plan = self.active_plan(state, values)
        completed = matched_runs(state)
        activity_id = values.get("activityId")
        action = values.get("action")
        today = self.today()
        if action in ("accept_insight", "dismiss_insight"):
            insight = pace_insight(state, completed, self.run_reviews(state, completed), today)
            if insight["status"] != "suggestion" or insight["id"] != values.get("insightId"):
                raise ValueError("This pace insight changed. Review the latest suggestion.")
            if action == "dismiss_insight":
                plan.setdefault("dismissedPaceInsights", []).append(insight["evidenceId"])
                self.save(state)
            else:
                efforts = [step for item in future_tempo_workouts(plan, completed, today) for step in tempo_steps(item)]
                self.apply_pace(state, plan, efforts, insight["proposed"], None)
            return None
        if "manualFast" in values:
            if activity_id is not None:
                raise ValueError("Choose one pace source.")
            fast = values["manualFast"]
            slow = values.get("manualSlow")
            fast_seconds = manual_pace_seconds(fast)
            slow_seconds = fast_seconds if slow in (None, "") else manual_pace_seconds(slow)
            if fast_seconds > slow_seconds:
                raise ValueError("The faster pace must have a smaller time per km than the slower pace.")
            benchmark = {"manualFast": fast, "manualSlow": slow}
            proposed = [fast_seconds, slow_seconds]
        elif activity_id is None:
            minutes = duration_minutes(values.get("benchmarkMinutes"), 8, 900, "race time")
            benchmark = {"benchmarkKm": values.get("benchmarkKm"), "benchmarkMinutes": minutes}
            proposed = tempo_pace(benchmark["benchmarkKm"], benchmark["benchmarkMinutes"])
        else:
            run = self.benchmark_run(state, values, completed)
            if self.garmin is not None and activity_id not in state["benchmarkChecks"]:
                raise ValueError("Preview this Garmin run before applying the pace suggestion.")
            benchmark = {"activityId": activity_id, "continuous": True}
            # Elapsed time keeps pauses from making a benchmark look faster.
            proposed = tempo_pace(run["metres"] / 1000, run["elapsedSeconds"] / 60)
        efforts = [step for item in future_tempo_workouts(plan, completed, today) for step in tempo_steps(item)]
        if not efforts:
            raise ValueError("There are no future tempo efforts to update.")
        current = efforts[0]["pace"]
        change = {**benchmark, "current": current, "proposed": proposed,
                  "changed": any(step["pace"] != proposed for step in efforts)}
        if action == "preview":
            return change
        if (action != "accept" or values.get("current") != current
                or values.get("proposed") != proposed):
            raise ValueError("Review the latest pace suggestion before applying it.")
        if change["changed"]:
            self.apply_pace(state, plan, efforts, proposed, activity_id)
        return None

    def apply_pace(self, state, plan, efforts, proposed, activity_id):
        for step in efforts:
            step["pace"] = proposed
        plan["paceBenchmarkId"] = activity_id
        if "marathon" in plan:
            metadata = plan["marathon"]
            metadata["tempoPace"] = proposed
            if guidance := metadata.get("easyGuidance"):
                centre = sum(guidance["range"]) // 2
                guidance["range"] = easy_range(centre, proposed)
                completed = matched_runs(state)
                today = self.today().isoformat()
                eligible = {item["id"] for item in plan["workouts"] if item["date"] >= today
                            and item["id"] not in completed and item.get("easyPace")
                            and item["easyPace"][0] < proposed[-1] + 15}
                plan["workouts"] = apply_easy_range(plan["workouts"], guidance["range"], eligible)
        self.save(state)
        if plan["published"]:
            try:
                self.publish(state)
            except PublishError as error:
                raise PublishError(f"Paces saved. Publishing is pending. {error}") from error

    def publish(self, state, workout_ids=None):
        if self.intervals is None:
            raise PublishError("Set INTERVALS_API_KEY on the server before publishing.")
        plan = state["plan"]
        if not plan:
            raise PublishError("Create a plan first.")
        completed = matched_runs(state)
        upcoming = [item for item in plan["workouts"]
                    if item["date"] >= self.today().isoformat() and item["id"] not in completed
                    and (workout_ids is None or item["id"] in workout_ids)]
        removals = []
        if workout_ids is None:
            self.clear_retired_workouts(state)
            removals = [item for item in plan["workouts"] if item["skipped"] and calendar_attempted(item)]
        if removals:
            self.remove_calendar_workouts(state, removals)
        changes = [(item, workout_fingerprint(item)) for item in upcoming if not item["skipped"]]
        changes = [(item, fingerprint) for item, fingerprint in changes if needs_publish(item, fingerprint)]
        for offset in range(0, len(changes), 25):
            self.send_calendar_workouts(state, changes[offset:offset + 25])
        plan["published"] = True
        self.save(state)

    def remove_calendar_workouts(self, state, workouts):
        for item in workouts:
            item["publishUnconfirmed"] = True
        self.save(state)
        try:
            self.intervals.remove(workouts)
        except PublishError as error:
            if record_week_publish_error(workouts, str(error)):
                self.save(state)
            raise
        for item in workouts:
            for key in (*CALENDAR_FIELDS, "pendingWeekPublish"):
                item.pop(key, None)
        self.save(state)

    def send_calendar_workouts(self, state, changes):
        workouts = [item for item, _ in changes]
        for item in workouts:
            item["attempted"] = True
            item["publishUnconfirmed"] = True
        self.save(state)
        try:
            result = self.intervals.send(workouts)
        except PublishError as error:
            if record_week_publish_error(workouts, str(error)):
                self.save(state)
            raise
        missing = []
        for item, fingerprint in changes:
            remote_id = result.get(f"fitness-{item['id']}")
            if remote_id is None:
                missing.append(item)
                continue
            item["remoteId"], item["sentDate"] = remote_id, item["date"]
            item["sentFingerprint"] = fingerprint
            item.pop("publishUnconfirmed", None)
            item.pop("pendingWeekPublish", None)
        message = "Intervals.icu did not confirm every workout. Try publishing again."
        record_week_publish_error(missing, message)
        self.save(state)
        if missing:
            raise PublishError(message)

    def publish_week_operations(self, state, workouts):
        if not workouts:
            return
        if self.intervals is None:
            record_week_publish_error(workouts, "Set INTERVALS_API_KEY on the server before publishing.")
            self.save(state)
            return
        updates = []
        for item in workouts:
            if item["pendingWeekPublish"]["operation"] == "update":
                updates.append((item, workout_fingerprint(item)))
            else:
                try:
                    self.remove_calendar_workouts(state, [item])
                except PublishError:
                    continue
        if updates:
            try:
                self.send_calendar_workouts(state, updates)
            except PublishError:
                pass  # The week is saved and each unconfirmed operation remains pending.


class Handler(BaseHTTPRequestHandler):
    def authorized(self):
        password = self.server.password
        if not password:
            return True
        try:
            scheme, token = self.headers.get("Authorization", "").split(" ", 1)
            credentials = b64decode(token, validate=True) if scheme.lower() == "basic" else b""
        except (ValueError, Base64Error):
            credentials = b""
        if compare_digest(credentials, f"runner:{password}".encode()):
            return True
        self.respond(401, b"Sign in to Run Fatboy Run.", "text/plain", {"WWW-Authenticate": 'Basic realm="Run Fatboy Run"'})
        return False

    def respond(self, status, body, content_type, headers=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; base-uri 'none'")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def json(self, status, value):
        self.respond(status, json.dumps(value).encode(), "application/json")

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/healthz":
            try:
                with closing(sqlite3.connect(self.server.database)) as db:
                    db.execute("SELECT id FROM planner LIMIT 1").fetchone()
            except sqlite3.Error:
                self.json(503, {"status": "unavailable"})
            else:
                self.json(200, {"status": "ok"})
            return
        if path == "/api/widget/today":
            token = self.server.widget_token
            if not token:
                self.json(404, {"error": "The Home Screen widget is disabled."})
            elif not compare_digest(self.headers.get("Authorization", "").encode(), f"Bearer {token}".encode()):
                self.json(401, {"error": "A valid widget token is required."})
            else:
                self.json(200, self.server.widget_today())
            return
        if not self.authorized():
            return
        if path == "/api/state":
            self.json(200, self.server.view(self.server.load()))
        elif path in ASSETS:
            name, content_type = ASSETS[path]
            self.respond(200, (ROOT / "public" / name).read_bytes(), content_type)
        else:
            self.json(404, {"error": "Page not found."})

    def do_POST(self):
        if not self.authorized():
            return
        path = urlsplit(self.path).path
        if path not in ("/api/plan", "/api/plan/cancel", "/api/marathon", "/api/race-plan", "/api/calendar/cleanup", "/api/edit", "/api/publish",
                        "/api/schedule/week",
                        "/api/activities/sync", "/api/activities/link", "/api/activities/effort", "/api/pace"):
            self.json(404, {"error": "Page not found."})
            return
        if self.headers.get("X-Fitness-Request") != "1" or self.headers.get_content_type() != "application/json":
            self.json(403, {"error": "This action requires a request from the planner."})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 8192:
                raise ValueError()
            values = json.loads(self.rfile.read(length))
            if not isinstance(values, dict):
                raise ValueError()
        except (ValueError, UnicodeError):
            self.json(400, {"error": "Invalid request data."})
            return
        if path == "/api/activities/sync":
            try:
                state = self.server.sync_garmin(values.get("automatic") is True)
                self.json(200, self.server.view(state))
            except GarminError as error:
                self.json(502, {**self.server.view(self.server.load()), "error": str(error)})
            return
        tempo_preview = path == "/api/pace" and values.get("action") == "preview"
        goal_benchmark = (path in ("/api/marathon", "/api/race-plan")
                          and values.get("mode") == "benchmark" and values.get("action") == "save")
        if (tempo_preview or goal_benchmark) and values.get("activityId") is not None:
            try:
                self.server.check_garmin_benchmark({**values, "raceForecast": path == "/api/race-plan"})
            except ValueError as error:
                self.json(400, {"error": str(error)})
                return
            except GarminError as error:
                self.json(502, {**self.server.view(self.server.load()), "error": str(error)})
                return
        with self.server.lock:
            state = self.server.load()
            try:
                suggestion, schedule, marathon_preview, week_preview = None, None, None, None
                if path == "/api/plan":
                    marathon_preview = self.server.make_plan(state, values)
                elif path == "/api/marathon":
                    marathon_preview = self.server.marathon_change(state, values)
                elif path == "/api/race-plan":
                    marathon_preview = self.server.race_change(state, values)
                elif path == "/api/plan/cancel":
                    self.server.cancel_plan(state, values)
                elif path == "/api/calendar/cleanup":
                    self.server.clear_retired_workouts(state)
                elif path == "/api/edit":
                    schedule = self.server.edit(state, values)
                elif path == "/api/schedule/week":
                    week_preview = self.server.week_schedule(state, values)
                elif path == "/api/activities/link":
                    self.server.link_activity(state, values)
                elif path == "/api/activities/effort":
                    self.server.record_effort(state, values)
                elif path == "/api/pace":
                    suggestion = self.server.pace_change(state, values)
                else:
                    self.server.active_plan(state, values)
                    self.server.publish(state)
                result = self.server.view(state)
                if suggestion is not None:
                    result["suggestion"] = suggestion
                if schedule is not None:
                    result["schedule"] = schedule
                if marathon_preview is not None:
                    result["marathonPreview"] = marathon_preview
                if week_preview is not None:
                    result["weekPreview"] = week_preview
                self.json(200, result)
            except (ValueError, OverflowError) as error:
                details = self.server.view(state) if path in ("/api/pace", "/api/marathon", "/api/schedule/week") else {}
                self.json(400, {**details, "error": str(error)})
            except PublishError as error:
                self.json(502, {**self.server.view(state), "error": str(error)})


def main():
    parser = argparse.ArgumentParser(description="Start Run Fatboy Run, a personal race planner.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", default=8080, type=int)
    parser.add_argument("--database", default=ROOT / "data" / "fitness.sqlite", type=Path)
    args = parser.parse_args()
    password = os.environ.get("FITNESS_PASSWORD")
    if args.host != "127.0.0.1" and (not password or len(password) < 12):
        parser.error("Set a FITNESS_PASSWORD of at least 12 characters before binding beyond localhost.")
    key = os.environ.get("INTERVALS_API_KEY", "").strip()
    garmin_key = os.environ.get("GARMIN_PERSONAL_API_KEY", "").strip()
    try:
        garmin_sync_minutes = int(os.environ.get("GARMIN_SYNC_MINUTES", "15"))
    except ValueError:
        parser.error("GARMIN_SYNC_MINUTES must be 0 or a whole number of at least 5.")
    if garmin_sync_minutes != 0 and garmin_sync_minutes < 5:
        parser.error("GARMIN_SYNC_MINUTES must be 0 or a whole number of at least 5.")
    args.database.parent.mkdir(parents=True, exist_ok=True)
    timezone = ZoneInfo(os.environ.get("FITNESS_TIMEZONE", "Europe/London"))
    widget_token = os.environ.get("FITNESS_WIDGET_TOKEN", "").strip()
    with FitnessServer((args.host, args.port), args.database, timezone, password,
                       Intervals(key) if key else None, Garmin(garmin_key) if garmin_key else None,
                       widget_token=widget_token) as server:
        stop = Event()
        if garmin_key and garmin_sync_minutes:
            Thread(target=server.background_sync, args=(stop, garmin_sync_minutes), daemon=True).start()
        print(f"Run Fatboy Run is running at http://{args.host}:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()


if __name__ == "__main__":
    main()
