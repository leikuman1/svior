/* svior web UI. Facade over the FastAPI API: poll snapshots, WS for wakeups,
   all dynamic strings via textContent. Interactions stay synchronous-feeling:
   buttons disable while their request is in flight and re-enable right after. */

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
function stateBadge(state: unknown): HTMLElement {
  const s = String(state ?? "");
  const cls = ["accepted", "done"].includes(s) ? "ok" : ["failed", "cancelled", "takeover"].includes(s) ? "bad"
    : ["created", "queued", "planned", "leased", "executing", "reviewing", "running"].includes(s) ? "active" : "";
  return h("span", { class: `badge ${cls}`, text: s || "未知" });
}

// ---------- state ----------
let snap: Snapshot | null = null;
let cfg: Dict | null = null;
let pollBusy = false;
let wsDebounce: number | undefined;
let noticeTimer: number | undefined;
const selectedTask: { id: string | null } = { id: null };
let detailsBusy = false;
const rules: { rules: Dict[]; index: number } = { rules: [], index: -1 };
let cfgLoaded = false;
const approvalDetailsOpen: Dict<boolean> = {};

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
    $("global-status").textContent = snap.status?.running
      ? `运行中 · 活跃任务 ${snap.status.tasks_active ?? 0} · Token ${snap.status.token_total ?? 0}`
      : "启动中…";
    if (changed) renderAll(true);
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
    const button = h("button", { text: page.title, onclick: () => switchPage(page) });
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

// ---------- 工作台 ----------
const createForm = {
  goal: h("textarea", { placeholder: "要完成的目标…" }) as HTMLTextAreaElement,
  title: textInput("任务标题（可选）"),
  acceptance: h("textarea", { placeholder: "验收标准，用分号或换行分隔…" }) as HTMLTextAreaElement,
};
const taskSubmit = h("button", { class: "btn primary", text: "创建任务" }) as HTMLButtonElement;
taskSubmit.addEventListener("click", () => action(taskSubmit, async () => {
  const { goal, title, acceptance } = createForm;
  const draft = [goal.value, title.value, acceptance.value];
  const items = draft[2].split(/[;；\n]+/).map((t) => t.trim()).filter(Boolean);
  await api("POST", "/api/tasks", { goal: draft[0], title: draft[1], acceptance: items });
  notice("任务已创建。");
  [goal, title, acceptance].forEach((input, i) => { if (input.value === draft[i]) input.value = ""; });
  void refresh();
}));

pages.push({
  id: "workbench", title: "工作台",
  render() {
    const s = snap ?? {};
    const nodes: Node[] = [];
    // pending approvals first: they block runtime work
    for (const a of (s.approvals ?? []).slice(0, LIST_CAP)) {
      const open = approvalDetailsOpen[a.id] === true;
      const detail = h("pre", { class: "detail", text: fmt(a.detail, 20000), style: open ? "" : "display:none" });
      const toggle = h("button", { class: "btn small", text: open ? "收起完整请求" : "查看完整请求",
        onclick: (ev: Event) => {
          approvalDetailsOpen[a.id] = !open;
          (ev.target as HTMLElement).textContent = !open ? "收起完整请求" : "查看完整请求";
          detail.style.display = !open ? "" : "none";
        } });
      nodes.push(card("待审批", h("div", { class: "kv" }, h("b", { text: "请求：" }), a.summary as string), detail,
        h("div", { class: "row" }, toggle,
          h("button", { class: "btn small primary", text: "允许",
            onclick: (ev: Event) => action(ev.target as HTMLButtonElement, async () => { await api("POST", `/api/approvals/${a.id}/resolve`, { allow: true }); notice("已允许该审批。"); refresh(); }) }),
          h("button", { class: "btn small", text: "拒绝",
            onclick: (ev: Event) => action(ev.target as HTMLButtonElement, async () => { await api("POST", `/api/approvals/${a.id}/resolve`, { allow: false }); notice("已拒绝该审批。"); refresh(); }) }))));
    }
    // create form
    const { goal, title, acceptance } = createForm;
    nodes.push(card("创建后台任务", goal, field("任务标题（可选）", title), acceptance,
      h("div", { class: "row" }, taskSubmit)));
    // task list
    const taskRows: HTMLElement[] = [];
    for (const t of (s.tasks ?? []).slice(0, LIST_CAP)) {
      const row = h("div", { class: `list-item${selectedTask.id === t.id ? " selected" : ""}` },
        h("span", { class: "row" }, stateBadge(t.state), h("span", { text: fmt(t.title || t.goal, 120) })));
      row.addEventListener("click", () => { selectedTask.id = t.id as string; renderAll(); });
      taskRows.push(row);
    }
    const taskCount = (s.tasks ?? []).length;
    nodes.push(card(`任务列表（${taskCount}）`,
      taskRows.length ? h("div", { class: "list" }, ...taskRows) : h("span", { class: "muted", text: "暂无任务。" })));
    // selected task details + cancel/takeover
    const detail = h("pre", { class: "detail", text: "选中任务后显示阶段与证据…" });
    if (selectedTask.id) {
      const task = (s.tasks ?? []).find((t: Dict) => t.id === selectedTask.id);
      if (task) {
        const active = !["accepted", "failed", "cancelled", "takeover"].includes(String(task.state));
        const controls = h("div", { class: "row" },
          active ? h("button", { class: "btn small", text: "取消任务", onclick: (ev: Event) => action(ev.target as HTMLButtonElement, async () => { await api("POST", `/api/tasks/${task.id}/cancel`); notice("已请求取消。"); refresh(); }) }) : null,
          active ? h("button", { class: "btn small", text: "人工接管", onclick: (ev: Event) => action(ev.target as HTMLButtonElement, async () => { await api("POST", `/api/tasks/${task.id}/takeover`); notice("已请求接管。"); refresh(); }) }) : null);
        nodes.push(card("任务详情", h("div", { class: "kv" }, h("b", { text: "目标：" }), fmt(task.goal, 600), h("br"), h("b", { text: "状态：" }), stateBadge(task.state)), controls, detail));
        void loadDetails(detail);
      } else {
        selectedTask.id = null;
        nodes.push(card("任务详情", detail));
      }
    } else {
      nodes.push(card("任务详情", detail));
    }
    showPage(this, ...nodes);
  },
});

