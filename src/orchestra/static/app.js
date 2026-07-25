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
  busy: false,      // a poll is in flight; do not stack another
};

const $ = (sel) => document.querySelector(sel);

const api = async (path, opts) => {
  const res = await fetch(path, opts);
  if (!res.ok) throw new Error(`${res.status} ${await res.text()}`);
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
  const runs = await api("/api/runs").catch(() => null);
  if (!runs) return;
  const list = $("#run-list");
  list.replaceChildren(...runs.map((run) => {
    const li = el("li", run.run_id === state.runId ? "selected" : "");
    const dot = el("span", "dot", run.alive ? "●" : run.status === "paused" ? "⏸" : "·");
    dot.classList.add(run.alive ? "alive" : run.status === "paused" ? "paused" : "idle");
    li.append(dot, el("span", null, run.run_id), document.createElement("br"));
    li.append(el("small", null,
      `${run.status ?? "-"} — ${(run.goal ?? run.target_repo ?? "").slice(0, 40)}`));
    li.onclick = () => { selectRun(run.run_id); };
    return li;
  }));
}

function selectRun(runId) {
  state.runId = runId;
  state.selected = null;
  $("#detail-header").textContent = "";
  $("#detail-body").textContent = "select an invocation";
  stopTail();
  refreshRun();
  refreshRuns();
}

/* ---- one run: items, invocations, pending gates ------------------------ */

const GLYPH = (inv) => inv.running ? ["●", "running"]
  : inv.exit_code === 0 ? ["✓", "ok"] : ["!", "bad"];

async function refreshRun() {
  if (!state.runId || state.busy) return;
  state.busy = true;
  try {
    const [detail, pending] = await Promise.all([
      api(`/api/runs/${state.runId}`).catch(() => null),
      api(`/api/runs/${state.runId}/pending`).catch(() => ({ pending: [] })),
    ]);
    if (!detail) return;
    $("#run-title").textContent =
      `${state.runId} — ${detail.run.status ?? ""}${detail.run.alive ? " (running)" : ""}`;
    renderPending(pending.pending ?? []);
    renderItems(detail.items ?? [], detail.launch_log);
  } finally {
    state.busy = false;
  }
}

function renderItems(items, launchLog) {
  const tree = $("#item-tree");
  if (!items.length) {
    const empty = el("div", "empty", "no work items yet — ");
    const link = el("a", null, "launch log");
    link.href = "#";
    link.onclick = (event) => {
      event.preventDefault();
      selectFile(launchLog, "launch log");
    };
    empty.append(link);
    tree.replaceChildren(empty);
    return;
  }
  tree.replaceChildren(...items.map((item) => {
    const div = el("div", "item");
    const head = el("div", "head", `${item.item_id} ${item.title ?? ""}`);
    head.append(el("span", "status", ` · ${item.status ?? ""} · ${item.phase ?? ""}`));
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
  if (inv.running) {
    const kill = el("button", "kill", "kill");
    kill.onclick = async (event) => {
      event.stopPropagation();
      if (!confirm(`Kill ${inv.role} v${inv.iteration}? You'll then choose retry/skip/abort.`)) return;
      kill.disabled = true;
      await api(`/api/runs/${state.runId}/items/${item.item_id}/kill`, { method: "POST" })
        .catch((err) => alert(`kill failed: ${err.message}`));
      setTimeout(refreshRun, 800);
    };
    row.append(kill);
  }
  row.onclick = () => select(item, inv);
  return row;
}

function renderPending(rows) {
  const box = $("#pending-box");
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
      btn.onclick = async () => {
        btn.disabled = true;
        const body = { decision: option };
        if (item_id) body.item = item_id;
        await api(`/api/runs/${state.runId}/resume`, {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify(body),
        }).catch((err) => { alert(`resume failed: ${err.message}`); btn.disabled = false; });
        setTimeout(refreshRun, 1500);
      };
      actions.append(btn);
    }
    div.append(actions);
    return div;
  }));
}

/* ---- detail pane: output / prompt / artifact --------------------------- */

function select(item, inv) {
  state.selected = { itemId: item.item_id, inv, artifacts: item.artifacts ?? [] };
  $("#detail-header").textContent =
    `${item.item_id} · ${inv.role} v${inv.iteration} · ${inv.vendor ?? "?"} ` +
    `${inv.model ?? ""} · ${inv.running ? "running" : `exit ${inv.exit_code}`}`;
  renderTab();
  refreshRun();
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
      effort: role.includes("review") ? "xhigh" : "high",
      sandbox: role === "implement" ? "workspace-write" : "read-only",
      ...(value === "codex" ? { model: "gpt-5.6-sol" } : {}),
    };
  }
  const payload = {
    repo: form.get("repo"),
    base_ref: String(form.get("base_ref") || "main"),
    gates: String(form.get("gates") ?? "").split(",").map((s) => s.trim()).filter(Boolean),
    max_iterations: Number(form.get("max_iterations") || 3),
    agent_specs: specs,
  };
  const body = String(form.get("body") ?? "").trim();
  if (!body) { $("#launch-error").textContent = "give it a goal or at least one item"; return; }
  if (form.get("mode") === "goal") {
    payload.goal = body;
  } else {
    payload.items = body.split("\n").map((s) => s.trim()).filter(Boolean).map((line) => {
      const skip = /\[skip\]\s*$/i.test(line);
      return { title: line.replace(/\[skip\]\s*$/i, "").trim(), skip_investigation: skip };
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
