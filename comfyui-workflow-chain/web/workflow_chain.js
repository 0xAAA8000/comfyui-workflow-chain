import { app } from "../../scripts/app.js";
import { api } from "../../scripts/api.js";

// ---------------------------------------------------------------------------
// 小物
// ---------------------------------------------------------------------------

const esc = (value) =>
  String(value ?? "").replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

async function apiJson(path, options) {
  const resp = await api.fetchApi(path, options);
  const text = await resp.text();
  let data = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch (e) {
    /* JSON でない応答はそのまま扱う */
  }
  if (!resp.ok) {
    throw new Error((data && data.error) || text || resp.statusText);
  }
  return data;
}

function viewUrl(output) {
  const params = new URLSearchParams({
    filename: output.filename,
    subfolder: output.subfolder || "",
    type: output.type || "output",
  });
  return api.apiURL ? api.apiURL(`/view?${params}`) : `/api/view?${params}`;
}

function newId() {
  return `s${Date.now().toString(36)}${Math.random().toString(36).slice(2, 6)}`;
}

function currentWorkflowName() {
  const name =
    app.extensionManager?.workflow?.activeWorkflow?.filename ??
    app.extensionManager?.workflow?.activeWorkflow?.path ??
    app.workflowManager?.activeWorkflow?.name ??
    "";
  return String(name).replace(/^.*[\\/]/, "").replace(/\.json$/i, "");
}

async function captureCurrentWorkflow() {
  const graph = await app.graphToPrompt();
  if (!graph?.output || !Object.keys(graph.output).length) {
    throw new Error("現在のキャンバスにワークフローがありません");
  }
  return { prompt: graph.output, workflow: graph.workflow };
}

const STATUS_LABEL = {
  pending: "待機",
  running: "実行中",
  completed: "完了",
  completed_with_errors: "完了（エラーあり）",
  error: "エラー",
  cancelled: "中断",
  skipped: "スキップ",
};

const MODE_LABEL = {
  auto: "自動",
  annotated: "output を直接参照",
  copy_to_input: "input へコピー",
  absolute: "絶対パス",
};

// ---------------------------------------------------------------------------
// 状態
// ---------------------------------------------------------------------------

const state = {
  chain: { name: "", steps: [], continue_on_error: false },
  chains: [],
  analyses: {},   // stepId -> {output_nodes, file_inputs, all_inputs}
  showAllInputs: {}, // stepId -> bool
  run: null,
  runTimer: null,
};

// 実行中は毎秒再描画するので、編集中の入力欄があるときは描き直さない
function isEditing() {
  const active = document.activeElement;
  return !!(panel && active && panel.contains(active)
    && /^(INPUT|SELECT|TEXTAREA)$/.test(active.tagName || ""));
}

function emptyChain() {
  return { name: "", steps: [], continue_on_error: false };
}

async function analyzeStep(step, force = false) {
  if (!force && state.analyses[step.id]) return state.analyses[step.id];
  try {
    const result = await apiJson("/workflow_chain/analyze", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ prompt: step.prompt }),
    });
    state.analyses[step.id] = result;
    return result;
  } catch (e) {
    state.analyses[step.id] = { output_nodes: [], file_inputs: [], all_inputs: [], error: String(e) };
    return state.analyses[step.id];
  }
}

async function analyzeAll() {
  await Promise.all(state.chain.steps.map((s) => analyzeStep(s)));
}

// ---------------------------------------------------------------------------
// パネル
// ---------------------------------------------------------------------------

let overlay, panel, bodyEl, statusEl;

