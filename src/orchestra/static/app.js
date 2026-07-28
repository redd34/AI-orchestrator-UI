/* agent-orchestra web UI.
 *
 * Governing rule (TUI spec §7): render what the run reports. The invocation tree is
 * whatever /api/runs/{id} returns; pause actions are whatever the interrupt payload's
 * `options` array names; the artifact tab shows whatever artifacts the run recorded for
 * that stage and iteration. No role list, no gate list, no pipeline shape lives here —
 * the builder's vocabulary comes from /api/vocabulary, which reads it off `schemas.py`,
 * because a second copy of the vendor list in this file is a copy that goes stale the
 * moment a vendor is added.
 *
 * Everything user-supplied reaches the DOM through textContent, never innerHTML: a goal
 * containing "<" is ordinary, and an agent's stdout is entirely untrusted text.
 */
"use strict";

const state = {
  runId: null,
  selected: null,   // {itemId, inv, artifacts}
  tab: "output",
  tail: null,       // active EventSource
  busy: false,      // a run poll is in flight; do not stack another
  runsBusy: false,  // ditto for the sidebar poll
  detail: null,     // last /api/runs/{id} payload, re-rendered as-is on a 304
  detailEtag: null,
  // A resume takes a second or two to write run.pid, and until it does the run still
  // reports itself idle. Without this window the gate buttons come back enabled on the
  // very next poll and a second pass can be launched into the same worktree.
  resumeGuardUntil: 0,
  vocab: null,      // /api/vocabulary: vendors, efforts, sandboxes, roles, templates
  stages: [],       // the pipeline being built, the builder's single source of truth
  validateTimer: null,
  // A tail arrives in arbitrary chunks, so the last one is usually half a line. Holding
  // it back is what stops a JSON event being parsed as two broken halves.
  streamTail: "",
};

const $ = (sel) => document.querySelector(sel);

const runPath = (suffix = "") => `/api/runs/${encodeURIComponent(state.runId)}${suffix}`;

const api = async (path, opts) => {
  const res = await fetch(path, opts);
  if (!res.ok) {
    const body = await res.text();
    let detail = body;
    try { detail = String(JSON.parse(body).detail ?? body); } catch { /* not json */ }
    throw new Error(`${res.status} ${detail}`);
  }
  return res.headers.get("content-type")?.includes("json") ? res.json() : res.text();
};

