from base64 import b64encode, urlsafe_b64encode
from datetime import date, datetime, timedelta, timezone
from email.message import Message
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from time import time
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo
from zipfile import ZipFile

from garmin import Garmin, GarminError
from intervals import PublishError, event_payload
from planner import step, workout
from run_review import decode_workout_splits, review
from server import FitnessServer


class GarminTests(unittest.TestCase):
    def test_garmin_identifies_recoveries_and_repeats(self):
        garmin = Garmin("garmin-fixture")
        workouts = [
            [{"steps": [{"intensity": "active"}, {"intensity": "recovery"}]}],
            [{"steps": [{"durationType": "repeat_until_steps_cmplt"}]}],
            [{"steps": [{"intensity": "warmup"}, {"intensity": "active"}, {"intensity": "cooldown"}]}],
        ]
        with patch.object(garmin, "api_read", side_effect=workouts) as read:
            self.assertTrue(garmin.activity_has_intervals("42"))
            self.assertTrue(garmin.activity_has_intervals("42"))
            self.assertFalse(garmin.activity_has_intervals("42"))
        self.assertEqual(read.call_args.args[0], "/activity-service/activity/42/workouts")

    def test_garmin_protocol_and_local_date(self):
        payload = urlsafe_b64encode(json.dumps({"exp": time() + 3600}).encode()).decode().rstrip("=")
        token = f"header.{payload}.signature"
        data = {"activityId": 42, "startTimeGMT": "2026-07-05 23:30:00", "activityName": "Test run",
                "distance": 5000.3, "duration": 1500.1, "elapsedDuration": 1510}
        responses = [BytesIO(token.encode()), HTTPError("", 401, "", Message(), None),
                     BytesIO(token.encode()), BytesIO(json.dumps([data, data]).encode()), BytesIO(b"[]")]
        with patch("garmin.urlopen", side_effect=responses) as http:
            garmin = Garmin("garmin-fixture")
            zone = ZoneInfo("Europe/London")
            day = date(2026, 7, 6)
            runs = garmin.runs(day, day, zone)
            garmin.runs(day, day, zone)
        first_token, first_read, _, second_read, _ = [call.args[0] for call in http.call_args_list]
        self.assertEqual(first_token.get_method(), "POST")
        self.assertEqual(first_token.get_header("Accept"), "*/*")
        self.assertEqual(first_token.get_header("Authorization"), "ApiKey garmin-fixture")
        self.assertEqual(first_read.get_header("Authorization"), f"Bearer {token}")
        self.assertEqual(parse_qs(urlsplit(second_read.full_url).query)["activityType"], ["running"])
        self.assertEqual(runs, {"42": {"id": "42", "name": "Test run", "date": day.isoformat(),
                                      "metres": 5000, "seconds": 1500, "elapsedSeconds": 1510}})

    def test_fit_workout_laps_generate_rep_review(self):
        from garmin_fit_sdk import Encoder, Profile

        planned = workout(date(2026, 7, 6), "Tempo intervals", [step("Warm up", 1200),
                          step("Controlled tempo", 400, [300, 325]), step("Easy jog", 250),
                          step("Controlled tempo", 400, [300, 325]), step("Cool down", 1000)])
        encoder = Encoder()
        types = Profile["mesg_num"]
        encoder.on_mesg(types["FILE_ID"], {"manufacturer": "development", "product": 1,
                        "type": "activity", "time_created": datetime(2026, 7, 6, tzinfo=timezone.utc)})
        for index, target in enumerate(planned["steps"]):
            encoder.on_mesg(types["WORKOUT_STEP"], {"message_index": index, "duration_type": "distance",
                            "duration_value": target["metres"] * 100})
        for index, metres, seconds in [(1, 200, 64), (1, 200, 62), (2, 250, 110), (3, 400, 134)]:
            encoder.on_mesg(types["LAP"], {"wkt_step_index": index, "total_distance": metres,
                            "total_timer_time": seconds})
        with BytesIO() as buffer:
            with ZipFile(buffer, "w") as archive:
                archive.writestr("42_ACTIVITY.fit", encoder.close())
            fit_archive = buffer.getvalue()
        evidence = decode_workout_splits(fit_archive)
        result = review(planned, {"metres": 3300, "seconds": 1210}, evidence)
        self.assertEqual([(rep["pace"], rep["status"]) for rep in result["reps"]],
                         [(315, "in_range"), (335, "slow")])
        planned["steps"][1]["metres"] = 500
        self.assertNotIn("reps", review(planned, {"metres": 3300, "seconds": 1210}, evidence))
        self.assertIsNone(decode_workout_splits(b"PKbroken"))


