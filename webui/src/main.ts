/* svior web UI. Facade over the FastAPI API: poll snapshots, WS for wakeups,
   all dynamic strings via textContent. Interactions stay synchronous-feeling:
   buttons disable while their request is in flight and re-enable right after. */

import { startWorkspace } from "./workspace";

// ---------- types (loose: backend payloads evolve) ----------
type Dict<T = any> = Record<string, T>;
interface Snapshot {
  status?: Dict; identity?: Dict; context?: Dict; embedding?: Dict;
  exploration?: Dict; agents?: Dict; tasks?: Dict[]; events?: Dict[];
  approvals?: Dict[]; memories?: Dict[]; messages?: Dict[]; napcat_status?: string;
}
const LIST_CAP = 200;

// ---------- tiny DOM helpers ----------
function h(tag: string, attrs: Dict = {}, ...children: (Node | string | null)[]): HTMLElement {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") el.className = v as string;
    else if (k.startsWith("on") && typeof v === "function") el.addEventListener(k.slice(2), v as EventListener);
    else if (k === "text") el.textContent = v as string;
    else if (v !== null && v !== undefined && v !== false) el.setAttribute(k, String(v));
  }
  for (const c of children) if (c !== null) el.append(c);
  return el;
}
const $ = (id: string) => document.getElementById(id) as HTMLElement;
function field(label: string, input: HTMLElement): HTMLLabelElement {
  const l = document.createElement("label");
  l.className = "field";
  l.append(h("span", { text: label }), input);
  return l as HTMLLabelElement;
}
function numberInput(value: number, max = 10000000): HTMLInputElement {
  const i = document.createElement("input");
  i.type = "number"; i.min = "0"; i.max = String(max); i.value = String(value);
  return i;
}
function textInput(placeholder = ""): HTMLInputElement {
  const i = document.createElement("input");
  i.placeholder = placeholder; return i;
}
function passwordInput(placeholder = ""): HTMLInputElement {
  const i = textInput(placeholder); i.type = "password"; i.autocomplete = "new-password"; return i;
}
function fmt(value: unknown, max = 3000): string {
  const text = value === null || value === undefined ? "" : typeof value === "string" ? value : JSON.stringify(value);
  return text.length > max ? text.slice(0, max) + "…" : text;
}

// ---------- state ----------
let snap: Snapshot | null = null;
let cfg: Dict | null = null;
let pollBusy = false;
let wsDebounce: number | undefined;
let noticeTimer: number | undefined;
const rules: { rules: Dict[]; index: number; version?: number } = { rules: [], index: -1 };
let cfgLoaded = false;