/** A <span class="cls">text</span>, built the safe way. */
function el(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

/* ---- runs sidebar ------------------------------------------------------ */

async function refreshRuns() {
  if (state.runsBusy) return;  // a slow response must not stack the next poll behind it
  state.runsBusy = true;
  let runs;
  try {
    runs = await api("/api/runs").catch(() => null);
  } finally {
    state.runsBusy = false;
  }
  if (!runs) return;
  const list = $("#run-list");
  list.replaceChildren(...runs.map((run) => {
    const li = el("li", run.run_id === state.runId ? "selected" : "");
    li.dataset.runId = run.run_id;
    const dot = el("span", "dot", run.alive ? "●" : run.status === "paused" ? "⏸" : "·");
    dot.classList.add(run.alive ? "alive" : run.status === "paused" ? "paused" : "idle");
    li.append(dot, el("span", null, run.run_id), document.createElement("br"));
    li.append(el("small", null,
      `${run.status ?? "-"} — ${(run.goal ?? run.target_repo ?? "").slice(0, 40)}`));
    // Parallelism here is across runs, so the sidebar is the only place the concurrency
    // model is visible at all.
    for (const inv of run.running ?? []) {
      li.append(document.createElement("br"));
      li.append(el("small", "running-now",
        `▸ ${inv.item_id} ${inv.stage ?? inv.role} ${inv.vendor ?? ""} v${inv.iteration} ` +
        sinceStarted(inv.started_at)));
    }
    li.onclick = () => { selectRun(run.run_id); };
    return li;
  }));
}

function selectRun(runId) {
  state.runId = runId;
  state.selected = null;
  state.detail = null;
  state.detailEtag = null;
  $("#detail-header").textContent = "";
  $("#detail-body").textContent = "select an invocation";
  stopTail();
  for (const li of document.querySelectorAll("#run-list li")) {
    li.classList.toggle("selected", li.dataset.runId === runId);
  }
  refreshRun();
  refreshRuns();
}

/* ---- one run: items, invocations, pending gates ------------------------ */

const GLYPH = (inv) => inv.running ? ["●", "running"]
  : inv.exit_code === 0 ? ["✓", "ok"] : ["!", "bad"];

/** Compact h/m/s. Returns "" for anything unparseable rather than "NaN". */
function fmtDuration(ms) {
  if (!Number.isFinite(ms) || ms < 0) return "";
  const s = Math.floor(ms / 1000);
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m${String(s % 60).padStart(2, "0")}s`;
  return `${Math.floor(m / 60)}h${String(m % 60).padStart(2, "0")}m`;
}

function sinceStarted(startedAt) {
  const start = Date.parse(startedAt ?? "");
  return Number.isNaN(start) ? "" : fmtDuration(Date.now() - start);
}

/** Wall-clock cost of one invocation; elapsed-so-far while it is still running. */
function invDuration(inv) {
  const start = Date.parse(inv.started_at ?? "");
  if (Number.isNaN(start)) return "";
  const end = inv.finished_at ? Date.parse(inv.finished_at) : Date.now();
  return Number.isNaN(end) ? "" : fmtDuration(end - start);
}

/** The run detail, revalidated with its ETag: a 304 means "render what you had". */
async function fetchDetail() {
  const res = await fetch(runPath(), {
    headers: state.detailEtag ? { "if-none-match": state.detailEtag } : {},
  });
  if (res.status === 304) return state.detail;
  if (!res.ok) return null;
  state.detailEtag = res.headers.get("etag");
  return res.json();
}

async function refreshRun() {
  if (!state.runId || state.busy) return;
  state.busy = true;
  const runId = state.runId;
  try {
    const [detail, pending] = await Promise.all([
      fetchDetail().catch(() => null),
      api(runPath("/pending")).catch(() => ({ pending: [] })),
    ]);
    if (!detail || state.runId !== runId) return;  // the user moved on mid-flight
    state.detail = detail;
    renderRunHeader(detail);
    renderRunPipeline(detail);
    renderPending(pending.pending ?? [], detail.run.alive);
    renderItems(detail.items ?? []);
    followLive(detail);
  } finally {
    state.busy = false;
  }
}

/** Open whatever is running, so watching a run costs no clicks.
 *
 *  Only one agent runs per item at a time and items run sequentially, so "what is running"
 *  is a single invocation in practice; the newest wins if that ever stops being true.
 */
function followLive(detail) {
  if (!$("#follow-live").checked) return;
  const running = (detail.items ?? []).flatMap(
    (item) => (item.invocations ?? []).filter((inv) => inv.running).map((inv) => [item, inv]));
  if (!running.length) return;
  const [item, inv] = running[running.length - 1];
  const sel = state.selected;
  // Re-selecting would restart the tail from byte 0 and replay the whole session.
  if (sel && sel.itemId === item.item_id && invKey(sel.inv) === invKey(inv)) return;
  select(item, inv, rowFor(item.item_id, invKey(inv)));
}

const rowFor = (itemId, key) => document.querySelector(
  `#item-tree .inv[data-item="${CSS.escape(itemId)}"][data-inv="${CSS.escape(key)}"]`);

function renderRunHeader(detail) {
  $("#run-title").textContent =
    `${state.runId} — ${detail.run.status ?? ""}${detail.run.alive ? " (running)" : ""}`;
  const actions = $("#run-actions");
  actions.replaceChildren();
  // Permanent, not only while the item list is empty: a failed item's error message
  // lands in the run's own stdout, and that is exactly when items do exist.
  const link = el("a", null, "launch log");
  link.href = "#";
  link.onclick = (event) => {
    event.preventDefault();
    selectFile(detail.launch_log, "launch log");
  };
  const del = el("button", "danger", "delete run");
  del.onclick = () => deleteRun(detail);
  actions.append(link, del);
}

/* ---- the pipeline, as configured and as reached ------------------------ */

/** A one-line summary of what this run was told to do. */
function renderRunPipeline(detail) {
  const box = $("#run-pipeline");
  const stages = detail.run.pipeline ?? detail.items?.find((i) => i.pipeline)?.pipeline;
  if (!stages?.length) { box.replaceChildren(); return; }
  const line = el("div", "pipeline-line");
  line.append(el("span", "label", "pipeline"));
  line.append(el("code", null, stages.map(stageLabel).join("  →  ")));
  box.replaceChildren(line);
}

/** `code_review(codex)⇄` — the vendor and whether it sends work back. */
function stageLabel(stage) {
  return `${stage.id}(${stage.agent?.vendor ?? "?"})${stage.reviews ? "⇄" : ""}`;
}

/** One chip per stage: where this item is, where it has been, what is left. */
function stageStrip(item) {
  const strip = el("div", "strip");
  const reached = new Set((item.invocations ?? []).map((inv) => inv.stage ?? inv.role));
  for (const stage of item.pipeline ?? []) {
    const done = reached.has(stage.id);
    const here = item.stage === stage.id;
    const chip = el("span", `chip${done ? " done" : ""}${here ? " here" : ""}`, stage.id);
    // Everything about the stage that is not in its name, on hover — the instruction
    // especially, since it is the thing you set and then want to check you set.
    chip.title = [
      `role: ${stage.role}`,
      `agent: ${[stage.agent?.vendor, stage.agent?.model, stage.agent?.effort,
                 stage.agent?.sandbox].filter(Boolean).join(" ")}`,
      stage.reviews ? `reviews: ${stage.reviews}` : null,
      stage.gate ? `gate: ${stage.gate}` : null,
      stage.instruction ? `asked for: ${stage.instruction}` : null,
    ].filter(Boolean).join("\n");
    if (stage.reviews) chip.append(el("span", "mark", "⇄"));
    if (stage.gate) chip.append(el("span", "mark", "⏸"));
    strip.append(chip);
  }
  return strip;
}

async function deleteRun(detail) {
  const runId = state.runId;
  const branches = (detail.items ?? []).map((i) => i.branch).filter(Boolean);
  if (!confirm(
    `Delete run ${runId} completely?\n\n` +
    `This removes its git worktree(s)` +
    (branches.length ? ` and branch(es) ${branches.join(", ")}` : "") +
    `, everything under runs/${runId}/ (logs, prompts, artifacts), its registry rows ` +
    `and its checkpointer threads.\n\n` +
    `The run cannot be resumed or inspected afterwards. This cannot be undone.`)) return;
  try {
    await api(runPath(), { method: "DELETE" });
  } catch (err) {
    alert(`delete failed: ${err.message}`);
    return;
  }
  state.runId = null;
  state.selected = null;
  state.detail = null;
  state.detailEtag = null;
  stopTail();
  $("#run-title").textContent = "select a run";
  $("#run-actions").replaceChildren();
  $("#pending-box").replaceChildren();
  $("#item-tree").replaceChildren();
  $("#detail-header").textContent = "";
  $("#detail-body").textContent = "select an invocation";
  setTimeout(refreshRuns, 1200);  // the CLI needs a moment to finish tearing it down
}

async function resetItem(item) {
  if (!confirm(
    `Discard every uncommitted agent change for ${item.item_id}?\n\n` +
    (item.worktree_path ? `${item.worktree_path}\n\n` : "") +
    `The worktree is reset to the run's base ref: anything the agents wrote and did not ` +
    `commit is lost. The run, its logs and its artifacts are kept.\n\n` +
    `This cannot be undone.`)) return;
  await api(runPath("/reset"), {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ item: item.item_id }),
  }).catch((err) => alert(`reset failed: ${err.message}`));
  setTimeout(refreshRun, 1200);
}

