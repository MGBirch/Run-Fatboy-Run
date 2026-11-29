import argparse
from base64 import b64decode
from binascii import Error as Base64Error
from contextlib import closing
from datetime import datetime, timedelta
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
from garmin import Garmin, GarminError
from intervals import Intervals, PublishError, event_payload
from planner import generate, parse_date, tempo_pace
from run_review import EFFORT_LABEL, review


ROOT = Path(__file__).resolve().parent
ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
    "/icon.png": ("icon.png", "image/png"),
}
INTERVAL_TITLE = re.compile(r"\b(?:intervals?|reps?|repeats?)\b|\b\d+\s*[x×]\s*\d", re.IGNORECASE)


def workout_fingerprint(item):
    payload = json.dumps(event_payload(item), sort_keys=True, ensure_ascii=False)
    return sha256(payload.encode()).hexdigest()


def needs_publish(item, fingerprint):
    return item.get("publishUnconfirmed") or item.get("sentFingerprint") != fingerprint


def manual_pace_seconds(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,2}:[0-5][0-9]", value.strip()):
        raise ValueError("Enter a pace as minutes:seconds per km, for example 4:30.")
    minutes, seconds = map(int, value.strip().split(":"))
    pace = minutes * 60 + seconds
    if not 150 <= pace <= 1200:
        raise ValueError("Enter a pace between 2:30 and 20:00 per km.")
    return pace