// ---------- api ----------
async function api(method: string, path: string, body?: unknown): Promise<unknown> {
  const res = await fetch(path, {
    method, headers: body ? { "content-type": "application/json" } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(String((data as Dict).detail ?? `HTTP ${res.status}`));
  return data;
}
function notice(text: string, error = false): void {
  const el = $("notice");
  el.textContent = text;
  el.className = `show${error ? " error" : ""}`;
  window.clearTimeout(noticeTimer);
  noticeTimer = window.setTimeout(() => { el.className = ""; }, error ? 8000 : 5000);
}
async function action(button: HTMLButtonElement | null, run: () => Promise<void>): Promise<void> {
  if (button) button.disabled = true;
  try { await run(); }
  catch (e) { notice(String((e as Error).message), true); }
  finally { if (button) button.disabled = false; }
}

// ---------- snapshot / ws ----------
async function refresh(): Promise<void> {
  if (pollBusy || document.hidden) return;
  pollBusy = true;
  try {
    const next = await api("GET", "/api/snapshot") as Snapshot;
    const changed = JSON.stringify(next) !== JSON.stringify(snap);
    snap = next;
    $("global-status").textContent = snap.status?.running ? "已连接" : "启动中…";
    workspace?.updateSnapshot(snap);
    if (changed && currentPage) renderAll(true);
  } catch (e) {
    $("global-status").textContent = "后台不可达";
  } finally { pollBusy = false; }
}
function renderAll(background = false): void {
  // Configuration editors do not depend on snapshots. Keep their drafts and focus.
  if (background && ["settings", "governance"].includes(currentPage?.id ?? "")) return;
  const focused = document.activeElement as HTMLInputElement | HTMLTextAreaElement | null;
  const restoreFocus = !!focused && !!currentPage && $(`page-${currentPage.id}`).contains(focused);
  const selection = restoreFocus && (focused instanceof HTMLTextAreaElement ||
    focused instanceof HTMLInputElement && ["text", "search", "password"].includes(focused.type))
    ? [focused.selectionStart, focused.selectionEnd] : null;
  currentPage?.render();
  if (restoreFocus && focused?.isConnected) {
    focused.focus({ preventScroll: true });
    if (selection) focused.setSelectionRange(selection[0], selection[1]);
  }
}
function wake(): void {
  window.clearTimeout(wsDebounce);
  workspace?.wake();
  wsDebounce = window.setTimeout(refresh, 300);
}
function connectWs(): void {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${proto}://${location.host}/api/events`);
  ws.onmessage = wake;
  ws.onclose = () => window.setTimeout(connectWs, 3000);
}

// ---------- page scaffolding ----------
type Page = { id: string; title: string; render: () => void; show?: () => void; _button?: HTMLElement };
const pages: Page[] = [];
let currentPage: Page | null = null;

function initNav(): void {
  const nav = $("nav");
  const main = $("pages");
  for (const page of pages) {
    const container = h("section", { id: `page-${page.id}`, style: "display:none" });
    main.append(container);
    page.render();
    const symbols: Dict<string> = { memory: "◇", settings: "⚙", identity: "◎", exploration: "⌁", governance: "⊞" };
    const button = h("button", { "data-page": page.id, onclick: () => workspace.openSecondary(page.id) },
      h("span", { class: "nav-symbol", "aria-hidden": "true", text: symbols[page.id] ?? "·" }), h("span", { text: page.title }));
    page._button = button;
    nav.append(button);
  }
}
function switchPage(page: Page): void {
  currentPage = page;
  for (const p of pages) {
    ($(`page-${p.id}`) as HTMLElement).style.display = p === page ? "" : "none";
    (p._button as HTMLElement).setAttribute("aria-current", p === page ? "page" : "false");
  }
  page.show?.();
  page.render();
}
function showPage(page: Page, ...nodes: Node[]): void {
  const container = $(`page-${page.id}`);
  container.replaceChildren(...nodes);
}
function card(title: string, ...nodes: (Node | null)[]): HTMLElement {
  return h("div", { class: "card" }, h("h2", { text: title }), ...nodes);
}

// ---------- 记忆 ----------
const memorySearch = textInput("在当前列表中过滤…");
const memoryContent = h("textarea", { placeholder: "例如：偏好中文回复" }) as HTMLTextAreaElement;
const memoryAdd = h("button", { class: "btn primary", text: "添加记忆" }) as HTMLButtonElement;
memoryAdd.addEventListener("click", () => action(memoryAdd, async () => {
  const content = memoryContent.value;
  await api("POST", "/api/memories", { content, layer: "preference" });
  if (memoryContent.value === content) memoryContent.value = "";
  notice("记忆已保存。"); void refresh();
}));

pages.push({
  id: "memory", title: "记忆",
  render() {
    const content = memoryContent;
    const add = memoryAdd;
    const query = memorySearch.value.trim().toLowerCase();
    const items: HTMLElement[] = [];
    for (const m of (snap?.memories ?? []).slice(0, LIST_CAP)) {
      if (query && !String(m.content).toLowerCase().includes(query)) continue;
      const item = h("div", { class: "list-item" }, h("span", { class: "row" },
        h("span", { text: fmt(m.content, 300) }), h("span", { class: "badge", text: String(m.layer ?? "") })));
      item.append(h("button", { class: "btn small", text: "撤销",
        onclick: (ev: Event) => action(ev.target as HTMLButtonElement, async () => {
          await api("DELETE", `/api/memories/${m.id}`); notice("记忆已撤销。"); refresh();
        }) }));
      items.push(item);
    }
    memorySearch.oninput = () => renderAll();
    showPage(this, card("添加记忆", content, h("div", { class: "row" }, add)),
      card("记忆列表", memorySearch,
        items.length ? h("div", { class: "list" }, ...items) : h("span", { class: "muted", text: "没有匹配的记忆。" })));
  },
});

// ---------- 设置 ----------
const roleModels: Dict<HTMLInputElement> = {};

function secretField(label: string, configured: boolean) {
  const input = passwordInput(configured ? "已配置，留空保留" : label);
  const clear = document.createElement("input"); clear.type = "checkbox";
  clear.onchange = () => { input.disabled = clear.checked; };
  return {
    node: h("div", {}, field(label, input), h("label", { class: "row" }, clear,
      h("span", { text: "清除已保存的值（环境变量仍可生效）" }))),
    apply(patch: Dict, section: string, key: string) {
      if (clear.checked || input.value) patch[section][key] = clear.checked ? "" : input.value;
    },
  };
}

async function saveConfig(revision: number, patch: Dict): Promise<void> {
  const result = await api("POST", "/api/settings", { ...patch, _revision: revision }) as Dict;
  notice(String(result.message ?? "设置已保存。"));
  cfgLoaded = false;
  rules.version = undefined;
  exploration.version = undefined;
  await loadConfig();
  void refresh();
}

pages.push({
  id: "settings", title: "设置",
  show() { void loadConfig(); },
  render() {
    const c = cfg;
    if (!c) { showPage(this, card("设置", h("span", { class: "muted", text: "正在读取配置…" }))); return; }
    const llmBase = textInput(); llmBase.value = c.llm?.base_url ?? "";
    const llmModel = textInput(); llmModel.id = "settings-model"; llmModel.value = c.llm?.model ?? "";
    const llmKey = secretField("API Key", c.llm?.api_key_configured);
    const embedEnabled = document.createElement("input") as HTMLInputElement;
    embedEnabled.type = "checkbox"; embedEnabled.checked = !!c.embedding?.enabled;
    const embedBase = textInput("留空继承主模型地址"); embedBase.value = c.embedding?.base_url ?? "";
    const embedModel = textInput(); embedModel.value = c.embedding?.model ?? "";
    const embedKey = secretField("向量检索 API Key", c.embedding?.api_key_configured);
    const name = textInput(); name.value = c.identity?.name ?? "";
    const persona = h("textarea") as HTMLTextAreaElement; persona.value = c.identity?.persona ?? "";
    const budgets: Dict<HTMLInputElement> = {};
    const budgetRow = (key: string, label: string) => {
      budgets[key] = numberInput(c.context?.[key] ?? 0);
      return field(label, budgets[key]);
    };
    for (const [role, title] of [["planner", "规划者"], ["executor", "执行者"], ["reviewer", "验收者"]] as const) {
      roleModels[role] = textInput("留空继承主模型");
      roleModels[role].value = c[role]?.model ?? "";
    }
    const napEnabled = document.createElement("input") as HTMLInputElement;
    napEnabled.type = "checkbox"; napEnabled.checked = !!c.napcat?.enabled;
    const napUrl = textInput("ws://127.0.0.1:3001"); napUrl.value = c.napcat?.ws_url ?? "";
    const napToken = secretField("Token", c.napcat?.token_configured);
    const napGroups = textInput("允许响应的群号，逗号分隔"); napGroups.value = (c.napcat?.allowed_groups ?? []).join(",");
    const save = h("button", { class: "btn primary", text: "保存设置" }) as HTMLButtonElement;
    save.addEventListener("click", () => action(save, async () => {
      const patch: Dict = {
        llm: { base_url: llmBase.value.trim(), model: llmModel.value.trim() },
        embedding: { enabled: embedEnabled.checked, base_url: embedBase.value.trim(), model: embedModel.value.trim() },
        identity: { name: name.value.trim(), persona: persona.value.trim() },
        context: Object.fromEntries(Object.entries(budgets).map(([k, i]) => [k, Number(i.value)])),
        napcat: { enabled: napEnabled.checked, ws_url: napUrl.value.trim(), allowed_groups: napGroups.value.split(/[,，\s]+/).filter(Boolean) },
      };
      for (const [role, input] of Object.entries(roleModels)) patch[role] = { model: (input as HTMLInputElement).value.trim() };
      llmKey.apply(patch, "llm", "api_key");
      embedKey.apply(patch, "embedding", "api_key");
      napToken.apply(patch, "napcat", "token");
      await saveConfig(c._revision, patch);
    }));
    showPage(this,
      card("主模型（OpenAI 兼容接口）", field("接口地址（不含 /chat/completions）", llmBase),
        field("模型", llmModel), llmKey.node),
      card("向量检索", h("label", { class: "row" }, embedEnabled, h("span", { text: "启用向量检索" })),
        field("API 地址", embedBase), field("向量模型", embedModel), embedKey.node),
      card("身份与上下文", field("智能体名称", name), field("角色设定", persona),
        budgetRow("recent_turns", "最近对话轮数"), budgetRow("history_chars", "历史字符预算"),
        budgetRow("resident_chars", "常驻偏好字符预算"), budgetRow("recall_chars", "召回字符预算")),
      card("协作智能体模型", field("规划者 planner", roleModels["planner"]),
        field("执行者 executor", roleModels["executor"]), field("验收者 reviewer", roleModels["reviewer"])),
      card("QQ（NapCat / OneBot 11）", h("label", { class: "row" }, napEnabled, h("span", { text: "启用 QQ 通道" })),
        field("WebSocket 地址", napUrl), napToken.node, field("允许的群号", napGroups)),
      card("生效方式", h("span", { class: "muted", text: "一般设置保存后立即用于后续操作。QQ 连接和向量空间等变更会标为待重启。" }),
        c._effective?.restart_required?.length ? h("p", { role: "status", text: `待重启字段：${c._effective.restart_required.join("、")}` }) : null,
        h("div", { class: "row" }, save)));
  },
});

async function loadConfig(): Promise<void> {
  if (cfgLoaded) return;
  try { cfg = await api("GET", "/api/config") as Dict; cfgLoaded = true; renderAll(); }
  catch (e) { notice(String((e as Error).message), true); }
}

// ---------- 身份与上下文 ----------
const ownerInput = textInput("所有者个人 QQ 号");

pages.push({
  id: "identity", title: "身份与上下文",
  render() {
    const s = snap ?? {};
    const id = s.identity ?? {};
    const cx = s.context ?? {};
    const nodes: Node[] = [card("持续协作的个人身份", h("div", { class: "kv" },
      h("b", { text: "智能体：" }), fmt(id.name), h("br"),
      h("b", { text: "持久编号：" }), fmt(id.id), h("br"),
      h("b", { text: "所有者：" }), fmt(id.owner_id, 60), h("br"),
      h("b", { text: "角色设定：" }), fmt(id.persona, 1200)),
      h("span", { class: "muted", text: "身份跨重启稳定；绑定只共享记忆作用域，不提升工具权限。" }))];
    const items: HTMLElement[] = [];
    for (const b of (id.bindings ?? []).slice(0, LIST_CAP)) {
      const item = h("div", { class: "list-item", text: `${b.channel} · ${b.external_id} → ${b.principal ?? "owner"}` });
      item.append(h("button", { class: "btn small", text: "解除绑定",
        onclick: (ev: Event) => action(ev.target as HTMLButtonElement, async () => {
          await api("DELETE", `/api/identity/bindings/${b.channel}/${b.external_id}`);
          notice("绑定已解除。"); refresh();
        }) }));
      items.push(item);
    }
    const bind = h("button", { class: "btn primary", text: "绑定个人账号" }) as HTMLButtonElement;
    bind.addEventListener("click", () => action(bind, async () => {
      const external = ownerInput.value.trim();
      if (!/^[0-9]{5,20}$/.test(external)) { notice("请输入个人 QQ 号（5 至 20 位数字），不支持群聊绑定。", true); return; }
      await api("POST", "/api/identity/bindings", { channel: "qq", external_id: external, principal: "owner" });
      ownerInput.value = ""; notice("已绑定。"); refresh();
    }));
    nodes.push(card("绑定所有者的 QQ 私聊账号（可选）", ownerInput, h("div", { class: "row" }, bind),
      items.length ? h("div", { class: "list" }, ...items) : h("span", { class: "muted", text: "暂无绑定。" })));
    nodes.push(card("上下文状态", h("div", { class: "kv" },
      h("b", { text: "最近对话：" }), `${cx.history_turns ?? 0} 轮`, h("br"),
      h("b", { text: "常驻偏好：" }), `${Array.isArray(cx.preferences) ? cx.preferences.length : 0} 条`,
      h("br"), h("b", { text: "向量检索：" }), `${s.embedding?.state ?? "未知"} · ${fmt(s.embedding?.model, 80)}`)));
    showPage(this, ...nodes);
  },
});

// ---------- 自主探索 ----------
const exploration: Dict = { selectedId: null };

pages.push({
  id: "exploration", title: "自主探索",
  show() { void loadConfig(); },
  render() {
    const c = cfg;
    if (!c) { showPage(this, card("自主探索", h("span", { class: "muted", text: "正在读取配置…" }))); return; }
    const ex = c.exploration ?? {};
    if (exploration.enabledInput === undefined || exploration.version !== c._revision) {
      exploration.version = c._revision;
      const enabled = document.createElement("input") as HTMLInputElement;
      enabled.type = "checkbox"; enabled.checked = !!ex.enabled;
      const goal = h("textarea", { placeholder: "探索目标、问题边界和预期证据…" }) as HTMLTextAreaElement;
      goal.value = String(ex.goal ?? "");
      exploration.enabledInput = enabled;
      exploration.goalInput = goal;
      exploration.tasks = numberInput(ex.max_tasks_per_day ?? 3, 1000);
      exploration.tokens = numberInput(ex.max_tokens_per_day ?? 20000);
      exploration.seconds = numberInput(ex.max_task_seconds ?? 600, 86400);
    }
    const enabled = exploration.enabledInput as HTMLInputElement;
    const goal = exploration.goalInput as HTMLTextAreaElement;
    const save = h("button", { class: "btn", text: "保存探索设置" }) as HTMLButtonElement;
    save.addEventListener("click", () => action(save, async () => {
      const goalText = goal.value.trim();
      if (enabled.checked && !goalText) { notice("启用自主探索前请填写探索目标。", true); return; }
      await saveConfig(c._revision, { exploration: {
        enabled: enabled.checked, goal: goalText,
        max_tasks_per_day: Number((exploration.tasks as HTMLInputElement).value),
        max_tokens_per_day: Number((exploration.tokens as HTMLInputElement).value),
        max_task_seconds: Number((exploration.seconds as HTMLInputElement).value) } });
    }));
    const propose = h("button", { class: "btn primary", text: "现在提出探索提案" }) as HTMLButtonElement;
    propose.addEventListener("click", () => action(propose, async () => {
      await api("POST", "/api/exploration/propose"); notice("提案已生成。"); refresh();
    }));
    const nodes: Node[] = [card("自主探索章程",
      h("label", { class: "row" }, enabled, h("span", { text: "启用自主探索（默认关闭）" })),
      goal,
      field("每日任务上限", exploration.tasks as HTMLInputElement),
      field("每日 token 上限", exploration.tokens as HTMLInputElement),
      field("单任务时限（秒）", exploration.seconds as HTMLInputElement),
      h("span", { class: "muted", text: "提案需审核后执行；执行中的任务可在全部任务与审批中取消。" }),
      h("div", { class: "row" }, save, propose))];
    const proposals: Dict[] = snap?.exploration?.proposals ?? [];
    const items: HTMLElement[] = [];
    let selected = proposals.find((p) => p.id === exploration.selectedId) ?? proposals[0];
    for (const p of proposals.slice(0, LIST_CAP)) {
      const row = h("div", { class: `list-item${selected?.id === p.id ? " selected" : ""}` },
        h("span", { class: "row" }, h("span", { class: "badge", text: String(p.status ?? "") }),
          h("span", { text: fmt(p.proposal?.question ?? p.question, 120) })));
      row.addEventListener("click", () => { exploration.selectedId = p.id; renderAll(); });
      items.push(row);
    }
    if (selected) {
      const d: Dict = { ...(selected.proposal ?? {}), ...selected };
      const eligible = ["proposed", "pending", "pending_review", "draft"].includes(String(selected.status));
      const detailText = ["question", "hypothesis", "experiment", "acceptance", "task_id", "error"]
        .map((k) => `${k}: ${fmt(d[k], 2000)}`).join("\n");
      nodes.push(card(`提案（${proposals.length}）`,
        items.length ? h("div", { class: "list" }, ...items) : h("span", { class: "muted", text: "暂无提案。保存探索章程后，可请求生成提案。" }),
        h("pre", { class: "detail", text: detailText }),
        h("div", { class: "row" },
          h("button", { class: "btn small primary", text: "审核并执行", disabled: eligible ? null : "",
            onclick: (ev: Event) => action(ev.target as HTMLButtonElement, async () => {
              await api("POST", `/api/exploration/${selected!.id}/approve`); selected!.status = "running"; notice("提案已批准执行。"); renderAll(); refresh();
            }) }),
          h("button", { class: "btn small", text: "拒绝提案", disabled: eligible ? null : "",
            onclick: (ev: Event) => action(ev.target as HTMLButtonElement, async () => {
              await api("POST", `/api/exploration/${selected!.id}/reject`); selected!.status = "rejected"; notice("提案已拒绝。"); renderAll(); refresh();
            }) }))));
    } else {
      nodes.push(card("提案（0）", h("span", { class: "muted", text: "暂无提案。保存探索章程后，可请求生成提案。" })));
    }
    showPage(this, ...nodes);
  },
});

// ---------- 工具与权限 ----------
const TOOL_NAMES = ["read", "glob", "grep", "write", "edit", "bash"];

pages.push({
  id: "governance", title: "工具与权限",
  show() { void loadConfig(); },
  render() {
    if (!cfg) { showPage(this, card("工具与权限规则", h("span", { class: "muted", text: "正在读取配置…" }))); return; }
    const c = cfg;
    if (rules.version !== c._revision) {
      rules.rules = structuredClone(c.governance?.rules ?? []);
      rules.index = -1;
      rules.version = c._revision;
    }
    const auto = c.governance?.auto_mode === true;
    const policy = c.governance?.auto_policy ?? {};
    const run = numberInput(policy.max_auto_per_run ?? 5, 1000);
    const minute = numberInput(policy.max_auto_per_minute ?? 10, 1000);
    const autoSave = h("button", { class: "btn", text: "保存自动模式额度" }) as HTMLButtonElement;
    autoSave.addEventListener("click", () => action(autoSave, () => saveConfig(c._revision, { governance: {
      auto_policy: { max_auto_per_run: Number(run.value), max_auto_per_minute: Number(minute.value) },
    } })));
    const toggle = h("button", { class: "btn", text: auto ? "关闭 Auto" : "开启 Auto" }) as HTMLButtonElement;
    toggle.addEventListener("click", () => action(toggle, () => saveConfig(c._revision, { governance: { auto_mode: !auto } })));
    const autoCard = card("Auto 自动权限",
      h("p", { text: `当前${auto ? "已开启" : "已关闭"}。开启后，本地工作区目录查询由内置只读工具完成。` }),
      field("每次运行最多自动放行", run), field("全服务每分钟最多自动放行", minute),
      h("p", { class: "muted", text: "其他 shell 命令仍需人工审批。自动决策会记入会话记录。" }),
      h("div", { class: "row" }, toggle, autoSave));
    const nodes: Node[] = [card("工具与权限规则", h("span", { class: "muted", text: "本地设置属于管理员操作。规则保存后立即应用于后续操作；shell 命令默认要求审批。" })), autoCard];
    const items: HTMLElement[] = [];
    rules.rules.forEach((rule: Dict, i: number) => {
      const row = h("div", { class: `list-item${rules.index === i ? " selected" : ""}`, text: String(rule.match ?? "default") });
      row.addEventListener("click", () => { rules.index = i; renderAll(); });
      items.push(row);
    });
    const editor = card("规则编辑",
      items.length ? h("div", { class: "list" }, ...items) : h("span", { class: "muted", text: "还没有规则。" }),
      h("div", { class: "row" },
        h("button", { class: "btn small", text: "新增规则", onclick: () => { rules.rules.push({ match: "default", allowed_tools: ["read", "glob", "grep"], approval_tools: ["bash"] }); rules.index = rules.rules.length - 1; renderAll(); } }),
        h("button", { class: "btn small", text: "删除选中规则", onclick: () => { if (rules.index >= 0) { const i = rules.index; rules.index = -1; rules.rules.splice(i, 1); renderAll(); } } })));
    const rule: Dict | undefined = rules.rules[rules.index];
    if (rule) {
      const rawMatch = String(rule.match ?? "default");
      const scopeSelect = document.createElement("select") as HTMLSelectElement;
      for (const [label, key] of [["默认", "default"], ["本地", "session:local"], ["用户", "user"], ["群聊", "group"], ["会话", "session"]] as const) {
        const opt = document.createElement("option");
        opt.value = key; opt.textContent = label; scopeSelect.append(opt);
      }
      const identifier = textInput("用户 / 群 / 会话标识；默认与本地留空");
      if (rawMatch === "session:local" || rawMatch === "default") scopeSelect.value = rawMatch;
      else { const [scope, ident] = rawMatch.split(":"); scopeSelect.value = scope; identifier.value = ident ?? ""; }
      const toolBoxes: Dict<HTMLInputElement> = {};
      const toolRow = h("div", { class: "row" });
      for (const tool of TOOL_NAMES) {
        const box = document.createElement("input") as HTMLInputElement;
        box.type = "checkbox"; box.checked = (rule.allowed_tools ?? []).includes(tool);
        toolBoxes[tool] = box;
        toolRow.append(h("label", { class: "row" }, box, h("span", { text: tool })));
      }
      const turns = numberInput(rule.max_turns ?? 24, 1000);
      const tokens = numberInput(rule.max_tokens ?? 32000);
      const rate = numberInput(rule.rate_per_minute ?? 12, 10000);
      const spawn = document.createElement("input") as HTMLInputElement;
      spawn.type = "checkbox"; spawn.checked = rule.allow_task_spawn !== false;
      const knowledge = textInput("管理员显式授权的知识域，逗号分隔；留空不额外授权");
      knowledge.value = (rule.knowledge_scopes ?? []).join(",");
      const save = h("button", { class: "btn primary", text: "保存规则" }) as HTMLButtonElement;
      save.addEventListener("click", () => action(save, async () => {
        rule.match = (scopeSelect.value === "default" || scopeSelect.value === "session:local")
          ? scopeSelect.value : `${scopeSelect.value}:${identifier.value.trim()}`;
        rule.allowed_tools = TOOL_NAMES.filter((t) => toolBoxes[t].checked);
        rule.approval_tools = Array.from(new Set([...(rule.approval_tools ?? []), "bash"]));
        rule.max_turns = Number(turns.value);
        rule.max_tokens = Number(tokens.value);
        rule.rate_per_minute = Number(rate.value);
        rule.allow_task_spawn = spawn.checked;
        rule.knowledge_scopes = knowledge.value.split(/[,，\s]+/).filter(Boolean);
        const matches = rules.rules.map((r: Dict) => String(r.match ?? "default"));
        if (new Set(matches).size !== matches.length || matches.some((m) => m.endsWith(":"))) {
          notice("规则匹配标识不能为空或重复。", true); renderAll(); return;
        }
        await saveConfig(c._revision, { governance: { rules: rules.rules } });
      }));
      editor.append(field("匹配范围", scopeSelect), field("匹配标识", identifier),
        toolRow, field("最大轮数", turns), field("最大 token", tokens),
        field("每分钟消息数", rate), h("label", { class: "row" }, spawn, h("span", { text: "允许创建任务" })),
        field("知识域（管理员）", knowledge), h("div", { class: "row" }, save));
    }
    nodes.push(editor);
    showPage(this, ...nodes);
  },
});

// ---------- boot ----------
// The conversation workspace replaces the former workbench and chat pages.
// The existing secondary page editors keep their configuration and API behavior.
const workspace = startWorkspace({ api, notice, secondary(id) {
  if (id) {
    const page = pages.find(p => p.id === id);
    if (page) switchPage(page);
    else { currentPage = null; notice("找不到这个页面。", true); }
  } else {
    currentPage = null;
    for (const p of pages) p._button?.setAttribute("aria-current", "false");
  }
} });
initNav();
void refresh();
setInterval(refresh, 2000);
document.addEventListener("visibilitychange", () => { if (!document.hidden) { void refresh(); workspace.wake(); } });
connectWs();