function renderItems(items) {
  const tree = $("#item-tree");
  if (!items.length) {
    tree.replaceChildren(el("div", "empty", "no work items yet"));
    return;
  }
  tree.replaceChildren(...items.map((item) => {
    const div = el("div", "item");
    const head = el("div", "head", `${item.item_id} ${item.title ?? ""}`);
    // The stage, not the phase: "implementation" was the whole answer when there were two
    // phases and four roles, and stopped being one when the stage list became yours.
    const where = item.stage ? `at ${item.stage}` : (item.phase ?? "");
    head.append(el("span", "status", ` · ${item.status ?? ""} · ${where}`));
    // The branch is the one string a user who just approved the final gate wants to
    // paste into a terminal; the worktree path is on hover for the same reason.
    if (item.branch) {
      const branch = el("code", "branch", item.branch);
      if (item.worktree_path) branch.title = item.worktree_path;
      head.append(document.createTextNode(" "), branch);
    }
    const reset = el("button", "reset", "reset changes");
    reset.onclick = (event) => { event.stopPropagation(); resetItem(item); };
    head.append(reset);
    div.append(head);
    if (item.pipeline?.length) div.append(stageStrip(item));
    for (const inv of item.invocations ?? []) {
      div.append(invocationRow(item, inv));
    }
    return div;
  }));
}

/** Stage and iteration, which is what identifies an invocation once a pipeline may run
 *  the same role twice. */
const invKey = (inv) => `${inv.stage ?? inv.role}#${inv.iteration}`;