async function loadDetails(target: HTMLElement): Promise<void> {
  if (detailsBusy || !selectedTask.id) return;
  detailsBusy = true;
  try {
    const d = await api("GET", `/api/tasks/${selectedTask.id}`) as Dict;
    const lines: string[] = [`阶段：${d.phase ?? "?"} · ${d.status ?? ""}`];
    for (const stage of (d.stages ?? []).slice(0, 20)) {
      lines.push(`— ${stage.role} [${stage.status}]`);
      if (stage.plan?.steps) lines.push(`  计划：${fmt(stage.plan.steps, 800)}`);
      if (stage.result?.output) lines.push(`  输出：${fmt(stage.result.output, 1500)}`);
      if (stage.evidence) lines.push(`  证据：${fmt(stage.evidence, 800)}`);
    }
    const text = lines.join("\n");
    if (target.textContent !== text) target.textContent = text;
  } catch (e) { /* snapshot may lag a just-created task */ }
  finally { detailsBusy = false; }
}

// ---------- 对话 ----------
const chatInput = h("textarea", { placeholder: "和 svior 聊天…" }) as HTMLTextAreaElement;
let chatBusy = false;
const chatSend = h("button", { class: "btn primary", text: "发送" }) as HTMLButtonElement;
chatSend.addEventListener("click", () => action(chatSend, async () => {
  if (chatBusy) return;
  chatBusy = true;
  const text = chatInput.value;
  try {
    await api("POST", "/api/chat", { text });
    if (chatInput.value === text) chatInput.value = "";
    void refresh();
  } finally { chatBusy = false; }
}));
chatInput.addEventListener("keydown", (ev) => {
  if (ev.key === "Enter" && !ev.shiftKey && !ev.isComposing && !chatBusy) {
    ev.preventDefault(); chatSend.click();
  }
});

pages.push({
  id: "chat", title: "对话",
  render() {
    const msgs: HTMLElement[] = [];
    for (const m of (snap?.messages ?? []).slice(-LIST_CAP)) {
      msgs.push(h("div", { class: `msg ${m.direction === "in" ? "in" : "out"}`, text: fmt(m.text, 4000) }));
    }
    const list = h("div", { class: "list", style: "max-height:60vh" }, ...msgs);
    const send = chatSend;
    showPage(this, card("对话", msgs.length ? list : h("span", { class: "muted", text: "还没有消息。" })),
      card("发送消息", chatInput, h("div", { class: "row" }, send)));
  },
});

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

function keepSecret(input: HTMLInputElement, patch: Dict, section: string, key: string): void {
  if (input.value) patch[section] = { ...(patch[section] ?? {}), [key]: input.value };
}