function ensurePanel() {
  if (overlay) return;

  const style = document.createElement("style");
  style.textContent = `
  #wfchain-overlay { position: fixed; inset: 0; background: rgba(0,0,0,.55);
    display: none; z-index: 1300; align-items: center; justify-content: center; }
  #wfchain-overlay.open { display: flex; }
  #wfchain-panel { width: min(1040px, 94vw); height: min(84vh, 900px);
    background: var(--comfy-menu-bg, #202020); color: var(--fg-color, #ddd);
    border: 1px solid var(--border-color, #444); border-radius: 8px;
    display: flex; flex-direction: column; font-size: 13px;
    box-shadow: 0 12px 48px rgba(0,0,0,.6); }
  #wfchain-panel header { display: flex; align-items: center; gap: 8px;
    padding: 10px 14px; border-bottom: 1px solid var(--border-color, #444); flex-wrap: wrap; }
  #wfchain-panel header h2 { margin: 0; font-size: 15px; font-weight: 600; flex: 0 0 auto; }
  #wfchain-body { flex: 1; overflow-y: auto; padding: 12px 14px; }
  #wfchain-status { padding: 6px 14px; border-top: 1px solid var(--border-color, #444);
    min-height: 20px; color: #9ad; white-space: pre-wrap; }
  .wfc-step { border: 1px solid var(--border-color, #444); border-radius: 6px;
    margin-bottom: 12px; background: var(--comfy-input-bg, #262626); }
  .wfc-step.disabled { opacity: .5; }
  .wfc-step.running { border-color: #4a9; box-shadow: 0 0 0 1px #4a9 inset; }
  .wfc-step.error { border-color: #c55; }
  .wfc-step-head { display: flex; align-items: center; gap: 8px; padding: 8px 10px;
    border-bottom: 1px solid var(--border-color, #3a3a3a); flex-wrap: wrap; }
  .wfc-step-head .idx { font-weight: 700; opacity: .7; min-width: 1.4em; }
  .wfc-step-head input.title { flex: 1 1 200px; min-width: 140px; }
  .wfc-step-body { padding: 8px 10px; }
  .wfc-links { margin-top: 4px; }
  .wfc-link { display: flex; flex-wrap: wrap; gap: 6px; align-items: center;
    padding: 6px; border: 1px dashed var(--border-color, #4a4a4a); border-radius: 5px;
    margin-bottom: 6px; }
  .wfc-link label { opacity: .75; font-size: 11px; }
  #wfchain-panel input, #wfchain-panel select, #wfchain-panel button, #wfchain-panel textarea {
    background: var(--comfy-input-bg, #1a1a1a); color: var(--input-text, #ddd);
    border: 1px solid var(--border-color, #555); border-radius: 4px; padding: 3px 6px;
    font-size: 12px; font-family: inherit; }
  #wfchain-panel button { cursor: pointer; }
  #wfchain-panel button:hover { border-color: #888; }
  #wfchain-panel button.primary { background: #2d6a4f; border-color: #3d8a68; }
  #wfchain-panel button.danger { background: #6a2d2d; border-color: #8a3d3d; }
  .wfc-badge { font-size: 11px; padding: 1px 7px; border-radius: 9px; border: 1px solid #666; }
  .wfc-badge.running { background: #2d5a6a; border-color: #4a9; }
  .wfc-badge.completed { background: #2d6a4f; }
  .wfc-badge.error { background: #6a2d2d; }
  .wfc-badge.cancelled, .wfc-badge.skipped { background: #55552d; }
  .wfc-out { font-size: 11px; opacity: .85; margin-left: 6px; }
  .wfc-out a { color: #7bf; }
  .wfc-err { color: #f88; font-size: 11px; white-space: pre-wrap; margin-top: 4px; }
  .wfc-hint { opacity: .6; font-size: 11px; margin: 4px 0 8px; }
  #wfchain-open-btn { position: fixed; right: 12px; bottom: 12px; z-index: 1200;
    background: var(--comfy-menu-bg, #202020); color: var(--fg-color, #ddd);
    border: 1px solid var(--border-color, #555); border-radius: 6px;
    padding: 6px 10px; cursor: pointer; font-size: 12px; opacity: .85; }
  #wfchain-open-btn:hover { opacity: 1; }
  .wfc-log { font-family: monospace; font-size: 11px; max-height: 140px; overflow-y: auto;
    background: #151515; border: 1px solid var(--border-color, #444); border-radius: 4px;
    padding: 6px; white-space: pre-wrap; }
  `;
  document.head.appendChild(style);

  overlay = document.createElement("div");
  overlay.id = "wfchain-overlay";
  overlay.innerHTML = `
    <div id="wfchain-panel">
      <header>
        <h2>Workflow Chain</h2>
        <select data-action="chain-select" style="min-width:180px"></select>
        <button data-action="chain-new">新規</button>
        <button data-action="chain-save">保存</button>
        <button data-action="chain-delete" class="danger">削除</button>
        <span style="flex:1"></span>
        <label style="font-size:11px"><input type="checkbox" data-action="continue-on-error"> エラーでも続行</label>
        <button data-action="chain-run" class="primary">▶ 実行</button>
        <button data-action="chain-cancel" class="danger">■ 中断</button>
        <button data-action="close">✕</button>
      </header>
      <div id="wfchain-body"></div>
      <div id="wfchain-status"></div>
    </div>`;
  document.body.appendChild(overlay);

  panel = overlay.querySelector("#wfchain-panel");
  bodyEl = overlay.querySelector("#wfchain-body");
  statusEl = overlay.querySelector("#wfchain-status");

  overlay.addEventListener("mousedown", (e) => {
    if (e.target === overlay) closePanel();
  });
  panel.addEventListener("click", onClick);
  panel.addEventListener("change", onChange);
}