function invocationRow(item, inv) {
  const [glyph, cls] = GLYPH(inv);
  const sel = state.selected;
  const row = el("div", "inv" + (sel && sel.itemId === item.item_id &&
    invKey(sel.inv) === invKey(inv) ? " selected" : ""));
  // followLive re-finds this row across the two-second rebuild that replaced it.
  row.dataset.item = item.item_id;
  row.dataset.inv = invKey(inv);
  const name = el("span", null, `${inv.stage ?? inv.role} v${inv.iteration}`);
  // A stage id names the step; the role names the prompt behind it. They differ exactly
  // when you asked one prompt for two different things, which is worth being able to see.
  if (inv.stage && inv.role && inv.stage !== inv.role) name.title = `role: ${inv.role}`;
  row.append(
    el("span", `glyph ${cls}`, glyph),
    name,
    el("small", null, `${inv.vendor ?? ""} ${inv.model ?? ""}`),
  );
  const took = invDuration(inv);
  if (took) row.append(el("small", "took", took));
  if (inv.running) {
    const kill = el("button", "kill", "kill");
    kill.onclick = async (event) => {
      event.stopPropagation();
      if (!confirm(`Kill ${inv.role} v${inv.iteration}? You'll then choose retry/skip/abort.`)) return;
      kill.disabled = true;
      await api(runPath(`/items/${encodeURIComponent(item.item_id)}/kill`), { method: "POST" })
        .catch((err) => alert(`kill failed: ${err.message}`));
      setTimeout(refreshRun, 800);
    };
    row.append(kill);
  }
  row.onclick = () => {
    // Clicking one means "I want to look at this one". Leaving follow on would drag you
    // back to whatever is running on the next poll, two seconds later.
    $("#follow-live").checked = false;
    select(item, inv, row);
  };
  return row;
}

function renderPending(rows, alive) {
  const box = $("#pending-box");
  // A resume pass only commits its results when it *ends*, so every one of these rows
  // is stale for the whole minutes-long duration of a pass while still offering live
  // buttons. Disabling per click cannot work: this list is rebuilt every two seconds.
  const locked = Boolean(alive) || Date.now() < state.resumeGuardUntil;
  box.replaceChildren(...rows.map(({ item_id, interrupt }) => {
    const div = el("div", "pending");
    const who = item_id ?? "the item list";
    const at = interrupt.stage ? ` at ${interrupt.stage}` : "";
    const rounds = interrupt.iterations ? ` after ${interrupt.iterations} rounds` : "";
    const what = interrupt.kind === "killed"
      ? `${who}: ${interrupt.reason === "failed" ? "agent failed, nothing can absorb it" : "agent killed"}${at}`
      : interrupt.kind === "loop_exhausted" ? `${who}: loop still not converged${rounds}${at}`
      : `${who}: waiting at the ${interrupt.gate} gate${at}`;
    div.append(el("div", null, `⏸ ${what}`));
    if (interrupt.verdict?.rationale) {
      const line = el("div");
      line.append(el("small", null, interrupt.verdict.rationale));
      div.append(line);
    }
    for (const issue of interrupt.verdict?.blocking ?? []) {
      div.append(el("div", null, `  ✗ ${issue.what} [${issue.where ?? "-"}]`));
    }
    for (const item of interrupt.items ?? []) {
      div.append(el("div", null, `  · ${item.item_id}  ${item.title}`));
    }
    const actions = el("div", "actions");
    // `more` is the one decision that carries a number — how many further rounds this loop
    // gets — and the server's resume request already pairs the two. Left implicit, a loop
    // that needed one more round silently gets the default.
    const extra = document.createElement("input");
    extra.type = "number";
    extra.className = "extra";
    extra.min = "1";
    extra.value = "2";
    extra.title = "further rounds to grant this loop";
    // Options come from the payload: a gate, an exhausted loop and a killed agent all
    // offer different answers, and this file must not know which is which.
    for (const option of interrupt.options ?? ["approve", "abort"]) {
      if (option === "edit") continue;  // needs a new item list; only Studio can supply one
      const btn = el("button", null, option);
      btn.disabled = locked;
      btn.onclick = async () => {
        btn.disabled = true;
        state.resumeGuardUntil = Date.now() + 10000;
        const body = { decision: option };
        if (item_id) body.item = item_id;
        if (option === "more") body.extra = Math.max(1, Number(extra.value) || 2);
        await api(runPath("/resume"), {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify(body),
        }).catch((err) => {
          alert(`resume failed: ${err.message}`);
          state.resumeGuardUntil = 0;
        });
        refreshRun();
        setTimeout(refreshRun, 1500);
      };
      actions.append(btn);
      if (option === "more") { extra.disabled = locked; actions.append(extra); }
    }
    div.append(actions);
    return div;
  }));
  if (locked && rows.length) {
    box.prepend(el("div", "pass-running", "⏵ a pass is running — actions resume when it ends"));
  }
}

/* ---- detail pane: output / prompt / artifact --------------------------- */

