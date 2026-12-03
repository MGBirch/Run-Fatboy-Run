from base64 import urlsafe_b64decode
from datetime import datetime, timedelta, timezone
import json
from math import isfinite
from time import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from run_review import MAX_FIT_BYTES, decode_workout_splits


BASE_URL = "https://personal.connectapi.garmin.com"
TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"
ACTIVITIES_PATH = "/activitylist-service/activities/search/activities"
WORKOUT_FEELINGS = {0: "Very weak", 25: "Weak", 50: "Normal", 75: "Strong", 100: "Very strong"}


class GarminError(Exception):
    pass


def run_summary(raw, zone):
    if not isinstance(raw, dict):
        return None
    activity_id = raw.get("activityId")
    metres = raw.get("distance")
    seconds = raw.get("duration") or raw.get("elapsedDuration")
    if type(activity_id) is not int or activity_id <= 0 or not all(
        type(value) in (int, float) and 1 <= value < 10_000_000 for value in (metres, seconds)
    ):
        return None
    try:
        if raw.get("startTimeGMT"):
            start = datetime.fromisoformat(raw["startTimeGMT"].replace("Z", "+00:00"))
            if start.tzinfo is None:
                start = start.replace(tzinfo=timezone.utc)
            start = start.astimezone(zone)
        else:
            start = datetime.fromisoformat(raw["startTimeLocal"])
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    elapsed = raw.get("elapsedDuration")
    return {
        "id": str(activity_id), "date": start.date().isoformat(),
        "name": str(raw.get("activityName") or "Run")[:120],
        "metres": round(metres), "seconds": round(seconds),
        "elapsedSeconds": round(elapsed) if type(elapsed) in (int, float) and seconds <= elapsed < 10_000_000
        else round(seconds),
    }


class Garmin:
    def __init__(self, key):
        self.key = key
        self.token = ""
        self.expiry = 0

    def token_for_request(self):
        if self.expiry > time() + 60:
            return self.token
        request = Request(BASE_URL + TOKEN_PATH, method="POST", data=b"", headers={
            "Authorization": f"ApiKey {self.key}", "Accept": "*/*",
        })
        try:
            with urlopen(request, timeout=15) as response:
                token = response.read(8192).decode().strip()
            payload = token.split(".")[1]
            expiry = float(json.loads(urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))["exp"])
            if not isfinite(expiry) or expiry <= time():
                raise ValueError("Expired token")
        except HTTPError as error:
            error.close()
            if error.code in (401, 403):
                raise GarminError("Garmin rejected the Personal API key. Check whether it has expired.") from error
            raise GarminError(f"Garmin sign-in returned HTTP {error.code}. Try syncing again.") from error
        except (OSError, ValueError, KeyError, IndexError, TypeError) as error:
            raise GarminError("Could not obtain a Garmin access token. Try syncing again.") from error
        self.token, self.expiry = token, expiry
        return token

    def api_read(self, path, accept, consume):
        for attempt in range(2):
            token = self.token_for_request()
            request = Request(BASE_URL + path, headers={"Authorization": f"Bearer {token}", "Accept": accept})
            try:
                with urlopen(request, timeout=15) as response:
                    return consume(response)
            except HTTPError as error:
                error.close()
                if error.code == 401 and attempt == 0:
                    self.expiry = 0
                else:
                    raise GarminError(f"Garmin activity sync returned HTTP {error.code}. Try again.") from error
            except (OSError, ValueError) as error:
                raise GarminError("Could not read Garmin activities. Try syncing again.") from error

    def activity_page(self, query):
        page = self.api_read(ACTIVITIES_PATH + "?" + urlencode(query), "application/json", json.load)
        if not isinstance(page, list):
            raise GarminError("Garmin returned an unexpected activity list. Try syncing again.")
        return page

    def activity_check_in(self, activity_id):
        activity = self.api_read(f"/activity-service/activity/{int(activity_id)}", "application/json", json.load)
        summary = activity.get("summaryDTO") if isinstance(activity, dict) else None
        if not isinstance(summary, dict):
            raise GarminError("Garmin returned unexpected activity details.")
        effort = summary.get("directWorkoutRpe")
        feeling = summary.get("directWorkoutFeel")
        check_in = {}
        if type(effort) is int and 0 <= effort <= 100:
            check_in["effort"] = effort / 10
        if type(feeling) is int and feeling in WORKOUT_FEELINGS:
            check_in["feeling"] = WORKOUT_FEELINGS[feeling]
        return check_in

    def workout_splits(self, activity_id):
        data = self.api_read(f"/download-service/files/activity/{int(activity_id)}", "*/*",
                             lambda response: response.read(MAX_FIT_BYTES + 1))
        if len(data) > MAX_FIT_BYTES:
            return None
        return decode_workout_splits(data)

    def activity_has_intervals(self, activity_id):
        workouts = self.api_read(f"/activity-service/activity/{int(activity_id)}/workouts", "application/json", json.load)
        if not isinstance(workouts, list):
            raise GarminError("Garmin returned unexpected workout details.")
        for workout in workouts:
            if not isinstance(workout, dict):
                raise GarminError("Garmin returned unexpected workout details.")
            steps = workout.get("steps") or []
            if not isinstance(steps, list) or any(not isinstance(step, dict) for step in steps):
                raise GarminError("Garmin returned unexpected workout steps.")
            work_steps = 0
            for step in steps:
                intensity = str(step.get("intensity") or "").lower()
                duration = str(step.get("durationType") or "").lower()
                if intensity in {"recovery", "rest", "interval"} or duration.startswith("repeat"):
                    return True
                if intensity in {"active", "work", "main"}:
                    work_steps += 1
            if work_steps > 1:
                return True
        return False

    def runs(self, first, last, zone):
        limit = 50
        query = {"limit": limit, "activityType": "running",
                 "startDate": first - timedelta(days=1), "endDate": last + timedelta(days=1)}
        results = {}
        seen_pages = set()
        for offset in range(0, 5000, limit):
            page = self.activity_page({**query, "start": offset})
            for raw in page:
                activity = run_summary(raw, zone)
                if activity and first.isoformat() <= activity["date"] <= last.isoformat():
                    results[activity["id"]] = activity
            if len(page) < limit:
                return results
            page_ids = tuple(str(row.get("activityId")) for row in page if isinstance(row, dict))
            if page_ids in seen_pages:
                break
            seen_pages.add(page_ids)
        raise GarminError("Garmin activity pagination did not finish. Try syncing again.")