class FitnessServer(ThreadingHTTPServer):
    def __init__(self, address, database, timezone, password, intervals, garmin=None):
        self.database = database
        self.timezone = timezone
        self.password = password
        self.intervals = intervals
        self.garmin = garmin
        self.garmin_lock = Lock()
        self.lock = Lock()
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS planner (id INTEGER PRIMARY KEY, state TEXT NOT NULL)")
        super().__init__(address, Handler)

    def today(self):
        return datetime.now(self.timezone).date()

    def load(self):
        with closing(sqlite3.connect(self.database)) as db:
            row = db.execute("SELECT state FROM planner WHERE id = 1").fetchone()
        state = json.loads(row[0]) if row else {"plan": None, "retired": []}
        state.setdefault("activities", {})
        state.setdefault("manualLinks", {})
        state.setdefault("workoutSplits", {})
        state.setdefault("benchmarkChecks", {})
        state.setdefault("runEfforts", {})
        if state["plan"]:
            for item in state["plan"]["workouts"]:
                if item.get("sentDate") and "sentFingerprint" not in item:
                    # Legacy plans only tracked date. Keep already acknowledged workouts stable.
                    item["sentFingerprint"] = workout_fingerprint({**item, "date": item["sentDate"]})
        return state

    def save(self, state):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("INSERT OR REPLACE INTO planner (id, state) VALUES (1, ?)", (json.dumps(state),))

    def view(self, state):
        plan = state["plan"]
        matches = matched_runs(state)
        reviews = {item["id"]: review(item, state["activities"][matches[item["id"]]],
                                      state["workoutSplits"].get(matches[item["id"]], {}).get("evidence"))
                   for item in plan["workouts"] if item["id"] in matches} if plan else {}
        if plan:
            for item in plan["workouts"]:
                activity_id = matches.get(item["id"])
                effort = state["runEfforts"].get(activity_id)
                if effort and item["kind"] in {"Easy run", "Long run"}:
                    reviews[item["id"]]["effort"] = effort
        pending = [item["id"] for item in plan["workouts"]
                   if needs_publish(item, workout_fingerprint(item))] if plan else []
        return {"plan": state["plan"], "cleanupPending": len(state["retired"]),
                "connected": self.intervals is not None, "today": self.today().isoformat(),
                "pendingWorkouts": pending,
                "garminConfigured": self.garmin is not None,
                "lastGarminSync": state.get("lastGarminSync"), "matches": matches, "reviews": reviews,
                "intervalActivities": sorted(self.interval_activities(state, matches)),
                "activities": sorted(state["activities"].values(), key=lambda run: (run["date"], run["id"]), reverse=True)}

    def make_plan(self, state, values):
        old = state["plan"]
        if old and values.get("replaceId") != old["id"]:
            raise ValueError("Confirm replacement of the current plan.")
        state["plan"] = generate(values, self.today())
        state["plan"]["published"] = False
        state["manualLinks"].clear()
        if old:
            self.retire_workouts(state, old)
        self.save(state)

    def retire_workouts(self, state, plan):
        today = self.today().isoformat()
        state["retired"].extend(
            item for item in plan["workouts"]
            if (item.get("attempted") or item.get("remoteId") is not None or item.get("sentDate"))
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

    def edit(self, state, values):
        plan = self.active_plan(state, values)
        item = next((item for item in plan["workouts"] if item["id"] == values.get("id")), None)
        if not item or item["kind"] == "Race day" or item["date"] < self.today().isoformat():
            raise ValueError("Only upcoming training sessions can be edited.")
        if item["id"] in matched_runs(state):
            raise ValueError("Unlink the completed run before editing this session.")
        destination = parse_date(values.get("date"))
        skipped = values.get("skipped")
        if type(skipped) is not bool or not self.today() <= destination < parse_date(plan["date"]):
            raise ValueError("Choose a training date between today and race day.")
        if not skipped:
            for other in plan["workouts"]:
                if other is item or other["skipped"]:
                    continue
                gap = abs((parse_date(other["date"]) - destination).days)
                if gap == 0:
                    raise ValueError("There is already a run on that date.")
                hard = {"Tempo intervals", "Long run", "Race day"}
                if gap == 1 and item["kind"] in hard and other["kind"] in hard:
                    raise ValueError("Leave a day between demanding sessions.")
        item["date"], item["skipped"] = destination.isoformat(), skipped
        plan["workouts"].sort(key=lambda item: item["date"])
        self.save(state)
        if plan["published"]:
            self.publish(state)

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
                    state["lastGarminSync"] = datetime.now(self.timezone).isoformat(timespec="seconds")
                    self.save(state)
            return self.refresh_workout_splits(state, now)

    def refresh_workout_splits(self, state, now):
        plan = state["plan"]
        if not plan:
            return state
        matches = matched_runs(state)
        pending = []
        for item in reversed(plan["workouts"]):
            activity_id = matches.get(item["id"])
            if not activity_id or not any(step["label"] == EFFORT_LABEL for step in item["steps"]):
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
        if not item or item["kind"] not in {"Easy run", "Long run"}:
            raise ValueError("Choose a completed easy or long run.")
        activity_id = matched_runs(state).get(item["id"])
        if activity_id is None or activity_id != values.get("activityId"):
            raise ValueError("The matched run changed. Reopen the workout and try again.")
        effort = values.get("effort")
        if "effort" not in values or effort not in (None, "easy", "moderate", "hard"):
            raise ValueError("Choose Easy, Moderate, or Hard.")
        if effort is None:
            state["runEfforts"].pop(activity_id, None)
        else:
            state["runEfforts"][activity_id] = effort
        self.save(state)

    def interval_activities(self, state, matches):
        intervals = {activity_id for activity_id, has_intervals in state["benchmarkChecks"].items() if has_intervals}
        intervals.update(activity_id for activity_id, entry in state["workoutSplits"].items() if entry.get("evidence"))
        intervals.update(run["id"] for run in state["activities"].values() if INTERVAL_TITLE.search(run["name"]))
        if state["plan"]:
            intervals.update(matches[item["id"]] for item in state["plan"]["workouts"] if item["id"] in matches
                             and any(step["label"] == EFFORT_LABEL for step in item["steps"]))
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
            self.active_plan(state, values)
            run = self.benchmark_run(state, values, matched_runs(state))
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
            benchmark = {"benchmarkKm": values.get("benchmarkKm"), "benchmarkMinutes": values.get("benchmarkMinutes")}
            proposed = tempo_pace(benchmark["benchmarkKm"], benchmark["benchmarkMinutes"])
        else:
            run = self.benchmark_run(state, values, completed)
            if self.garmin is not None and activity_id not in state["benchmarkChecks"]:
                raise ValueError("Preview this Garmin run before applying the pace suggestion.")
            benchmark = {"activityId": activity_id, "continuous": True}
            # Elapsed time keeps pauses from making a benchmark look faster.
            proposed = tempo_pace(run["metres"] / 1000, run["elapsedSeconds"] / 60)
        today = self.today().isoformat()
        efforts = [step for item in plan["workouts"]
                   if item["date"] > today and not item["skipped"] and item["id"] not in completed
                   for step in item["steps"] if step["label"] == EFFORT_LABEL]
        if not efforts:
            raise ValueError("There are no future tempo efforts to update.")
        current = efforts[0]["pace"]
        change = {**benchmark, "current": current, "proposed": proposed,
                  "changed": any(step["pace"] != proposed for step in efforts)}
        if values.get("action") == "preview":
            return change
        if (values.get("action") != "accept" or values.get("current") != current
                or values.get("proposed") != proposed):
            raise ValueError("Review the latest pace suggestion before applying it.")
        if change["changed"]:
            for step in efforts:
                step["pace"] = proposed
            plan["paceBenchmarkId"] = activity_id
            self.save(state)
            if plan["published"]:
                try:
                    self.publish(state)
                except PublishError as error:
                    raise PublishError(f"Paces saved. Publishing is pending. {error}") from error
        return None

    def publish(self, state):
        if self.intervals is None:
            raise PublishError("Set INTERVALS_API_KEY on the server before publishing.")
        plan = state["plan"]
        if not plan:
            raise PublishError("Create a plan first.")
        completed = matched_runs(state)
        upcoming = [item for item in plan["workouts"]
                    if item["date"] >= self.today().isoformat() and item["id"] not in completed]
        self.clear_retired_workouts(state)
        removals = [item for item in plan["workouts"] if item["skipped"] and item.get("attempted")]
        if removals:
            self.intervals.remove(removals)
            for item in removals:
                for key in ("remoteId", "sentDate", "sentFingerprint", "attempted", "publishUnconfirmed"):
                    item.pop(key, None)
            self.save(state)
        changes = [(item, workout_fingerprint(item)) for item in upcoming if not item["skipped"]]
        changes = [(item, fingerprint) for item, fingerprint in changes if needs_publish(item, fingerprint)]
        for offset in range(0, len(changes), 25):
            batch = changes[offset:offset + 25]
            for item, _ in batch:
                item["attempted"] = True
                item["publishUnconfirmed"] = True
            self.save(state)
            result = self.intervals.send([item for item, _ in batch])
            for item, fingerprint in batch:
                remote_id = result.get(f"fitness-{item['id']}")
                if remote_id is not None:
                    item["remoteId"], item["sentDate"] = remote_id, item["date"]
                    item["sentFingerprint"] = fingerprint
                    item.pop("publishUnconfirmed", None)
            self.save(state)
            if any(item.get("publishUnconfirmed") for item, _ in batch):
                raise PublishError("Intervals.icu did not confirm every workout. Try publishing again.")
        plan["published"] = True
        self.save(state)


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
        self.respond(401, b"Sign in to Fitness.", "text/plain", {"WWW-Authenticate": 'Basic realm="Fitness"'})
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
        if path not in ("/api/plan", "/api/plan/cancel", "/api/calendar/cleanup", "/api/edit", "/api/publish",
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
        if path == "/api/pace" and values.get("action") == "preview" and values.get("activityId") is not None:
            try:
                self.server.check_garmin_benchmark(values)
            except ValueError as error:
                self.json(400, {"error": str(error)})
                return
            except GarminError as error:
                self.json(502, {**self.server.view(self.server.load()), "error": str(error)})
                return
        with self.server.lock:
            state = self.server.load()
            try:
                suggestion = None
                if path == "/api/plan":
                    self.server.make_plan(state, values)
                elif path == "/api/plan/cancel":
                    self.server.cancel_plan(state, values)
                elif path == "/api/calendar/cleanup":
                    self.server.clear_retired_workouts(state)
                elif path == "/api/edit":
                    self.server.edit(state, values)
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
                self.json(200, result)
            except (ValueError, OverflowError) as error:
                details = self.server.view(state) if path == "/api/pace" else {}
                self.json(400, {**details, "error": str(error)})
            except PublishError as error:
                self.json(502, {**self.server.view(state), "error": str(error)})


def main():
    parser = argparse.ArgumentParser(description="Run the personal race planner.")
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
    with FitnessServer((args.host, args.port), args.database, timezone, password,
                       Intervals(key) if key else None, Garmin(garmin_key) if garmin_key else None) as server:
        stop = Event()
        if garmin_key and garmin_sync_minutes:
            Thread(target=server.background_sync, args=(stop, garmin_sync_minutes), daemon=True).start()
        print(f"Fitness is running at http://{args.host}:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()


if __name__ == "__main__":
    main()
