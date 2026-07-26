/* agent-orchestra web UI.
 *
 * Governing rule (TUI spec §7): render what the run reports. The invocation tree is
 * whatever /api/runs/{id} returns; pause actions are whatever the interrupt payload's
 * `options` array names; the artifact tab shows whatever artifacts the run recorded for
 * that (role, iteration). No role list, no gate list, no pipeline shape lives here.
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
        `▸ ${inv.item_id} ${inv.role} v${inv.iteration} ${sinceStarted(inv.started_at)}`));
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
    renderPending(pending.pending ?? [], detail.run.alive);
    renderItems(detail.items ?? []);
  } finally {
    state.busy = false;
  }
}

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
    head.append(el("span", "status", ` · ${item.status ?? ""} · ${item.phase ?? ""}`));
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
    for (const inv of item.invocations ?? []) {
      div.append(invocationRow(item, inv));
    }
    return div;
  }));
}

function invocationRow(item, inv) {
  const [glyph, cls] = GLYPH(inv);
  const sel = state.selected;
  const row = el("div", "inv" + (sel && sel.itemId === item.item_id &&
    sel.inv.role === inv.role && sel.inv.iteration === inv.iteration ? " selected" : ""));
  row.append(
    el("span", `glyph ${cls}`, glyph),
    el("span", null, `${inv.role} v${inv.iteration}`),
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
  row.onclick = () => select(item, inv, row);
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
    const what = interrupt.kind === "killed" ? `${who}: agent killed (${interrupt.phase})`
      : interrupt.kind === "loop_exhausted" ? `${who}: ${interrupt.phase} loop exhausted`
      : `${who}: waiting at the ${interrupt.gate} gate`;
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
    `${item.item_id} · ${inv.role} v${inv.iteration}`,
    [inv.vendor ?? "?", inv.model, inv.effort, inv.sandbox].filter(Boolean).join(" "),
    inv.running ? `running${took ? ` ${took}` : ""}` : `exit ${inv.exit_code}${took ? ` in ${took}` : ""}`,
  ];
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
  state.selected = null;
  stopTail();
  $("#detail-header").textContent = label;
  $("#detail-body").textContent =
    await api(`/api/file?path=${encodeURIComponent(path)}`).catch(() => `(no ${label} yet)`);
}

function stopTail() { state.tail?.close(); state.tail = null; }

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
  if (state.tab === "verdict") {
    // Whatever the run recorded for this (role, iteration) — a verdict for a reviewer,
    // a report for a producer, a diff for the implementer. Never a guessed filename.
    const mine = sel.artifacts.filter(
      (a) => a.role === inv.role && Number(a.iteration) === Number(inv.iteration));
    if (!mine.length) { body.textContent = "(no artifact recorded for this invocation yet)"; return; }
    const parts = await Promise.all(mine.map(async (a) =>
      `── ${a.path} (${a.kind}) ──\n` +
      await api(`/api/file?path=${encodeURIComponent(a.path)}`).catch(() => "(unreadable)")));
    body.textContent = parts.join("\n\n");
    return;
  }

  body.textContent = "";
  const source = new EventSource(`/api/tail?path=${encodeURIComponent(inv.log)}`);
  state.tail = source;
  source.onmessage = (event) => {
    body.textContent += JSON.parse(event.data).chunk;
    body.scrollTop = body.scrollHeight;
  };
  source.addEventListener("eof", () => source.close());
  source.onerror = () => source.close();
}

$("#tabs").onclick = (event) => {
  const tab = event.target.dataset?.tab;
  if (!tab) return;
  state.tab = tab;
  for (const b of $("#tabs").children) b.classList.toggle("active", b.dataset.tab === tab);
  renderTab();
};

/* ---- new run dialog ----------------------------------------------------- */

// The DEFAULT staffing form only. The tree above never assumes these roles: a custom
// pipeline still renders, it just isn't configurable from this form yet.
const ROLES_HINT = ["investigate", "investigation_review", "implement", "code_review"];
const VENDORS = ["claude", "codex", "cursor"];