function select(item, inv, row) {
  state.selected = { itemId: item.item_id, inv, artifacts: item.artifacts ?? [] };
  // Repaint the highlight in place. A full refreshRun() here cost a round trip and a
  // rebuild of the whole tree just to move one CSS class.
  for (const other of document.querySelectorAll("#item-tree .inv.selected")) {
    other.classList.remove("selected");
  }
  row?.classList.add("selected");

  const took = invDuration(inv);
  const facts = [
    `${item.item_id} · ${inv.stage ?? inv.role} v${inv.iteration}`,
    inv.stage && inv.role && inv.stage !== inv.role ? `role ${inv.role}` : null,
    inv.reviews ? `reviews ${inv.reviews}` : null,
    [inv.vendor ?? "?", inv.model, inv.effort, inv.sandbox].filter(Boolean).join(" "),
    inv.running ? `running${took ? ` ${took}` : ""}` : `exit ${inv.exit_code}${took ? ` in ${took}` : ""}`,
  ].filter(Boolean);
  const header = $("#detail-header");
  header.replaceChildren(el("div", null, facts.join(" · ")));
  // The command line is what you actually want the moment a vendor CLI misbehaves.
  if (Array.isArray(inv.argv) && inv.argv.length) {
    const argv = el("small", "argv", inv.argv.join(" "));
    argv.title = inv.argv.join(" ");
    header.append(argv);
  }
  renderTab();
}

async function selectFile(path, label) {
  // Same reason as clicking an invocation: asking for the launch log means you want to
  // read it, and follow would drag you back to the running agent on the next poll.
  $("#follow-live").checked = false;
  state.selected = null;
  stopTail();
  $("#detail-header").textContent = label;
  $("#detail-body").textContent =
    await api(`/api/file?path=${encodeURIComponent(path)}`).catch(() => `(no ${label} yet)`);
}

function stopTail() { state.tail?.close(); state.tail = null; state.streamTail = ""; }

/* ---- the live session --------------------------------------------------
 *
 * A vendor whose output is watchable writes a transcript, not an answer: Claude runs under
 * `--output-format stream-json`, one JSON event per line, because plain `-p` flushes
 * everything at exit and a tail of it shows nothing and then all of it. That transcript is
 * what reaches this pane, so this is where it becomes readable.
 *
 * Events are matched by name and anything unrecognised is dropped, rather than the other
 * way round: a single `commands_changed` event is a screenful of skill descriptions, and
 * new event types get added to these CLIs regularly. The `raw` toggle is the escape hatch
 * for everything this decides not to show, so nothing is unreachable — only quiet.
 *
 * Output that is not a transcript at all — `codex exec`, `cursor-agent`, a launch log —
 * falls through and is printed verbatim.
 */

/** The JSON event on this line, or null if it is not one. */
function streamEvent(line) {
  const text = line.trim();
  if (!text.startsWith("{")) return null;
  try {
    const parsed = JSON.parse(text);
    return parsed && typeof parsed === "object" && parsed.type ? parsed : null;
  } catch { return null; }
}

/** Collapse to a single line and cap it: this is a session log, not the artifact. */
function oneLine(value, limit) {
  const text = String(value ?? "").replace(/\s+/g, " ").trim();
  return text.length > limit ? `${text.slice(0, limit)}…` : text;
}

/** The part of a tool's input worth showing — the path, the command, the pattern. */
function toolBrief(input) {
  if (!input || typeof input !== "object") return "";
  for (const key of ["file_path", "path", "command", "pattern", "url", "description"]) {
    if (input[key]) return oneLine(input[key], 120);
  }
  return oneLine(JSON.stringify(input), 120);
}

/** `[[cssClass, text], …]` for one event. Empty means "not worth a line". */
function describeEvent(ev) {
  if (ev.type === "system") {
    if (ev.subtype !== "init") return [];
    return [["meta", `⚙ ${[ev.model, ev.permissionMode, ev.cwd].filter(Boolean).join(" · ")}`]];
  }
  if (ev.type === "assistant") {
    return (ev.message?.content ?? []).flatMap((block) => {
      if (block?.type === "text" && block.text?.trim()) return [["say", block.text.trim()]];
      if (block?.type === "thinking") return [["think", `💭 ${oneLine(block.thinking, 200)}`]];
      if (block?.type === "tool_use") return [["tool", `▸ ${block.name} ${toolBrief(block.input)}`]];
      return [];
    });
  }
  if (ev.type === "user") {
    return (ev.message?.content ?? []).flatMap((block) => {
      if (block?.type !== "tool_result") return [];
      const body = typeof block.content === "string" ? block.content
        : (block.content ?? []).filter((c) => c?.type === "text").map((c) => c.text).join("\n");
      return [[block.is_error ? "bad" : "res", `  ⤷ ${oneLine(body, 160) || "(no output)"}`]];
    });
  }
  if (ev.type === "result") {
    const took = Number.isFinite(ev.duration_ms) ? ` · ${fmtDuration(ev.duration_ms)}` : "";
    const cost = Number.isFinite(ev.total_cost_usd) ? ` · $${ev.total_cost_usd.toFixed(3)}` : "";
    const why = ev.is_error ? ` ${ev.subtype ?? "error"}` : "";
    return [[ev.is_error ? "bad" : "ok", `${ev.is_error ? "✗" : "✓"} finished${why}${took}${cost}`]];
  }
  return [];
}