pages.push({
  id: "settings", title: "设置",
  show() { void loadConfig(); },
  render() {
    const c = cfg;
    if (!c) { showPage(this, card("设置", h("span", { class: "muted", text: "正在读取配置…" }))); return; }
    const llmBase = textInput(); llmBase.value = c.llm?.base_url ?? "";
    const llmModel = textInput(); llmModel.value = c.llm?.model ?? "";
    const llmKey = passwordInput(c.llm?.api_key_configured ? "已配置密钥；留空保留" : "API Key");
    const embedEnabled = document.createElement("input") as HTMLInputElement;
    embedEnabled.type = "checkbox"; embedEnabled.checked = !!c.embedding?.enabled;
    const embedBase = textInput("留空继承主模型地址"); embedBase.value = c.embedding?.base_url ?? "";
    const embedModel = textInput(); embedModel.value = c.embedding?.model ?? "";
    const embedKey = passwordInput(c.embedding?.api_key_configured ? "已配置密钥；留空保留" : "API Key");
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
    const napToken = passwordInput(c.napcat?.token_configured ? "已配置 Token；留空保留" : "Token");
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
      keepSecret(llmKey, patch, "llm", "api_key");
      keepSecret(embedKey, patch, "embedding", "api_key");
      keepSecret(napToken, patch, "napcat", "token");
      const result = await api("POST", "/api/settings", patch) as Dict;
      notice(String(result.message ?? "设置已保存。"));
      for (const i of [llmKey, embedKey, napToken]) i.value = "";
      cfgLoaded = false;
    }));
    showPage(this,
      card("主模型（OpenAI 兼容接口）", field("接口地址（不含 /chat/completions）", llmBase),
        field("模型", llmModel), field("API Key", llmKey)),
      card("向量检索", h("label", { class: "row" }, embedEnabled, h("span", { text: "启用向量检索" })),
        field("API 地址", embedBase), field("向量模型", embedModel), field("API Key", embedKey)),
      card("身份与上下文", field("智能体名称", name), field("角色设定", persona),
        budgetRow("recent_turns", "最近对话轮数"), budgetRow("history_chars", "历史字符预算"),
        budgetRow("resident_chars", "常驻偏好字符预算"), budgetRow("recall_chars", "召回字符预算")),
      card("协作智能体模型", field("规划者 planner", roleModels["planner"]),
        field("执行者 executor", roleModels["executor"]), field("验收者 reviewer", roleModels["reviewer"])),
      card("QQ（NapCat / OneBot 11）", h("label", { class: "row" }, napEnabled, h("span", { text: "启用 QQ 通道" })),
        field("WebSocket 地址", napUrl), field("Token", napToken), field("允许的群号", napGroups)),
      card("生效方式", h("span", { class: "muted", text: "设置保存后需要重启 svior 生效；密钥只在输入时提交，留空表示保留现有值。" }),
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
    if (exploration.enabledInput === undefined) {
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
      await api("POST", "/api/settings", { exploration: {
        enabled: enabled.checked, goal: goalText,
        max_tasks_per_day: Number((exploration.tasks as HTMLInputElement).value),
        max_tokens_per_day: Number((exploration.tokens as HTMLInputElement).value),
        max_task_seconds: Number((exploration.seconds as HTMLInputElement).value) } });
      notice("探索章程已保存，重启后生效。"); cfgLoaded = false; refresh();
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
      h("span", { class: "muted", text: "提案需审核后执行；执行中的任务可在工作台取消。" }),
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
  show() {
    void loadConfig().then(() => {
      if (cfg && !rules.rules.length) {
        rules.rules = JSON.parse(JSON.stringify(cfg.governance?.rules ?? [])) as Dict[];
        renderAll();
      }
    });
  },
  render() {
    if (!cfg) { showPage(this, card("工具与权限规则", h("span", { class: "muted", text: "正在读取配置…" }))); return; }
    const nodes: Node[] = [card("工具与权限规则", h("span", { class: "muted", text: "本地设置属于管理员操作。规则保存后重启生效；shell 命令始终要求审批。" }))];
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
      const save = h("button", { class: "btn primary", text: "保存规则并重启生效" }) as HTMLButtonElement;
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
        await api("POST", "/api/settings", { governance: { rules: JSON.parse(JSON.stringify(rules.rules)) } });
        notice("权限规则已保存，重启后生效。"); cfgLoaded = false; refresh();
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
initNav();
switchPage(pages[0]);
void refresh();
setInterval(refresh, 1000);
document.addEventListener("visibilitychange", () => { if (!document.hidden) void refresh(); });
connectWs();
