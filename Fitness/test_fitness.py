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
from unittest.mock import Mock, call, patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo
from zipfile import ZipFile

from garmin import Garmin, GarminError
from intervals import PublishError, event_payload
from marathon import garmin_baseline, group_workouts, marathon_summary, monday, training_target
from marathon_goal import practice_steps
from marathon_quality import QUALITY_KINDS, TEMPLATES, is_tempo_check, is_tune_up, quality_workout, work_steps
from planner import DISTANCES, generate, step, workout
from race_profiles import TAPER_FACTORS, race_reference
from run_review import decode_workout_splits, marathon_step, review
from server import FitnessServer


class GarminTests(unittest.TestCase):
    def test_activity_check_in_normalizes_independent_ratings(self):
        garmin = Garmin("garmin-fixture")
        samples = [
            ({"directWorkoutRpe": 65, "directWorkoutFeel": 75}, {"effort": 6.5, "feeling": "Strong"}),
            ({"directWorkoutRpe": 0, "directWorkoutFeel": 0}, {"effort": 0, "feeling": "Very weak"}),
            ({"directWorkoutRpe": None, "directWorkoutFeel": 25}, {"feeling": "Weak"}),
            ({"directWorkoutRpe": 40, "directWorkoutFeel": 10}, {"effort": 4}),
            ({"directWorkoutRpe": 101, "directWorkoutFeel": False}, {}),
        ]
        for summary, expected in samples:
            with self.subTest(summary=summary), patch.object(garmin, "api_read", return_value={"summaryDTO": summary}) as read:
                self.assertEqual(garmin.activity_check_in("42"), expected)
                read.assert_called_once_with("/activity-service/activity/42", "application/json", json.load)
        with patch.object(garmin, "api_read", return_value=[]), self.assertRaises(GarminError):
            garmin.activity_check_in("42")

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

        tune_up = quality_workout(3300, {"family": "race", "event": "5k", "level": 0, "tuneUp": True,
                                         "pace": [300, 325]})
        planned = {**workout(date(2026, 7, 6), "Race pace intervals", []), **tune_up}
        self.assertTrue(event_payload(planned)["description"].endswith("1000mtr Cool down"))
        encoder = Encoder()
        types = Profile["mesg_num"]
        encoder.on_mesg(types["FILE_ID"], {"manufacturer": "development", "product": 1,
                        "type": "activity", "time_created": datetime(2026, 7, 6, tzinfo=timezone.utc)})
        for index, target in enumerate(planned["steps"]):
            encoder.on_mesg(types["WORKOUT_STEP"], {"message_index": index, "duration_type": "distance",
                            "duration_value": target["metres"] * 100})
        for index, metres, seconds in [(1, 200, 64), (1, 200, 62), (2, 300, 110), (3, 400, 134)]:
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


def marathon_settings(today, weeks=20, weekly=21.4, longest=12):
    return {"event": "marathon", "date": (today + timedelta(weeks=weeks, days=6)).isoformat(),
            "weekly": weekly, "longest": longest, "days": [0, 2, 4, 6], "longDay": 6,
            "recentKm": 10, "recentMinutes": 44}


class MarathonProgressionTests(unittest.TestCase):
    def test_marathon_tempo_builds_and_each_recovery_phase_has_a_purpose(self):
        start = date(2026, 11, 30)
        fixtures = [(37, 12, 200, [0, 2, 4, 6], "challenging"),
                    (32, 14, 275, [0, 3, 5], "balanced")]
        for weekly, longest, goal, days, difficulty in fixtures:
            with self.subTest(weekly=weekly, goal=goal):
                settings = {**marathon_settings(start, weeks=25, weekly=weekly, longest=longest),
                            "goal": goal, "days": days, "longDay": days[-1], "difficulty": difficulty}
                plan = generate(settings, start)
                tempos = [item for item in plan["workouts"] if item["kind"] == "Tempo intervals"]
                self.assertEqual([work_steps(item)[0]["metres"] for item in tempos[:5]],
                                 [800, 800, 1000, 1000, 1200])
                self.assertEqual(plan["goal"], goal)
                self.assertEqual(plan["marathon"]["baseline"]["weekly"], weekly)
                for week, items in group_workouts(plan["workouts"]).items():
                    quality = [item for item in items if item["kind"] in QUALITY_KINDS]
                    self.assertLessEqual(len(quality), 1)
                    phase = plan["marathon"]["phases"][week.isoformat()]
                    if phase in ("base", "easier"):
                        self.assertFalse(quality)
                    for item in quality:
                        self.assertFalse(is_tempo_check(item))
                        self.assertEqual(sum(step["metres"] for step in item["steps"]), item["metres"])
                        warmup, cooldown = item["steps"][0]["metres"], item["steps"][-1]["metres"]
                        if phase == "taper":
                            self.assertTrue(is_tune_up(item))
                            self.assertEqual((warmup, cooldown), (1200, 1000))
                        else:
                            self.assertEqual((warmup, cooldown), (1500, 1200))
                            count, rep = TEMPLATES["tempo"][item["quality"]["level"]]
                            self.assertEqual([entry["metres"] for entry in work_steps(item)], [rep] * count)

    def test_templates_fall_back_to_the_available_distance(self):
        tempo = {"family": "tempo", "level": 3, "pace": [270, 270]}
        self.assertEqual([step["metres"] for step in work_steps(quality_workout(5700, tempo))], [800] * 3)
        self.assertIsNone(quality_workout(5690, tempo))
        check = quality_workout(3300, {"check": True})
        self.assertTrue(is_tempo_check(check))
        self.assertEqual([step["metres"] for step in work_steps(check)], [400, 400])
        self.assertTrue(all(rep["pace"] is None for rep in work_steps(check)))
        self.assertIsNone(quality_workout(3290, {"check": True}))

    def test_tight_weeks_use_easy_running_and_legacy_reviews_keep_their_tempo_pace(self):
        monday = date(2026, 11, 30)
        slots = [workout(monday + timedelta(days=day), "Easy run", []) for day in (0, 2, 6)]
        prescription = {"family": "intervals", "level": 0, "pace": [260, 270]}
        _, quality, _ = training_target(slots, 9.4, 4.7, slots[2], slots[1], prescription, tempo=[280, 290])
        self.assertEqual(quality["kind"], "Easy run")
        _, legacy, _ = training_target(slots, 9.4, 4.7, slots[2], slots[1], prescription,
                                      tempo=[280, 290], legacy=True)
        self.assertTrue(is_tempo_check(legacy))
        self.assertEqual([rep["pace"] for rep in work_steps(legacy)], [[280, 290]] * 2)

    def test_partial_opening_week_is_easy_and_prorated_at_minimum_plan_lengths(self):
        start = date(2026, 12, 2)
        for event, (race_metres, weeks, minimum_km, minimum_long, _) in DISTANCES.items():
            for days in ([0, 2, 6], [0, 1, 2, 3, 4, 6]):
                with self.subTest(event=event, days=days):
                    weekly = max(minimum_km, 12)
                    settings = {**marathon_settings(start, weeks=weeks, weekly=weekly, longest=minimum_long),
                                "event": event, "days": days, "recentKm": None, "recentMinutes": None}
                    plan = generate(settings, start)
                    scheduled = plan["workouts"][:-1]
                    self.assertEqual(plan["workouts"][-1]["metres"], race_metres)
                    opening = next(iter(group_workouts(scheduled).values()))
                    self.assertTrue(all(item["kind"] not in QUALITY_KINDS for item in opening))
                    self.assertLessEqual(sum(item["metres"] for item in opening),
                                         weekly * 1000 * (len(days) - days.index(2)) / len(days))
                    self.assertTrue(all(item["metres"] > 0 for item in scheduled))
                    phases = list(plan["raceProgress"]["phases"].values())
                    self.assertEqual(phases[-len(TAPER_FACTORS[event]):], ["taper"] * len(TAPER_FACTORS[event]))

    def test_monday_race_has_a_taper_before_race_week_and_no_long_run_the_day_before(self):
        start = date(2026, 11, 30)
        race = start + timedelta(weeks=10)
        plan = generate({**marathon_settings(start, weekly=22, longest=8), "event": "5k",
                         "date": race.isoformat()}, start)
        final_training_week = (race - timedelta(weeks=1)).isoformat()
        self.assertEqual(plan["raceProgress"]["phases"][final_training_week], "taper")
        self.assertEqual(plan["workouts"][-2]["date"], (race - timedelta(days=1)).isoformat())
        self.assertEqual(plan["workouts"][-2]["kind"], "Easy run")

    def test_shorter_races_build_different_race_specific_reps_and_taper(self):
        start = date(2026, 11, 30)
        for event, reps in (("5k", [400, 600, 800]), ("10k", [600, 800, 1000]),
                            ("half", [1500, 2000, 2500, 3000])):
            with self.subTest(event=event):
                plan = generate({**marathon_settings(start, weekly=37, longest=10), "event": event,
                                 "recentDate": (start - timedelta(days=10)).isoformat(), "goal": 90}, start)
                actual, tune_ups = [], []
                hard_dates = []
                for week, items in group_workouts(plan["workouts"]).items():
                    phase = plan["raceProgress"]["phases"][week.isoformat()]
                    quality = [item for item in items if item["kind"] in QUALITY_KINDS]
                    self.assertLessEqual(len(quality), 1)
                    self.assertTrue(all(not is_tempo_check(item) for item in quality))
                    if phase in ("base", "easier"):
                        self.assertFalse(quality)
                    for item in quality:
                        if phase == "taper":
                            self.assertTrue(is_tune_up(item))
                            self.assertEqual([rep["metres"] for rep in work_steps(item)], [400, 400])
                            self.assertEqual(item["steps"][-1]["metres"], 1000)
                            tune_ups.append(item)
                        elif phase == "race-specific":
                            self.assertEqual(item["kind"], "Race pace intervals")
                            actual.append(work_steps(item)[0]["metres"])
                            self.assertEqual(item["steps"][-1]["metres"], 1200)
                    hard_dates.extend(date.fromisoformat(item["date"]) for item in items
                                      if item["kind"] in QUALITY_KINDS or item["kind"] in ("Long run", "Race day"))
                self.assertEqual(actual, reps)
                self.assertEqual(len(tune_ups), 1)
                self.assertTrue(all((b - a).days >= 2 for a, b in zip(hard_dates, hard_dates[1:])))

    def test_marathon_practice_uses_the_long_run_as_its_hard_slot(self):
        start = date(2026, 11, 30)
        plan = generate({**marathon_settings(start, weekly=42, longest=18), "goal": 210,
                         "recentDate": start.isoformat()}, start)
        previous = None
        blocks = 0
        for week, items in group_workouts(plan["workouts"]).items():
            practice = next((item for item in items if marathon_step(item)), None)
            if not practice:
                continue
            blocks += 1
            self.assertEqual(practice["kind"], "Long run")
            self.assertEqual(marathon_step(practice)["metres"], min(4000, 1000 + 1000 * blocks))
            self.assertEqual(plan["marathon"]["phases"][week.isoformat()], "race-specific")
            self.assertFalse(any(item["kind"] in QUALITY_KINDS for item in items))
            self.assertEqual(practice["metres"], sum(entry["metres"] for entry in practice["steps"]))
            if previous:
                self.assertGreaterEqual(week - previous, timedelta(weeks=2))
            previous = week
        self.assertGreaterEqual(blocks, 2)

    def test_race_estimates_use_same_distance_or_a_distance_specific_model(self):
        result = {"metres": 10000, "seconds": 3000}
        self.assertEqual(race_reference("10k", result, 37), 300)
        self.assertEqual(race_reference("half", result, 37), 317)
        self.assertEqual(race_reference("marathon", result, 37), 356)
        self.assertLess(race_reference("marathon", result, 55), race_reference("marathon", result, 37))
        self.assertIsNone(race_reference("marathon", result, None))

    def test_garmin_baseline_uses_distinct_windows_and_local_dates(self):
        today = date(2026, 11, 29)
        state = {"lastGarminSync": "2026-11-29T21:43:16+00:00", "activities": {
            str(index): {"date": (today - timedelta(days=age)).isoformat(), "metres": distance}
            for index, (age, distance) in enumerate([(1, 7800), (4, 12000), (10, 16200), (17, 24000),
                                                    (27, 25600), (29, 26000), (30, 30000), (-1, 99900)])}}
        result = garmin_baseline(state, today, ZoneInfo("Europe/London"))
        self.assertEqual((result["weekly"], result["longest"], result["count"]), (21.4, 26, 5))
        self.assertEqual((result["weeklyFrom"], result["longestFrom"]), ("2026-11-02", "2026-10-31"))
        self.assertTrue(result["available"])
        self.assertFalse(result["stale"])
        state["lastGarminSync"] = None
        self.assertTrue(garmin_baseline(state, today, ZoneInfo("Europe/London"))["stale"])

    def test_short_runway_keeps_base_building_and_tapers(self):
        today = date(2026, 11, 30)
        plan = generate(marathon_settings(today, weeks=14), today)
        summary = marathon_summary(plan["workouts"], plan["marathon"])
        weeks = summary["weeks"]
        self.assertEqual((weeks[0]["phase"], weeks[0]["metres"], weeks[0]["longMetres"]), ("base", 21400, 10700))
        self.assertEqual(weeks[5]["phase"], "easier")
        self.assertEqual([week["phase"] for week in weeks[-3:]], ["taper"] * 3)
        self.assertLess(summary["peak"]["metres"], 24000)
        self.assertGreaterEqual((date.fromisoformat(plan["date"]) - date.fromisoformat(summary["peak"]["date"])).days, 21)
        self.assertEqual(plan["workouts"][-1]["metres"], 42195)
        previous = None
        for week in weeks:
            if week["phase"] not in ("base", "build", "race-specific"):
                continue
            if previous:
                self.assertLessEqual(week["metres"], previous["metres"] * 1.035 + 10)
                self.assertLessEqual(week["longMetres"] - previous["longMetres"],
                                     min(previous["longMetres"] * 0.10, 2000) + 10)
            previous = week

    def test_established_runner_can_reach_32_km_and_duration_caps_the_peak(self):
        today = date(2026, 11, 30)
        settings = marathon_settings(today, weeks=18, weekly=55, longest=22)
        plan = generate(settings, today, {"easyPace": 320})
        summary = marathon_summary(plan["workouts"], plan["marathon"])
        self.assertEqual(summary["peak"]["metres"], 32000)
        self.assertEqual(sum(week["longMetres"] == 32000 for week in summary["weeks"]), 1)
        self.assertGreater(summary["weeks"][-3]["metres"], summary["weeks"][-2]["metres"])
        for pace, cap in [(None, 30000), (370, 29180)]:
            plan = generate(settings, today, {"easyPace": pace})
            summary = marathon_summary(plan["workouts"], plan["marathon"])
            self.assertEqual(summary["peak"]["metres"], cap)
            self.assertLessEqual(summary["peak"].get("seconds", 0), 10800)


class PlannerTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.relay = Relay()
        self.garmin = Mock()
        self.garmin.activity_has_intervals.return_value = False
        self.garmin.activity_check_in.return_value = {}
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

    def api(self, path, data=None, expected=200, auth=True, authorization=None):
        headers = {"Content-Type": "application/json", "X-Fitness-Request": "1"}
        if authorization is not None:
            headers["Authorization"] = authorization
        elif auth:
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
        self.assertEqual(self.api("/api/state", auth=False, expected=401), b"Sign in to Run Fatboy Run.")
        shell = self.api("/")
        self.assertIn(b"<title>Run Fatboy Run</title>", shell)
        self.assertIn(b"This Week", shell)
        self.assertIn(b"Pace Insights", shell)
        manifest = json.loads(self.api("/manifest.webmanifest"))
        self.assertEqual((manifest["id"], manifest["name"], manifest["short_name"]), ("/", "Run Fatboy Run", "Run Fatboy Run"))
        self.assertIn(b"renderWeek", self.api("/app.js"))
        self.assertIn(b"Script.setWidget", self.api("/iphone-widget.js"))

    def test_widget_token_only_reads_the_daily_summary(self):
        authorization = "Bearer widget-fixture"
        path = "/api/widget/today"
        self.api(path, expected=404, authorization=authorization)
        self.server.widget_token = "widget-fixture"
        self.api(path, expected=401, auth=False)
        self.api(path, expected=401, authorization="Bearer wrong")
        self.api(path, expected=401)
        self.api(path, {}, expected=401, authorization=authorization)
        self.api("/api/state", expected=401, authorization=authorization)
        self.api("/api/edit", {}, expected=401, authorization=authorization)
        summary = self.api(path, authorization=authorization)
        self.assertEqual(summary["status"], "no_plan")
        self.assertEqual(set(summary), {"date", "status", "workout", "nextWorkout", "nextMidnight"})

    def test_widget_follows_schedule_changes_and_the_training_date(self):
        self.today = date(2026, 3, 28)
        self.server.today = lambda: self.today
        self.server.widget_token = "widget-fixture"
        self.seed_plan()

        def check(status, item=None, actual_metres=None):
            before = self.server.load()
            summary = self.api("/api/widget/today", authorization="Bearer widget-fixture")
            daily = self.api("/api/state")["daily"]
            self.assertEqual(summary["date"], self.today.isoformat())
            self.assertEqual(summary["status"], status)
            field = "workout" if status == "workout" else "nextWorkout"
            if item:
                self.assertEqual(daily[field].pop("id"), item["id"])
                expected = {"date": item["date"], "kind": item["kind"], "metres": item["metres"],
                            "completed": actual_metres is not None}
                if actual_metres is not None:
                    expected["actualMetres"] = actual_metres
                self.assertEqual(summary[field], expected)
            midnight = summary.pop("nextMidnight")
            self.assertEqual(summary, daily)
            self.assertEqual(self.server.load(), before)
            return midnight

        self.assertEqual(check("rest", self.tempo), "2026-03-29T00:00:00+00:00")
        self.today += timedelta(days=1)
        self.assertEqual(check("workout", self.tempo), "2026-03-30T00:00:00+01:00")
        values = {"planId": "plan", "id": self.tempo["id"], "date": self.tempo["date"], "skipped": True}
        self.api("/api/edit", values)
        check("rest", self.long)

        destination = self.today + timedelta(days=8)
        self.api("/api/edit", {**values, "date": destination.isoformat(), "skipped": False})
        check("rest", self.long)
        self.today = destination
        moved = {**self.tempo, "date": destination.isoformat()}
        check("workout", moved)
        state = self.server.load()
        actual_metres = moved["metres"] + 120
        state["activities"]["completed"] = self.run_activity("completed", actual_metres, moved["date"])
        self.server.save(state)
        check("workout", moved, actual_metres=actual_metres)

        self.today = date.fromisoformat(state["plan"]["date"]) + timedelta(days=1)
        check("finished")

    def test_race_preview_alert_acknowledgement_and_working_goal_approval(self):
        start = date(2026, 11, 30)
        self.server.today = lambda: start
        self.seed_plan()
        settings = {**marathon_settings(start, weeks=12, weekly=32, longest=12), "event": "10k",
                    "recentMinutes": 52, "recentDate": (start - timedelta(days=10)).isoformat(),
                    "goal": 40, "replaceId": "plan"}
        preview = self.api("/api/plan", {**settings, "action": "preview"})["marathonPreview"]
        outlook = preview["outlook"]
        self.assertEqual((outlook["originalPace"], outlook["supportedPace"]), (240, 312))
        self.assertEqual((outlook["status"], outlook["alert"]["pace"]), ("unreachable", 315))
        self.assertEqual(self.server.load()["plan"]["id"], "plan")
        saved = self.api("/api/plan", {**settings, "action": "apply", "token": preview["token"]})
        plan_id = saved["plan"]["id"]
        alert = saved["raceOutlook"]["alert"]
        ack = self.api("/api/race-plan", {"planId": plan_id, "mode": "ack", "action": "save", "key": alert["key"]})
        self.assertTrue(ack["raceOutlook"]["alert"]["dismissed"])
        self.assertTrue(self.api("/api/state")["raceOutlook"]["alert"]["dismissed"])
        request = {"planId": plan_id, "mode": "goal"}
        revised = self.api("/api/race-plan", {**request, "action": "preview"})["marathonPreview"]
        self.assertEqual(revised["outlook"]["workingPace"], 315)
        self.assertEqual(self.server.load()["plan"]["goal"], 40)
        self.assertFalse(self.relay.updated)
        adopted = self.api("/api/race-plan", {**request, "action": "apply", "token": revised["token"]})
        self.assertEqual((adopted["raceOutlook"]["workingPace"], adopted["raceOutlook"]["originalPace"]), (315, 240))
        self.assertEqual([item["id"] for item in adopted["plan"]["workouts"]],
                         [item["id"] for item in saved["plan"]["workouts"]])
        self.assertIsNone(adopted["raceOutlook"]["alert"])

    def test_workout_refresh_keeps_completed_sessions_dates_and_calendar_ids(self):
        start = date(2026, 11, 30)
        today = start + timedelta(weeks=3)
        self.server.today = lambda: today
        plan = generate({**marathon_settings(start, weeks=14, weekly=32, longest=12),
                         "event": "half", "goal": 100}, start)
        plan.pop("raceProgress")
        plan["published"] = True
        past = next(item for item in plan["workouts"] if item["kind"] == "Tempo intervals")
        future = next(item for item in plan["workouts"] if item["kind"] == "Tempo intervals" and item["date"] > today.isoformat())
        future["steps"][-1]["metres"] += 6500
        future["metres"] += 6500
        for item in plan["workouts"]:
            item.update(sentDate=item["date"], remoteId=f"fitness-{item['id']}", attempted=True)
        history = {past["id"]: self.run_activity(past["id"], past["metres"], past["date"])}
        self.server.save({"plan": plan, "retired": [], "activities": history,
                          "manualLinks": {past["id"]: past["id"]}})
        before = self.server.load()
        request = {"planId": plan["id"], "mode": "upgrade"}
        preview = self.api("/api/race-plan", {**request, "action": "preview"})["marathonPreview"]
        self.assertEqual(self.server.load(), before)
        self.assertFalse(self.relay.updated)
        self.assertTrue(preview["weekChanges"])
        self.assertTrue(all(week["metres"] <= week["beforeMetres"] and
                            week["longMetres"] <= week["beforeLongMetres"] for week in preview["weekChanges"]))
        self.assertIn("beforeSteps", preview["changes"][0])
        self.assertIn("steps", preview["changes"][0])
        saved = self.api("/api/race-plan", {**request, "action": "apply", "token": preview["token"]})
        self.assertEqual(saved["matches"], {past["id"]: past["id"]})
        result = {item["id"]: item for item in saved["plan"]["workouts"]}
        for item in before["plan"]["workouts"]:
            self.assertEqual(result[item["id"]]["date"], item["date"])
            if item["date"] <= today.isoformat():
                self.assertEqual(result[item["id"]], item)
        self.assertTrue(saved["raceOutlook"]["formatCurrent"])
        self.assertNotEqual(result[future["id"]]["steps"], future["steps"])
        if result[future["id"]]["kind"] in QUALITY_KINDS:
            self.assertLessEqual(result[future["id"]]["steps"][-1]["metres"], 1200)
        self.assertIn(f"fitness-{future['id']}", self.relay.updated)
        self.assertNotIn(f"fitness-{past['id']}", self.relay.updated)

    def test_marathon_forecast_needs_corroboration_for_a_shorter_benchmark(self):
        start = date(2026, 11, 30)
        self.server.today = lambda: start
        values = {**marathon_settings(start, weekly=37, longest=13), "goal": 160}
        preview = self.api("/api/plan", {**values, "action": "preview"})["marathonPreview"]
        saved = self.api("/api/plan", {**values, "action": "apply", "token": preview["token"]})
        base = {"planId": saved["plan"]["id"], "mode": "benchmark", "action": "save", "distance": "10k"}
        first = self.api("/api/race-plan", {**base, "date": "2026-11-15", "minutes": 50})
        self.assertEqual(first["raceOutlook"]["status"], "stretch")
        self.assertIsNone(first["raceOutlook"]["alert"])
        second = self.api("/api/race-plan", {**base, "date": "2026-11-22", "minutes": 49})
        self.assertEqual(second["raceOutlook"]["status"], "unreachable")
        self.assertEqual(second["raceOutlook"]["alert"]["pace"] % 5, 0)

    def test_workout_review_waits_for_splits_then_previews_one_change(self):
        start = date(2026, 11, 30)
        plan = generate({**marathon_settings(start, weeks=14, weekly=32, longest=12), "event": "10k",
                         "recentDate": start.isoformat(), "goal": 44}, start)
        plan["published"] = True
        tempo = [item for item in plan["workouts"] if item.get("quality", {}).get("family") == "tempo"
                 and not is_tempo_check(item)]
        prior = tempo[:2]
        self.server.today = lambda: date.fromisoformat(prior[-1]["date"]) + timedelta(days=1)
        shape = quality_workout(12000, {"family": "tempo", "level": 0, "pace": work_steps(tempo[0])[0]["pace"]})
        for item in tempo[:3]:
            item.update(shape)
        activities = {item["id"]: self.run_activity(item["id"], item["metres"], item["date"]) for item in prior}
        splits = {}
        for item in prior:
            targets = work_steps(item)
            splits[item["id"]] = {"evidence": {"planned": [entry["metres"] for entry in item["steps"]],
                                               "actual": {str(index): {"metres": entry["metres"],
                                                                       "seconds": entry["metres"] * targets[0]["pace"][0] / 1000}
                                                          for index, entry in enumerate(item["steps"]) if entry in targets}}}
        state = {"plan": plan, "retired": [], "activities": activities, "workoutSplits": {prior[0]["id"]: splits[prior[0]["id"]]},
                 "tempoEfforts": {item["id"]: "moderate" for item in prior}}
        self.server.save(state)
        self.assertEqual(self.api("/api/state")["raceOutlook"]["recommendation"]["status"], "pending")
        state["workoutSplits"] = splits
        state["garminCheckIns"] = {item["id"]: {"checkIn": {"effort": 6, "feeling": "Strong"}} for item in prior}
        state["tempoEfforts"] = {}
        latest = state["garminCheckIns"][prior[-1]["id"]]["checkIn"]
        latest["feeling"] = "Weak"
        self.server.save(state)
        held = self.api("/api/state")["raceOutlook"]["recommendation"]
        self.assertEqual(held["status"], "hold")
        self.assertIn("feeling weak", held["reason"])
        latest["feeling"] = "Strong"
        self.server.save(state)
        recommendation = self.api("/api/state")["raceOutlook"]["recommendation"]
        self.assertEqual(recommendation["status"], "progress")
        self.assertTrue(recommendation["available"])
        request = {"planId": plan["id"], "mode": "adjust"}
        preview = self.api("/api/race-plan", {**request, "action": "preview"})["marathonPreview"]
        changed = next(item for item in preview["changes"] if item["kind"] == "Tempo intervals")
        self.assertEqual(changed["work"][0]["metres"], 1000)
        self.assertEqual(changed["work"][0]["pace"], changed["beforeWork"][0]["pace"])
        self.assertFalse(self.relay.updated)
        saved = self.api("/api/race-plan", {**request, "action": "apply", "token": preview["token"]})
        calendar_ids = {f"fitness-{item['id']}" for item in saved["plan"]["workouts"]
                        if item["date"] in {row["date"] for row in preview["changes"]}}
        self.assertEqual(set(self.relay.updated), calendar_ids)
        self.api("/api/race-plan", {**request, "action": "apply", "token": preview["token"]}, expected=400)

    def test_marathon_creation_previews_without_saving_and_accepts_a_lower_baseline(self):
        today = date(2026, 11, 30)
        self.server.today = lambda: today
        values = marathon_settings(today)
        self.api("/api/plan", values, expected=400)
        preview = self.api("/api/plan", {**values, "action": "preview"})
        self.assertIsNone(preview["plan"])
        self.assertFalse(self.relay.updated)
        self.assertEqual(preview["marathonPreview"]["weeks"][0]["longMetres"], 10700)
        token = preview["marathonPreview"]["token"]
        self.api("/api/plan", {**values, "weekly": 22, "action": "apply", "token": token}, expected=400)
        saved = self.api("/api/plan", {**values, "action": "apply", "token": token})
        self.assertFalse(saved["plan"]["published"])
        self.assertEqual(saved["marathonSummary"]["baseline"]["weekly"], 21.4)
        self.assertEqual(saved["marathonSummary"]["peak"], preview["marathonPreview"]["peak"])

    def seed_marathon_review(self):
        start = date(2026, 11, 30)
        today = start + timedelta(weeks=6)
        self.server.today = lambda: today
        plan = generate(marathon_settings(start, weekly=40, longest=16), start)
        plan["published"] = True
        for item in plan["workouts"]:
            item.update(sentDate=item["date"], remoteId=f"fitness-{item['id']}", attempted=True)
        activities = {str(index): self.run_activity(str(index), metres, (today - timedelta(days=age)).isoformat())
                      for index, (age, metres) in enumerate([(8, 12000), (7, 8500), (3, 8500), (1, 11000)])}
        self.server.save({"plan": plan, "retired": [], "activities": activities,
                          "lastGarminSync": f"{today}T08:00:00+00:00"})
        return plan, today

    def seed_quality_evidence(self, family, required):
        start = date(2026, 11, 30)
        plan = generate(marathon_settings(start, weeks=27, weekly=40, longest=16), start)
        plan["published"] = False
        workouts = [item for item in plan["workouts"] if item.get("quality", {}).get("family") == "tempo"]
        last = workouts[required]
        pace = work_steps(workouts[0])[0]["pace"] if family == "tempo" else [264, 274]
        initial = quality_workout(15000, {"family": family, "level": 0, "pace": pace})
        for item in workouts[:required + 1]:
            item.update(initial)
        today = monday(date.fromisoformat(last["date"]))
        self.server.today = lambda: today
        activities = {
            item["id"]: self.run_activity(item["id"], item["metres"], item["date"])
            for item in plan["workouts"] if item["date"] < today.isoformat()
        }
        splits, efforts = {}, {}
        for item in workouts[:required]:
            reviewed_start = (today - timedelta(weeks=1)).isoformat()
            week = monday(date.fromisoformat(item["date"])).isoformat()
            if week != reviewed_start:
                plan["marathon"]["checkIns"][week] = {"recovery": "recovered"}
            efforts[item["id"]] = "moderate"
            steps = item["steps"]
            work = work_steps(item)
            pace = work[0]["pace"][0] + 3
            splits[item["id"]] = {"evidence": {"planned": [step["metres"] for step in steps], "actual": {
                str(index): {"metres": step["metres"], "seconds": step["metres"] * pace / 1000}
                for index, step in enumerate(steps) if step in work}}}
        self.server.save({"plan": plan, "retired": [], "activities": activities, "tempoEfforts": efforts,
                          "workoutSplits": splits, "lastGarminSync": f"{today}T08:00:00+00:00"})
        return plan, last, today

    def test_weekly_pace_report_shows_the_last_session_and_delayed_splits(self):
        plan, today = self.seed_marathon_review()
        state = self.server.load()
        item = next(item for item in state["plan"]["workouts"] if item["kind"] == "Easy run"
                    and (today - timedelta(days=7)).isoformat() <= item["date"] < today.isoformat())
        item.update(quality_workout(3700, {"check": True, "pace": [274, 289]}))
        self.server.save(state)
        weekly = self.api("/api/state")["weeklyReview"]
        self.assertEqual([(entry["kind"], entry["status"]) for entry in weekly["paceSessions"]],
                         [("Short tempo check", "missed")])
        state["lastGarminSync"] = None
        self.server.save(state)
        self.assertEqual(self.api("/api/state")["weeklyReview"]["paceSessions"][0]["status"], "sync")
        state["activities"]["short-check"] = self.run_activity("short-check", item["metres"], item["date"])
        state["manualLinks"][item["id"]] = "short-check"
        self.server.save(state)
        self.assertEqual(self.api("/api/state")["weeklyReview"]["paceSessions"][0]["status"], "pending")
        state["workoutSplits"]["short-check"] = {"evidence": {"planned": [step["metres"] for step in item["steps"]],
            "actual": {"1": {"metres": 600, "seconds": 180}, "3": {"metres": 600, "seconds": 183}}}}
        state["tempoEfforts"]["short-check"] = "moderate"
        self.server.save(state)
        report = self.api("/api/state")["weeklyReview"]["paceSessions"][0]
        self.assertEqual((report["status"], report["effort"]), ("recorded", "moderate"))
        self.assertEqual([rep["pace"] for rep in report["recorded"]], [300, 305])
        long = next(item for item in state["plan"]["workouts"] if item["kind"] == "Long run"
                    and (today - timedelta(days=7)).isoformat() <= item["date"] < today.isoformat())
        long["steps"] = practice_steps(long["metres"], 2000, [325, 335])
        state["activities"]["long"] = self.run_activity("long", long["metres"], long["date"])
        state["manualLinks"][long["id"]] = "long"
        state["workoutSplits"]["long"] = {"evidence": {"planned": [step["metres"] for step in long["steps"]],
            "actual": {"1": {"metres": 2000, "seconds": 660}}}}
        state["plan"]["workouts"] = [work for work in state["plan"]["workouts"] if work["id"] != item["id"]]
        self.server.save(state)
        report = self.api("/api/state")["weeklyReview"]["paceSessions"]
        self.assertEqual([(entry["kind"], entry["recorded"][0]["pace"]) for entry in report],
                         [("Marathon-pace practice", 330)])

    def test_easy_pace_manual_start_works_without_garmin_and_stays_out_of_watch_payload(self):
        plan, today = self.seed_marathon_review()
        self.server.garmin = None
        values = {"planId": plan["id"], "mode": "easyPace", "action": "start", "pace": "4:35"}
        result = self.api("/api/marathon", values)
        self.assertEqual(result["easyPace"]["current"], [304, 334])
        self.assertFalse(self.relay.updated)
        future = [item for item in result["plan"]["workouts"] if item["date"] >= today.isoformat()
                  and item["kind"] == "Easy run"]
        self.assertTrue(future)
        for item in future:
            self.assertEqual(item["easyPace"], [304, 334])
            self.assertNotIn(" Pace", event_payload(item)["description"])
        self.api("/api/marathon", values, expected=400)

    def test_easy_pace_median_uses_confirmed_history_and_ignores_excluded_runs(self):
        plan, today = self.seed_marathon_review()
        state = self.server.load()
        for index, (age, pace) in enumerate([(2, 370), (4, 350), (6, 345), (9, 290)]):
            activity = str(index + 20)
            run = self.run_activity(activity, 6000, (today - timedelta(days=age)).isoformat())
            state["activities"][activity] = {**run, "seconds": pace * 6}
        self.server.save(state)
        values = {"planId": plan["id"], "mode": "easyPace"}
        for activity in ("20", "21", "22", "23"):
            self.api("/api/marathon", {**values, "action": "mark", "activityId": activity, "mark": "confirmed"})
        result = self.api("/api/marathon", {**values, "action": "mark", "activityId": "23", "mark": "excluded"})
        self.assertEqual(result["easyPace"]["suggested"], [335, 365])
        saved = self.api("/api/marathon", {**values, "action": "start"})
        self.assertEqual(saved["easyPace"]["current"], [335, 365])
        self.assertEqual(set(saved["plan"]["marathon"]["easyGuidance"]["used"]), {"20", "21", "22"})

    def test_weekly_easy_pace_updates_the_approved_week_and_uses_new_evidence(self):
        plan, today = self.seed_marathon_review()
        state = self.server.load()
        state["plan"]["marathon"]["easyGuidance"] = {"range": [335, 365], "used": []}
        state["activities"] = {}
        newest_easy = []
        for item in state["plan"]["workouts"]:
            if item["kind"] == "Easy run":
                item["easyPace"] = [335, 365]
            if (today - timedelta(weeks=2)).isoformat() <= item["date"] < today.isoformat():
                run = self.run_activity(item["id"], item["metres"], item["date"])
                state["activities"][item["id"]] = {**run, "seconds": round(item["metres"] * .34)}
                if item["kind"] == "Easy run":
                    newest_easy.append(item["id"])
        rated = newest_easy[-3:]
        state["garminCheckIns"] = {activity: {"checkIn": {"effort": 3, "feeling": "Normal"}} for activity in rated}
        latest_check_in = state["garminCheckIns"][rated[-1]]["checkIn"]
        latest_check_in["feeling"] = "Weak"
        self.server.save(state)
        values = {"planId": plan["id"], "mode": "weekly", "recovery": "recovered"}
        held = self.api("/api/marathon", {**values, "action": "preview"})["marathonPreview"]
        self.assertEqual(held["easyPace"]["range"], [335, 365])
        latest_check_in["feeling"] = "Normal"
        self.server.save(state)
        preview = self.api("/api/marathon", {**values, "action": "preview"})["marathonPreview"]
        self.assertEqual(preview["easyPace"]["range"], [330, 360])
        self.assertFalse(preview["willPublish"])
        self.api("/api/marathon", {"planId": plan["id"], "mode": "easyPace", "action": "mark",
                                   "activityId": rated[-1], "mark": "excluded"})
        self.api("/api/marathon", {**values, "action": "apply", "token": preview["token"]}, expected=400)
        preview = self.api("/api/marathon", {**values, "action": "preview"})["marathonPreview"]
        self.assertEqual(preview["easyPace"]["range"], [335, 365])

        state = self.server.load()
        state["easyPaceMarks"] = {}
        state["garminCheckIns"] = {}
        state["runEfforts"] = {activity: "moderate" for activity in rated}
        self.server.save(state)
        preview = self.api("/api/marathon", {**values, "action": "preview"})["marathonPreview"]
        self.assertEqual(preview["easyPace"]["range"], [340, 370])
        result = self.api("/api/marathon", {**values, "action": "apply", "token": preview["token"]})
        updated = result["plan"]
        self.assertEqual(set(updated["marathon"]["easyGuidance"]["used"]), set(rated))
        self.assertFalse(self.relay.updated)
        for item in updated["workouts"]:
            if item["kind"] == "Easy run":
                expected = [340, 370] if today.isoformat() <= item["date"] < (today + timedelta(days=7)).isoformat() else [335, 365]
                self.assertEqual(item["easyPace"], expected)
        for workout_id in rated:
            self.assertEqual(result["reviews"][workout_id]["easyPace"], [335, 365])

    def test_quality_progresses_only_the_supported_workout_within_the_approved_week(self):
        for family, required, count, distance in [("tempo", 3, 3, 1000), ("intervals", 2, 5, 400)]:
            with self.subTest(family=family):
                plan, workout, today = self.seed_quality_evidence(family, required)
                values = {"planId": plan["id"], "mode": "weekly", "recovery": "recovered"}
                preview = self.api("/api/marathon", {**values, "action": "preview"})["marathonPreview"]
                quality = preview["quality"]
                self.assertEqual((quality["family"], quality["level"], quality["ready"]), (family, 1, required))
                self.assertTrue(all(item["paceSpread"] == 0 for item in quality["evidence"]))
                self.assertFalse(self.server.load()["plan"]["marathon"]["qualityLevels"])
                changed = next(item for item in preview["changes"] if item["date"] == workout["date"])
                self.assertEqual([rep["metres"] for rep in changed["work"]], [distance] * count)
                self.assertEqual(changed["work"][0]["pace"], work_steps(workout)[0]["pace"])
                saved = self.api("/api/marathon", {**values, "action": "apply", "token": preview["token"]})["plan"]
                self.assertEqual(saved["marathon"]["qualityLevels"], {family: 1})
                old = {item["id"]: item for item in plan["workouts"]}
                for item in saved["workouts"]:
                    if not today.isoformat() <= item["date"] < (today + timedelta(weeks=1)).isoformat():
                        self.assertEqual(item, old[item["id"]])

    def test_missing_splits_and_busy_weeks_hold_the_level(self):
        plan, _, today = self.seed_quality_evidence("tempo", 3)
        values = {"planId": plan["id"], "mode": "weekly", "action": "preview", "recovery": "recovered"}
        state = self.server.load()
        saved_splits = state["workoutSplits"].copy()
        state["workoutSplits"].pop(next(iter(saved_splits)))
        self.server.save(state)
        preview = self.api("/api/marathon", values)["marathonPreview"]
        self.assertEqual(preview["quality"]["ready"], 2)
        self.assertNotIn("level", preview["quality"])
        state["workoutSplits"] = saved_splits
        self.server.save(state)
        busy = self.api("/api/marathon", {**values, "missedReason": "schedule"})["marathonPreview"]
        self.assertEqual(busy["decision"], "hold")
        self.assertNotIn("level", busy["quality"])
        easier = self.api("/api/marathon", {**values, "recovery": "extra_recovery"})["marathonPreview"]
        self.assertFalse(any(item["kind"] in QUALITY_KINDS for item in easier["changes"]))
        state["activities"] = {}
        self.server.save(state)
        zero = self.api("/api/marathon", {**values, "missedReason": "schedule"})["marathonPreview"]
        self.assertFalse(zero["changes"])
        saved = self.api("/api/marathon", {**values, "action": "apply", "missedReason": "schedule", "token": zero["token"]})
        self.assertEqual(saved["weeklyReview"]["checkIn"]["missedReason"], "schedule")
        self.assertEqual(saved["plan"]["marathon"]["baseline"], plan["marathon"]["baseline"])

    def seed_marathon_goal(self):
        plan, today = self.seed_marathon_review()
        state = self.server.load()
        plan["goal"] = 240
        state["plan"]["goal"] = 240
        state["plan"]["raceProgress"].pop("trainingStart")
        race = (today + timedelta(weeks=7, days=6)).isoformat()
        state["plan"]["date"] = race
        race_workout = {**state["plan"]["workouts"][-1], "date": race, "sentDate": race}
        state["plan"]["workouts"] = [item for item in state["plan"]["workouts"] if item["date"] < race] + [race_workout]
        plan = state["plan"]
        state["activities"] = {
            item["id"]: self.run_activity(item["id"], item["metres"], item["date"])
            for item in plan["workouts"] if (today - timedelta(weeks=2)).isoformat() <= item["date"] < today.isoformat()
        }
        self.server.save(state)
        benchmark = {"planId": plan["id"], "mode": "benchmark", "action": "save",
                     "date": (today - timedelta(days=12)).isoformat(), "distance": "10k", "minutes": 55}
        return plan, today, benchmark

    def test_marathon_goal_uses_elapsed_time_and_can_use_a_saved_plan_without_a_benchmark(self):
        plan, today, benchmark = self.seed_marathon_goal()
        state = self.server.load()
        del state["plan"]["marathon"]
        run = self.run_activity("race", 9960, benchmark["date"])
        state["activities"]["race"] = {**run, "elapsedSeconds": 3300, "seconds": 3180}
        state["activities"]["old"] = self.run_activity("old", 10000, (today - timedelta(days=85)).isoformat())
        state["activities"]["intervals"] = {**run, "id": "intervals", "name": "10K intervals"}
        self.server.save(state)

        goals = self.api("/api/state")["goalProgress"]
        self.assertEqual((goals["pace"], goals["seconds"], goals["practicePace"]), (341, 14400, None))
        self.assertIn("race", goals["activityIds"])
        self.assertNotIn("old", goals["activityIds"])
        self.assertNotIn("intervals", goals["activityIds"])
        source = {"planId": plan["id"], "mode": "benchmark", "action": "save", "activityId": "race"}
        self.api("/api/marathon", source, expected=400)
        saved = self.api("/api/marathon", {**source, "continuous": True})
        self.garmin.activity_has_intervals.assert_called_once_with("race")
        goals = saved["goalProgress"]
        self.assertEqual(goals["benchmark"]["seconds"], 3300)
        self.assertEqual(goals["practicePace"], [375, 385])
        self.assertIn("Preview marathon upgrade", goals["reason"])
        self.assertEqual(saved["plan"]["id"], plan["id"])
        self.assertFalse(self.relay.updated)

    def test_goal_waits_for_a_recent_completed_long_run(self):
        plan, today, benchmark = self.seed_marathon_goal()
        state = self.server.load()
        for run in state["activities"].values():
            run["metres"] = min(run["metres"], 12000)
        self.server.save(state)
        self.api("/api/marathon", benchmark)
        values = {"planId": plan["id"], "mode": "weekly", "action": "preview", "recovery": "recovered"}
        practice = self.api("/api/marathon", values)["marathonPreview"]["practice"]
        self.assertIn("Complete a 14 km long run", practice["reason"])
        self.assertNotIn("metres", practice)

    def test_goal_weekly_review_publishes_only_approved_workouts_and_retries_the_same_ids(self):
        plan, today, benchmark = self.seed_marathon_goal()
        self.api("/api/marathon", benchmark)
        values = {"planId": plan["id"], "mode": "weekly", "recovery": "recovered"}
        ease = self.api("/api/marathon", {**values, "recovery": "extra_recovery", "action": "preview"})["marathonPreview"]
        self.assertNotIn("metres", ease["practice"])
        preview = self.api("/api/marathon", {**values, "action": "preview"})["marathonPreview"]
        block = preview["practice"]
        self.assertEqual((block["metres"], block["pace"]), (2000, [375, 385]))
        self.assertGreaterEqual(block["longMetres"], 14000)
        self.assertTrue(any(item["beforeKind"] == "Tempo intervals" and item["kind"] == "Easy run"
                            for item in preview["changes"]))
        self.assertFalse(self.relay.updated)
        self.assertFalse(any(marathon_step(item) for item in self.server.load()["plan"]["workouts"]))

        self.relay.fail = True
        result = self.api("/api/marathon", {**values, "action": "apply", "token": preview["token"]}, expected=502)
        pending = set(result["pendingWorkouts"])
        self.assertIn(block["workoutId"], pending)
        workout_id = f"fitness-{block['workoutId']}"
        self.assertIn("2000mtr 6:15/km-6:25/km Pace Marathon pace practice", self.relay.updated[workout_id]["description"])
        saved = {item["id"]: item for item in result["plan"]["workouts"]}
        for item in plan["workouts"]:
            if not today.isoformat() <= item["date"] < (today + timedelta(weeks=1)).isoformat():
                self.assertEqual(saved[item["id"]]["steps"], item["steps"])
        self.relay.fail = False
        self.assertFalse(self.api("/api/publish", {"planId": plan["id"]})["pendingWorkouts"])
        self.assertEqual(set(self.relay.updated), {f"fitness-{item_id}" for item_id in pending})

    def test_goal_practice_advances_only_with_split_and_recovery_evidence(self):
        plan, today, benchmark = self.seed_marathon_goal()
        self.api("/api/marathon", benchmark)
        state = self.server.load()
        evidence = {}
        for age, length in [(8, 3000), (22, 2000)]:
            day = today - timedelta(days=age)
            item = next(item for item in state["plan"]["workouts"] if item["date"] == day.isoformat())
            item["steps"] = practice_steps(item["metres"], length, [375, 385])
            state["activities"][item["id"]] = self.run_activity(item["id"], item["metres"], day.isoformat())
            week = day - timedelta(days=day.weekday())
            state["plan"]["marathon"]["checkIns"][week.isoformat()] = {"recovery": "recovered"}
            evidence[item["id"]] = {"planned": [step["metres"] for step in item["steps"]],
                                    "actual": {"1": {"metres": length, "seconds": length * 0.38}}}
        self.server.save(state)
        values = {"planId": plan["id"], "mode": "weekly", "action": "preview", "recovery": "recovered"}
        preview = self.api("/api/marathon", values)["marathonPreview"]
        self.assertEqual((preview["practice"]["metres"], preview["practice"]["pace"]), (3000, [375, 385]))

        self.garmin.workout_splits.side_effect = evidence.get
        self.server.refresh_workout_splits(self.server.load(), datetime.fromisoformat(f"{today}T09:00:00+00:00"))
        reviews = self.api("/api/state")["reviews"]
        for workout_id in evidence:
            self.assertEqual(reviews[workout_id]["marathonBlock"]["status"], "in_range")
            self.assertNotIn("reps", reviews[workout_id])
        longer = self.api("/api/marathon", values)["marathonPreview"]
        self.assertEqual((longer["practice"]["metres"], longer["practice"]["pace"]), (4000, [375, 385]))
        self.api("/api/marathon", {**values, "action": "apply", "token": preview["token"]}, expected=400)

        state = self.server.load()
        last_id = next(iter(evidence))
        state["workoutSplits"][last_id]["evidence"]["actual"]["1"]["seconds"] = 1200
        self.server.save(state)
        repeated = self.api("/api/marathon", values)["marathonPreview"]
        self.assertEqual((repeated["practice"]["metres"], repeated["practice"]["pace"]), (3000, [375, 385]))
        state["workoutSplits"][last_id]["evidence"] = evidence[last_id]
        self.server.save(state)
        self.api("/api/marathon", {**benchmark, "minutes": 50, "date": (today - timedelta(days=1)).isoformat()})
        faster = self.api("/api/marathon", values)["marathonPreview"]
        self.assertEqual((faster["practice"]["metres"], faster["practice"]["pace"]), (3000, [370, 380]))
        self.assertFalse(self.relay.updated)

    def test_goal_practice_avoids_a_taper_and_a_second_block_within_two_weeks(self):
        plan, today, benchmark = self.seed_marathon_goal()
        self.api("/api/marathon", benchmark)
        values = {"planId": plan["id"], "mode": "weekly", "action": "preview", "recovery": "recovered"}
        state = self.server.load()
        saved = state["plan"]
        original_race = saved["date"]
        saved["date"] = (today + timedelta(days=33)).isoformat()
        self.server.save(state)
        preview = self.api("/api/marathon", values)["marathonPreview"]
        self.assertIn("at least four weeks", preview["practice"]["reason"])
        self.assertNotIn("metres", preview["practice"])

        saved["date"] = original_race
        day = (today - timedelta(days=1)).isoformat()
        previous = next(item for item in saved["workouts"] if item["date"] == day)
        previous["steps"] = practice_steps(previous["metres"], 2000, [375, 385])
        self.server.save(state)
        preview = self.api("/api/marathon", values)["marathonPreview"]
        self.assertIn("two weeks", preview["practice"]["reason"])
        self.assertNotIn("metres", preview["practice"])

    def test_weekly_review_uses_unmatched_runs_and_sync_retries_only_use_existing_ids(self):
        plan, today = self.seed_marathon_review()
        values = {"planId": plan["id"], "mode": "weekly", "recovery": "extra_recovery"}
        result = self.api("/api/state")["weeklyReview"]
        self.assertEqual((result["status"], result["completedMetres"], result["longestMetres"]),
                         ("ready", 28000, 11000))
        self.assertEqual(result["targetStart"], today.isoformat())
        preview = self.api("/api/marathon", {**values, "action": "preview"})["marathonPreview"]
        self.assertEqual(preview["decision"], "ease")
        self.assertTrue(all(item["kind"] != "Tempo intervals" for item in preview["changes"]))
        self.assertFalse(self.relay.updated)
        self.api("/api/marathon", {**values, "action": "apply", "token": "stale"}, expected=400)
        self.relay.fail = True
        apply = {**values, "action": "apply", "token": preview["token"]}
        result = self.api("/api/marathon", apply, expected=502)
        pending = set(result["pendingWorkouts"])
        self.assertTrue(pending)
        self.assertEqual(result["weeklyReview"]["status"], "reviewed")
        self.api("/api/marathon", apply, expected=400)
        old_workouts = {item["id"]: item for item in plan["workouts"]}
        for item in result["plan"]["workouts"]:
            if item["id"] in pending:
                self.assertTrue(today.isoformat() <= item["date"] < (today + timedelta(weeks=1)).isoformat())
            else:
                self.assertEqual(item["metres"], old_workouts[item["id"]]["metres"])
        self.relay.fail = False
        self.assertFalse(self.api("/api/publish", {"planId": plan["id"]})["pendingWorkouts"])
        self.assertEqual(set(self.relay.updated), {f"fitness-{workout_id}" for workout_id in pending})

    def test_weekly_review_requires_sync_and_updates_the_preview_when_evidence_changes(self):
        plan, today = self.seed_marathon_review()
        values = {"planId": plan["id"], "mode": "weekly", "recovery": "recovered"}
        state = self.server.load()
        state["lastGarminSync"] = (today - timedelta(days=2)).isoformat() + "T18:00:00+00:00"
        self.server.save(state)
        self.assertEqual(self.api("/api/state")["weeklyReview"]["status"], "sync")
        self.api("/api/marathon", {**values, "action": "preview"}, expected=400)
        state["lastGarminSync"] = f"{today}T08:00:00+00:00"
        self.server.save(state)
        preview = self.api("/api/marathon", {**values, "action": "preview"})["marathonPreview"]
        self.assertEqual(preview["decision"], "hold")
        state["activities"]["late"] = self.run_activity("late", 15000, (today - timedelta(days=2)).isoformat())
        self.server.save(state)
        self.api("/api/marathon", {**values, "action": "apply", "token": preview["token"]}, expected=400)
        updated = self.api("/api/marathon", {**values, "action": "preview"})["marathonPreview"]
        self.assertEqual(updated["decision"], "build")
        self.assertFalse(self.relay.updated)

    def test_weekly_review_resumes_the_build_after_a_completed_easier_week(self):
        plan, today = self.seed_marathon_review()
        state = self.server.load()
        state["activities"] = {
            item["id"]: self.run_activity(item["id"], item["metres"], item["date"])
            for item in plan["workouts"] if (today - timedelta(weeks=2)).isoformat() <= item["date"] < today.isoformat()
        }
        self.server.save(state)
        values = {"planId": plan["id"], "mode": "weekly", "recovery": "recovered"}
        result = self.api("/api/marathon", {**values, "action": "preview"})["marathonPreview"]
        self.assertEqual(result["decision"], "build")
        self.assertIn("Resume from your last build week", result["reason"])
        self.assertFalse(result["changes"])

    def test_marathon_upgrade_preserves_the_legacy_plan_and_calendar_ids(self):
        plan, today = self.seed_marathon_review()
        state = self.server.load()
        del state["plan"]["marathon"]
        slots = [item for item in state["plan"]["workouts"] if item["date"] >= (today + timedelta(weeks=1)).isoformat()]
        moved, skipped = slots[:2]
        moved["date"] = (date.fromisoformat(moved["date"]) + timedelta(days=1)).isoformat()
        moved["sentDate"] = moved["date"]
        moved.pop("sentFingerprint")
        skipped["skipped"] = True
        state["manualLinks"][plan["workouts"][0]["id"]] = "0"
        self.server.save(state)
        before = self.server.load()
        values = {"planId": plan["id"], "mode": "upgrade", "weekly": 21.4, "longest": 12}
        preview = self.api("/api/marathon", {**values, "action": "preview"})["marathonPreview"]
        self.assertTrue(preview["changes"])
        self.assertEqual(self.server.load(), before)
        self.assertFalse(self.relay.updated)
        saved = self.api("/api/marathon", {**values, "action": "apply", "token": preview["token"]})["plan"]
        self.assertEqual((saved["id"], saved["date"]), (plan["id"], plan["date"]))
        self.assertEqual(self.server.load()["manualLinks"], before["manualLinks"])
        self.assertEqual([item["id"] for item in saved["workouts"]], [item["id"] for item in plan["workouts"]])
        changed_dates = {item["date"] for item in preview["changes"]}
        self.assertIn(moved["date"], changed_dates)
        self.assertNotIn(skipped["date"], changed_dates)
        self.assertEqual(set(self.relay.updated), {f"fitness-{item['id']}" for item in saved["workouts"]
                                                 if item["date"] in changed_dates})
        self.assertEqual(saved["marathon"]["tempoPace"], [274, 289])

    def test_schedule_preview_is_read_only_and_retry_preserves_the_workout_id(self):
        self.seed_plan()
        values = {"planId": "plan", "id": self.tempo["id"]}
        destination = (self.today + timedelta(days=8)).isoformat()
        options = self.api("/api/edit", {**values, "action": "options"})["schedule"]["dates"]
        self.assertIn(destination, options)
        self.assertNotIn((self.today + timedelta(days=2)).isoformat(), options)
        move = {**values, "date": destination, "skipped": False}
        preview = self.api("/api/edit", {**move, "action": "preview"})["schedule"]
        self.assertEqual(len(preview["weeks"]), 2)
        self.assertFalse(self.relay.updated)
        self.assertEqual(self.server.load()["plan"]["workouts"][1]["date"], self.tempo["date"])
        self.api("/api/edit", {**move, "action": "apply", "token": "stale"}, expected=400)
        self.relay.fail = True
        result = self.api("/api/edit", {**move, "action": "apply", "token": preview["token"]}, expected=502)
        self.assertIn(self.tempo["id"], result["pendingWorkouts"])
        self.assertIn("Schedule saved", result["error"])
        self.relay.fail = False
        self.api("/api/publish", {"planId": "plan"})
        remote_key = f"fitness-{self.tempo['id']}"
        self.assertEqual(list(self.relay.updated), [remote_key])
        self.assertEqual(self.relay.updated[remote_key]["start_date_local"], destination + "T00:00:00")
        skip = {**move, "skipped": True}
        preview = self.api("/api/edit", {**skip, "action": "preview"})["schedule"]
        self.assertIn(remote_key, self.relay.updated)
        result = self.api("/api/edit", {**skip, "action": "apply", "token": preview["token"]})
        skipped = next(item for item in result["plan"]["workouts"] if item["id"] == self.tempo["id"])
        self.assertTrue(skipped["skipped"])
        self.assertEqual(skipped["metres"], self.tempo["metres"])
        self.assertFalse(self.relay.updated)

    def seed_adjustable_week(self, *, published=False):
        start = date(2026, 11, 30)
        self.server.today = lambda: start
        workouts = [workout(start + timedelta(days=offset), kind, [step("Running", metres)])
                    for offset, kind, metres in [(-1, "Long run", 11000), (1, "Tempo intervals", 8000),
                                                 (3, "Easy run", 5000), (5, "Long run", 12000),
                                                 (6, "Easy run", 4000), (7, "Tempo intervals", 7000)]]
        if published:
            for item in workouts:
                # Older saves recorded sentDate instead of a payload fingerprint.
                item.update(sentDate=item["date"], attempted=True, remoteId=f"fitness-{item['id']}")
            self.relay.send(workouts)
        plan = {"id": "plan", "name": "Fixture", "event": "10k", "date": (start + timedelta(weeks=8)).isoformat(),
                "published": published, "workouts": workouts}
        self.server.save({"plan": plan, "retired": []})
        return start, workouts, {"planId": "plan", "weekStart": start.isoformat()}

    def test_adjust_week_validates_swaps_against_the_final_calendar_and_week_boundaries(self):
        start, workouts, values = self.seed_adjustable_week()
        _, tempo, easy, long_run, sunday, _ = workouts
        path = "/api/schedule/week"
        move = {"id": tempo["id"], "date": easy["date"], "skipped": False}
        occupied = self.api(path, {**values, "action": "preview", "changes": [move]}, expected=400)
        self.assertIn("already a run", occupied["error"])

        changes = [move, {"id": easy["id"], "date": tempo["date"], "skipped": False}]
        preview = self.api(path, {**values, "action": "preview", "changes": changes})["weekPreview"]
        self.assertEqual((preview["before"]["metres"], preview["after"]["metres"]), (29000, 29000))
        self.assertEqual(self.server.load()["plan"]["workouts"], workouts)
        self.assertFalse(self.relay.updated)
        result = self.api(path, {**values, "action": "apply", "changes": changes, "token": preview["token"]})
        swapped = {item["id"]: item["date"] for item in result["plan"]["workouts"]}
        self.assertEqual((swapped[tempo["id"]], swapped[easy["id"]]), (easy["date"], tempo["date"]))
        self.assertEqual(result["pendingWeekChanges"], [])

        for changes in [
            [{"id": long_run["id"], "date": sunday["date"], "skipped": False},
             {"id": sunday["id"], "date": long_run["date"], "skipped": False}],
            [{"id": tempo["id"], "date": start.isoformat(), "skipped": False}],
        ]:
            conflict = self.api(path, {**values, "action": "preview", "changes": changes}, expected=400)
            self.assertIn("Leave a day between demanding sessions", conflict["error"])

    def test_adjust_week_suggests_skips_when_space_runs_out_and_rejects_stale_matches(self):
        start, workouts, values = self.seed_adjustable_week()
        _, tempo, easy, long_run, sunday, _ = workouts
        path = "/api/schedule/week"
        available = {tempo["date"], long_run["date"]}
        dates = [(start + timedelta(days=offset)).isoformat() for offset in range(7)]
        unavailable = [day for day in dates if day not in available]
        request = {**values, "unavailableDates": unavailable}
        preview = self.api(path, {**request, "action": "propose"})["weekPreview"]
        self.assertEqual(preview["after"]["metres"], 20000)
        self.assertEqual({item["id"] for item in preview["changes"] if item["skipped"]}, {easy["id"], sunday["id"]})
        initial = self.server.load()
        initial["activities"]["42"] = self.run_activity("42", easy["metres"], easy["date"])
        self.server.save(initial)
        stale = self.api(path, {**request, "action": "apply", "changes": preview["changes"],
                                "token": preview["token"]}, expected=400)
        self.assertIn("Preview the week again", stale["error"])
        self.assertEqual(self.server.load(), initial)
        self.assertFalse(self.relay.updated)

    def test_adjust_week_persists_all_operations_and_retries_only_unconfirmed_items(self):
        _, workouts, values = self.seed_adjustable_week(published=True)
        _, tempo, easy, long_run, sunday, other = workouts
        path = "/api/schedule/week"
        changes = [{"id": tempo["id"], "date": easy["date"], "skipped": False},
                   {"id": easy["id"], "date": tempo["date"], "skipped": False},
                   {"id": long_run["id"], "date": long_run["date"], "skipped": True},
                   {"id": sunday["id"], "date": sunday["date"], "skipped": True}]
        preview = self.api(path, {**values, "action": "preview", "changes": changes})["weekPreview"]
        expected = {tempo["id"]: "update", easy["id"]: "update", long_run["id"]: "remove", sunday["id"]: "remove"}
        send, remove = self.relay.send, self.relay.remove
        removals = []

        def partial_removal(items):
            key = items[0]["id"]
            removals.append(key)
            if len(removals) == 1:
                saved = {item["id"]: item for item in self.server.load()["plan"]["workouts"]}
                self.assertEqual({key: item["pendingWeekPublish"]["operation"] for key, item in saved.items()
                                  if "pendingWeekPublish" in item}, expected)
                for change in changes:
                    self.assertEqual((saved[change["id"]]["date"], saved[change["id"]]["skipped"]),
                                     (change["date"], change["skipped"]))
            remove(items)
            if key == long_run["id"]:
                raise PublishError("Removal response was lost.")

        def partial_update(items):
            confirmed = send(items)
            return {f"fitness-{tempo['id']}": confirmed[f"fitness-{tempo['id']}"]}

        with patch.object(self.relay, "remove", side_effect=partial_removal) as removed, \
                patch.object(self.relay, "send", side_effect=partial_update) as updated:
            result = self.api(path, {**values, "action": "apply", "changes": changes, "token": preview["token"]})
            self.assertEqual(removed.call_count, 2)
            self.assertEqual({item["id"] for item in updated.call_args.args[0]}, {tempo["id"], easy["id"]})
        pending = {item["id"]: item for item in result["pendingWeekChanges"]}
        self.assertEqual(set(pending), {easy["id"], long_run["id"]})
        self.assertIn("did not confirm", pending[easy["id"]]["error"])
        self.assertIn("response was lost", pending[long_run["id"]]["error"])
        self.assertEqual(result["pendingWeekChanges"], self.api("/api/state")["pendingWeekChanges"])
        self.assertIn(f"fitness-{other['id']}", self.relay.updated)

        with patch.object(self.relay, "send", wraps=send) as updated, patch.object(self.relay, "remove", wraps=remove) as removed:
            result = self.api(path, {**values, "action": "retry", "id": easy["id"]})
            self.assertEqual([item["id"] for item in updated.call_args.args[0]], [easy["id"]])
            removed.assert_not_called()
            self.assertEqual([item["id"] for item in result["pendingWeekChanges"]], [long_run["id"]])
            result = self.api(path, {**values, "action": "retry", "id": long_run["id"]})
            self.assertEqual([item["id"] for item in removed.call_args.args[0]], [long_run["id"]])
            updated.assert_called_once()
            self.assertEqual(result["pendingWeekChanges"], [])

    def test_adjust_week_restores_a_workout_after_an_unconfirmed_removal(self):
        _, workouts, values = self.seed_adjustable_week(published=True)
        item = workouts[3]
        path = "/api/schedule/week"
        change = {"id": item["id"], "date": item["date"], "skipped": True}
        self.relay.fail_removal = True
        preview = self.api(path, {**values, "action": "preview", "changes": [change]})["weekPreview"]
        skipped = self.api(path, {**values, "action": "apply", "changes": [change], "token": preview["token"]})
        self.assertEqual(skipped["pendingWeekChanges"][0]["operation"], "remove")
        self.assertNotIn(f"fitness-{item['id']}", self.relay.updated)

        change["skipped"] = False
        preview = self.api(path, {**values, "action": "preview", "changes": [change]})["weekPreview"]
        restored = self.api(path, {**values, "action": "apply", "changes": [change], "token": preview["token"]})
        self.assertEqual(restored["pendingWeekChanges"], [])
        self.assertIn(f"fitness-{item['id']}", self.relay.updated)

    def test_clock_times_round_trip_as_exact_seconds_and_numeric_minutes_still_work(self):
        start = self.today
        setup = {"event": "half", "date": (start + timedelta(weeks=12)).isoformat(), "weekly": 30,
                 "longest": 12, "days": [1, 3, 6], "longDay": 6, "goal": "1:45:30",
                 "recentKm": 21.1, "recentMinutes": "1:45:30", "recentDate": (start - timedelta(days=5)).isoformat()}
        preview = self.api("/api/plan", {**setup, "action": "preview"})["marathonPreview"]
        self.assertEqual(preview["outlook"]["workingSeconds"], 6330)
        self.api("/api/plan", {**setup, "action": "apply", "token": preview["token"]})
        reloaded = self.api("/api/state")
        self.assertEqual(reloaded["plan"]["goal"], 105.5)
        self.assertEqual(reloaded["raceOutlook"]["workingSeconds"], 6330)
        self.assertEqual(reloaded["raceOutlook"]["benchmark"]["seconds"], 6330)

        plan_id = reloaded["plan"]["id"]
        benchmark = {"planId": plan_id, "mode": "benchmark", "action": "save",
                     "date": start.isoformat(), "distance": "half"}
        saved = self.api("/api/race-plan", {**benchmark, "minutes": "105:30"})
        self.assertEqual(saved["plan"]["raceProgress"]["benchmarks"][0]["seconds"], 6330)
        saved = self.api("/api/race-plan", {**benchmark, "minutes": 105.5})
        self.assertEqual(saved["plan"]["raceProgress"]["benchmarks"][0]["seconds"], 6330)
        invalid = self.api("/api/race-plan", {**benchmark, "minutes": "1:45:60"}, expected=400)
        self.assertIn("Enter finish time as m:ss or h:mm:ss", invalid["error"])

        review = {"planId": plan_id, "action": "preview", "benchmarkKm": 21.1}
        clock = self.api("/api/pace", {**review, "benchmarkMinutes": "1:45:30"})["suggestion"]
        numeric = self.api("/api/pace", {**review, "benchmarkMinutes": 105.5})["suggestion"]
        self.assertEqual(clock, numeric)
        self.assertEqual(round(clock["benchmarkMinutes"] * 60), 6330)

    def seed_insight(self, pace_seconds):
        self.seed_plan()
        state = self.server.load()
        steps = [step("Warm up", 1200), step("Controlled tempo", 400, [320, 335]), step("Easy jog", 250)]
        previous = []
        for index in range(3):
            day = self.today - timedelta(days=(3 - index) * 7)
            item = workout(day, "Tempo intervals", steps)
            activity_id = str(index + 40)
            state["activities"][activity_id] = self.run_activity(activity_id, item["metres"], day.isoformat())
            state["workoutSplits"][activity_id] = {"evidence": {"planned": [1200, 400, 250],
                "actual": {"1": {"metres": 400, "seconds": pace_seconds * .4}}}}
            previous.append({"id": item["id"], "activityId": activity_id})
            state["plan"]["workouts"].insert(index, item)
        self.server.save(state)
        return previous

    def test_pace_insight_waits_for_effort_and_only_publishes_future_targets_on_approval(self):
        previous = self.seed_insight(325)
        self.assertEqual(self.api("/api/state")["paceInsight"]["status"], "waiting")
        for item in previous:
            result = self.api("/api/activities/effort", {"planId": "plan", **item, "effort": "easy"})
        insight = result["paceInsight"]
        self.assertEqual(insight["proposed"], [315, 330])
        self.assertEqual(insight["affectedCount"], 1)
        self.assertEqual(len(insight["evidence"]), 3)
        self.assertFalse(self.relay.updated)
        self.api("/api/pace", {"planId": "plan", "action": "accept_insight", "insightId": "stale"}, expected=400)
        result = self.api("/api/pace", {"planId": "plan", "action": "accept_insight", "insightId": insight["id"]})
        self.assertEqual(list(self.relay.updated), [f"fitness-{self.tempo['id']}"])
        self.assertEqual(result["plan"]["workouts"][0]["steps"][1]["pace"], [320, 335])
        self.assertEqual(result["paceInsight"]["status"], "waiting")

    def test_garmin_check_ins_supply_tempo_evidence_and_hold_after_a_weak_run(self):
        previous = self.seed_insight(325)
        self.garmin.runs.return_value = {}
        self.garmin.activity_check_in.return_value = {"effort": 3, "feeling": "Normal"}
        result = self.api("/api/activities/sync", {"automatic": True})
        insight = result["paceInsight"]
        self.assertEqual((insight["status"], insight["shift"]), ("suggestion", -5))
        self.assertEqual([session["garminCheckIn"]["effort"] for session in insight["evidence"]], [3, 3, 3])
        state = self.server.load()
        state["garminCheckIns"][previous[-1]["activityId"]]["checkIn"]["feeling"] = "Weak"
        self.server.save(state)
        self.assertEqual(self.api("/api/state")["paceInsight"]["status"], "steady")
        self.assertFalse(self.relay.updated)

    def test_slower_insight_requires_complete_splits_and_can_be_dismissed(self):
        previous = self.seed_insight(345)
        for item in previous:
            self.api("/api/activities/effort", {"planId": "plan", **item, "effort": "hard"})
        state = self.server.load()
        evidence = state["workoutSplits"].pop(previous[-1]["activityId"])
        self.server.save(state)
        self.assertEqual(self.api("/api/state")["paceInsight"]["status"], "waiting")
        state["workoutSplits"][previous[-1]["activityId"]] = evidence
        self.server.save(state)
        mixed = self.api("/api/activities/effort", {"planId": "plan", **previous[-1], "effort": "moderate"})
        self.assertEqual(mixed["paceInsight"]["status"], "steady")
        hard = self.api("/api/activities/effort", {"planId": "plan", **previous[-1], "effort": "hard"})
        insight = hard["paceInsight"]
        self.assertEqual(insight["proposed"], [325, 340])
        self.api("/api/pace", {"planId": "plan", "action": "dismiss_insight", "insightId": insight["id"]})
        self.assertEqual(self.api("/api/state")["paceInsight"]["status"], "dismissed")
        self.assertFalse(self.relay.updated)

        state = self.server.load()
        template = next(item for item in state["plan"]["workouts"] if item["id"] == previous[-1]["id"])
        day = self.today - timedelta(days=3)
        newer = workout(day, "Tempo intervals", template["steps"])
        state["plan"]["workouts"].insert(3, newer)
        state["activities"]["99"] = self.run_activity("99", newer["metres"], day.isoformat())
        state["workoutSplits"]["99"] = evidence
        self.server.save(state)
        latest = self.api("/api/activities/effort", {"planId": "plan", "id": newer["id"], "activityId": "99", "effort": "hard"})
        new_insight = latest["paceInsight"]
        self.assertEqual(new_insight["status"], "suggestion")
        self.assertNotEqual(new_insight["id"], insight["id"])

        manual = self.api("/api/pace", {"planId": "plan", "manualFast": "5:35", "action": "preview"})["suggestion"]
        self.api("/api/pace", {"planId": "plan", **manual, "action": "accept"})
        self.api("/api/pace", {"planId": "plan", "action": "accept_insight", "insightId": new_insight["id"]}, expected=400)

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
        self.garmin.runs.return_value = {"19": self.run_activity("19", 1600, tempo["date"]),
                                         "20": self.run_activity("20", self.past["metres"])}
        self.garmin.workout_splits.return_value = {"planned": [1200, 400], "actual": {
            "1": {"metres": 400, "seconds": 132},
        }}
        check_ins = {"19": {"effort": 6, "feeling": "Strong"}, "20": {"effort": 2, "feeling": "Normal"}}
        self.garmin.activity_check_in.side_effect = check_ins.__getitem__
        state = self.api("/api/activities/sync", {})
        self.assertEqual(state["reviews"][tempo["id"]]["reps"][0]["status"], "in_range")
        self.assertEqual(state["reviews"][tempo["id"]]["garminCheckIn"], check_ins["19"])
        self.assertEqual(state["reviews"][tempo["id"]]["effort"], "moderate")
        self.assertEqual(state["reviews"][self.past["id"]]["garminCheckIn"], check_ins["20"])
        self.assertEqual(state["reviews"][self.past["id"]]["effort"], "easy")
        self.api("/api/activities/sync", {})
        self.garmin.workout_splits.assert_called_once_with("19")
        self.assertFalse(self.relay.updated)

    def test_garmin_check_in_for_manual_match_accepts_partial_and_corrected_ratings(self):
        self.seed_plan()
        self.garmin.runs.return_value = {key: self.run_activity(key, self.past["metres"]) for key in ("41", "42")}
        state = self.api("/api/activities/sync", {})
        self.assertFalse(state["matches"])
        self.garmin.activity_check_in.assert_not_called()
        values = {"planId": "plan", "id": self.past["id"], "activityId": "42"}
        self.api("/api/activities/link", values)
        self.garmin.activity_check_in.return_value = {"feeling": "Very weak"}
        state = self.api("/api/activities/sync", {"automatic": True})
        self.garmin.activity_check_in.assert_called_once_with("42")
        self.assertEqual(state["reviews"][self.past["id"]]["garminCheckIn"], {"feeling": "Very weak"})
        self.assertNotIn("effort", state["reviews"][self.past["id"]])

        state = self.api("/api/activities/effort", {**values, "effort": "hard"})
        self.assertEqual(state["reviews"][self.past["id"]]["effort"], "hard")
        self.garmin.activity_check_in.return_value = {"effort": 3, "feeling": "Normal"}
        state = self.api("/api/activities/sync", {})
        self.assertEqual(state["reviews"][self.past["id"]]["garminCheckIn"], {"effort": 3, "feeling": "Normal"})
        self.assertEqual(state["reviews"][self.past["id"]]["effort"], "easy")
        self.assertEqual(self.server.load()["runEfforts"]["42"], "hard")
        self.assertFalse(self.relay.updated)

    def test_garmin_check_in_backfills_four_per_sync_and_refreshes_recent_runs(self):
        self.seed_plan()
        state = self.server.load()
        workouts = []
        for day in (1, 2, 4, 7, 8, 9):
            item = workout(self.today - timedelta(days=day), "Easy run", [step("Easy", 5000)])
            workouts.append(item)
            state["activities"][str(day)] = self.run_activity(str(day), item["metres"], item["date"])
        state["plan"]["workouts"][:1] = reversed(workouts)
        self.server.save(state)
        now = datetime.fromisoformat(f"{self.today}T12:00:00").replace(tzinfo=self.server.timezone)
        state = self.server.refresh_garmin_check_ins(state, now, automatic=True)
        self.assertEqual(self.garmin.activity_check_in.call_args_list, [call("1"), call("2"), call("4"), call("7")])
        self.garmin.activity_check_in.reset_mock()
        state = self.server.refresh_garmin_check_ins(state, now + timedelta(minutes=15), automatic=False)
        self.assertEqual(self.garmin.activity_check_in.call_args_list, [call("8"), call("9"), call("1"), call("2")])
        self.garmin.activity_check_in.reset_mock()
        state = self.server.refresh_garmin_check_ins(state, now + timedelta(minutes=30), automatic=True)
        self.garmin.activity_check_in.assert_not_called()
        self.server.refresh_garmin_check_ins(state, now + timedelta(days=1, minutes=30), automatic=True)
        self.assertEqual(self.garmin.activity_check_in.call_args_list, [call("1"), call("2"), call("4")])

    def test_garmin_check_in_retries_after_an_hour_and_preserves_the_last_score(self):
        self.seed_plan()
        state = self.server.load()
        state["activities"]["42"] = self.run_activity("42", self.past["metres"])
        self.server.save(state)
        now = datetime.fromisoformat(f"{self.today}T12:00:00").replace(tzinfo=self.server.timezone)
        first = {"effort": 2, "feeling": "Normal"}
        correction = {"effort": 0, "feeling": "Very weak"}
        self.garmin.activity_check_in.side_effect = [first, GarminError("Temporary failure"), correction]
        state = self.server.refresh_garmin_check_ins(state, now, automatic=True)
        failed = self.server.refresh_garmin_check_ins(state, now + timedelta(minutes=15), automatic=False)
        self.assertEqual(failed["garminCheckIns"]["42"]["checkIn"], first)
        pending = self.server.refresh_garmin_check_ins(failed, now + timedelta(minutes=74), automatic=True)
        self.assertEqual(self.garmin.activity_check_in.call_count, 2)
        refreshed = self.server.refresh_garmin_check_ins(pending, now + timedelta(minutes=75), automatic=True)
        self.assertEqual(refreshed["garminCheckIns"]["42"]["checkIn"], correction)
        self.assertNotIn("retryAt", refreshed["garminCheckIns"]["42"])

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

    def test_reapplying_a_tempo_target_repairs_existing_short_checks(self):
        self.seed_plan()
        state = self.server.load()
        day = self.today + timedelta(days=8)
        check = {**workout(day, "Tempo intervals", []), **quality_workout(3700, {"check": True})}
        check.update(sentDate=check["date"], remoteId=f"fitness-{check['id']}", attempted=True)
        past_check = {**check, "id": "past-check", "date": self.past["date"], "sentDate": self.past["date"]}
        state["plan"]["workouts"].extend((past_check, check))
        self.server.save(state)
        values = {"planId": "plan", "manualFast": "5:20", "manualSlow": "5:35"}

        preview = self.api("/api/pace", {**values, "action": "preview"})["suggestion"]
        self.assertEqual(preview["current"], preview["proposed"])
        self.assertTrue(preview["changed"])
        self.assertFalse(self.relay.updated)

        applied = self.api("/api/pace", {**values, **preview, "action": "accept"})
        items = {item["id"]: item for item in applied["plan"]["workouts"]}
        self.assertTrue(all(rep["pace"] == [320, 335] for rep in work_steps(items[check["id"]])))
        self.assertTrue(all(entry["pace"] is None for entry in items[check["id"]]["steps"] if entry["label"] != "Controlled tempo"))
        self.assertTrue(all(rep["pace"] is None for rep in work_steps(items[past_check["id"]])))
        self.assertEqual(list(self.relay.updated), [f"fitness-{check['id']}"])
        self.assertIn("5:20/km-5:35/km Pace Controlled tempo", self.relay.updated[f"fitness-{check['id']}"]["description"])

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