/** Append whole lines from `chunk`, holding back the partial one at the end. */
function appendStream(body, chunk) {
  // Only chase the bottom if the reader is already there — otherwise scrolling up to read
  // something is impossible while the agent is still writing.
  const pinned = body.scrollHeight - body.scrollTop - body.clientHeight < 40;
  const lines = (state.streamTail + chunk).split("\n");
  state.streamTail = lines.pop();
  const raw = $("#raw-stream").checked;
  for (const line of lines) {
    if (raw) { body.append(el("div", "ev", line)); continue; }
    const ev = streamEvent(line);
    if (!ev) { if (line.trim()) body.append(el("div", "ev", line)); continue; }
    for (const [cls, text] of describeEvent(ev)) body.append(el("div", `ev ${cls}`, text));
  }
  if (pinned) body.scrollTop = body.scrollHeight;
}

async function renderTab() {
  stopTail();
  const sel = state.selected;
  const body = $("#detail-body");
  if (!sel) { body.textContent = "select an invocation"; return; }
  const { inv } = sel;

  if (state.tab === "prompt") {
    body.textContent = await api(`/api/file?path=${encodeURIComponent(inv.prompt)}`)
      .catch(() => "(no prompt file)");
    return;
  }
  if (state.tab === "artifact") {
    // Whatever the run recorded for this (stage, iteration) — a verdict for a reviewer,
    // a report for a producer, a diff for a writer. Never a guessed filename. Matched on
    // stage, with role as the fallback for artifacts recorded before stages had ids: two
    // stages can share a role, so role alone would show you the wrong one's output.
    const mine = sel.artifacts.filter((a) =>
      ((a.stage || a.role) === (inv.stage ?? inv.role)) &&
      Number(a.iteration) === Number(inv.iteration));
    if (!mine.length) { body.textContent = "(no artifact recorded for this invocation yet)"; return; }
    const parts = await Promise.all(mine.map(async (a) =>
      `── ${a.path} (${a.kind}) ──\n` +
      await api(`/api/file?path=${encodeURIComponent(a.path)}`).catch(() => "(unreadable)")));
    body.textContent = parts.join("\n\n");
    return;
  }

  body.replaceChildren();
  const source = new EventSource(`/api/tail?path=${encodeURIComponent(inv.log)}`);
  state.tail = source;
  source.onmessage = (event) => appendStream(body, JSON.parse(event.data).chunk);
  source.addEventListener("eof", () => {
    // The last line of a finished log has no newline after it, so it is still held back.
    appendStream(body, "\n");
    source.close();
  });
  source.onerror = () => source.close();
}

$("#tabs").onclick = (event) => {
  const tab = event.target.dataset?.tab;
  if (!tab) return;  // the follow / raw toggles live here too and are not tabs
  state.tab = tab;
  for (const b of $("#tabs").querySelectorAll("button")) {
    b.classList.toggle("active", b.dataset.tab === tab);
  }
  renderTab();
};

// Re-tails from the start: the toggle is about how the same bytes are rendered, and the
// server has no notion of "the log so far, formatted differently".
$("#raw-stream").onchange = renderTab;
// Ticking follow back on should act now, not in two seconds' time.
$("#follow-live").onchange = () => { if (state.detail) followLive(state.detail); };

/* ---- the pipeline builder ----------------------------------------------
 *
 * `state.stages` is the single source of truth. Every control writes into it and then
 * re-renders, rather than the DOM holding half the pipeline and this file the other half:
 * reordering a stage has to move its instruction, its staffing and its `reviews` target
 * with it, and reading those back out of inputs at submit time is how that goes wrong.
 *
 * The vocabulary — vendors, efforts, sandboxes, roles, templates — is fetched, never
 * hardcoded. The rules are checked by the server as you type, for the same reason: this
 * file must not hold a second, drifting copy of what a valid pipeline is.
 */

/** A <select> over `options`, with `value` selected; `blank` adds an empty first choice. */
function selectOf(options, value, blank) {
  const sel = document.createElement("select");
  if (blank !== undefined) sel.append(new Option(blank, ""));
  for (const option of options) sel.append(new Option(option, option));
  sel.value = value ?? "";
  return sel;
}

function labelled(text, control, cls) {
  const wrap = el("label", cls);
  wrap.append(el("span", "cap", text), control);
  return wrap;
}