function setStatus(message, isError = false) {
  if (!statusEl) return;
  statusEl.textContent = message || "";
  statusEl.style.color = isError ? "#f88" : "#9ad";
}

function openPanel() {
  ensurePanel();
  overlay.classList.add("open");
  refreshChainList().then(render);
  pollRun();
}

function closePanel() {
  overlay?.classList.remove("open");
}

// ---------------------------------------------------------------------------
// 描画
// ---------------------------------------------------------------------------

function stepStatus(step) {
  if (!state.run) return null;
  return state.run.steps?.find((s) => s.id === step.id) ?? null;
}

function renderLinkRow(step, stepIndex, link, linkIndex) {
  const previous = state.chain.steps.slice(0, stepIndex);
  const fromStep = state.chain.steps.find((s) => s.id === link.from_step);
  const fromAnalysis = fromStep ? state.analyses[fromStep.id] : null;
  const toAnalysis = state.analyses[step.id] || { file_inputs: [], all_inputs: [] };
  const nodeList = state.showAllInputs[step.id] ? toAnalysis.all_inputs : toAnalysis.file_inputs;
  const toNode = (nodeList || []).find((n) => n.id === String(link.to_node));

  const stepOptions = previous
    .map((s, i) => `<option value="${esc(s.id)}" ${s.id === link.from_step ? "selected" : ""}>`
      + `${i + 1}. ${esc(s.title)}</option>`).join("");

  const outOptions = [`<option value="">自動（最初の出力）</option>`]
    .concat((fromAnalysis?.output_nodes || []).map((n) =>
      `<option value="${esc(n.id)}" ${String(link.from_node) === n.id ? "selected" : ""}>`
      + `#${esc(n.id)} ${esc(n.title)}</option>`)).join("");

  const toNodeOptions = [`<option value="">— 選択 —</option>`]
    .concat((nodeList || []).map((n) =>
      `<option value="${esc(n.id)}" ${String(link.to_node) === n.id ? "selected" : ""}>`
      + `#${esc(n.id)} ${esc(n.title)}</option>`)).join("");

  const toInputOptions = (toNode?.inputs || []).map((inp) =>
    `<option value="${esc(inp.name)}" ${link.to_input === inp.name ? "selected" : ""}>`
    + `${esc(inp.name)}</option>`).join("");

  const modeOptions = Object.entries(MODE_LABEL).map(([value, label]) =>
    `<option value="${value}" ${(link.mode || "auto") === value ? "selected" : ""}>`
    + `${esc(label)}</option>`).join("");

  return `
  <div class="wfc-link" data-step="${esc(step.id)}" data-link="${linkIndex}">
    <label>入力元</label>
    <select data-field="from_step">${stepOptions}</select>
    <select data-field="from_node" title="出力ノード">${outOptions}</select>
    <input data-field="from_key" list="wfc-keys" placeholder="キー(自動)" style="width:90px"
           value="${esc(link.from_key || "")}">
    <input data-field="from_index" type="number" title="何番目のファイルか（-1 で最後）"
           style="width:60px" value="${Number(link.from_index ?? 0)}">
    <label>→ 差し込み先</label>
    <select data-field="to_node">${toNodeOptions}</select>
    <select data-field="to_input">${toInputOptions}</select>
    <select data-field="mode" title="値の渡し方">${modeOptions}</select>
    <button data-action="link-remove" class="danger">×</button>
  </div>`;
}

