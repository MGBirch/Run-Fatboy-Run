from base64 import b64encode
import json
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


class PublishError(Exception):
    pass


def pace_text(seconds):
    return f"{seconds // 60}:{seconds % 60:02d}/km"


def event_payload(workout):
    lines = []
    for step in workout["steps"]:
        target = step["pace"]
        pace = ""
        if target:
            bounds = pace_text(target[0])
            if target[0] != target[1]:
                bounds += f"-{pace_text(target[1])}"
            pace = f" {bounds} Pace"
        lines.append(f"- {step['metres']}mtr{pace} {step['label']}")
    return {
        "category": "WORKOUT", "type": "Run", "external_id": f"fitness-{workout['id']}",
        "start_date_local": f"{workout['date']}T00:00:00",
        "name": workout["kind"], "description": "\n".join(lines),
    }


class Intervals:
    def __init__(self, key):
        self.authorization = "Basic " + b64encode(f"API_KEY:{key}".encode()).decode()

    def request(self, method, endpoint, data):
        request = Request(
            "https://intervals.icu/api/v1/athlete/0/events/" + endpoint,
            data=json.dumps(data).encode(), method=method,
            headers={
                "Authorization": self.authorization,
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": "FitnessRacePlanner/1.0",
            },
        )
        try:
            with urlopen(request, timeout=15) as response:
                return json.load(response)
        except HTTPError as error:
            if error.code == 401:
                raise PublishError("Intervals.icu returned HTTP 401 Unauthorized. Check the API key.") from error
            if error.code == 403:
                detail = ""
                if error.headers and error.headers.get("CF-Mitigated") == "challenge":
                    detail = " (Cloudflare challenge)"
                elif error.headers and error.headers.get_content_type() == "text/html":
                    detail = " (HTML response)"
                raise PublishError(f"Intervals.icu returned HTTP 403 Forbidden for the calendar request{detail}.") from error
            raise PublishError(f"Intervals.icu returned HTTP {error.code}. Try publishing again.") from error
        except (URLError, OSError, ValueError) as error:
            raise PublishError("No usable response from Intervals.icu. Try publishing again.") from error

    def send(self, workouts):
        events = self.request("POST", "bulk?upsert=true", [event_payload(item) for item in workouts])
        if not isinstance(events, list):
            raise PublishError("Intervals.icu returned an unexpected response. Try publishing again.")
        return {event.get("external_id"): event["id"] for event in events
                if isinstance(event, dict) and event.get("id") is not None}

    def remove(self, workouts):
        targets = [{"id": item["remoteId"]} if item.get("remoteId") is not None
                   else {"external_id": f"fitness-{item['id']}"} for item in workouts]
        self.request("PUT", "bulk-delete", targets)