/** Producers that run before `index` — the only legal targets for a `reviews`. */
function reviewableBefore(index) {
  return state.stages.slice(0, index).filter((s) => !s.reviews).map((s) => s.id);
}

/* A re-render replaces the whole stage list, which blurs whatever input the user was in
 * — and a blur can fire the `change` handler that asked for the render in the first
 * place. Re-entering `replaceChildren` that way throws ("the node to be removed is no
 * longer a child of this node"), so every handler asks for a render and exactly one
 * happens, after the event has finished. */
let renderQueued = false;
function queueRender() {
  if (renderQueued) return;
  renderQueued = true;
  setTimeout(() => { renderQueued = false; renderStages(); }, 0);
}

function renderStages() {
  const list = $("#stage-list");
  const vocab = state.vocab ?? {};
  list.replaceChildren(...state.stages.map((stage, index) => {
    const card = el("div", "stage");

    const head = el("div", "stage-head");
    head.append(el("span", "num", `${index + 1}`));

    const id = document.createElement("input");
    id.className = "id";
    id.value = stage.id ?? "";
    id.placeholder = "stage id";
    id.oninput = () => { stage.id = id.value.trim(); scheduleValidate(); };
    // Not a re-render on every keystroke: that would move the caret to the end of the
    // field on every character typed.
    id.onchange = queueRender;
    head.append(labelled("id", id, "grow"));

    const role = selectOf(vocab.roles ?? [], stage.role);
    role.onchange = () => { stage.role = role.value; queueRender(); };
    head.append(labelled("prompt role", role));

    const vendor = selectOf(vocab.vendors ?? [], stage.agent?.vendor);
    vendor.onchange = () => { stage.agent.vendor = vendor.value; queueRender(); };
    head.append(labelled("vendor", vendor));

    const model = document.createElement("input");
    model.value = stage.agent?.model ?? "";
    model.placeholder = "default";
    model.oninput = () => { stage.agent.model = model.value.trim() || null; };
    head.append(labelled("model", model, "grow"));

    const effort = selectOf(vocab.efforts ?? [], stage.agent?.effort);
    effort.onchange = () => { stage.agent.effort = effort.value; };
    head.append(labelled("effort", effort));

    const controls = el("span", "stage-controls");
    for (const [glyph, hint, fn] of [
      ["↑", "move earlier", () => move(index, -1)],
      ["↓", "move later", () => move(index, 1)],
      ["⧉", "duplicate", () => duplicate(index)],
      ["✕", "remove", () => remove(index)],
    ]) {
      const btn = el("button", null, glyph);
      btn.type = "button";
      btn.title = hint;
      btn.onclick = fn;
      controls.append(btn);
    }
    head.append(controls);
    card.append(head);

    const second = el("div", "stage-head");

    const reviews = selectOf(reviewableBefore(index), stage.reviews, "— produces work —");
    reviews.onchange = () => {
      stage.reviews = reviews.value || null;
      // A reviewer reads; only a producer is asked to change files. Flipping the one
      // implies the other, and leaving them inconsistent is rejected by the server.
      if (stage.reviews) { stage.writes = false; stage.agent.sandbox = "read-only"; }
      queueRender();
    };
    second.append(labelled("reviews", reviews, "grow"));

    const gate = selectOf(vocab.gates ?? [], stage.gate, "— no pause —");
    gate.onchange = () => { stage.gate = gate.value || null; scheduleValidate(); };
    second.append(labelled("pause after (gate)", gate));

    const sandbox = selectOf(vocab.sandboxes ?? [], stage.agent?.sandbox);
    sandbox.onchange = () => { stage.agent.sandbox = sandbox.value; scheduleValidate(); };
    second.append(labelled("sandbox", sandbox));

    const writes = document.createElement("input");
    writes.type = "checkbox";
    writes.checked = Boolean(stage.writes);
    writes.disabled = Boolean(stage.reviews);
    writes.onchange = () => {
      stage.writes = writes.checked;
      if (stage.writes && stage.agent.sandbox === "read-only") {
        stage.agent.sandbox = "workspace-write";
      }
      queueRender();
    };
    second.append(labelled("edits the code", writes, "check"));
    card.append(second);

    const instruction = document.createElement("textarea");
    instruction.rows = 2;
    instruction.value = stage.instruction ?? "";
    instruction.placeholder =
      "What this stage is asked for — \"only the auth module\", \"write the tests and " +
      "nothing else\", \"check the migration path\". Left empty, the role's prompt stands alone.";
    instruction.oninput = () => { stage.instruction = instruction.value; };
    card.append(labelled("asking for", instruction, "full"));
    return card;
  }));
  scheduleValidate();
}

