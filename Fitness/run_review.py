from io import BytesIO
from itertools import groupby
from math import isfinite
from zipfile import BadZipFile, ZipFile
from zlib import error as ZipDecodeError


MAX_FIT_BYTES = 16 * 1024 * 1024
EFFORT_LABEL = "Controlled tempo"
INTERVAL_LABEL = "Faster interval"
MARATHON_PACE_LABEL = "Marathon pace practice"
RACE_PACE_LABEL = "Race pace interval"
PACE_STEP_LABELS = {EFFORT_LABEL, INTERVAL_LABEL, MARATHON_PACE_LABEL, RACE_PACE_LABEL}


def marathon_step(workout):
    return next((step for step in workout["steps"] if step["label"] == MARATHON_PACE_LABEL), None)


def garmin_check_in(state, activity_id):
    return state.get("garminCheckIns", {}).get(activity_id, {}).get("checkIn", {})


def felt_weak(check_in):
    return bool(check_in and check_in.get("feeling") in ("Very weak", "Weak"))


def resolved_effort(check_in, manual_effort, *, structured=False):
    score = check_in.get("effort")
    if score is None:
        return manual_effort
    if score >= (8 if structured else 6):
        return "hard"
    return "easy" if score <= 3 else "moderate"


def numeric(value, minimum=0):
    return type(value) in (int, float) and isfinite(value) and value >= minimum


def decode_workout_splits(data):
    try:
        from garmin_fit_sdk import Decoder, Stream
    except ImportError:
        return None
    try:
        if data.startswith(b"PK"):
            with ZipFile(BytesIO(data)) as archive:
                files = [entry for entry in archive.infolist() if entry.filename.lower().endswith(".fit")]
                if len(files) != 1 or files[0].file_size > MAX_FIT_BYTES:
                    return None
                data = archive.read(files[0])
        decoder = Decoder(Stream.from_bytes_io(BytesIO(data)))
        messages, errors = decoder.read(merge_heart_rates=False)
    except (BadZipFile, OSError, RuntimeError, ValueError, ZipDecodeError):
        return None
    if errors:
        return None

    # Keep only the workout structure and lap totals. FIT data can also contain location and health data.
    planned_steps = messages.get("workout_step_mesgs", [])
    if not planned_steps:
        return None
    distances = {}
    for item in planned_steps:
        index = item.get("message_index")
        distance = item.get("duration_distance")
        if type(index) is not int or not numeric(distance, 1) or index in distances:
            return None
        distances[index] = distance
    if set(distances) != set(range(len(distances))):
        return None

    indexed_laps = (lap for lap in messages.get("lap_mesgs", []) if "wkt_step_index" in lap)
    actual = {}
    previous = -1
    for index, laps in groupby(indexed_laps, key=lambda lap: lap["wkt_step_index"]):
        if type(index) is not int or index <= previous or index not in distances:
            return None
        previous = index
        laps = list(laps)
        if all(numeric(lap.get("total_distance")) and numeric(lap.get("total_timer_time"), 0.001) for lap in laps):
            actual[str(index)] = {"metres": sum(lap["total_distance"] for lap in laps),
                                  "seconds": sum(lap["total_timer_time"] for lap in laps)}
    if not actual:
        return None
    return {"planned": [distances[index] for index in range(len(distances))], "actual": actual}


def review_split(step, lap):
    target = step["pace"]
    if not lap or not lap["metres"]:
        return {"status": "missing", "target": target}
    pace = round(lap["seconds"] * 1000 / lap["metres"])
    status = "recorded"
    if lap["metres"] < step["metres"] * 0.9:
        status = "short"
    elif target:
        status = "fast" if pace < target[0] else "slow" if pace > target[1] else "in_range"
    return {"status": status, "target": target, "pace": pace, "metres": round(lap["metres"])}


def review(workout, activity, evidence):
    result = {
        "plannedMetres": workout["metres"], "actualMetres": activity["metres"],
        "seconds": activity["seconds"], "averagePace": round(activity["seconds"] * 1000 / activity["metres"]),
    }
    efforts = [(index, step) for index, step in enumerate(workout["steps"]) if step["label"] in PACE_STEP_LABELS]
    if not efforts:
        return result
    matching_steps = evidence and len(evidence["planned"]) == len(workout["steps"]) and all(
        abs(metres - step["metres"]) <= 5 for metres, step in zip(evidence["planned"], workout["steps"])
    )
    laps = evidence["actual"] if matching_steps else {}
    reps = []
    for index, step in efforts:
        split = review_split(step, laps.get(str(index)))
        if step["label"] == MARATHON_PACE_LABEL:
            result["marathonBlock"] = {"plannedMetres": step["metres"], **split}
        else:
            reps.append(split)
    if reps:
        result["plannedReps"] = len(reps)
    if any(rep["status"] != "missing" for rep in reps):
        result["reps"] = reps
    return result