function renderStep(step, index) {
  const status = stepStatus(step);
  const analysis = state.analyses[step.id];
  const cls = ["wfc-step"];
  if (!step.enabled) cls.push("disabled");
  if (status?.status === "running") cls.push("running");
  if (status?.status === "error") cls.push("error");

  const badge = status
    ? `<span class="wfc-badge ${status.status}">${esc(STATUS_LABEL[status.status] || status.status)}</span>`
    : "";

  const outputs = (status?.outputs || []).map((o) =>
    `<div class="wfc-out">[${esc(o.key)}] <a href="${esc(viewUrl(o))}" target="_blank">`
    + `${esc(o.subfolder ? o.subfolder + "/" + o.filename : o.filename)}</a></div>`).join("");

  const applied = (status?.applied_links || []).map((l) =>
    `<div class="wfc-out">${esc(l.to)} ← ${esc(l.value)} <em>(${esc(MODE_LABEL[l.mode] || l.mode)})</em></div>`
  ).join("");

  const links = index === 0
    ? `<div class="wfc-hint">最初のステップには入力リンクを設定できません。</div>`
    : (step.links || []).map((l, i) => renderLinkRow(step, index, l, i)).join("")
      + `<button data-action="link-add" data-step="${esc(step.id)}">＋ 入力リンクを追加</button>`;

  const nodeCount = Object.keys(step.prompt || {}).length;

  return `
  <div class="wfc-step ${cls.slice(1).join(" ")}" data-step="${esc(step.id)}">
    <div class="wfc-step-head">
      <span class="idx">${index + 1}</span>
      <input type="checkbox" data-action="step-toggle" ${step.enabled ? "checked" : ""} title="有効/無効">
      <input class="title" data-field="title" value="${esc(step.title)}">
      ${badge}
      <button data-action="step-open" title="このワークフローをキャンバスに開く">開く</button>
      <button data-action="step-update" title="現在のキャンバスの内容で置き換える">取込み直す</button>
      <button data-action="step-up">↑</button>
      <button data-action="step-down">↓</button>
      <button data-action="step-remove" class="danger">削除</button>
    </div>
    <div class="wfc-step-body">
      <div class="wfc-hint">${nodeCount} ノード / 元: ${esc(step.source || "-")}
        ${analysis?.error ? ` <span class="wfc-err">解析エラー: ${esc(analysis.error)}</span>` : ""}
        ${index > 0 ? `<label style="margin-left:10px"><input type="checkbox" data-action="toggle-all-inputs"
          ${state.showAllInputs[step.id] ? "checked" : ""}> すべての入力を候補に出す</label>` : ""}
      </div>
      <div class="wfc-links">${links}</div>
      ${applied}
      ${outputs}
      ${status?.error ? `<div class="wfc-err">${esc(status.error)}</div>` : ""}
    </div>
  </div>`;
}

function render() {
  if (!overlay) return;
  const select = panel.querySelector('[data-action="chain-select"]');
  select.innerHTML = [`<option value="">— 新規チェーン —</option>`]
    .concat(state.chains.map((c) =>
      `<option value="${esc(c.name)}" ${c.name === state.chain.name ? "selected" : ""}>`
      + `${esc(c.name)} (${c.steps})</option>`)).join("");

  panel.querySelector('[data-action="continue-on-error"]').checked =
    !!state.chain.continue_on_error;

  const runInfo = state.run
    ? `<div class="wfc-hint">実行 ${esc(STATUS_LABEL[state.run.status] || state.run.status)}
        ${state.run.error ? `<span class="wfc-err">${esc(state.run.error)}</span>` : ""}</div>
       <div class="wfc-log">${esc((state.run.log || []).slice(-40)
        .map((l) => l.message).join("\n"))}</div>`
    : "";

  bodyEl.innerHTML = `
    <datalist id="wfc-keys">
      <option value="images"><option value="gifs"><option value="audio"><option value="video">
    </datalist>
    <div style="display:flex;gap:8px;align-items:center;margin-bottom:10px;flex-wrap:wrap">
      <label>チェーン名</label>
      <input data-field="chain-name" value="${esc(state.chain.name)}" style="min-width:220px">
      <button data-action="step-add-current" class="primary">＋ 現在のワークフローをステップに追加</button>
    </div>
    <div class="wfc-hint">
      キャンバスで対象のワークフローを開いてから「＋ 現在のワークフローをステップに追加」を押します。
      追加した順に実行され、入力リンクで前のステップの出力ファイルを次のステップのノードに差し込めます。
    </div>
    ${state.chain.steps.map(renderStep).join("") || `<div class="wfc-hint">ステップがありません。</div>`}
    ${runInfo}`;
}

// ---------------------------------------------------------------------------
// 操作
// ---------------------------------------------------------------------------

function findStep(el) {
  const holder = el.closest("[data-step]");
  if (!holder) return null;
  return state.chain.steps.find((s) => s.id === holder.dataset.step) || null;
}

