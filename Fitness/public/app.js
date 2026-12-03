const byId = (id) => document.getElementById(id);
const trainingTabs = [...byId("training-tabs").querySelectorAll("a")];
const days = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
const distances = {"5k": "5K", "10k": "10K", half: "Half marathon", marathon: "Marathon"};
const dateFormat = new Intl.DateTimeFormat("en-GB", {day: "numeric", month: "short", timeZone: "UTC"});
const fullDate = new Intl.DateTimeFormat("en-GB", {dateStyle: "full", timeZone: "UTC"});
const toDate = (value) => new Date(`${value}T00:00:00Z`);
const isoDate = (value) => value.toISOString().slice(0, 10);
const kilometres = (metres) => `${(metres / 1000).toLocaleString("en-GB", {maximumFractionDigits: 2})} km`;
const pace = (seconds) => `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
const paceRange = (range) => !range ? "By effort"
  : range[0] === range[1] ? `${pace(range[0])}/km` : `${pace(range[0])}–${pace(range[1])}/km`;
const duration = (seconds) => seconds >= 3600
  ? `${Math.floor(seconds / 3600)}:${pace(seconds % 3600).padStart(5, "0")}` : pace(seconds);
function durationInput(value) {
  const text = (value || "").trim();
  if (!text) return null;
  return /^[0-9]+(?:\.[0-9]+)?$/.test(text) ? Number(text) : text;
}
const qualityKinds = new Set(["Tempo intervals", "Faster intervals", "Race pace intervals"]);
const workLabels = new Set(["Controlled tempo", "Faster interval", "Race pace interval"]);
const easyEffortLabels = {easy: "Easy", moderate: "Moderate", hard: "Hard"};
const workoutName = (workout) => workout.quality?.tuneUp ? "Race-pace tune-up"
  : workout.quality?.check ? "Short tempo check" : workout.kind;

let state;
let weekStart;
let editingId;
let reviewActivityId;
let editingWorkout;
let schedulePreview;
let weekAdjustment;
let weekAdjustmentPreview;
let setupOpen = false;
let busy = false;
let suggestion;
let syncError = "";
let marathonRequest;
let marathonPreview;
let marathonMode;
const garminFilledForms = new WeakSet();

function shiftDate(value, count) {
  const date = toDate(value);
  date.setUTCDate(date.getUTCDate() + count);
  return isoDate(date);
}

function monday(value) {
  return shiftDate(value, -((toDate(value).getUTCDay() + 6) % 7));
}

function announce(message, error = false) {
  const notice = byId("feedback");
  notice.textContent = message;
  notice.classList.toggle("error", error);
}

function renderTab() {
  const active = trainingTabs.find((link) => link.hash === location.hash) || trainingTabs[0];
  for (const link of trainingTabs) {
    byId(link.getAttribute("aria-controls")).hidden = link !== active;
    if (link === active) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  return byId(active.getAttribute("aria-controls")).querySelector("h1");
}

function focusHeading(heading) {
  window.scrollTo(0, 0);
  heading.focus({preventScroll: true});
}

function openTab(hash) {
  if (hash !== location.hash) history.pushState(null, "", hash);
  focusHeading(renderTab());
  if (hash === "#insights") refreshState();
}

async function api(path, values) {
  const options = values ? {
    method: "POST",
    headers: {"Content-Type": "application/json", "X-Fitness-Request": "1"},
    body: JSON.stringify(values),
  } : {};
  const response = await fetch(`/api/${path}`, options);
  if (!response.headers.get("content-type")?.includes("application/json")) {
    throw new Error("Could not reach the planner. Check your connection and reload.");
  }
  const result = await response.json();
  if (response.ok || result.today) {
    if (state && state.today !== result.today && weekStart === monday(state.today)) weekStart = monday(result.today);
    state = result;
  }
  if (!response.ok) {
    const error = new Error(result.error || "The request could not be completed.");
    error.status = response.status;
    throw error;
  }
  return result;
}

function labelFor(workout) {
  if (workout.pendingWeekPublish?.operation === "remove") return "Skipped · removal pending";
  if (workout.skipped) return workout.attempted ? "Skipped · sync pending" : "Skipped";
  if (state.matches[workout.id]) return "Completed";
  if (workout.pendingWeekPublish?.operation === "update") return "Update pending";
  if (workout.date < state.today) return "No run matched";
  if (!state.pendingWorkouts.includes(workout.id)) return "Sent to Intervals.icu";
  return workout.attempted || state.plan.published ? "Update pending" : "Ready to publish";
}

function appendText(parent, tag, value, className) {
  const node = document.createElement(tag);
  node.textContent = value;
  if (className) node.className = className;
  parent.append(node);
  return node;
}

function runDetails(run) {
  return `${kilometres(run.metres)} · ${duration(run.seconds)} · ${pace(Math.round(run.seconds * 1000 / run.metres))}/km`;
}

function practiceLabel(block) {
  return `${kilometres(block.metres)} at ${paceRange(block.pace)}`;
}

function workoutSummary(workout) {
  if (workout.easyPace) return `Suggested ${paceRange(workout.easyPace)} · Keep it conversational`;
  const practice = workout.steps.find((step) => step.label === "Marathon pace practice");
  if (practice) return `Includes ${practiceLabel(practice)} · Marathon-pace practice`;
  if (workout.kind === "Race day" && state.raceOutlook?.workingPace) {
    const target = state.raceOutlook.workingPace;
    const seconds = target === state.raceOutlook.originalPace ? state.raceOutlook.originalSeconds
      : Math.round(target * workout.metres / 1000);
    return `Working goal ${duration(seconds)} · ${pace(target)}/km`;
  }
  const repetitions = workout.steps.filter((step) => workLabels.has(step.label));
  const first = repetitions[0];
  if (!first) return workout.kind === "Race day" ? "Race distance" : (workout.steps[0]?.label || "");
  if (!repetitions.every((step) => step.metres === first.metres && paceRange(step.pace) === paceRange(first.pace))) {
    return `${repetitions.length} reps · See workout steps for individual targets`;
  }
  const jogs = workout.steps.filter((step) => step.label === "Easy jog");
  const recovery = jogs.length && jogs.every((step) => step.metres === jogs[0].metres)
    ? ` · ${jogs[0].metres} m jog recoveries` : "";
  const effort = {"Faster intervals": "controlled faster effort", "Race pace intervals": "controlled race effort"}[workout.kind]
    || "controlled tempo effort";
  const target = first.pace ? `at ${paceRange(first.pace)}` : `at ${effort}`;
  return `${repetitions.length} × ${first.metres} m ${target}${recovery}`;
}

function workoutStepText(step) {
  const distance = step.metres < 1000 ? `${step.metres} m` : kilometres(step.metres);
  const target = step.pace ? ` · ${paceRange(step.pace)}` : "";
  return `${step.label} · ${distance}${target}`;
}

function syncDetail(workout) {
  const status = labelFor(workout);
  return status === "Sent to Intervals.icu"
    ? `${status}. After Garmin sync, select Run, hold MENU, then open Training Calendar.` : status;
}

function renderToday(plan) {
  const {date, status, workout: scheduled, nextWorkout} = state.daily;
  const workout = plan.workouts.find((item) => item.id === (scheduled || nextWorkout)?.id);
  const button = byId("today-open");
  const dateLabel = byId("today-date");
  dateLabel.dateTime = date;
  dateLabel.textContent = fullDate.format(toDate(date));
  byId("today-workout").textContent = scheduled ? `${scheduled.kind} · ${kilometres(scheduled.metres)}`
    : status === "finished" ? "Plan finished" : "Rest day";
  byId("today-summary").textContent = scheduled && workout ? workoutSummary(workout) : nextWorkout
    ? `Next run · ${dateFormat.format(toDate(nextWorkout.date))} · ${nextWorkout.kind} · ${kilometres(nextWorkout.metres)}`
    : "No upcoming runs";
  byId("today-sync").textContent = scheduled && workout ? labelFor(workout) : "";
  button.hidden = !workout;
  button.textContent = scheduled?.completed ? "View run review" : nextWorkout ? "View next workout" : "View workout";
  button.onclick = workout ? () => showWorkout(workout) : null;
}

const tempoEffortLabels = {easy: "Too easy", moderate: "About right", hard: "Too hard"};

function garminCheckInText(checkIn) {
  const parts = [];
  if (checkIn.effort !== undefined) parts.push(`${checkIn.effort}/10 effort`);
  if (checkIn.feeling) parts.push(`Felt ${checkIn.feeling.toLowerCase()}`);
  return parts.join(" · ");
}

function effortText(session, labels) {
  const checkIn = session.garminCheckIn;
  const parts = [];
  if (checkIn) parts.push(`Garmin · ${garminCheckInText(checkIn)}`);
  if (checkIn?.effort === undefined && session.effort) parts.push(labels[session.effort]);
  return parts.join(" · ");
}

function renderInsight() {
  const insight = state.paceInsight;
  const panel = byId("pace-insights");
  const list = byId("insights-evidence");
  panel.hidden = !insight || insight.status === "no_future";
  if (panel.hidden) return;
  const suggested = insight.status === "suggestion";
  list.hidden = !suggested;
  list.replaceChildren();
  byId("insight-form").hidden = !suggested;
  const messages = {
    needs_target: "Set a current tempo target in Review tempo pace to start comparing sessions.",
    waiting: insight.comparable < 3
      ? `${insight.comparable} of 3 comparable tempo sessions so far. Comparable sessions have the same target, reps and recoveries.`
      : `${insight.ready} of 3 sessions have complete Garmin splits and an effort check-in.`,
    steady: "Your recent tempo sessions don’t show a consistent reason to change pace.",
    dismissed: "Pace suggestion dismissed. New comparable sessions can trigger another review.",
  };
  if (!suggested) {
    byId("insights-status").textContent = messages[insight.status];
    return;
  }
  const unit = insight.affectedCount === 1 ? "workout" : "workouts";
  byId("insights-status").textContent = `Current ${paceRange(insight.current)} · Suggested ${paceRange(insight.proposed)} · ${insight.affectedCount} upcoming ${unit}`;
  for (const session of insight.evidence) {
    const item = appendText(list, "li", "");
    const date = dateFormat.format(toDate(session.date));
    const result = insight.shift < 0 ? `${session.inRange + session.faster}/${session.reps} reps in range or faster`
      : `${session.slower}/${session.reps} reps slower than target`;
    const link = appendText(item, "button", `${date} · ${effortText(session, tempoEffortLabels)} · ${result}`, "insight-link");
    link.type = "button";
    link.addEventListener("click", () => {
      const workout = state.plan.workouts.find((entry) => entry.id === session.workoutId);
      if (workout) showWorkout(workout);
    });
  }
}

function repSummary(reps) {
  const scored = reps.filter((rep) => ["in_range", "fast", "slow"].includes(rep.status));
  if (!scored.length) return "";
  const hits = scored.filter((rep) => rep.status === "in_range").length;
  return `${hits} of ${scored.length} ${scored.length === reps.length ? "reps" : "scored reps"} in range`;
}

function repResult(rep) {
  if (rep.status === "fast") return `${rep.target[0] - rep.pace} sec/km faster than target`;
  if (rep.status === "slow") return `${rep.pace - rep.target[1]} sec/km slower than target`;
  return {in_range: "In range", recorded: "Recorded", short: "Short rep (unscored)", missing: "No matching split"}[rep.status];
}

function renderReview(review, kind) {
  byId("run-review").hidden = !review;
  if (!review) return;
  const structured = qualityKinds.has(kind);
  const canRateEffort = structured || kind === "Easy run" || kind === "Long run";
  byId("effort-form").hidden = !canRateEffort || review.garminCheckIn?.effort !== undefined;
  byId("effort-label").textContent = structured ? "How did the reps feel?" : "How did it feel?";
  const select = byId("run-effort");
  for (const option of Array.from(select.options).slice(1)) {
    option.textContent = structured ? tempoEffortLabels[option.value] : easyEffortLabels[option.value];
  }
  select.value = review.effort || "";
  const metrics = byId("review-metrics");
  metrics.replaceChildren();
  const fields = [
    ["Planned distance", kilometres(review.plannedMetres)], ["Actual distance", kilometres(review.actualMetres)],
    ["Recorded time", duration(review.seconds)], ["Average pace", `${pace(review.averagePace)}/km`],
  ];
  if (review.easyPace) fields.push(["Suggested easy pace", paceRange(review.easyPace)]);
  if (review.garminCheckIn) fields.push(["Garmin check-in", garminCheckInText(review.garminCheckIn)]);
  for (const [label, value] of fields) {
    const item = appendText(metrics, "div", "");
    appendText(item, "dt", label);
    appendText(item, "dd", value);
  }
  const note = byId("review-interval-summary");
  const rows = byId("review-rep-rows");
  rows.replaceChildren();
  byId("review-reps").hidden = !review.reps;
  if (review.reps) {
    const common = review.reps[0].target;
    const shared = common && review.reps.every((rep) => rep.target?.[0] === common[0] && rep.target?.[1] === common[1]);
    const summary = repSummary(review.reps) || "Garmin interval splits";
    const complete = review.reps.filter((rep) => ["in_range", "fast", "slow", "recorded"].includes(rep.status));
    const paces = complete.map((rep) => rep.pace);
    const spread = paces.length > 1 ? ` · ${Math.max(...paces) - Math.min(...paces)} sec/km between fastest and slowest` : "";
    note.textContent = shared ? `${summary} · Target ${paceRange(common)}${spread}`
      : `${complete.length}/${review.reps.length} reps completed${spread}`;
    for (const [index, rep] of review.reps.entries()) {
      const row = appendText(rows, "tr", "");
      const label = appendText(row, "th", String(index + 1));
      label.scope = "row";
      if (rep.metres !== undefined) appendText(label, "small", `${rep.metres} m`);
      const actual = appendText(row, "td", rep.pace === undefined ? "—" : `${pace(rep.pace)}/km`);
      if (!shared && rep.target) {
        appendText(actual, "small", `Target ${paceRange(rep.target)}`);
      }
      appendText(row, "td", repResult(rep), rep.status === "in_range" ? "in-range" : "");
    }
  } else {
    note.textContent = review.plannedReps ? "Interval splits could not be matched. Start the scheduled workout on your Garmin to capture them." : "";
  }
  note.hidden = !note.textContent;
  const block = review.marathonBlock;
  byId("review-marathon-block").hidden = !block;
  if (block) {
    byId("review-marathon-target").textContent = practiceLabel({metres: block.plannedMetres, pace: block.target});
    byId("review-marathon-result").textContent = block.status === "missing"
      ? "Start the scheduled workout on Garmin to record the practice split."
      : `${kilometres(block.metres)} recorded at ${pace(block.pace)}/km · ${repResult(block)}`;
  }
  const comparable = byId("endurance-progress-runs");
  comparable.replaceChildren();
  byId("endurance-progress").hidden = !review.comparableRuns?.length;
  for (const run of review.comparableRuns || []) {
    appendText(comparable, "li", `${dateFormat.format(toDate(run.date))} · ${kilometres(run.metres)} · ${pace(run.averagePace)}/km`);
  }
}

function chooseRuns(select, runs, emptyLabel, selected = select.value) {
  select.replaceChildren(new Option(emptyLabel, ""));
  for (const run of runs) {
    select.add(new Option(`${dateFormat.format(toDate(run.date))} · ${run.name} · ${kilometres(run.metres)}`, run.id));
  }
  if (runs.some((run) => run.id === selected)) select.value = selected;
}

function renderGarmin() {
  const last = state.lastGarminSync;
  const syncDate = last ? last.slice(0, 10) : null;
  const lastLabel = last ? `Last synced ${dateFormat.format(toDate(syncDate))} at ${last.slice(11, 16)}.` : "Garmin runs haven’t synced yet.";
  const status = byId("garmin-status");
  status.textContent = !state.garminConfigured ? "Set the Garmin Personal API key on the server to import runs."
    : syncError ? `${syncError} ${lastLabel}` : lastLabel;
  status.classList.toggle("error", Boolean(syncError));
  byId("garmin-sync").disabled = !state.garminConfigured || busy;
  byId("pace-review").hidden = false;
  const activities = state.activities.filter((run) => !state.intervalActivities.includes(run.id));
  const source = byId("pace-source");
  source.options[0].disabled = !activities.length;
  if (!activities.length && source.value === "garmin") source.value = "manual";
  chooseRuns(byId("pace-activity"), activities, "Choose a Garmin run");
  byId("pace-filter").textContent = state.intervalActivities.length ? "Known interval workouts are excluded." : "";
  for (const mode of ["garmin", "manual", "target"]) {
    const fields = byId(`pace-${mode}`);
    fields.hidden = source.value !== mode;
    for (const input of fields.querySelectorAll("input, select")) input.disabled = fields.hidden;
  }
  byId("pace-accept").hidden = !suggestion;
  if (suggestion) {
    const currentPace = paceRange(suggestion.current);
    const proposedPace = paceRange(suggestion.proposed);
    if (!suggestion.changed) {
      byId("pace-suggestion").textContent = `Your upcoming tempo efforts already use ${proposedPace}.`;
    } else if (currentPace === proposedPace) {
      byId("pace-suggestion").textContent = `Apply ${proposedPace} across upcoming tempo reps, including short checks.`;
    } else {
      byId("pace-suggestion").textContent = `Current ${currentPace} · ${suggestion.manualFast ? "New target" : "Suggested"} ${proposedPace}`;
    }
    const activity = state.activities.find((run) => run.id === suggestion.activityId);
    const benchmark = activity
      ? `${activity.name} · ${dateFormat.format(toDate(activity.date))} · ${kilometres(activity.metres)} in ${duration(activity.elapsedSeconds)}`
      : `${kilometres(suggestion.benchmarkKm * 1000)} in ${duration(Math.round(suggestion.benchmarkMinutes * 60))} · Entered result`;
    byId("pace-benchmark-summary").textContent = suggestion.manualFast ? "Manually entered tempo target." : `Based on ${benchmark}`;
    byId("pace-accept").querySelector("button").hidden = !suggestion.changed;
  }
}

function canAdjustWorkout(item) {
  return item.kind !== "Race day" && item.date >= state.today && item.date < state.plan.date && !state.matches[item.id];
}

function renderWeekPublishing(plan) {
  const pending = state.pendingWeekChanges || [];
  byId("week-publishing").hidden = !pending.length;
  const list = byId("week-publishing-list");
  list.replaceChildren();
  for (const operation of pending) {
    const item = appendText(list, "li", "");
    const detail = appendText(item, "div", "");
    const date = dateFormat.format(toDate(operation.date));
    appendText(detail, "strong", `${operation.name} · ${date}`);
    const status = operation.operation === "remove" ? "Removal pending" : "Update pending";
    appendText(detail, "p", operation.error ? `${status} · ${operation.error}` : status, operation.error ? "error" : "hint");
    const form = appendText(item, "form", "");
    const button = appendText(form, "button", "Retry", "quiet");
    button.type = "submit";
    button.disabled = !state.connected || busy;
    button.setAttribute("aria-label", `Retry ${operation.name} on ${date}`);
    submit(form, async () => {
      await api("schedule/week", {action: "retry", planId: plan.id, id: operation.id});
      announce("Calendar change sent.");
    });
  }
}

function renderWeek(plan) {
  const current = monday(state.today);
  const first = [monday(plan.workouts[0].date), current].sort()[0];
  const last = [monday(plan.date), current].sort().at(-1);
  if (!weekStart) weekStart = current;
  if (weekStart > last) weekStart = last;
  if (weekStart < first) weekStart = first;
  const end = shiftDate(weekStart, 6);
  byId("week-label").textContent = weekStart === current ? "This Week" : "Training Week";
  byId("week-dates").textContent = `${dateFormat.format(toDate(weekStart))} – ${dateFormat.format(toDate(end))}`;
  byId("previous").disabled = weekStart <= first;
  byId("next").disabled = weekStart >= last;
  byId("this-week").disabled = weekStart === current;

  const inWeek = ({date}) => date >= weekStart && date <= end;
  const sessions = plan.workouts.filter(inWeek);
  byId("adjust-week").hidden = !sessions.some(canAdjustWorkout);
  byId("adjust-week").disabled = busy;
  renderWeekPublishing(plan);
  const runs = state.activities.filter(inWeek);
  const sumDistance = (items) => kilometres(items.reduce((total, item) => total + item.metres, 0));
  byId("week-planned").textContent = sumDistance(sessions.filter((item) => !item.skipped));
  byId("week-completed").textContent = sumDistance(runs);
  const list = byId("workouts");
  list.replaceChildren();
  for (const [index, name] of days.entries()) {
    const date = shiftDate(weekStart, index);
    const today = date === state.today;
    const row = appendText(list, "li", "", today ? "day-card today" : "day-card");
    if (today) row.setAttribute("aria-current", "date");
    const stamp = appendText(row, "div", "", "day-stamp");
    appendText(stamp, "strong", today ? `${name} · Today` : name);
    appendText(stamp, "span", dateFormat.format(toDate(date)));
    const body = appendText(row, "div", "", "day-sessions");
    const scheduled = sessions.filter((item) => item.date === date);
    const shown = new Set(scheduled.map((item) => state.matches[item.id]));
    const otherRuns = runs.filter((run) => run.date === date && !shown.has(run.id));
    for (const item of scheduled) {
      const completed = state.activities.find((run) => run.id === state.matches[item.id]);
      const button = appendText(body, "button", "", completed ? "workout completed" : "workout");
      button.type = "button";
      const title = appendText(button, "span", "");
      appendText(title, "strong", workoutName(item));
      const reps = state.reviews[item.id]?.reps;
      const result = (reps && repSummary(reps)) || (completed && `${kilometres(completed.metres)} on Garmin`);
      const easy = item.easyPace && !item.skipped ? ` · ${paceRange(item.easyPace)} suggested` : "";
      appendText(title, "small", completed ? `Completed · ${result}` : `${labelFor(item)}${easy}`);
      appendText(button, "span", kilometres(item.metres), "distance");
      button.addEventListener("click", () => showWorkout(item));
    }
    for (const run of otherRuns) {
      appendText(body, "p", `${run.name} · ${runDetails(run)} · Garmin Connect`, "hint rest unmatched-run");
    }
    if (!scheduled.length && !otherRuns.length) appendText(body, "p", "Rest day", "hint rest");
  }
}

const phaseLabels = {base: "Base", build: "Build", easier: "Easier week", "race-specific": "Race-specific", taper: "Taper"};
const decisionLabels = {build: "Build", hold: "Hold", ease: "Ease back"};

function weekLabel(start) {
  return `${dateFormat.format(toDate(start))} – ${dateFormat.format(toDate(shiftDate(start, 6)))}`;
}

function showTrainingWeeks(container, weeks, openWeek) {
  container.replaceChildren();
  for (const week of weeks) {
    const row = appendText(container, "li", "");
    const date = dateFormat.format(toDate(week.start));
    if (openWeek) {
      const button = appendText(row, "button", date, "insight-link");
      button.type = "button";
      button.onclick = () => {
        weekStart = week.start;
        renderWeek(state.plan);
        openTab("#schedule");
      };
    } else {
      appendText(row, "strong", date);
    }
    const phase = week.phase ? `${phaseLabels[week.phase]} · ` : "";
    appendText(row, "span", `${phase}${kilometres(week.metres)} total${week.longMetres ? ` · ${kilometres(week.longMetres)} long` : ""}${week.quality ? ` · ${week.quality}` : ""}`);
  }
}

function peakLabel(summary) {
  const peak = summary.peak;
  if (!peak) return "No long run scheduled";
  return `Peak long run ${kilometres(peak.metres)} · ${dateFormat.format(toDate(peak.date))}${peak.seconds ? ` · about ${duration(peak.seconds)}` : ""}`;
}

function renderGarminBaseline(prefix) {
  const baseline = state.garminBaseline;
  const available = baseline.available && baseline.weekly >= 1 && baseline.longest >= 1;
  const window = `${dateFormat.format(toDate(baseline.weeklyFrom))} – ${dateFormat.format(toDate(baseline.through))}`;
  const longestFrom = dateFormat.format(toDate(baseline.longestFrom));
  const last = state.lastGarminSync;
  const status = last ? `Last synced ${dateFormat.format(toDate(last.slice(0, 10)))} at ${last.slice(11, 16)}.` : "";
  const recent = available
    ? `${kilometres(baseline.weekly * 1000)}/week from ${baseline.count} ${baseline.count === 1 ? "run" : "runs"} (${window}). Longest ${kilometres(baseline.longest * 1000)} since ${longestFrom}.`
    : "Enter the weekly distance and longest run you can comfortably repeat.";
  byId(`${prefix}-baseline`).textContent = [recent, status,
    baseline.stale && last && state.garminConfigured ? "Sync to refresh this baseline." : "",
    syncError].filter(Boolean).join(" ");
  byId(`${prefix}-use-garmin`).disabled = !available || baseline.stale || busy;
  byId(`${prefix}-sync-garmin`).hidden = !state.garminConfigured;
  byId(`${prefix}-sync-garmin`).disabled = busy;
}

function fillGarminBaseline(form) {
  form.elements.weekly.value = state.garminBaseline.weekly;
  form.elements.longest.value = state.garminBaseline.longest;
  garminFilledForms.add(form);
}

function showForecastMetrics(container, outlook) {
  container.replaceChildren();
  const entries = [
    ["Original goal", outlook.originalPace, outlook.originalSeconds],
    ["Working goal", outlook.workingPace, outlook.workingSeconds],
    ["Benchmark estimate", outlook.supportedPace],
  ];
  for (const [label, target, seconds] of entries) {
    const metric = appendText(container, "div", "");
    appendText(metric, "dt", label);
    appendText(metric, "dd", target ? `${pace(target)}/km${seconds ? ` · ${duration(seconds)}` : ""}` : "—");
  }
}

function forecastStatus(outlook) {
  const message = {
    benchmark: "Add a recent continuous race or time trial to estimate your current race pace.",
    reference: "Your recent result sets a starting pace for race-specific training.",
    supported: "Your recent benchmark supports the working target.",
    stretch: "The working goal is a stretch. A new benchmark can show whether the gap is closing.",
    unreachable: "The current evidence and remaining race-specific sessions suggest the working goal is out of reach.",
    finished: "Your scheduled race day has passed.",
  }[outlook.status];
  if (!["stretch", "unreachable"].includes(outlook.status)) return message;
  const sessions = outlook.raceSessions === 1 ? "session" : "sessions";
  const gap = `${outlook.gap} sec/km to close across ${outlook.raceSessions} remaining race-specific ${sessions}.`;
  const budget = outlook.improvementBudget ? `The forecast allows up to ${outlook.improvementBudget} sec/km with confirming splits and a new benchmark.` : "";
  return [message, gap, budget].filter(Boolean).join(" ");
}

function showForecastWeeks(container, weeks) {
  container.replaceChildren();
  for (const week of weeks) {
    const row = appendText(container, "li", "");
    appendText(row, "strong", `${weekLabel(week.start)} · ${week.raceDay ? "Race week" : phaseLabels[week.phase]}`);
    if (week.metres) {
      const long = week.longMetres ? ` · ${kilometres(week.longMetres)} long` : "";
      appendText(row, "span", `${kilometres(week.metres)} training${long}`);
    }
    if (week.workMetres) {
      const kind = week.check ? "Short tempo check" : week.kind === "Long run" ? "Marathon-pace practice" : week.kind;
      appendText(row, "span", `${kind} · ${kilometres(week.workMetres)} work · ${paceRange(week.workPace)}`);
    }
    const paceChanges = week.conditionalPace && week.conditionalPace !== week.workPace?.[0];
    if (week.conditionalKind || week.conditionalMetres > week.workMetres || paceChanges) {
      const work = week.conditionalKind ? `${week.conditionalKind} · ` : "";
      const target = week.conditionalPace ? ` at ${pace(week.conditionalPace)}/km` : "";
      appendText(row, "span", `If confirmed by training · ${work}${kilometres(week.conditionalMetres)} work${target}`, "conditional-work");
    }
  }
}

function renderMarathonGoal() {
  const goal = state.raceOutlook;
  const review = goal?.recommendation;
  byId("race-adjustment").hidden = !review;
  byId("race-adjustment-preview").hidden = !review?.available;
  if (review) {
    const date = dateFormat.format(toDate(review.date));
    byId("race-adjustment-reason").textContent = `${date} · ${review.kind}. ${review.reason}`;
  }
  byId("marathon-goal").hidden = !goal;
  if (!goal) return;
  showForecastMetrics(byId("race-forecast-metrics"), goal);
  byId("marathon-goal-reason").textContent = forecastStatus(goal);
  showForecastWeeks(byId("race-forecast-weeks"), goal.weeks);
  const alert = goal.alert;
  byId("race-target-alert").hidden = !alert;
  if (alert) {
    byId("race-target-heading").textContent = alert.dismissed ? "Working goal kept" : "Goal looks out of reach";
    byId("race-target-alternative").textContent = `Suggested working goal ${pace(alert.pace)}/km · ${duration(alert.seconds)} finish`;
    byId("race-target-keep").hidden = alert.dismissed;
  }
  const benchmark = goal.benchmark;
  const benchmarkText = benchmark
    ? `${kilometres(benchmark.metres)} in ${duration(benchmark.seconds)} · ${fullDate.format(toDate(benchmark.date))} · ${benchmark.activityId ? "Garmin" : "Entered result"}`
    : "";
  byId("marathon-goal-benchmark").textContent = benchmarkText;
  byId("forecast-weekly-input").hidden = state.plan.event !== "marathon" || goal.weeklySource === "Garmin";
  const form = byId("goal-benchmark-form");
  const activityIds = new Set(goal.activityIds);
  const activities = state.activities.filter((run) => activityIds.has(run.id));
  form.elements.source.options[1].disabled = !activities.length;
  if (!activities.length) form.elements.source.value = "manual";
  chooseRuns(form.elements.activityId, activities, "Choose a result");
  form.elements.date.min = shiftDate(state.today, -84);
  form.elements.date.max = state.today;
  for (const mode of ["manual", "garmin"]) {
    const fields = byId(`goal-benchmark-${mode}`);
    fields.hidden = form.elements.source.value !== mode;
    for (const input of fields.querySelectorAll("input, select")) input.disabled = fields.hidden;
  }
}

function renderEasyPace() {
  const settings = state.easyPace;
  byId("easy-pace-settings").hidden = !settings;
  if (!settings) return;
  byId("easy-pace-status").textContent = settings.current ? `Suggested range ${paceRange(settings.current)}`
    : "Confirm three recent easy runs or enter a comfortable starting pace.";
  byId("easy-pace-start").hidden = Boolean(settings.current);
  const suggested = byId("easy-pace-suggestion");
  suggested.hidden = !settings.suggested;
  if (settings.suggested) suggested.querySelector("button").textContent = `Use suggested ${paceRange(settings.suggested)}`;
  const history = byId("easy-pace-history");
  const runs = state.activities.filter((run) => Object.hasOwn(settings.candidates, run.id));
  history.hidden = !runs.length;
  const select = history.elements.activityId;
  chooseRuns(select, runs, "Choose a run");
  for (const option of select.options) {
    const mark = settings.candidates[option.value];
    if (mark) option.textContent += mark === "confirmed" ? " · Confirmed easy" : " · Excluded";
  }
}

function renderEasyExclusion() {
  const form = byId("easy-pace-exclusion");
  const candidates = state.easyPace?.candidates;
  form.hidden = !candidates || editingWorkout.kind !== "Easy run" || !Object.hasOwn(candidates, reviewActivityId);
  if (!form.hidden) {
    const excluded = candidates[reviewActivityId] === "excluded";
    form.querySelector("button").textContent = excluded ? "Include in easy-pace trend" : "Exclude from easy-pace trend";
  }
}

function renderWeeklyPace(sessions) {
  const list = byId("weekly-pace-sessions");
  list.replaceChildren();
  byId("weekly-pace-empty").hidden = Boolean(sessions.length);
  const statuses = {skipped: "Skipped", missed: "No run recorded", sync: "Waiting for Garmin sync",
    pending: "Garmin splits pending"};
  for (const session of sessions) {
    const item = appendText(list, "li", "");
    const button = appendText(item, "button", `${dateFormat.format(toDate(session.date))} · ${session.kind}`, "insight-link");
    button.type = "button";
    button.onclick = () => {
      const workout = state.plan.workouts.find((workout) => workout.id === session.id);
      if (workout) showWorkout(workout);
    };
    const block = session.planned[0];
    const distance = session.planned.length > 1 ? `${session.planned.length} × ${block.metres} m` : kilometres(block.metres);
    const target = block.pace ? ` · Target ${paceRange(block.pace)}` : " · By effort";
    appendText(item, "span", `${distance}${target}`);
    const actual = session.status === "recorded"
      ? `Recorded ${session.recorded.map((rep) => rep.pace === undefined ? "missing" : `${pace(rep.pace)}/km${rep.status === "short" ? " (short)" : ""}`).join(", ")}`
      : statuses[session.status];
    const labels = session.kind === "Marathon-pace practice" ? easyEffortLabels : tempoEffortLabels;
    const effort = effortText(session, labels);
    appendText(item, "span", effort ? `${actual} · ${effort}` : actual);
  }
}

function renderMarathon(plan) {
  renderMarathonGoal();
  renderEasyPace();
  const runningMarathon = plan.event === "marathon" && plan.date > state.today;
  byId("marathon-upgrade").hidden = !runningMarathon;
  byId("race-upgrade").hidden = plan.date <= state.today;
  const summary = state.marathonSummary;
  byId("marathon-roadmap").hidden = !summary;
  if (summary) {
    byId("marathon-peak").textContent = peakLabel(summary);
    byId("marathon-peak-reason").textContent = summary.reason;
    showTrainingWeeks(byId("marathon-roadmap-list"), summary.weeks, true);
  }
  const review = state.weeklyReview;
  byId("weekly-review").hidden = !review;
  if (!review) return;
  byId("weekly-review-dates").textContent = `Last completed week · ${weekLabel(review.start)}`;
  byId("weekly-review-schedule").textContent = `This week’s schedule · ${weekLabel(monday(state.today))}`;
  byId("weekly-review-preview").textContent = `Preview changes for ${weekLabel(review.targetStart)}`;
  renderWeeklyPace(review.paceSessions || []);
  byId("weekly-planned").textContent = kilometres(review.plannedMetres);
  byId("weekly-actual").textContent = review.status === "sync" ? "Sync needed" : kilometres(review.completedMetres);
  byId("weekly-longest").textContent = review.status === "sync" || !review.longestMetres ? "—" : kilometres(review.longestMetres);
  const status = {
    ready: `${review.runCount} ${review.runCount === 1 ? "run" : "runs"} recorded for the week under review.`,
    reviewed: review.checkIn ? `${decisionLabels[review.checkIn.decision]} · ${review.checkIn.reason}${review.checkIn.practice?.metres ? ` Marathon practice ${practiceLabel(review.checkIn.practice)}.` : ""}` : "",
    upcoming: "Your review starts after your first completed training week.",
    taper: "There’s no full training week available for an adjustment.",
    sync: state.garminConfigured ? "Sync Garmin to get the completed week’s recorded runs." : "Connect Garmin to compare planned and recorded runs.",
    no_runs: "Garmin has no recorded runs for the week under review. Log a check-in to record what happened.",
    insufficient: "The recorded distance for the completed week is too low to suggest a training change.",
  };
  byId("weekly-review-status").textContent = syncError && review.status === "sync" ? syncError : status[review.status];
  byId("weekly-review-form").hidden = !["ready", "no_runs"].includes(review.status);
  byId("weekly-review-sync").hidden = review.status !== "sync" || !state.garminConfigured;
  byId("weekly-review-sync").disabled = busy;
}

function renderMarathonDialog() {
  if (!byId("marathon-dialog").open) return;
  const preview = marathonPreview;
  byId("marathon-dialog-title").textContent = {new: "Race plan preview", upgrade: "Rebuild marathon mileage",
    weekly: preview?.targetStart ? `Training changes for ${weekLabel(preview.targetStart)}` : "Upcoming training changes",
    refresh: "Refresh workouts", adjust: "Workout adjustment", goal: "Suggested race goal"}[marathonMode];
  byId("upgrade-form").hidden = marathonMode !== "upgrade" || Boolean(preview);
  if (!byId("upgrade-form").hidden) renderGarminBaseline("upgrade");
  byId("marathon-proposal").hidden = !preview;
  if (!preview) return;
  const weekly = preview.mode === "weekly";
  const proposedChanges = preview.changes || [];
  const action = proposedChanges.length ? "Apply training changes" : "Save check-in";
  const baseline = preview.baseline;
  const summary = weekly ? `${decisionLabels[preview.decision]} · ${weekLabel(preview.targetStart)}`
    : baseline ? `${peakLabel(preview)}. Starting from ${kilometres(baseline.weekly * 1000)}/week and a recent ${kilometres(baseline.longest * 1000)} long run.`
    : preview.mode === "new" ? `${distances[preview.event]} · ${fullDate.format(toDate(preview.raceDate))}` : "";
  byId("marathon-proposal-summary").textContent = summary;
  const outlook = preview.outlook;
  byId("race-preview-metrics").hidden = !outlook;
  byId("race-preview-status").hidden = !outlook;
  if (outlook) {
    showForecastMetrics(byId("race-preview-metrics"), outlook);
    byId("race-preview-status").textContent = forecastStatus(outlook);
  }
  const sync = preview.mode === "new"
    ? (state.plan ? "Saving replaces your current plan. Publishing the draft updates the Garmin calendar." : "Save as a draft and publish when ready.")
    : proposedChanges.length ? (preview.willPublish ? "Changed workouts will be sent to Intervals.icu." : "Changes will be saved in Run Fatboy Run.")
    : "Your workouts already fit this recommendation.";
  byId("marathon-proposal-reason").textContent = `${preview.reason || ""} ${sync}`.trim();
  const practice = byId("marathon-proposal-practice");
  practice.hidden = !preview.practice && !preview.goal;
  if (preview.practice) {
    const block = preview.practice;
    practice.textContent = block.metres ? `Marathon practice ${practiceLabel(block)}. ${block.reason}` : block.reason;
  } else if (preview.goal) {
    practice.textContent = `Goal ${duration(preview.goal.seconds)} · ${pace(preview.goal.pace)}/km`;
  }
  const easy = preview.easyPace;
  byId("marathon-proposal-easy").hidden = !easy;
  if (easy) {
    const changed = easy.current.some((value, index) => value !== easy.range[index]);
    byId("marathon-easy-range").textContent = changed ? `${paceRange(easy.current)} → ${paceRange(easy.range)}` : paceRange(easy.range);
    byId("marathon-easy-reason").textContent = easy.reason;
    const evidence = byId("marathon-easy-evidence");
    evidence.replaceChildren();
    for (const run of easy.evidence) {
      appendText(evidence, "li", `${dateFormat.format(toDate(run.date))} · ${pace(run.pace)}/km · ${effortText(run, easyEffortLabels)}`);
    }
  }
  const quality = preview.quality;
  byId("marathon-proposal-quality").hidden = !quality;
  if (quality) {
    const family = quality.family === "tempo" ? "Tempo" : "Faster intervals";
    byId("marathon-quality-heading").textContent = `${family} · ${quality.ready}/${quality.required} successful sessions`;
    byId("marathon-quality-reason").textContent = quality.reason;
    const evidence = byId("marathon-quality-evidence");
    evidence.replaceChildren();
    for (const session of quality.evidence) {
      const row = appendText(evidence, "li", "");
      appendText(row, "strong", dateFormat.format(toDate(session.date)));
      const rating = effortText(session, tempoEffortLabels);
      const effort = rating ? ` · ${rating}` : "";
      const spread = session.paceSpread === null ? "" : ` · ${session.paceSpread} sec/km spread`;
      appendText(row, "span", `${session.completed}/${session.reps} complete · ${session.nearTarget} near target${effort}${spread}`);
    }
  }
  byId("marathon-proposal-roadmap").hidden = !outlook && !preview.weeks;
  if (outlook) showForecastWeeks(byId("marathon-proposal-weeks"), outlook.weeks);
  else if (preview.weeks) showTrainingWeeks(byId("marathon-proposal-weeks"), preview.weeks, false);
  const weekChanges = preview.weekChanges || [];
  byId("marathon-proposal-week-changes").hidden = !weekChanges.length;
  const totals = byId("marathon-proposal-week-totals");
  totals.replaceChildren();
  for (const week of weekChanges) {
    const row = appendText(totals, "li", "");
    appendText(row, "strong", weekLabel(week.start));
    appendText(row, "span", `${kilometres(week.beforeMetres)} → ${kilometres(week.metres)} training`);
    if (week.beforeLongMetres || week.longMetres) {
      appendText(row, "span", `${kilometres(week.beforeLongMetres)} → ${kilometres(week.longMetres)} long run`);
    }
  }
  byId("marathon-proposal-adjustments").hidden = !proposedChanges.length;
  byId("marathon-proposal-count").textContent = `${proposedChanges.length} ${proposedChanges.length === 1 ? "changed workout" : "changed workouts"}`;
  const list = byId("marathon-proposal-workouts");
  list.replaceChildren();
  for (const item of proposedChanges) {
    const row = appendText(list, "li", "");
    appendText(row, "strong", dateFormat.format(toDate(item.date)));
    const repDisplay = (steps) => steps?.length ? ` (${steps.length} × ${steps[0].metres} m at ${paceRange(steps[0].pace)})` : "";
    const before = item.beforePractice ? ` (includes ${practiceLabel(item.beforePractice)})`
      : item.beforeEasyPace ? ` (${paceRange(item.beforeEasyPace)} suggested)` : repDisplay(item.beforeWork);
    const after = item.practice ? ` (includes ${practiceLabel(item.practice)})`
      : item.easyPace ? ` (${paceRange(item.easyPace)} suggested)` : repDisplay(item.work);
    appendText(row, "span", `${item.beforeKind} ${kilometres(item.beforeMetres)}${before} → ${item.kind} ${kilometres(item.metres)}${after}`);
    if (item.beforeSteps && item.steps) {
      const details = appendText(row, "details", "", "conditional-work");
      appendText(details, "summary", "Workout steps");
      for (const [title, steps] of [["Current", item.beforeSteps], ["Proposed", item.steps]]) {
        appendText(details, "strong", title);
        const list = appendText(details, "ol", "");
        for (const step of steps) appendText(list, "li", workoutStepText(step));
      }
    }
  }
  byId("marathon-apply").querySelector("button").textContent = {new: "Save race plan", upgrade: "Apply workout refresh", weekly: action,
    adjust: "Apply workout change", goal: "Adopt working goal"}[preview.mode];
}

function openMarathonDialog(mode) {
  marathonMode = mode;
  byId("marathon-dialog-error").textContent = "";
  byId("marathon-dialog").showModal();
  byId("marathon-proposal-roadmap").open = mode === "new";
  byId("marathon-proposal-week-changes").open = mode === "upgrade";
  byId("marathon-proposal-adjustments").open = mode !== "new";
  renderMarathonDialog();
}

function render() {
  const plan = state.plan;
  const cleanup = byId("cleanup-form");
  cleanup.hidden = !state.cleanupPending;
  cleanup.querySelector("button").disabled = !state.connected || busy;
  if (state.cleanupPending) {
    const noun = state.cleanupPending === 1 ? "workout" : "workouts";
    byId("cleanup-status").textContent = `${state.cleanupPending} old ${noun} to remove from Intervals.icu.`
      + (state.connected ? "" : " Set the Intervals.icu key on the server to finish cleanup.");
  }
  byId("setup").hidden = Boolean(plan) && !setupOpen;
  byId("setup-back").hidden = !plan || !setupOpen;
  byId("calendar").hidden = !plan || setupOpen;
  const marathonSetup = byId("plan-form").elements.event.value === "marathon";
  byId("marathon-setup").hidden = !marathonSetup;
  byId("generate-plan").textContent = "Preview race plan";
  if (marathonSetup) renderGarminBaseline("setup");
  renderMarathonDialog();
  if (!plan || setupOpen) return;
  renderTab();

  byId("race-title").textContent = plan.name;
  byId("race-meta").textContent = `${distances[plan.event]} · ${fullDate.format(toDate(plan.date))}`;
  const forecast = state.raceOutlook;
  byId("race-goal").textContent = forecast?.workingSeconds ? `Working goal ${duration(forecast.workingSeconds)}` : "";
  byId("race-goal").hidden = !forecast?.workingSeconds;
  const updates = plan.workouts.some((item) => item.skipped ? item.attempted
    : item.date >= state.today && !state.matches[item.id] && state.pendingWorkouts.includes(item.id));
  const publish = byId("publish-form");
  publish.hidden = plan.published && !updates && !state.cleanupPending;
  byId("publish-status").textContent = !state.connected ? "Intervals.icu key required on the server."
    : state.cleanupPending ? "Publishing replaces pending workouts from the previous plan."
    : plan.published ? "Send pending changes to Intervals.icu." : "Send your future sessions to Intervals.icu.";
  const publishButton = publish.querySelector("button");
  publishButton.textContent = plan.published || plan.workouts.some((item) => item.attempted) ? "Retry Garmin update" : "Publish plan";
  publishButton.disabled = !state.connected || busy;

  renderToday(plan);
  renderInsight();
  renderWeek(plan);
  renderMarathon(plan);
  renderGarmin();
}

function showWorkout(workout) {
  editingId = workout.id;
  editingWorkout = workout;
  byId("workout-title").textContent = workoutName(workout);
  byId("workout-date").textContent = `${fullDate.format(toDate(workout.date))} · ${kilometres(workout.metres)}`;
  const raceGoal = byId("workout-goal-pace");
  raceGoal.hidden = workout.kind !== "Race day" || !state.raceOutlook?.workingPace;
  if (!raceGoal.hidden) raceGoal.textContent = workoutSummary(workout);
  const easy = byId("workout-easy-pace");
  easy.hidden = !workout.easyPace;
  if (!easy.hidden) easy.textContent = workoutSummary(workout);
  const steps = byId("steps");
  steps.replaceChildren();
  for (const step of workout.steps) appendText(steps, "li", workoutStepText(step));
  const form = byId("edit-form");
  const matched = state.matches[workout.id];
  reviewActivityId = matched;
  const run = state.activities.find((item) => item.id === matched);
  const canEdit = canAdjustWorkout(workout);
  byId("schedule-actions").hidden = !canEdit;
  byId("skip-button").textContent = workout.skipped ? "Restore workout" : "Skip workout";
  form.hidden = true;
  form.elements.date.min = state.today;
  form.elements.date.max = shiftDate(state.plan.date, -1);
  form.elements.date.value = workout.date;
  resetSchedulePreview();
  byId("move-options").replaceChildren();
  byId("workout-sync").hidden = workout.date < state.today || Boolean(run);
  byId("workout-sync").textContent = syncDetail(workout);
  const canLink = !workout.skipped && workout.date <= state.today && state.activities.length;
  byId("workout-activity").hidden = !canLink;
  byId("link-form").hidden = !canLink;
  byId("link-error").textContent = "";
  byId("activity-detail").textContent = run
    ? `${run.name} · ${dateFormat.format(toDate(run.date))} · ${runDetails(run)} · Garmin Connect`
    : "No run matched to this workout.";
  const review = state.reviews[workout.id];
  byId("workout-steps").open = !review;
  byId("effort-status").textContent = "";
  renderReview(review, workout.kind);
  renderEasyExclusion();
  const linked = new Set(Object.values(state.matches));
  chooseRuns(byId("activity-choice"), state.activities.filter((item) => item.id === matched || !linked.has(item.id)), "No match", matched || "");
  byId("workout-dialog").showModal();
}

function submit(form, task, handleError = (error) => announce(error.message, true)) {
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (busy) return;
    busy = true;
    const button = event.submitter || form.querySelector("button[type=submit], button");
    button.disabled = true;
    announce("");
    try {
      await task(event);
    } catch (error) {
      handleError(error);
    } finally {
      busy = false;
      button.disabled = false;
      render();
    }
  });
}

const choiceList = byId("running-days");
const longDay = byId("long-day");
for (const [index, name] of days.entries()) {
  const label = document.createElement("label");
  const check = document.createElement("input");
  check.type = "checkbox";
  check.name = "days";
  check.value = index;
  check.checked = [1, 3, 6].includes(index);
  label.append(check, name);
  choiceList.append(label);
}
function showLongDayChoices() {
  const previous = longDay.value || "6";
  longDay.replaceChildren(...Array.from(choiceList.querySelectorAll("input:checked"), (check) => new Option(days[check.value], check.value)));
  if (Array.from(longDay.options).some((option) => option.value === previous)) longDay.value = previous;
}
choiceList.addEventListener("change", showLongDayChoices);
showLongDayChoices();

const planForm = byId("plan-form");
planForm.elements.event.addEventListener("change", render);
submit(planForm, async () => {
  const values = new FormData(planForm);
  const data = Object.fromEntries(values);
  for (const key of ["weekly", "longest", "recentKm", "longDay"]) {
    data[key] = data[key] === "" || data[key] === undefined ? null : Number(data[key]);
  }
  data.goal = durationInput(data.goal);
  data.recentMinutes = durationInput(data.recentMinutes);
  data.days = values.getAll("days").map(Number);
  data.useGarmin = garminFilledForms.has(planForm);
  if (state.plan) data.replaceId = state.plan.id;
  marathonRequest = {path: "plan", data};
  marathonPreview = (await api("plan", {...data, action: "preview"})).marathonPreview;
  openMarathonDialog("new");
});

const upgradeForm = byId("upgrade-form");
byId("setup-use-garmin").onclick = () => fillGarminBaseline(planForm);
byId("upgrade-use-garmin").onclick = () => fillGarminBaseline(upgradeForm);
byId("marathon-upgrade").onclick = () => {
  byId("manage-plan").open = false;
  upgradeForm.reset();
  garminFilledForms.delete(upgradeForm);
  if (state.marathonSummary?.baseline) {
    upgradeForm.elements.weekly.value = state.marathonSummary.baseline.weekly;
    upgradeForm.elements.longest.value = state.marathonSummary.baseline.longest;
  }
  marathonPreview = null;
  openMarathonDialog("upgrade");
};
const marathonError = (error) => { byId("marathon-dialog-error").textContent = error.message; };
submit(upgradeForm, async () => {
  const {weekly, longest} = upgradeForm.elements;
  const data = {planId: state.plan.id, mode: "upgrade", weekly: Number(weekly.value),
    longest: Number(longest.value), useGarmin: garminFilledForms.has(upgradeForm)};
  marathonRequest = {path: "marathon", data};
  byId("marathon-dialog-error").textContent = "";
  marathonPreview = (await api("marathon", {...data, action: "preview"})).marathonPreview;
}, marathonError);

const weeklyForm = byId("weekly-review-form");
submit(weeklyForm, async () => {
  const data = {planId: state.plan.id, mode: "weekly", recovery: weeklyForm.elements.recovery.value,
    missedReason: weeklyForm.elements.missedReason.value || null};
  marathonRequest = {path: "marathon", data};
  marathonPreview = (await api("marathon", {...data, action: "preview"})).marathonPreview;
  openMarathonDialog("weekly");
});

async function updateEasyPace(values) {
  return api("marathon", {mode: "easyPace", planId: state.plan.id, ...values});
}

function easyPaceFeedback(message, error = false) {
  const status = byId("easy-pace-feedback");
  status.textContent = message;
  status.classList.toggle("error", error);
}

for (const form of [byId("easy-pace-start"), byId("easy-pace-suggestion")]) {
  submit(form, async () => {
    await updateEasyPace({action: "start", pace: form.elements.pace?.value});
    easyPaceFeedback("Starting pace saved.");
  }, (error) => easyPaceFeedback(error.message, true));
}

const easyHistory = byId("easy-pace-history");
submit(easyHistory, async (event) => {
  const mark = event.submitter?.value || "confirmed";
  await updateEasyPace({action: "mark", activityId: easyHistory.elements.activityId.value, mark});
  easyPaceFeedback(mark === "confirmed" ? "Easy run confirmed." : "Run excluded from the easy-pace trend.");
}, (error) => easyPaceFeedback(error.message, true));

submit(byId("easy-pace-exclusion"), async () => {
  const excluded = state.easyPace.candidates[reviewActivityId] === "excluded";
  await updateEasyPace({action: "mark", activityId: reviewActivityId, mark: excluded ? null : "excluded"});
  renderEasyExclusion();
}, (error) => { byId("effort-status").textContent = error.message; });

const goalBenchmarkForm = byId("goal-benchmark-form");
goalBenchmarkForm.elements.source.addEventListener("change", renderMarathonGoal);
goalBenchmarkForm.elements.activityId.addEventListener("change", () => {
  goalBenchmarkForm.elements.continuous.checked = false;
});
submit(goalBenchmarkForm, async () => {
  const fields = goalBenchmarkForm.elements;
  const values = fields.source.value === "garmin"
    ? {activityId: fields.activityId.value, continuous: fields.continuous.checked}
    : {distance: fields.distance.value, date: fields.date.value, minutes: durationInput(fields.minutes.value)};
  const status = byId("goal-benchmark-status");
  status.textContent = "";
  status.classList.remove("error");
  if (!byId("forecast-weekly-input").hidden && fields.weekly.value) values.weekly = Number(fields.weekly.value);
  await api("race-plan", {planId: state.plan.id, mode: "benchmark", action: "save", ...values});
  status.textContent = "Benchmark saved. Preview a workout refresh to use it in your schedule.";
}, (error) => {
  const status = byId("goal-benchmark-status");
  status.textContent = error.message;
  status.classList.add("error");
});

async function previewRaceChange(mode, dialogMode = mode) {
  if (busy) return;
  const data = {planId: state.plan.id, mode};
  busy = true;
  try {
    const result = await api("race-plan", {...data, action: "preview"});
    marathonRequest = {path: "race-plan", data};
    marathonPreview = result.marathonPreview;
    byId("manage-plan").open = false;
    openMarathonDialog(dialogMode);
  } catch (error) {
    announce(error.message, true);
  } finally {
    busy = false;
    render();
  }
}

byId("race-upgrade").onclick = () => previewRaceChange("upgrade", "refresh");
byId("race-adjustment-preview").onclick = () => previewRaceChange("adjust");
byId("race-target-adopt").onclick = () => previewRaceChange("goal");
byId("race-target-keep").onclick = async () => {
  if (busy) return;
  busy = true;
  try {
    await api("race-plan", {mode: "ack", action: "save", planId: state.plan.id, key: state.raceOutlook.alert.key});
  } catch (error) {
    announce(error.message, true);
  } finally {
    busy = false;
    render();
  }
};

submit(byId("marathon-apply"), async () => {
  const {path, data} = marathonRequest;
  const mode = marathonPreview.mode;
  try {
    await api(path, {...data, action: "apply", token: marathonPreview.token});
  } catch (error) {
    if (error.status !== 502) throw error;
    byId("marathon-dialog").close();
    if (mode === "weekly") weeklyForm.reset();
    announce(error.message, true);
    return;
  }
  byId("marathon-dialog").close();
  if (mode === "weekly") weeklyForm.reset();
  if (mode === "new") {
    setupOpen = false;
    weekStart = null;
    suggestion = null;
    history.replaceState(null, "", "#today");
    requestAnimationFrame(() => focusHeading(byId("today-heading")));
  }
  announce({new: "Race plan saved.", upgrade: "Upcoming workouts refreshed.",
    weekly: marathonPreview.changes?.length ? "Next week updated." : "Weekly check-in saved.",
    adjust: "Workout adjustment applied.", goal: "Working race goal updated."}[mode]);
}, marathonError);

byId("marathon-back").onclick = () => {
  if (marathonMode === "upgrade") {
    marathonPreview = null;
    byId("marathon-dialog-error").textContent = "";
    renderMarathonDialog();
    upgradeForm.elements.weekly.focus();
  } else {
    byId("marathon-dialog").close();
  }
};

submit(byId("publish-form"), async () => {
  await api("publish", {planId: state.plan.id});
  announce("Plan published to Intervals.icu. Check Garmin Connect after its next sync.");
});

submit(byId("cancel-form"), async () => {
  if (!window.confirm("Cancel this plan and remove its upcoming calendar workouts? Your recorded runs will stay in Garmin Connect.")) return;
  try {
    await api("plan/cancel", {planId: state.plan.id});
    announce("Plan cancelled. You can create a new plan.");
  } finally {
    if (!state.plan) {
      setupOpen = false;
      weekStart = null;
      suggestion = null;
      history.replaceState(null, "", "#today");
      requestAnimationFrame(() => focusHeading(byId("setup-heading")));
    }
  }
});

submit(byId("cleanup-form"), async () => {
  await api("calendar/cleanup", {});
  announce("Old workouts removed from Intervals.icu.");
});

const editForm = byId("edit-form");
const editError = (error) => { byId("edit-error").textContent = error.message; };

function resetSchedulePreview() {
  schedulePreview = null;
  byId("edit-error").textContent = "";
  byId("schedule-preview").hidden = true;
}

async function previewSchedule(date, skipped) {
  resetSchedulePreview();
  const result = await api("edit", {planId: state.plan.id, id: editingId, action: "preview", date, skipped});
  schedulePreview = result.schedule;
  const verb = skipped ? "Skip" : editingWorkout.skipped && date === editingWorkout.date ? "Restore" : "Move";
  byId("schedule-heading").textContent = `${verb} ${editingWorkout.kind.toLowerCase()}`;
  const weeks = byId("schedule-weeks");
  weeks.replaceChildren();
  for (const week of schedulePreview.weeks) {
    const end = shiftDate(week.start, 6);
    const total = week.sessions.filter((item) => !item.skipped).reduce((sum, item) => sum + item.metres, 0);
    appendText(weeks, "p", `${dateFormat.format(toDate(week.start))} – ${dateFormat.format(toDate(end))} · ${kilometres(total)} planned`);
    const days = appendText(weeks, "ol", "", "preview-days");
    for (let offset = 0; offset < 7; offset += 1) {
      const day = shiftDate(week.start, offset);
      const sessions = week.sessions.filter((item) => item.date === day);
      const active = sessions.filter((item) => !item.skipped || item.id === editingId);
      const names = active.map((item) => item.skipped ? `${item.kind} skipped` : `${item.kind} · ${kilometres(item.metres)}`);
      const marker = day === date || day === schedulePreview.fromDate;
      appendText(days, "li", `${dateFormat.format(toDate(day))} · ${names.join("; ") || "Rest day"}`, marker ? "preview-changed" : "");
    }
  }
  byId("schedule-apply").textContent = `Confirm ${verb.toLowerCase()}`;
  byId("schedule-preview").hidden = false;
  byId("schedule-heading").scrollIntoView({block: "nearest"});
}

submit(byId("move-options-form"), async () => {
  resetSchedulePreview();
  editForm.hidden = false;
  const result = await api("edit", {planId: state.plan.id, id: editingId, action: "options"});
  const options = byId("move-options");
  options.replaceChildren();
  if (!result.schedule.dates.length) appendText(options, "p", "Choose another date to check availability.", "hint");
  for (const date of result.schedule.dates.slice(0, 5)) {
    const button = appendText(options, "button", dateFormat.format(toDate(date)), "quiet");
    button.type = "button";
    button.onclick = () => {
      if (busy) return;
      editForm.elements.date.value = date;
      editForm.requestSubmit();
    };
  }
}, editError);

submit(editForm, async () => {
  await previewSchedule(editForm.elements.date.value, false);
}, editError);

submit(byId("skip-form"), async () => {
  editForm.hidden = true;
  await previewSchedule(editingWorkout.date, !editingWorkout.skipped);
}, editError);

submit(byId("schedule-confirm"), async () => {
  if (!schedulePreview) return;
  byId("edit-error").textContent = "";
  const {date, skip, token} = schedulePreview;
  try {
    await api("edit", {planId: state.plan.id, id: editingId, action: "apply", date, skipped: skip, token});
    weekStart = monday(date);
    byId("workout-dialog").close();
    announce("Schedule updated.");
  } catch (error) {
    const workout = state.plan?.workouts.find((item) => item.id === editingId);
    if (workout && workout.date === date && workout.skipped === skip && error.message.startsWith("Schedule saved.")) {
      weekStart = monday(date);
      byId("workout-dialog").close();
      announce(error.message, true);
    } else {
      resetSchedulePreview();
      editError(error);
    }
  }
});

editForm.elements.date.addEventListener("change", resetSchedulePreview);
byId("schedule-discard").addEventListener("click", resetSchedulePreview);

const weekAdjustForm = byId("adjust-week-form");

function resetWeekAdjustmentPreview() {
  weekAdjustmentPreview = null;
  byId("adjust-week-preview").hidden = true;
  byId("adjust-week-error").textContent = "";
}

function weekUnavailableDates() {
  return Array.from(byId("adjust-week-unavailable").querySelectorAll("input:checked"), (input) => input.value);
}

function renderWeekAdjustmentPreview(preview) {
  weekAdjustmentPreview = preview;
  byId("adjust-week-distance").textContent = `${kilometres(preview.before.metres)} → ${kilometres(preview.after.metres)} planned`;
  const list = byId("adjust-week-changes");
  list.replaceChildren();
  for (const change of preview.changes) {
    const original = preview.before.sessions.find((item) => item.id === change.id);
    const from = dateFormat.format(toDate(original.date));
    const to = dateFormat.format(toDate(change.date));
    const description = change.skipped ? `Skip ${from}` : original.skipped ? `Restore on ${to}` : `${from} → ${to}`;
    appendText(list, "li", `${original.name} · ${description}`, "preview-changed");
  }
  if (!preview.changes.length) appendText(list, "li", "No changes to save.", "hint");
  byId("adjust-week-save").disabled = !preview.changes.length;
  byId("adjust-week-preview").hidden = false;
  byId("adjust-week-preview-heading").scrollIntoView({block: "nearest"});
}

byId("adjust-week").addEventListener("click", () => {
  const plan = state.plan;
  const weekDates = days.map((_, index) => shiftDate(weekStart, index));
  const sessions = plan.workouts.filter((item) => weekDates.includes(item.date));
  const workouts = sessions.filter(canAdjustWorkout);
  const fixedDates = new Set(sessions.filter((item) => !item.skipped && !canAdjustWorkout(item)).map((item) => item.date));
  const dates = weekDates.filter((date) => date >= state.today && date < plan.date && !fixedDates.has(date));
  const unavailable = byId("adjust-week-unavailable");
  const editor = byId("adjust-week-workouts");
  unavailable.replaceChildren();
  editor.replaceChildren();
  byId("adjust-week-dates").textContent = weekLabel(weekStart);
  for (const date of dates) {
    const label = appendText(unavailable, "label", "");
    const input = appendText(label, "input", "");
    input.type = "checkbox";
    input.value = date;
    appendText(label, "span", dateFormat.format(toDate(date)));
  }
  const selections = new Map();
  for (const item of sessions) {
    const title = `${workoutName(item)} · ${dateFormat.format(toDate(item.date))}`;
    if (!workouts.includes(item)) {
      appendText(editor, "p", title, "hint");
      continue;
    }
    const label = appendText(editor, "label", title);
    const select = appendText(label, "select", "");
    select.add(new Option("Skip workout", "skip"));
    for (const date of dates) select.add(new Option(dateFormat.format(toDate(date)), date));
    select.value = item.skipped ? "skip" : item.date;
    selections.set(item.id, select);
  }
  weekAdjustment = {planId: plan.id, start: weekStart, workouts, selections};
  resetWeekAdjustmentPreview();
  byId("adjust-week-dialog").showModal();
});

weekAdjustForm.addEventListener("change", resetWeekAdjustmentPreview);

const weekAdjustmentError = (error) => {
  resetWeekAdjustmentPreview();
  byId("adjust-week-error").textContent = error.message;
};

submit(weekAdjustForm, async (event) => {
  resetWeekAdjustmentPreview();
  const {planId, start, workouts, selections} = weekAdjustment;
  const unavailableDates = weekUnavailableDates();
  const action = event.submitter?.value || "preview";
  const request = {planId, weekStart: start, unavailableDates, action};
  if (action === "preview") {
    request.changes = [];
    for (const item of workouts) {
      const chosen = selections.get(item.id).value;
      const skipped = chosen === "skip";
      const date = skipped ? item.date : chosen;
      if (date !== item.date || skipped !== item.skipped) request.changes.push({id: item.id, date, skipped});
    }
  }
  const {weekPreview} = await api("schedule/week", request);
  if (action === "propose") {
    const proposed = new Map(weekPreview.changes.map((item) => [item.id, item]));
    for (const item of workouts) {
      const choice = proposed.get(item.id) || item;
      selections.get(item.id).value = choice.skipped ? "skip" : choice.date;
    }
  }
  renderWeekAdjustmentPreview(weekPreview);
}, weekAdjustmentError);

submit(byId("adjust-week-confirm"), async () => {
  if (!weekAdjustmentPreview) return;
  const {planId, start} = weekAdjustment;
  const {changes, token} = weekAdjustmentPreview;
  const result = await api("schedule/week", {action: "apply", planId, weekStart: start,
    unavailableDates: weekUnavailableDates(), changes, token});
  byId("adjust-week-dialog").close();
  const pending = result.pendingWeekChanges.filter((operation) => changes.some((item) => item.id === operation.id));
  announce(pending.length ? "Week saved. Some calendar changes are pending." : "Week saved.", Boolean(pending.length));
}, weekAdjustmentError);

submit(byId("insight-form"), async (event) => {
  if (state.paceInsight?.status !== "suggestion") return;
  const action = event.submitter?.value || "accept_insight";
  await api("pace", {planId: state.plan.id, action, insightId: state.paceInsight.id});
  announce(action === "dismiss_insight" ? "Pace insight dismissed." : "Future tempo targets updated.");
});

submit(byId("link-form"), async () => {
  await api("activities/link", {planId: state.plan.id, id: editingId, activityId: byId("activity-choice").value || null});
  byId("workout-dialog").close();
  if (state.garminConfigured) {
    try {
      await api("activities/sync", {automatic: true});
      syncError = "";
    } catch (error) {
      syncError = error.message;
    }
  }
}, (error) => { byId("link-error").textContent = error.message; });

submit(byId("effort-form"), async () => {
  const effort = byId("run-effort").value || null;
  await api("activities/effort", {planId: state.plan.id, id: editingId, activityId: reviewActivityId, effort});
  renderReview(state.reviews[editingId], editingWorkout.kind);
  byId("effort-status").textContent = effort ? "Effort saved." : "Effort cleared.";
}, (error) => { byId("effort-status").textContent = error.message; });

submit(byId("pace-form"), async () => {
  suggestion = null;
  const source = byId("pace-source").value;
  let benchmark;
  if (source === "target") benchmark = {manualFast: byId("tempo-fast").value, manualSlow: byId("tempo-slow").value};
  else if (source === "manual") benchmark = {benchmarkKm: Number(byId("benchmark-km").value), benchmarkMinutes: durationInput(byId("benchmark-minutes").value)};
  else benchmark = {activityId: byId("pace-activity").value, continuous: byId("pace-continuous").checked};
  const result = await api("pace", {planId: state.plan.id, ...benchmark, action: "preview"});
  suggestion = result.suggestion;
});

submit(byId("pace-accept"), async () => {
  await api("pace", {...suggestion, planId: state.plan.id, action: "accept"});
  suggestion = null;
  announce("Future tempo targets updated.");
}, (error) => {
  suggestion = null;
  announce(error.message, true);
});

byId("pace-activity").addEventListener("change", () => { byId("pace-continuous").checked = false; });
for (const id of ["pace-source", "pace-activity", "pace-continuous", "benchmark-km", "benchmark-minutes", "tempo-fast", "tempo-slow"]) {
  byId(id).addEventListener(byId(id).type === "checkbox" || byId(id).tagName === "SELECT" ? "change" : "input", () => {
    suggestion = null;
    renderGarmin();
  });
}

async function syncGarmin(automatic, button = byId("garmin-sync")) {
  if (!state?.garminConfigured || busy) return;
  busy = true;
  button.disabled = true;
  button.textContent = "Syncing…";
  try {
    await api("activities/sync", {automatic});
    syncError = "";
  } catch (error) {
    syncError = error.message;
  } finally {
    busy = false;
    button.disabled = false;
    button.textContent = "Sync Garmin";
    render();
  }
}

byId("garmin-sync").addEventListener("click", () => syncGarmin(false));
for (const id of ["setup-sync-garmin", "upgrade-sync-garmin", "weekly-review-sync"]) {
  byId(id).addEventListener("click", (event) => syncGarmin(false, event.currentTarget));
}
for (const link of trainingTabs) {
  link.addEventListener("click", (event) => {
    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    openTab(link.hash);
  });
}
window.addEventListener("hashchange", () => {
  if (state?.plan && !setupOpen) openTab(location.hash);
});
byId("setup-toggle").addEventListener("click", () => {
  byId("manage-plan").open = false;
  setupOpen = true;
  render();
  focusHeading(byId("setup-heading"));
});
byId("setup-back").addEventListener("click", () => {
  setupOpen = false;
  render();
  focusHeading(renderTab());
});
byId("previous").addEventListener("click", () => { weekStart = shiftDate(weekStart, -7); render(); });
byId("next").addEventListener("click", () => { weekStart = shiftDate(weekStart, 7); render(); });
byId("this-week").addEventListener("click", () => { weekStart = monday(state.today); render(); });
byId("weekly-review-schedule").addEventListener("click", () => {
  weekStart = monday(state.today);
  renderWeek(state.plan);
  openTab("#schedule");
});
async function refreshState() {
  if (!state?.plan || document.hidden || busy || setupOpen || document.querySelector("dialog[open]")) return;
  busy = true;
  try {
    await api("state");
  } catch {
    // The next refresh or a manual sync can recover from a temporary connection loss.
    return;
  } finally {
    busy = false;
  }
  render();
}

document.addEventListener("visibilitychange", () => {
  if (document.visibilityState !== "visible") return;
  if (state?.garminConfigured) syncGarmin(true);
  else refreshState();
});
window.setInterval(refreshState, 60_000);

api("state").then(() => {
  planForm.elements.date.min = state.today;
  planForm.elements.recentDate.min = shiftDate(state.today, -84);
  planForm.elements.recentDate.max = state.today;
  render();
  return syncGarmin(true);
}).catch((error) => announce(error.message, true));