class Relay:
    def __init__(self):
        self.updated = {}
        self.fail = False
        self.fail_removal = False

    def send(self, workouts):
        payloads = [event_payload(item) for item in workouts]
        self.updated.update((payload["external_id"], payload) for payload in payloads)
        if self.fail:
            raise PublishError("Simulated lost response.")
        return {payload["external_id"]: payload["external_id"] for payload in payloads}

    def remove(self, workouts):
        for item in workouts:
            self.updated.pop(f"fitness-{item['id']}", None)
        if self.fail_removal:
            raise PublishError("Simulated lost removal response.")


class PlannerTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.relay = Relay()
        self.garmin = Mock()
        self.garmin.activity_has_intervals.return_value = False
        self.server = FitnessServer(("127.0.0.1", 0), Path(directory.name) / "fitness.sqlite",
                                    ZoneInfo("Europe/London"), "fixture-password", self.relay, self.garmin)
        self.addCleanup(self.server.server_close)
        self.thread = Thread(target=self.server.serve_forever)
        self.thread.start()
        self.addCleanup(self.stop_server)
        self.today = self.server.today()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def stop_server(self):
        self.server.shutdown()
        self.thread.join()

    def api(self, path, data=None, expected=200, auth=True):
        headers = {"Content-Type": "application/json", "X-Fitness-Request": "1"}
        if auth:
            headers["Authorization"] = "Basic " + b64encode(b"runner:fixture-password").decode()
        request = Request(self.base + path, None if data is None else json.dumps(data).encode(), headers)
        try:
            response = urlopen(request, timeout=5)
        except HTTPError as error:
            response = error
        with response:
            self.assertEqual(response.status, expected)
            body = response.read()
            return json.loads(body) if response.headers.get_content_type() == "application/json" else body

    def seed_plan(self):
        yesterday, tomorrow = self.today - timedelta(days=1), self.today + timedelta(days=1)
        self.past = workout(yesterday, "Easy run", [step("Easy", 5000)])
        self.tempo = workout(tomorrow, "Tempo intervals", [step("Warm up", 1200), step("Controlled tempo", 400, [320, 335])])
        self.long = workout(tomorrow + timedelta(days=2), "Long run", [step("Easy", 11000)])
        plan = {"id": "plan", "name": "Fixture", "event": "10k", "date": (tomorrow + timedelta(weeks=8)).isoformat(),
                "published": True, "workouts": [self.past, self.tempo, self.long]}
        for item in plan["workouts"]:
            item.update(sentDate=item["date"], remoteId=f"fitness-{item['id']}", attempted=True)
        self.server.save({"plan": plan, "retired": []})

    def run_activity(self, activity_id, metres, date_string=None):
        return {"id": activity_id, "name": "Garmin test run", "date": date_string or self.past["date"],
                "metres": metres, "seconds": 1400, "elapsedSeconds": 1440}

    def test_health_and_shell(self):
        self.assertEqual(self.api("/healthz", auth=False), {"status": "ok"})
        self.api("/api/state", auth=False, expected=401)
        self.assertIn(b"This Week", self.api("/"))
        self.assertIn(b"renderWeek", self.api("/app.js"))

    def test_sync_matches_and_manual_override_persist(self):
        self.seed_plan()
        run = self.run_activity("42", 5000)
        self.garmin.runs.return_value = {"42": run}
        state = self.api("/api/activities/sync", {"automatic": True})
        self.assertEqual(state["matches"], {self.past["id"]: "42"})
        self.assertEqual(state["reviews"][self.past["id"]],
                         {"plannedMetres": 5000, "actualMetres": 5000, "seconds": 1400, "averagePace": 280})
        self.garmin.workout_splits.assert_not_called()
        self.api("/api/activities/sync", {"automatic": True})
        self.garmin.runs.assert_called_once()
        extra = self.run_activity("43", 4800)
        self.garmin.runs.return_value = {"42": run, "43": extra}
        state = self.api("/api/activities/sync", {})
        self.assertEqual(len(state["activities"]), 2)
        self.assertEqual(state["matches"], {})
        link = {"planId": "plan", "id": self.past["id"]}
        state = self.api("/api/activities/link", {**link, "activityId": "43"})
        self.assertEqual(state["matches"], {self.past["id"]: "43"})
        self.api("/api/activities/link", {**link, "activityId": None})
        self.garmin.runs.side_effect = GarminError("Simulated Garmin outage.")
        failed_state = self.api("/api/activities/sync", {}, expected=502)
        self.assertEqual(len(failed_state["activities"]), 2)
        self.assertEqual(failed_state["lastGarminSync"], state["lastGarminSync"])
        self.assertEqual(failed_state["matches"], {})
        self.assertEqual(failed_state["reviews"], {})

    def test_sync_reviews_a_tempo_run_without_republishing(self):
        self.seed_plan()
        state = self.server.load()
        tempo = state["plan"]["workouts"][1]
        tempo["date"] = self.today.isoformat()
        self.server.save(state)
        self.garmin.runs.return_value = {"19": self.run_activity("19", 1600, tempo["date"])}
        self.garmin.workout_splits.return_value = {"planned": [1200, 400], "actual": {
            "1": {"metres": 400, "seconds": 132},
        }}
        state = self.api("/api/activities/sync", {})
        self.assertEqual(state["reviews"][tempo["id"]]["reps"][0]["status"], "in_range")
        self.api("/api/activities/sync", {})
        self.garmin.workout_splits.assert_called_once_with("19")
        self.assertFalse(self.relay.updated)

    def test_easy_run_effort_is_saved_with_the_matched_activity(self):
        self.seed_plan()
        self.garmin.runs.return_value = {"42": self.run_activity("42", 5000)}
        self.api("/api/activities/sync", {})
        values = {"planId": "plan", "id": self.past["id"], "activityId": "42"}
        self.api("/api/activities/effort", {**values, "activityId": "stale", "effort": "hard"}, expected=400)
        self.api("/api/activities/effort", {**values, "effort": "hard"})
        current = self.api("/api/state")
        self.assertEqual(current["reviews"][self.past["id"]]["effort"], "hard")
        self.api("/api/activities/effort", {**values, "effort": None})
        self.assertNotIn("effort", self.api("/api/state")["reviews"][self.past["id"]])
        self.assertFalse(self.relay.updated)

    def test_pace_only_change_upserts_same_remote_id_after_failure(self):
        self.seed_plan()
        self.api("/api/publish", {"planId": "plan"})
        self.assertFalse(self.relay.updated, "The upgrade should not republish unchanged workouts")
        self.garmin.runs.return_value = {"42": self.run_activity("42", 5000)}
        self.api("/api/activities/sync", {})
        values = {"planId": "plan", "activityId": "42", "continuous": True}
        review = self.api("/api/pace", {**values, "action": "preview"})["suggestion"]
        self.assertEqual(review["current"], [320, 335])
        self.assertFalse(self.relay.updated)
        self.relay.fail = True
        update = self.api("/api/pace", {**values, **review, "action": "accept"}, expected=502)
        self.assertIn(self.tempo["id"], update["pendingWorkouts"])
        self.relay.fail = False
        retried = self.api("/api/publish", {"planId": "plan"})
        self.assertNotIn(self.tempo["id"], retried["pendingWorkouts"])
        self.assertEqual(list(self.relay.updated), [f"fitness-{self.tempo['id']}"])
        past, changed, long_run = retried["plan"]["workouts"]
        self.assertEqual(changed["steps"][1]["pace"], review["proposed"])
        self.assertIsNone(changed["steps"][0]["pace"])
        self.assertEqual(changed["date"], self.tempo["date"])
        self.assertEqual(changed["metres"], self.tempo["metres"])
        self.assertEqual(long_run["steps"], self.long["steps"])
        self.assertEqual(past["steps"], self.past["steps"])

    def test_manual_tempo_target_previews_then_publishes_only_fast_steps(self):
        self.seed_plan()
        values = {"planId": "plan", "manualFast": "4:30", "manualSlow": ""}
        self.api("/api/pace", {**values, "manualFast": "4:75", "action": "preview"}, expected=400)
        self.api("/api/pace", {**values, "manualSlow": "4:25", "action": "preview"}, expected=400)
        ranged = self.api("/api/pace", {**values, "manualSlow": "4:40", "action": "preview"})["suggestion"]
        self.assertEqual(ranged["proposed"], [270, 280])
        single = self.api("/api/pace", {**values, "action": "preview"})["suggestion"]
        self.assertEqual(single["proposed"], [270, 270])
        self.assertFalse(self.relay.updated)
        applied = self.api("/api/pace", {**values, **single, "action": "accept"})
        workout = applied["plan"]["workouts"][1]
        self.assertEqual(workout["steps"][1]["pace"], [270, 270])
        self.assertIsNone(workout["steps"][0]["pace"])
        self.assertEqual(list(self.relay.updated), [f"fitness-{self.tempo['id']}"])
        self.assertIn("- 400mtr 4:30/km Pace Controlled tempo",
                      self.relay.updated[f"fitness-{self.tempo['id']}"]["description"])

    def test_interval_run_cannot_replace_benchmark_but_manual_result_can(self):
        self.seed_plan()
        state = self.server.load()
        state["plan"]["published"] = False
        self.server.save(state)
        self.garmin.runs.return_value = {"42": self.run_activity("42", 5000)}
        self.garmin.activity_has_intervals.return_value = True
        self.api("/api/activities/sync", {})

        imported = {"planId": "plan", "activityId": "42", "action": "preview"}
        unconfirmed = self.api("/api/pace", imported, expected=400)
        self.assertIn("Confirm", unconfirmed["error"])
        self.garmin.activity_has_intervals.assert_not_called()
        rejected = self.api("/api/pace", {**imported, "continuous": True}, expected=400)
        self.assertIn("contains intervals", rejected["error"])
        self.assertEqual(rejected["intervalActivities"], ["42"])
        self.assertEqual(rejected["plan"]["workouts"][1]["steps"][1]["pace"], [320, 335])

        manual = {"planId": "plan", "benchmarkKm": 5, "benchmarkMinutes": 24}
        suggested = self.api("/api/pace", {**manual, "action": "preview"})["suggestion"]
        updated = self.api("/api/pace", {"planId": "plan", **suggested, "action": "accept"})
        self.assertEqual(updated["plan"]["workouts"][1]["steps"][1]["pace"], suggested["proposed"])
        self.assertFalse(self.relay.updated)

    def test_cancel_removes_only_previous_plans_upcoming_workouts(self):
        self.seed_plan()
        self.relay.send([self.past, self.tempo, self.long])
        self.relay.updated["unrelated-event"] = {}
        self.garmin.runs.return_value = {"42": self.run_activity("42", 5000)}
        self.api("/api/activities/sync", {})

        self.api("/api/plan/cancel", {"planId": "other-plan"}, expected=400)
        self.assertIn(f"fitness-{self.long['id']}", self.relay.updated)
        result = self.api("/api/plan/cancel", {"planId": "plan"})
        self.assertIsNone(result["plan"])
        self.assertEqual(result["cleanupPending"], 0)
        self.assertEqual([run["id"] for run in result["activities"]], ["42"])
        self.assertEqual(set(self.relay.updated), {f"fitness-{self.past['id']}", "unrelated-event"})

        new_plan = self.api("/api/plan", {"date": (self.today + timedelta(weeks=9)).isoformat(),
                            "event": "10k", "weekly": 24, "longest": 9, "days": [1, 3, 6], "longDay": 6})["plan"]
        self.assertNotEqual(new_plan["id"], "plan")

    def test_cancel_retries_calendar_cleanup_after_lost_response(self):
        self.seed_plan()
        self.relay.send([self.tempo, self.long])
        self.relay.fail_removal = True
        result = self.api("/api/plan/cancel", {"planId": "plan"}, expected=502)
        self.assertIsNone(result["plan"])
        self.assertEqual(result["cleanupPending"], 2)
        self.assertEqual(self.api("/api/state")["cleanupPending"], 2)
        self.relay.fail_removal = False
        result = self.api("/api/calendar/cleanup", {})
        self.assertEqual(result["cleanupPending"], 0)
        self.assertFalse(self.relay.updated)

    def test_cancel_draft_without_calendar_credentials(self):
        self.seed_plan()
        state = self.server.load()
        for item in state["plan"]["workouts"]:
            for key in ("sentDate", "remoteId", "attempted", "sentFingerprint"):
                item.pop(key, None)
        state["plan"]["published"] = False
        self.server.save(state)
        self.server.intervals = None
        result = self.api("/api/plan/cancel", {"planId": "plan"})
        self.assertIsNone(result["plan"])
        self.assertEqual(result["cleanupPending"], 0)


if __name__ == "__main__":
    unittest.main()