async function onClick(event) {
  const target = event.target.closest("[data-action]");
  if (!target) return;
  const action = target.dataset.action;
  const step = findStep(target);
  const index = step ? state.chain.steps.indexOf(step) : -1;

  try {
    switch (action) {
      case "close":
        closePanel();
        break;

      case "chain-new":
        state.chain = emptyChain();
        state.analyses = {};
        state.run = null;
        render();
        setStatus("新しいチェーンを作りました");
        break;

      case "chain-save": {
        const name = state.chain.name.trim();
        if (!name) {
          setStatus("チェーン名を入力してください", true);
          return;
        }
        await apiJson(`/workflow_chain/chains/${encodeURIComponent(name)}`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(state.chain),
        });
        await refreshChainList();
        render();
        setStatus(`保存しました: ${name}`);
        break;
      }

      case "chain-delete": {
        const name = state.chain.name.trim();
        if (!name) return;
        if (!confirm(`チェーン「${name}」を削除しますか？`)) return;
        await apiJson(`/workflow_chain/chains/${encodeURIComponent(name)}`, { method: "DELETE" });
        state.chain = emptyChain();
        await refreshChainList();
        render();
        setStatus(`削除しました: ${name}`);
        break;
      }

      case "chain-run": {
        if (!state.chain.steps.length) {
          setStatus("ステップがありません", true);
          return;
        }
        const result = await apiJson("/workflow_chain/run", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ chain: state.chain }),
        });
        setStatus("実行を開始しました");
        startPolling(result.run_id);
        break;
      }

      case "chain-cancel":
        if (state.run?.run_id) {
          await apiJson(`/workflow_chain/runs/${state.run.run_id}/cancel`, { method: "POST" });
          setStatus("中断を要求しました（実行中のノードが終わり次第停止します）");
        }
        break;

      case "step-add-current": {
        const captured = await captureCurrentWorkflow();
        const newStep = {
          id: newId(),
          title: currentWorkflowName() || `ステップ ${state.chain.steps.length + 1}`,
          enabled: true,
          source: currentWorkflowName(),
          prompt: captured.prompt,
          workflow: captured.workflow,
          links: [],
        };
        state.chain.steps.push(newStep);
        await analyzeStep(newStep, true);
        render();
        setStatus(`ステップを追加しました: ${newStep.title}`);
        break;
      }

      case "step-open":
        if (!step?.workflow) {
          setStatus("このステップには UI 用ワークフローが保存されていません", true);
          return;
        }
        await app.loadGraphData(JSON.parse(JSON.stringify(step.workflow)));
        closePanel();
        break;

      case "step-update": {
        const captured = await captureCurrentWorkflow();
        step.prompt = captured.prompt;
        step.workflow = captured.workflow;
        step.source = currentWorkflowName();
        await analyzeStep(step, true);
        render();
        setStatus(`ステップ ${index + 1} を現在のワークフローで更新しました`);
        break;
      }

      case "step-up":
      case "step-down": {
        const to = action === "step-up" ? index - 1 : index + 1;
        if (to < 0 || to >= state.chain.steps.length) return;
        state.chain.steps.splice(to, 0, state.chain.steps.splice(index, 1)[0]);
        render();
        break;
      }

      case "step-remove":
        if (!confirm(`ステップ「${step.title}」を削除しますか？`)) return;
        state.chain.steps.splice(index, 1);
        // 消えたステップを参照しているリンクを外す
        for (const s of state.chain.steps) {
          s.links = (s.links || []).filter((l) => l.from_step !== step.id);
        }
        render();
        break;

      case "link-add": {
        const previous = state.chain.steps[index - 1];
        const analysis = state.analyses[step.id] || { file_inputs: [] };
        const candidate = analysis.file_inputs?.[0];
        step.links = step.links || [];
        step.links.push({
          from_step: previous?.id || "",
          from_node: "",
          from_key: "",
          from_index: 0,
          to_node: candidate?.id || "",
          to_input: candidate?.inputs?.[0]?.name || "",
          mode: "auto",
        });
        render();
        break;
      }

      case "link-remove": {
        const row = target.closest(".wfc-link");
        step.links.splice(Number(row.dataset.link), 1);
        render();
        break;
      }
    }
  } catch (e) {
    console.error("[workflow_chain]", e);
    setStatus(String(e.message || e), true);
  }
}