function move(index, delta) {
  const target = index + delta;
  if (target < 0 || target >= state.stages.length) return;
  const [stage] = state.stages.splice(index, 1);
  state.stages.splice(target, 0, stage);
  // A reviewer that has just been dragged above the stage it reviews no longer has a
  // legal target. Dropping the link beats an error the user cannot act on from here.
  for (let i = 0; i < state.stages.length; i += 1) {
    const s = state.stages[i];
    if (s.reviews && !reviewableBefore(i).includes(s.reviews)) s.reviews = null;
  }
  queueRender();
}

function duplicate(index) {
  const copy = structuredClone(state.stages[index]);
  copy.id = uniqueId(copy.id);
  state.stages.splice(index + 1, 0, copy);
  queueRender();
}

function remove(index) {
  const [gone] = state.stages.splice(index, 1);
  for (const stage of state.stages) if (stage.reviews === gone.id) stage.reviews = null;
  queueRender();
}

function uniqueId(base) {
  const taken = new Set(state.stages.map((s) => s.id));
  let candidate = `${base}-2`;
  for (let n = 2; taken.has(candidate); n += 1) candidate = `${base}-${n}`;
  return candidate;
}

function addStage() {
  state.stages.push({
    id: uniqueId("stage"),
    role: state.vocab?.roles?.[0] ?? "investigate",
    agent: { vendor: state.vocab?.vendors?.[0] ?? "claude", effort: "high", sandbox: "read-only" },
    instruction: "",
    reviews: null,
    gate: null,
    writes: false,
  });
  queueRender();
}

/** Ask the server whether this pipeline would run. Debounced — it is called per keystroke. */
function scheduleValidate() {
  clearTimeout(state.validateTimer);
  state.validateTimer = setTimeout(async () => {
    const status = $("#pipeline-status");
    const result = await api("/api/pipeline/validate", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(state.stages),
    }).catch((err) => ({ ok: false, error: err.message }));
    status.className = result.ok ? "ok" : "bad";
    status.textContent = result.ok ? result.summary : result.error;
    $("#launch-btn").disabled = !result.ok;
  }, 250);
}

/* ---- new run dialog ----------------------------------------------------- */

async function loadVocabulary() {
  state.vocab = await api("/api/vocabulary").catch(() => null);
  if (!state.vocab) return;
  const picker = $("#template-picker");
  picker.replaceChildren(...state.vocab.templates.map(
    (t) => new Option(t.title, t.name)));
  picker.onchange = () => applyTemplate(picker.value);
}

function applyTemplate(name) {
  const found = state.vocab?.templates?.find((t) => t.name === name);
  if (!found) return;
  $("#template-blurb").textContent = found.description;
  // Cloned, or editing one run's pipeline would edit the template for the next.
  state.stages = structuredClone(found.stages);
  renderStages();
}

$("#add-stage").onclick = addStage;
$("#copy-pipeline").onclick = async () => {
  const json = JSON.stringify(state.stages, null, 2);
  const status = $("#pipeline-status");
  try {
    await navigator.clipboard.writeText(json);
    status.className = "ok";
    status.textContent = "copied — orchestra run --pipeline that.json";
  } catch {
    // No clipboard permission (or no HTTPS). Showing the JSON still gets it to the user.
    status.className = "";
    status.textContent = json;
  }
};

$("#new-run-btn").onclick = async () => {
  if (!state.vocab) await loadVocabulary();
  if (!state.stages.length) applyTemplate($("#template-picker").value);
  $("#launch-error").textContent = "";
  renderStages();
  $("#new-run-dialog").showModal();
};

$("#new-run-form").onsubmit = async (event) => {
  if (event.submitter?.value !== "launch") return;
  event.preventDefault();
  const form = new FormData(event.target);
  const payload = {
    repo: form.get("repo"),
    base_ref: String(form.get("base_ref") || "main"),
    gates: String(form.get("gates") ?? "").split(",").map((s) => s.trim()).filter(Boolean),
    max_iterations: Number(form.get("max_iterations") || 3),
    pipeline: state.stages,
  };
  const body = String(form.get("body") ?? "").trim();
  if (!body) { $("#launch-error").textContent = "give it a goal or at least one item"; return; }
  if (form.get("mode") === "goal") {
    payload.goal = body;
  } else {
    payload.items = body.split("\n").map((s) => s.trim()).filter(Boolean)
      .map((title) => ({ title }));
  }
  try {
    const { run_id } = await api("/api/runs", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(payload),
    });
    $("#new-run-dialog").close();
    selectRun(run_id);
  } catch (err) {
    $("#launch-error").textContent = err.message;
  }
};

/* ---- polling loop ------------------------------------------------------- */

refreshRuns();
setInterval(refreshRuns, 3000);
setInterval(() => { if (state.runId) refreshRun(); }, 2000);