// What each role is for, in the words of someone deciding what to tell it. The textarea
// is appended to that role's system prompt, so the placeholder has to make clear which
// agent is being addressed — "code_review" alone does not.
const ROLE_BLURB = {
  investigate: "the agent that reads the codebase and writes the plan",
  investigation_review: "the agent that judges that plan before any code is written",
  implement: "the agent that writes the code",
  code_review: "the agent that judges the diff",
};

function buildPromptFields() {
  const box = $("#prompt-fields");
  box.replaceChildren(...ROLES_HINT.map((role) => {
    const label = document.createElement("label");
    label.append(el("span", "role", role));
    const area = document.createElement("textarea");
    area.name = `prompt:${role}`;
    area.rows = 3;
    area.placeholder = `Extra instructions for ${ROLE_BLURB[role]}.`;
    label.append(area);
    return label;
  }));
}

function buildStaffing() {
  const box = $("#staffing");
  box.replaceChildren(box.querySelector("legend"));
  for (const role of ROLES_HINT) {
    const label = document.createElement("label");
    const name = el("span", null, role);
    name.style.width = "170px";
    label.append(name);
    const select = document.createElement("select");
    select.name = `vendor:${role}`;
    for (const vendor of VENDORS) {
      const opt = new Option(vendor, vendor);
      // Reviewers default to a different vendor from the producer they review
      // (DECISIONS.md: independence is the point).
      if ((role.includes("review") && vendor === "codex") ||
          (!role.includes("review") && vendor === "claude")) opt.selected = true;
      select.append(opt);
    }
    label.append(select);
    box.append(label);
  }
}

$("#new-run-btn").onclick = () => {
  buildStaffing();
  buildPromptFields();
  $("#prompts").open = false;  // the form is dense enough; this is the rare case
  $("#launch-error").textContent = "";
  $("#new-run-dialog").showModal();
};

$("#new-run-form").onsubmit = async (event) => {
  if (event.submitter?.value !== "launch") return;
  event.preventDefault();
  const form = new FormData(event.target);
  const specs = {};
  for (const [key, value] of form) {
    if (!key.startsWith("vendor:")) continue;
    const role = key.slice("vendor:".length);
    specs[role] = {
      vendor: value,
      // null is the `default` rung — no level is passed and the vendor CLI uses its own.
      // Reviewers cap there; the producers doing the work are not the cost being capped.
      effort: role.includes("review") ? null : "high",
      // code_review writes one file, local/dev_notes.md, and its prompt says so.
      sandbox: role === "implement" || role === "code_review" ? "workspace-write" : "read-only",
      ...(value === "codex" ? { model: "gpt-5.6-sol" } : {}),
    };
  }
  // Empty ones are omitted, not sent as "": an untouched textarea must not append a
  // blank line to a role's system prompt. The server drops blanks too — this is so the
  // request says what was meant, rather than relying on it.
  const overrides = {};
  for (const [key, value] of form) {
    if (!key.startsWith("prompt:")) continue;
    const text = String(value).trim();
    if (text) overrides[key.slice("prompt:".length)] = text;
  }
  const payload = {
    repo: form.get("repo"),
    base_ref: String(form.get("base_ref") || "main"),
    gates: String(form.get("gates") ?? "").split(",").map((s) => s.trim()).filter(Boolean),
    max_iterations: Number(form.get("max_iterations") || 3),
    skip_investigation: form.get("skip_investigation") === "on",
    agent_specs: specs,
    // "" is the `default` rung, and null is how that is spelled on the wire.
    max_review_depth: String(form.get("max_review_depth") || "") || null,
    ...(Object.keys(overrides).length ? { prompt_overrides: overrides } : {}),
  };
  const body = String(form.get("body") ?? "").trim();
  if (!body) { $("#launch-error").textContent = "give it a goal or at least one item"; return; }
  if (form.get("mode") === "goal") {
    payload.goal = body;
  } else {
    payload.items = body.split("\n").map((s) => s.trim()).filter(Boolean).map((line) => {
      const item = { title: line.replace(/\[skip\]\s*$/i, "").trim() };
      // Only [skip] sets the key. An explicit false here would read as "this item asked
      // to be investigated" and would override the run-wide checkbox for every line.
      if (/\[skip\]\s*$/i.test(line)) { item.skip_investigation = true; }
      return item;
    });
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