async function onChange(event) {
  const el = event.target;
  const step = findStep(el);

  if (el.dataset.field === "chain-name") {
    state.chain.name = el.value;
    return;
  }
  if (el.dataset.action === "continue-on-error") {
    state.chain.continue_on_error = el.checked;
    return;
  }
  if (el.dataset.action === "chain-select") {
    await loadChain(el.value);
    return;
  }
  if (!step) return;

  if (el.dataset.action === "step-toggle") {
    step.enabled = el.checked;
    render();
    return;
  }
  if (el.dataset.action === "toggle-all-inputs") {
    state.showAllInputs[step.id] = el.checked;
    render();
    return;
  }
  if (el.dataset.field === "title") {
    step.title = el.value;
    return;
  }

  const row = el.closest(".wfc-link");
  if (row) {
    const link = step.links[Number(row.dataset.link)];
    const field = el.dataset.field;
    link[field] = field === "from_index" ? Number(el.value) : el.value;
    if (field === "to_node") {
      const analysis = state.analyses[step.id] || {};
      const list = state.showAllInputs[step.id] ? analysis.all_inputs : analysis.file_inputs;
      link.to_input = (list || []).find((n) => n.id === link.to_node)?.inputs?.[0]?.name || "";
    }
    render();
  }
}

async function refreshChainList() {
  try {
    const data = await apiJson("/workflow_chain/chains");
    state.chains = data.chains || [];
  } catch (e) {
    setStatus(`チェーン一覧を取得できません: ${e.message || e}`, true);
  }
}

async function loadChain(name) {
  if (!name) {
    state.chain = emptyChain();
    state.analyses = {};
    render();
    return;
  }
  const chain = await apiJson(`/workflow_chain/chains/${encodeURIComponent(name)}`);
  chain.steps = (chain.steps || []).map((s) => ({ ...s, id: s.id || newId() }));
  state.chain = chain;
  state.analyses = {};
  state.run = null;
  render();
  await analyzeAll();
  render();
  setStatus(`読み込みました: ${name}`);
}

// ---------------------------------------------------------------------------
// 実行状況のポーリング
// ---------------------------------------------------------------------------

function startPolling(runId) {
  state.run = { run_id: runId, status: "pending", steps: [], log: [] };
  if (state.runTimer) clearInterval(state.runTimer);
  state.runTimer = setInterval(() => pollRun(runId), 1000);
  pollRun(runId);
}

async function pollRun(runId) {
  const id = runId || state.run?.run_id;
  if (!id) return;
  try {
    const run = await apiJson(`/workflow_chain/runs/${id}`);
    state.run = run;
    const finished = !["running", "pending"].includes(run.status);
    if (overlay?.classList.contains("open") && (finished || !isEditing())) render();
    if (finished) {
      clearInterval(state.runTimer);
      state.runTimer = null;
      setStatus(`実行終了: ${STATUS_LABEL[run.status] || run.status}`,
        run.status === "error");
    }
  } catch (e) {
    clearInterval(state.runTimer);
    state.runTimer = null;
  }
}

// ---------------------------------------------------------------------------
// 登録
// ---------------------------------------------------------------------------

app.registerExtension({
  name: "Comfy.WorkflowChain",
  async setup() {
    ensurePanel();

    const button = document.createElement("button");
    button.id = "wfchain-open-btn";
    button.textContent = "⛓ Workflow Chain";
    button.onclick = openPanel;
    document.body.appendChild(button);

    // 新しいフロントエンドにはサイドバーからも入口を出す
    try {
      app.extensionManager?.registerSidebarTab?.({
        id: "workflow-chain",
        icon: "pi pi-link",
        title: "Workflow Chain",
        tooltip: "複数ワークフローの逐次実行",
        type: "custom",
        render: (el) => {
          const open = document.createElement("button");
          open.textContent = "Workflow Chain を開く";
          open.style.cssText = "margin:10px;padding:6px 10px;cursor:pointer";
          open.onclick = openPanel;
          el.appendChild(open);
        },
      });
    } catch (e) {
      /* 古いフロントエンドではボタンだけ使う */
    }

    // 実行中のチェーンがあれば拾い直す（ブラウザを開き直しても追える）
    try {
      const data = await apiJson("/workflow_chain/runs");
      const active = (data.runs || []).find((r) => ["running", "pending"].includes(r.status));
      if (active) startPolling(active.run_id);
    } catch (e) {
      /* 起動直後は無視 */
    }
  },
});
