import { markdown, copyText } from "./markdown";

type Data = Record<string, any>;
type Page<T> = { items: T[]; next_cursor?: string | number | null };
type Session = { id: string; title: string; created_at: number | string; updated_at: number | string; runtime_session_id?: string } & Data;
type Message = { id: number | string; direction: string; text: string; ts: number | string; request_id?: string; task_id?: string } & Data;
type Pending = { id: string; text: string; ts: number; status: "sending" | "failed" | "accepted"; messageId?: string | number; error?: string };
type Draft = { text: string; title: string; acceptance: string; mode: "chat" | "task"; taskGoal: string; taskKey?: string; taskSignature?: string };
type View = { id: string; root: HTMLElement; timeline: HTMLElement; approvals: HTMLElement; status: HTMLElement;
  messages: Map<string, Message>; tasks: Map<string, Data>; requests: Data[]; pending: Map<string, Pending>;
  cursor: string | number | null; taskCursor: string | number | null; loaded: boolean; busy: boolean; olderBusy: boolean; error: string;
  draft: Draft; scroll: number; bottom: boolean; nodes: Map<string, { signature: string; node: HTMLElement }> };
type Options = { api: (method: string, path: string, body?: unknown) => Promise<unknown>; notice: (text: string, error?: boolean) => void; secondary: (id: string | null) => void };
const $ = (id: string) => document.getElementById(id)!;
function el(tag: string, cls = "", text?: string): HTMLElement { const e = document.createElement(tag); e.className = cls; if (text !== undefined) e.textContent = text; return e; }
function button(text: string, cls: string, click: () => void): HTMLButtonElement { const b = el("button", cls, text) as HTMLButtonElement; b.type = "button"; b.addEventListener("click", click); return b; }
function full(value: unknown): string { return typeof value === "string" ? value : value == null ? "" : JSON.stringify(value, null, 2); }
function stamp(value: unknown): number { const n = Number(value); return Number.isFinite(n) ? (n < 1e12 ? n * 1000 : n) : Date.parse(String(value)) || 0; }
function time(value: unknown): string { return new Date(stamp(value)).toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" }); }
const labels: Record<string, string> = { created: "已创建", queued: "排队中", running: "正在处理", waiting_approval: "等待审批", completed: "已完成", failed: "执行失败", interrupted: "已中断", planned: "已规划", leased: "准备执行", executing: "执行中", reviewing: "验收中", accepted: "已完成", cancelled: "已取消", takeover: "已人工接管", done: "已完成", planner: "规划", executor: "执行", reviewer: "验收", finish: "结束", pending: "等待中", terminal: "已结束" };
const activeChat = new Set(["queued", "running", "waiting_approval"]);
const failedChat = new Set(["failed", "interrupted"]);
const terminal = new Set(["accepted", "completed", "done", "failed", "cancelled", "takeover", "interrupted"]);
function human(state: unknown): string { return labels[String(state)] || String(state || "等待中"); }
function badge(state: unknown): HTMLElement { return el("span", `badge ${["accepted", "completed", "done"].includes(String(state)) ? "ok" : ["failed", "interrupted", "cancelled"].includes(String(state)) ? "bad" : "active"}`, human(state)); }
function disclosure(title: string, content: HTMLElement): HTMLDetailsElement { const d = el("details", "disclosure") as HTMLDetailsElement; d.append(el("summary", "", title), content); return d; }
function readLocal<T>(key: string, fallback: T): T { try { return JSON.parse(localStorage.getItem(key) || "null") ?? fallback; } catch { return fallback; } }
function saveLocal(key: string, value: unknown): void { try { localStorage.setItem(key, JSON.stringify(value)); } catch { /* Drafts remain in memory if browser storage is unavailable. */ } }
function uuid(): string { return crypto.randomUUID?.() || `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`; }

export function startWorkspace(options: Options): { refresh: () => Promise<void>; wake: () => void; updateSnapshot: (s: Data) => void; openSecondary: (id: string) => void } {
  const { api, notice } = options;
  const sessions = new Map<string, Session>();
  const views = new Map<string, View>();
  const rows = new Map<string, { node: HTMLElement; title: HTMLElement; activity: HTMLElement; choose: HTMLButtonElement }>();
  const details = new Map<string, Data>();
  const detailBusy = new Set<string>();
  const taskOpen = new Set<string>();
  const approvalOpen = new Set<string>();
  const approvalNodes = new Map<string, { signature: string; node: HTMLElement }>();
  let approvals: Data[] = [];
  let autoDecisions: Data[] = [];
  let sessionCursor: string | number | null = null;
  let sessionBusy = false;
  let sessionsLoaded = false;
  let selected: string | null = null;
  let route = "";
  let navigationVersion = 0;
  let refreshBusy = false;
  let wakeTimer = 0;
  let creating = false;
  let globalTasks = new Map<string, Data>();
  let globalCursor: string | number | null = null;
  let globalLoaded = false;
  let globalBusy = false;
  let lastSnapshot = "";
  let drawerReturn: HTMLElement | null = null;
  let collapsed = readLocal("svior.sidebar-collapsed", false);
  const readTimes = readLocal<Record<string, number>>("svior.read-times", {});
  const failedStorage = "svior.pending.";
  const scroller = $("transcript-scroll");
  const sessionList = $("sessions");
  const composer = $("composer") as HTMLFormElement;
  const input = $("chat-input") as HTMLTextAreaElement;
  const titleInput = $("task-title") as HTMLInputElement;
  const acceptanceInput = $("task-acceptance") as HTMLTextAreaElement;
  const send = $("send") as HTMLButtonElement;
  const newButton = $("new-session") as HTMLButtonElement;
  const moreSessions = $("more-sessions") as HTMLButtonElement;
  const globalRoot = $("global-work");
  const globalApprovalRoot = $("global-approvals");
  const globalTaskRoot = $("global-task-list");
  const globalTaskNodes = new Map<string, { signature: string; node: HTMLElement }>();
  const globalMore = $("global-more") as HTMLButtonElement;
  const jump = $("jump-latest") as HTMLButtonElement;

  function draftSave(v: View): void { saveLocal(`svior.draft.${v.id}`, v.draft); }
  function pendingSave(v: View): void { saveLocal(failedStorage + v.id, [...v.pending.values()].map(p => ({ ...p, status: p.status === "sending" ? "failed" : p.status, error: p.status === "sending" ? "连接已中断，可安全重试原请求。" : p.error }))); }
  function view(id: string): View {
    const cached = views.get(id); if (cached) return cached;
    const root = el("div", "conversation");
    const older = button("加载更早消息", "btn small older", () => void loadOlder(id));
    older.hidden = true;
    const timeline = el("div", "timeline");
    const approvalRoot = el("div", "session-approvals");
    const status = el("div", "request-status"); status.setAttribute("role", "status"); status.setAttribute("aria-live", "polite");
    root.append(older, timeline, approvalRoot, status);
    const draft = readLocal<Draft>(`svior.draft.${id}`, { text: "", title: "", acceptance: "", mode: "chat", taskGoal: "" });
    const restored = readLocal<Pending[]>(failedStorage + id, []);
    const v: View = { id, root, timeline, approvals: approvalRoot, status, messages: new Map(), tasks: new Map(), requests: [], pending: new Map(restored.map(p => [p.id, p])), cursor: null, taskCursor: null, loaded: false, busy: false, olderBusy: false, error: "", draft, scroll: 0, bottom: true, nodes: new Map() };
    views.set(id, v); return v;
  }
  function current(): View | undefined { return selected ? views.get(selected) : undefined; }
  function rememberScroll(): void { const v = current(); if (v && route === "session") { v.scroll = scroller.scrollTop; v.bottom = nearBottom(); } }
  function nearBottom(): boolean { return scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop < 100; }
  function markRead(id: string): void {
    readTimes[id] = Date.now(); saveLocal("svior.read-times", readTimes);
    const row = rows.get(id); if (row) row.node.classList.remove("unread");
  }
  function routeTo(hash: string): void { if (location.hash === hash) void navigate(); else location.hash = hash; }
  function sessionHash(id: string): string { return `#/session/${encodeURIComponent(id)}`; }
  function closeDrawer(): void {
    document.body.classList.remove("drawer-open"); $("sidebar").removeAttribute("aria-modal"); $("sidebar").removeAttribute("role");
    $("drawer-toggle").setAttribute("aria-expanded", "false"); $("drawer-backdrop").hidden = true;
    $("main-shell").inert = false;
    if (drawerReturn?.isConnected) drawerReturn.focus({ preventScroll: true }); drawerReturn = null;
  }
  function openDrawer(): void {
    drawerReturn = document.activeElement as HTMLElement;
    document.body.classList.add("drawer-open"); $("sidebar").setAttribute("role", "dialog"); $("sidebar").setAttribute("aria-modal", "true");
    $("drawer-toggle").setAttribute("aria-expanded", "true"); $("drawer-backdrop").hidden = false; $("main-shell").inert = true;
    $("sidebar-close").focus();
  }
  function sidebarToggle(): void {
    if (matchMedia("(max-width: 767px)").matches) { if (document.body.classList.contains("drawer-open")) closeDrawer(); else openDrawer(); }
    else { collapsed = !collapsed; document.body.classList.toggle("sidebar-collapsed", collapsed); saveLocal("svior.sidebar-collapsed", collapsed); }
  }
  document.body.classList.toggle("sidebar-collapsed", collapsed);
  $("drawer-toggle").addEventListener("click", sidebarToggle);
  $("sidebar-close").addEventListener("click", () => { if (matchMedia("(max-width: 767px)").matches) closeDrawer(); else sidebarToggle(); });
  $("drawer-backdrop").addEventListener("click", closeDrawer);
  document.addEventListener("keydown", e => {
    if (!document.body.classList.contains("drawer-open")) return;
    if (e.key === "Escape") { e.preventDefault(); closeDrawer(); }
    if (e.key === "Tab") {
      const focusable = [...$("sidebar").querySelectorAll<HTMLElement>('button:not([disabled]), a[href], input:not([disabled]), [tabindex="0"]')].filter(n => n.getClientRects().length);
      const first = focusable[0], last = focusable[focusable.length - 1];
      if (e.shiftKey && (document.activeElement === first || !$("sidebar").contains(document.activeElement))) { e.preventDefault(); last?.focus(); }
      else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first?.focus(); }
    }
  });
  matchMedia("(max-width: 767px)").addEventListener("change", () => closeDrawer());
  scroller.addEventListener("scroll", () => {
    const v = current(); if (!v || route !== "session") return;
    v.scroll = scroller.scrollTop; v.bottom = nearBottom();
    if (v.bottom) { jump.hidden = true; markRead(v.id); }
  }, { passive: true });
  jump.addEventListener("click", () => { scroller.scrollTop = scroller.scrollHeight; jump.hidden = true; const v = current(); if (v) { v.bottom = true; markRead(v.id); } });

  function setHeader(title: string, subtitle = ""): void {
    $("workspace-title").textContent = title; $("workspace-subtitle").textContent = subtitle;
    $("rename-current").hidden = route !== "session" || !selected;
  }
  function updateComposer(): void {
    const v = current();
    const mode = v?.draft.mode ?? "chat";
    const busy = !!v && [...v.pending.values()].some(p => p.status === "sending");
    const running = v?.requests.find(r => activeChat.has(r.state));
    $("task-fields").hidden = mode !== "task";
    $("mode-chat").setAttribute("aria-pressed", String(mode === "chat"));
    $("mode-task").setAttribute("aria-pressed", String(mode === "task"));
    input.placeholder = mode === "task" ? "描述任务目标，svior 将在后台持续执行…" : "向 svior 发送消息…";
    input.setAttribute("aria-label", mode === "task" ? "后台任务目标" : "消息");
    send.textContent = mode === "task" ? "创建任务 ↗" : busy ? "提交中…" : "发送 ↑";
    send.disabled = !v || !input.value.trim() || (mode === "chat" && (!!running || busy || [...v.pending.values()].some(p => p.status === "accepted"))) || (mode === "task" && v.root.dataset.taskSending === "true");
    $("composer-hint").textContent = mode === "task" ? "任务独立运行，切换会话不会中断。" : running ? `${human(running.state)} · 可继续编辑草稿，或切换会话。` : "Enter 发送 · Shift + Enter 换行";
    $("composer-label").textContent = mode === "task" ? "后台任务" : "对话";
  }
  function restoreComposer(v: View): void {
    input.value = v.draft.mode === "task" ? v.draft.taskGoal : v.draft.text;
    titleInput.value = v.draft.title; acceptanceInput.value = v.draft.acceptance;
    resizeInput(); updateComposer();
  }
  function resizeInput(): void { input.style.height = "auto"; input.style.height = `${Math.min(input.scrollHeight, 200)}px`; }
  input.addEventListener("input", () => { const v = current(); if (!v) return; if (v.draft.mode === "task") v.draft.taskGoal = input.value; else v.draft.text = input.value; draftSave(v); resizeInput(); updateComposer(); });
  titleInput.addEventListener("input", () => { const v = current(); if (v) { v.draft.title = titleInput.value; draftSave(v); } });
  acceptanceInput.addEventListener("input", () => { const v = current(); if (v) { v.draft.acceptance = acceptanceInput.value; draftSave(v); } });
  for (const mode of ["chat", "task"] as const) $("mode-" + mode).addEventListener("click", () => { const v = current(); if (v) { v.draft.mode = mode; draftSave(v); restoreComposer(v); input.focus(); } });
  let composing = false;
  input.addEventListener("compositionstart", () => { composing = true; }); input.addEventListener("compositionend", () => { composing = false; });
  input.addEventListener("keydown", e => { if (e.key === "Enter" && !e.shiftKey && !e.isComposing && !composing && e.keyCode !== 229) { e.preventDefault(); if (!send.disabled) composer.requestSubmit(); } });
  composer.addEventListener("submit", e => { e.preventDefault(); if (send.disabled) return; const v = current(); if (v) { if (v.draft.mode === "task") void submitTask(v); else void submitChat(v); } });

  async function createSession(): Promise<void> {
    if (creating) return; creating = true; newButton.disabled = true;
    try { const s = await api("POST", "/api/sessions") as Session; sessions.set(s.id, s); renderSessions(); routeTo(sessionHash(s.id)); }
    catch (e) { notice((e as Error).message, true); }
    finally { creating = false; newButton.disabled = false; }
  }
  newButton.addEventListener("click", () => void createSession());
  moreSessions.addEventListener("click", () => void loadSessions(true));
  $("rename-current").addEventListener("click", () => { if (selected) rename(selected); });
  function rename(id: string): void {
    const s = sessions.get(id); if (!s) return;
    const dialog = $("rename-dialog") as HTMLDialogElement;
    const name = $("rename-input") as HTMLInputElement; name.value = s.title;
    dialog.dataset.session = id; dialog.showModal(); name.focus(); name.select();
  }
  $("rename-cancel").addEventListener("click", () => ($("rename-dialog") as HTMLDialogElement).close());
  $("rename-form").addEventListener("submit", e => { e.preventDefault(); void (async () => {
    const dialog = $("rename-dialog") as HTMLDialogElement, id = dialog.dataset.session!;
    const value = ($("rename-input") as HTMLInputElement).value.trim(); if (!value) return;
    const b = $("rename-save") as HTMLButtonElement; b.disabled = true;
    try { const s = await api("PATCH", `/api/sessions/${encodeURIComponent(id)}`, { title: value }) as Session; sessions.set(id, { ...sessions.get(id), ...s, id, title: s.title ?? value } as Session); renderSessions(); if (selected === id && route === "session") setHeader(s.title ?? value, "会话内容持续保存在本机"); dialog.close(); }
    catch (e) { notice((e as Error).message, true); }
    finally { b.disabled = false; }
  })(); });

  async function loadSessions(more = false): Promise<void> {
    if (sessionBusy) return; sessionBusy = true;
    try {
      const page = await api("GET", `/api/sessions?limit=40${more && sessionCursor ? `&cursor=${encodeURIComponent(sessionCursor)}` : ""}`) as Page<Session>;
      for (const s of page.items) {
        if (readTimes[s.id] == null) readTimes[s.id] = sessions.has(s.id) ? stamp(sessions.get(s.id)!.updated_at) : Date.now();
        sessions.set(s.id, s);
      }
      saveLocal("svior.read-times", readTimes);
      if (more || !sessionsLoaded) sessionCursor = page.next_cursor ?? null;
      sessionsLoaded = true;
      renderSessions(); $("session-error").hidden = true;
    } catch (e) { $("session-error").hidden = false; $("session-error").textContent = `会话列表暂不可用：${(e as Error).message}`; }
    finally { sessionBusy = false; moreSessions.disabled = false; }
  }
  function renderSessions(): void {
    const ordered = [...sessions.values()].sort((a, b) => stamp(b.updated_at) - stamp(a.updated_at) || b.id.localeCompare(a.id));
    let index = 0;
    for (const s of ordered) {
      let row = rows.get(s.id);
      if (!row) {
        const title = el("span", "session-title", s.title), activity = el("span", "session-activity");
        const choose = button("", "session-select", () => routeTo(sessionHash(s.id))); choose.append(title, activity);
        const menu = button("···", "session-menu", () => rename(s.id)); menu.setAttribute("aria-label", `重命名 ${s.title}`);
        const node = el("div", "session-row"); node.append(choose, menu);
        row = { node, title, activity, choose }; rows.set(s.id, row);
      }
      row.title.textContent = s.title || "新对话"; row.choose.title = s.title; row.choose.setAttribute("aria-current", selected === s.id && route === "session" ? "page" : "false");
      row.node.classList.toggle("selected", selected === s.id && route === "session");
      row.node.classList.toggle("unread", readTimes[s.id] != null && stamp(s.updated_at) > readTimes[s.id] && (s.id !== selected || route !== "session" || !current()?.bottom));
      const v = views.get(s.id);
      const waiting = approvals.some(a => belongs(a, s.id)) || Number(s.pending_approvals ?? 0) > 0;
      const chatting = selected === s.id && route === "session" ? v?.requests.some(r => activeChat.has(r.state)) || Number(s.active_requests ?? 0) > 0 : Number(s.active_requests ?? s.requests_active ?? 0) > 0;
      const state = waiting ? "待审批" : chatting ? "处理中" : Number(s.active_tasks ?? s.tasks_active ?? 0) > 0 ? "任务中" : "";
      row.activity.textContent = state; row.activity.hidden = !state;
      row.node.querySelector(".session-menu")?.setAttribute("aria-label", `重命名 ${s.title}`);
      if (sessionList.children[index] !== row.node) sessionList.insertBefore(row.node, sessionList.children[index] ?? null); index++;
    }
    moreSessions.hidden = !sessionCursor; $("session-empty").hidden = !!ordered.length;
  }

  async function navigate(): Promise<void> {
    const navigation = ++navigationVersion;
    rememberScroll();
    const match = location.hash.match(/^#\/?session\/([^/?]+)/);
    const page = location.hash.match(/^#\/?page\/([^/?]+)/);
    closeDrawer();
    $("workspace").hidden = false; globalRoot.hidden = true; $("pages").hidden = true;
    if (page) {
      route = "secondary"; $("workspace").hidden = true; composer.hidden = true; scroller.hidden = true; jump.hidden = true;
      options.secondary(decodeURIComponent(page[1])); setHeader(document.querySelector(`#nav button[data-page="${CSS.escape(decodeURIComponent(page[1]))}"]`)?.textContent || "设置");
      $("pages").hidden = false; renderSessions(); return;
    }
    if (location.hash === "#/tasks") {
      route = "tasks"; $("workspace").hidden = true; composer.hidden = true; scroller.hidden = true; jump.hidden = true; globalRoot.hidden = false;
      options.secondary(null); setHeader("全部任务与审批", "来自所有会话、QQ 与自主探索"); renderSessions(); renderGlobal(); await loadGlobal(); return;
    }
    options.secondary(null); route = "session"; scroller.hidden = false; composer.hidden = false;
    if (!match) {
      if (!sessions.size) await loadSessions();
      if (navigation !== navigationVersion) return;
      const last = readLocal<string | null>("svior.selected-session", null);
      const id = last && sessions.has(last) ? last : [...sessions.values()][0]?.id;
      if (id) { history.replaceState(null, "", sessionHash(id)); await navigate(); }
      else { await createSession(); }
      return;
    }
    let id: string;
    try { id = decodeURIComponent(match[1]); } catch { id = ""; }
    if (!sessions.has(id)) {
      await loadSessions();
      // A linked session may be on a later page; fetch its metadata without guessing a fallback route.
      if (!sessions.has(id)) {
        try { const s = await api("GET", `/api/sessions/${encodeURIComponent(id)}`) as Session; if (s.id) sessions.set(id, s); }
        catch { /* Message query below verifies a valid linked session even if no metadata endpoint is exposed. */ }
      }
    }
    if (navigation !== navigationVersion) return;
    selected = id; const v = view(id);
    saveLocal("svior.selected-session", id);
    scroller.replaceChildren(v.root);
    setHeader(sessions.get(id)?.title || "对话", "会话内容持续保存在本机");
    restoreComposer(v); renderView(v); renderSessions();
    if (v.loaded) { scroller.scrollTop = v.bottom ? scroller.scrollHeight : v.scroll; }
    else { scroller.scrollTop = 0; }
    markRead(id); await loadView(v);
  }
  window.addEventListener("hashchange", () => void navigate());
  $("all-tasks").addEventListener("click", () => routeTo("#/tasks"));
  const openSecondary = (id: string) => routeTo(`#/page/${encodeURIComponent(id)}`);

  async function loadView(v: View): Promise<void> {
    if (v.busy) return; v.busy = true;
    try {
      const [mp, rp, tp] = await Promise.all([
        api("GET", `/api/sessions/${encodeURIComponent(v.id)}/messages?before=0&limit=50`) as Promise<Page<Message>>,
        api("GET", `/api/sessions/${encodeURIComponent(v.id)}/requests`) as Promise<Page<Data>>,
        api("GET", `/api/sessions/${encodeURIComponent(v.id)}/tasks?limit=30`) as Promise<Page<Data>>,
      ]);
      // Reconcile missed events across more than one page after a long disconnect.
      // The initial visit remains bounded; older history still loads on demand.
      const knownNewest = Math.max(0, ...[...v.messages.keys()].map(Number).filter(Number.isFinite));
      let catchup = mp;
      while (v.loaded && knownNewest && catchup.next_cursor && catchup.items.length && Math.min(...catchup.items.map(m => Number(m.id))) > knownNewest) {
        const previous = catchup.next_cursor;
        catchup = await api("GET", `/api/sessions/${encodeURIComponent(v.id)}/messages?limit=50&before=${encodeURIComponent(previous)}`) as Page<Message>;
        for (const m of catchup.items) v.messages.set(String(m.id), m);
        if (catchup.next_cursor === previous) break;
      }
      for (const m of mp.items) v.messages.set(String(m.id), m);
      if (!v.loaded) v.cursor = mp.next_cursor ?? null;
      for (const t of tp.items) v.tasks.set(String(t.id), t);
      if (!v.loaded) v.taskCursor = tp.next_cursor ?? null;
      v.requests = rp.items; v.error = "";
      for (const p of [...v.pending.values()]) {
        const request = rp.items.find(r => r.client_request_id === p.id || r.id === p.id || r.request_id === p.id);
        const found = mp.items.find(m => String(m.id) === String(p.messageId) || m.client_request_id === p.id || m.request_id === p.id || request && (m.request_id === request.id || m.request_id === request.request_id || String(m.id) === String(request.message_id)));
        if (found || request) {
          if (found) v.pending.delete(p.id);
          else if (request?.message_id) {
            v.messages.set(String(request.message_id), { id: request.message_id, direction: "in", text: p.text, ts: p.ts / 1000, request_id: request.id ?? request.request_id });
            v.pending.delete(p.id);
          } else if (request) { p.status = "accepted"; p.messageId = request.message_id; }
          if (v.draft.text === p.text) { v.draft.text = ""; draftSave(v); if (v.id === selected && input.value === p.text && v.draft.mode === "chat") { input.value = ""; resizeInput(); } }
        }
      }
      pendingSave(v);
      const first = !v.loaded; v.loaded = true;
      renderView(v); renderSessions();
      if (selected === v.id && route === "session") {
        updateComposer();
        if (first && v.bottom) scroller.scrollTop = scroller.scrollHeight;
      }
      if (selected === v.id && route === "session" && !document.hidden) for (const t of v.tasks.values()) if (taskOpen.has(String(t.id)) || !terminal.has(String(t.state))) void loadTaskDetail(String(t.id), v);
    } catch (e) {
      v.error = (e as Error).message; renderView(v);
      if (selected === v.id && route === "session") updateComposer();
    } finally { v.busy = false; }
  }
  async function loadOlder(id: string): Promise<void> {
    const v = view(id); if (!v.cursor || v.olderBusy) return; v.olderBusy = true;
    const b = v.root.querySelector(".older") as HTMLButtonElement; b.disabled = true; b.textContent = "正在加载…";
    try { const p = await api("GET", `/api/sessions/${encodeURIComponent(id)}/messages?limit=50&before=${encodeURIComponent(v.cursor)}`) as Page<Message>; for (const m of p.items) v.messages.set(String(m.id), m); v.cursor = p.next_cursor ?? null; renderView(v, true); }
    catch (e) { notice((e as Error).message, true); }
    finally { v.olderBusy = false; b.disabled = false; b.textContent = "加载更早消息"; }
  }
  async function loadMoreTasks(v: View): Promise<void> {
    if (!v.taskCursor) return;
    try { const page = await api("GET", `/api/sessions/${encodeURIComponent(v.id)}/tasks?limit=30&cursor=${encodeURIComponent(v.taskCursor)}`) as Page<Data>; for (const t of page.items) v.tasks.set(String(t.id), t); v.taskCursor = page.next_cursor ?? null; renderView(v); }
    catch (e) { notice((e as Error).message, true); }
  }
  // Task progress changes text in place. Preserve native <details> state and focused
  // controls while replacing only a changed code block (whose copy handler owns its text).
  function patchTask(old: HTMLElement, next: HTMLElement): void {
    const patch = (a: Node, b: Node): void => {
      if (a.nodeType !== b.nodeType || a.nodeName !== b.nodeName) { a.parentNode?.replaceChild(b, a); return; }
      if (!(a instanceof HTMLElement) || !(b instanceof HTMLElement)) { if (a.textContent !== b.textContent) a.textContent = b.textContent; return; }
      if (a.classList.contains("code-block") && a.textContent !== b.textContent) { a.replaceWith(b); return; }
      for (const attr of [...a.attributes]) if (attr.name !== "open" && !b.hasAttribute(attr.name)) a.removeAttribute(attr.name);
      for (const attr of [...b.attributes]) if (attr.name !== "open" && a.getAttribute(attr.name) !== attr.value) a.setAttribute(attr.name, attr.value);
      const oldChildren = [...a.childNodes], nextChildren = [...b.childNodes];
      for (let i = 0; i < nextChildren.length; i++) {
        const incoming = nextChildren[i];
        const identity = (n: Node): string => n instanceof HTMLDetailsElement ? `details:${n.querySelector("summary")?.textContent}` : n instanceof HTMLButtonElement ? `button:${n.textContent}` : `${n.nodeName}:${n instanceof HTMLElement ? n.className : ""}`;
        let existing = a.childNodes[i];
        if (existing && identity(existing) !== identity(incoming)) {
          const match = oldChildren.find(n => n.parentNode === a && identity(n) === identity(incoming) && ![...a.childNodes].slice(0, i).includes(n));
          if (match) { a.insertBefore(match, existing); existing = match; }
          else { a.insertBefore(incoming, existing); continue; }
        }
        if (existing) patch(existing, incoming); else a.append(incoming);
      }
      while (a.childNodes.length > nextChildren.length) a.lastChild?.remove();
    };
    patch(old, next);
  }
  function syncNodes(root: HTMLElement, cache: Map<string, { signature: string; node: HTMLElement }>, items: { key: string; signature: string; make: () => HTMLElement }[]): boolean {
    const keep = new Set(items.map(i => i.key)); let changed = false;
    for (const [key, old] of cache) if (!keep.has(key)) { old.node.remove(); cache.delete(key); changed = true; }
    items.forEach((item, index) => {
      let old = cache.get(item.key);
      if (!old || old.signature !== item.signature) {
        const next = item.make();
        if (old?.node.classList.contains("task-card")) { patchTask(old.node, next); old.signature = item.signature; }
        else { if (old) old.node.replaceWith(next); old = { signature: item.signature, node: next }; }
        cache.set(item.key, old); changed = true;
      }
      if (root.children[index] !== old.node) { root.insertBefore(old.node, root.children[index] ?? null); changed = true; }
    }); return changed;
  }
  function renderView(v: View, prepend = false): void {
    const visible = selected === v.id && route === "session";
    const bottom = visible ? nearBottom() : v.bottom;
    const oldHeight = visible ? scroller.scrollHeight : 0, oldTop = visible ? scroller.scrollTop : v.scroll;
    const anchor = visible && !bottom ? [...v.timeline.children].find(n => n.getBoundingClientRect().bottom > scroller.getBoundingClientRect().top) as HTMLElement | undefined : undefined;
    const anchorY = anchor?.getBoundingClientRect().top;
    const items: { key: string; signature: string; ts: number; make: () => HTMLElement }[] = [];
    const requests = new Map(v.requests.map(r => [r.id ?? r.request_id, r]));
    const hasReply = new Set([...v.messages.values()]
      .filter(m => m.direction === "out" && m.request_id && !(m.task_id && v.tasks.has(String(m.task_id))))
      .map(m => m.request_id));
    for (const m of v.messages.values()) {
      // A task completion notice is represented by its durable task card.
      if (m.task_id && v.tasks.has(String(m.task_id)) && m.direction !== "in") continue;
      const request = m.request_id ? requests.get(m.request_id) : undefined;
      const state = failedChat.has(request?.state) ? request?.state : m.state;
      const failure = failedChat.has(state) ? state : undefined;
      const key = "m:" + m.id, ts = stamp(m.ts);
      items.push({ key, signature: JSON.stringify([m, failure]), ts,
        make: () => m.direction === "out" && failure ? requestRow(failure, m.text) : messageNode(m) });
      if (m.direction === "in" && failure && !hasReply.has(m.request_id)) {
        const error = request?.error || request?.error_message;
        items.push({ key: key + ":failure", signature: JSON.stringify([failure, error]), ts,
          make: () => requestRow(failure, error) });
      }
    }
    for (const p of v.pending.values()) items.push({ key: "p:" + p.id, signature: JSON.stringify(p), ts: p.ts, make: () => pendingNode(v, p) });
    for (const t of v.tasks.values()) items.push({ key: "t:" + t.id, signature: JSON.stringify([t, details.get(String(t.id))]), ts: stamp(t.created_at), make: () => taskCard(t, v) });
    for (const event of autoDecisions) {
      if (!belongs(event, v.id)) continue;
      items.push({ key: `auto:${event.id}`, signature: JSON.stringify(event), ts: stamp(event.ts),
        make: () => disclosure("Auto 已允许 · 工作区只读查询", el("pre", "detail", full(event.payload))) });
    }
    items.sort((a, b) => a.ts - b.ts || a.key.localeCompare(b.key, undefined, { numeric: true }));
    if (v.taskCursor) items.push({ key: "more-tasks", signature: String(v.taskCursor), ts: Infinity, make: () => button("加载更多会话任务", "btn small", () => void loadMoreTasks(v)) });
    if (!items.length && !v.error && v.loaded) items.push({ key: "empty", signature: "empty", ts: 0, make: emptyView });
    const changed = syncNodes(v.timeline, v.nodes, items);
    (v.root.querySelector(".older") as HTMLElement).hidden = !v.cursor;
    const waiting = approvals.filter(a => belongs(a, v.id));
    renderApprovals(v.approvals, waiting);
    const states = v.requests.filter(r => activeChat.has(r.state));
    const statusSignature = JSON.stringify([states, v.error, v.loaded]);
    if (v.status.dataset.signature !== statusSignature) {
      v.status.dataset.signature = statusSignature;
      v.status.replaceChildren();
      if (!v.loaded && !v.error) v.status.append(el("span", "muted", "正在读取会话…"));
      if (v.error) {
        const error = el("div", "inline-error", `无法读取会话：${v.error}`);
        error.append(button("重新读取", "text-button", () => void loadView(v)), button("返回可用会话", "text-button", () => routeTo("#/")));
        v.status.append(error);
      }
      for (const r of states) v.status.append(requestRow(r.state, r.error || r.error_message));
    }
    if (visible) {
      const running = v.requests.find(r => activeChat.has(r.state));
      setHeader(sessions.get(v.id)?.title || "对话", running ? human(running.state) : "会话内容持续保存在本机");
      if (changed) {
        if (prepend) scroller.scrollTop = oldTop + scroller.scrollHeight - oldHeight;
        else if (bottom) { scroller.scrollTop = scroller.scrollHeight; jump.hidden = true; markRead(v.id); }
        else {
          scroller.scrollTop = oldTop;
          if (anchor?.isConnected && anchorY !== undefined) scroller.scrollTop += anchor.getBoundingClientRect().top - anchorY;
          jump.hidden = false;
        }
      }
    }
  }
  function requestRow(state: string, error?: string): HTMLElement {
    const row = el("div", `request-row${failedChat.has(state) ? " request-error" : ""}`);
    const fallback: Record<string, string> = {
      interrupted: "请求已中断。可重新发送一条消息。",
      failed: "本次请求未能完成。可重新发送一条消息。",
      waiting_approval: "请处理下方审批，随后继续。",
    };
    row.append(badge(state), el("span", "", error || fallback[state] || "svior 正在处理，完成后将显示完整回复。"));
    return row;
  }
  function emptyView(): HTMLElement {
    const root = el("div", "empty-conversation");
    root.append(el("div", "empty-mark", "s"), el("p", "eyebrow", "YOUR PERSONAL AGENT"), el("h2", "", "今天，一起完成什么？"), el("p", "empty-description", "从一个想法开始，或把一个目标交给 svior。"));
    const examples = el("div", "prompt-examples");
    for (const text of ["帮我理清今天的工作重点", "把一个复杂目标拆成行动计划", "介绍你能为我做什么"]) examples.append(button(text + " ↗", "example-prompt", () => { const v = current(); if (v) { v.draft.text = text; v.draft.mode = "chat"; draftSave(v); restoreComposer(v); input.focus(); } }));
    root.append(examples); return root;
  }
  function messageNode(m: Message): HTMLElement {
    const user = m.direction === "in" || m.role === "user";
    const root = el("article", `message ${user ? "user-message" : "assistant-message"}`);
    const meta = el("div", "message-meta"); meta.append(el("span", "message-author", user ? "你" : "svior"), el("time", "", time(m.ts)));
    root.append(meta, user ? el("div", "user-content", m.text) : markdown(m.text));
    const copy = button("复制", "text-button message-copy", () => void copyText(m.text, copy)); copy.setAttribute("aria-label", user ? "复制消息" : "复制回复"); root.append(copy); return root;
  }
  function pendingNode(v: View, p: Pending): HTMLElement {
    const node = messageNode({ id: p.id, direction: "in", text: p.text, ts: p.ts / 1000 });
    const state = el("div", "pending-state", p.status === "sending" ? "正在提交…" : p.status === "accepted" ? "已接收，等待处理" : p.error || "发送失败，正文已保留。");
    if (p.status === "failed") state.append(button("重试原请求", "text-button", () => void submitChat(v, p)));
    node.append(state); return node;
  }
  async function submitChat(v: View, retry?: Pending): Promise<void> {
    if ([...v.pending.values()].some(p => p.status === "sending") || v.requests.some(r => activeChat.has(r.state))) return;
    const text = retry?.text ?? v.draft.text; if (!text.trim()) return;
    const p: Pending = retry ?? [...v.pending.values()].find(item => item.status === "failed" && item.text === text) ?? { id: uuid(), text, ts: Date.now(), status: "sending" };
    p.status = "sending"; p.error = ""; v.pending.set(p.id, p); pendingSave(v); renderView(v); updateComposer();
    try {
      const result = await api("POST", "/api/chat", { session_id: v.id, text: p.text, client_request_id: p.id }) as Data;
      if (result.ok === false) throw new Error(result.error || result.message || "请求未被接收");
      p.status = "accepted"; p.messageId = result.message_id;
      if (result.request_id) v.requests = [...v.requests.filter(r => r.id !== result.request_id), { id: result.request_id, client_request_id: p.id, message_id: result.message_id, state: result.state ?? "queued" }];
      if (v.draft.text === p.text) { v.draft.text = ""; draftSave(v); if (selected === v.id && input.value === p.text && v.draft.mode === "chat") { input.value = ""; resizeInput(); } }
      if (result.message_id) { v.messages.set(String(result.message_id), { id: result.message_id, direction: "in", text: p.text, ts: p.ts / 1000, request_id: result.request_id }); v.pending.delete(p.id); }
      pendingSave(v); renderView(v); await loadView(v); void loadSessions();
    } catch (e) { p.status = "failed"; p.error = `提交失败：${(e as Error).message}`; pendingSave(v); renderView(v); notice(p.error, true); }
    finally { if (selected === v.id) updateComposer(); }
  }
  async function submitTask(v: View): Promise<void> {
    if (v.root.dataset.taskSending === "true") return;
    const goal = v.draft.taskGoal.trim(); if (!goal) return;
    const values = { goal, title: v.draft.title.trim(), acceptance: v.draft.acceptance.split(/[;；\n]+/).map(s => s.trim()).filter(Boolean) };
    const signature = JSON.stringify(values);
    if (!v.draft.taskKey || v.draft.taskSignature !== signature) { v.draft.taskKey = uuid(); v.draft.taskSignature = signature; }
    const key = v.draft.taskKey; draftSave(v); v.root.dataset.taskSending = "true"; updateComposer();
    try {
      const result = await api("POST", "/api/tasks", { ...values, session_id: v.id, dedupe_key: key }) as Data;
      if (result.ok === false) throw new Error(result.error || "创建任务失败");
      const t = result.task ?? result; if (t.id) v.tasks.set(String(t.id), t);
      if (v.draft.taskGoal.trim() === goal && v.draft.title.trim() === values.title && JSON.stringify(v.draft.acceptance.split(/[;；\n]+/).map(s => s.trim()).filter(Boolean)) === JSON.stringify(values.acceptance)) {
        v.draft.taskGoal = ""; v.draft.title = ""; v.draft.acceptance = ""; v.draft.taskKey = undefined; draftSave(v); if (selected === v.id && v.draft.mode === "task") restoreComposer(v);
      }
      notice("任务已创建，将在当前会话中持续更新。"); renderView(v); await loadView(v); void loadSessions();
    } catch (e) { notice(`创建失败，草稿已保留：${(e as Error).message}`, true); }
    finally { delete v.root.dataset.taskSending; if (selected === v.id) updateComposer(); }
  }

  function taskCard(t: Data, v?: View): HTMLElement {
    const id = String(t.id), d = details.get(id);
    const root = el("article", "task-card"); root.dataset.task = id;
    const head = el("div", "task-heading"); head.append(el("span", "task-icon", "↗"), el("span", "eyebrow", "后台任务"), badge(t.state));
    root.append(head, el("h3", "", t.title || "后台任务"), el("p", "task-goal", t.goal || ""));
    const meta = el("div", "task-meta");
    meta.append(el("span", "", `${t.created_at ? time(t.created_at) : ""}${d?.phase ? ` · ${human(d.phase)}` : ""}`));
    root.append(meta);
    if (t.result) root.append(disclosure("最终结果", markdown(full(t.result))));
    if (t.error || t.last_error) root.append(el("p", "inline-error", full(t.error || t.last_error)));
    const detail = disclosure("计划、执行记录与验收证据", el("div", "task-detail")); detail.open = taskOpen.has(id);
    const content = detail.lastElementChild as HTMLElement;
    if (d) {
      content.append(el("p", "muted", `当前阶段：${human(d.phase)} · ${human(d.status)}`));
      for (const stage of d.stages ?? []) {
        const part = el("section", "task-stage"); part.append(el("h4", "", `${human(stage.role)} · ${human(stage.status)}`));
        if (stage.plan) part.append(disclosure("执行计划", el("pre", "detail", full(stage.plan))));
        if (stage.result?.output) part.append(markdown(full(stage.result.output)));
        if (stage.evidence) part.append(disclosure("验收证据", el("pre", "detail", full(stage.evidence))));
        if (stage.error) part.append(el("pre", "detail inline-error", full(stage.error)));
        part.append(disclosure("完整阶段记录", el("pre", "detail", full(stage)))); content.append(part);
      }
      if (!d.stages?.length) content.append(el("p", "muted", "尚无执行记录。"));
      content.append(disclosure("完整任务详情", el("pre", "detail", full(d))));
    } else content.append(el("p", "muted", detailBusy.has(id) ? "正在读取…" : "展开后读取完整持久化详情。"));
    detail.addEventListener("toggle", () => { if (detail.open) { taskOpen.add(id); if (!details.has(id)) void loadTaskDetail(id, v); } else taskOpen.delete(id); });
    root.append(detail);
    const controls = el("div", "task-controls");
    if (!terminal.has(String(t.state))) for (const [endpoint, label] of [["cancel", "取消任务"], ["takeover", "人工接管"]]) {
      const b = button(label, "btn small", () => void (async () => {
        b.disabled = true;
        try { const result = await api("POST", `/api/tasks/${encodeURIComponent(id)}/${endpoint}`) as Data; notice(result.ok ? (endpoint === "cancel" ? "已请求取消任务。" : "已请求人工接管。") : "任务状态已变化，操作未执行。", !result.ok); if (v) await loadView(v); else await loadGlobal(); void loadTaskDetail(id, v); }
        catch (e) { notice((e as Error).message, true); } finally { b.disabled = false; }
      })()); controls.append(b);
    }
    if (!v) {
      const sid = webSessionFor(t);
      if (sid) controls.append(button("打开来源会话", "text-button", () => routeTo(sessionHash(sid))));
      else controls.append(el("span", "muted", `来源：${t.origin?.channel || t.session_id || "后台"}`));
    }
    root.append(controls); return root;
  }
  async function loadTaskDetail(id: string, v?: View): Promise<void> {
    if (detailBusy.has(id)) return; detailBusy.add(id);
    try {
      const d = await api("GET", `/api/tasks/${encodeURIComponent(id)}`) as Data;
      if (!d.task && !d.stages) throw new Error("任务详情暂不可用");
      details.set(id, d);
      if (d.task?.id) {
        for (const cached of views.values()) if (cached.tasks.has(id)) cached.tasks.set(id, d.task);
        if (globalTasks.has(id)) globalTasks.set(id, d.task);
      }
      if (v) renderView(v); if (route === "tasks") renderGlobal();
    }
    catch (e) { notice((e as Error).message, true); }
    finally { detailBusy.delete(id); }
  }
  function webSessionFor(item: Data): string | null {
    if (item.web_session_id) return String(item.web_session_id);
    const raw = String(item.session_id || "");
    if (sessions.has(raw)) return raw;
    if (raw.startsWith("local:web:")) return raw.slice(10);
    if (raw.startsWith("web:")) return raw.slice(4);
    const chat = String(item.origin?.chat_id || item.chat_id || "");
    if (chat.startsWith("web:")) return chat.slice(4);
    if (raw === "local" || chat === "desktop" || raw === "legacy") return "legacy";
    return null;
  }
  function belongs(item: Data, id: string): boolean { return webSessionFor(item) === id || item.task_id && views.get(id)?.tasks.has(String(item.task_id)) || false; }
  function approvalNode(a: Data): HTMLElement {
    const root = el("article", "approval-card"); root.append(el("div", "eyebrow", "需要你的决定"), el("h3", "", a.summary || "工具执行请求"));
    const detail = disclosure("查看完整请求", el("pre", "detail", full(a.detail ?? a))); detail.open = approvalOpen.has(String(a.id));
    detail.addEventListener("toggle", () => { if (detail.open) approvalOpen.add(String(a.id)); else approvalOpen.delete(String(a.id)); }); root.append(detail);
    const controls = el("div", "row");
    for (const allow of [true, false]) {
      const b = button(allow ? "允许执行" : "拒绝", allow ? "btn primary small" : "btn small", () => void (async () => {
        controls.querySelectorAll("button").forEach(n => { n.disabled = true; });
        try {
          const result = await api("POST", `/api/approvals/${encodeURIComponent(a.id)}/resolve`, { allow, ...(route === "session" && selected ? { session_id: selected } : {}) }) as Data;
          const applied = result.ok === true;
          notice(applied ? humanApproval(result.decision, allow) : "审批已过期、已被处理或不存在；本次决定未生效。", !applied);
          if (applied) { approvals = approvals.filter(item => item.id !== a.id); for (const v of views.values()) renderView(v); renderGlobal(); }
          wake();
        } catch (e) { notice((e as Error).message, true); }
        finally { if (controls.isConnected) controls.querySelectorAll("button").forEach(n => { n.disabled = false; }); }
      })()); controls.append(b);
    }
    const sid = webSessionFor(a); if (route === "tasks" && sid) controls.append(button("打开会话", "text-button", () => routeTo(sessionHash(sid))));
    root.append(controls); return root;
  }
  function humanApproval(decision: unknown, allow: boolean): string {
    if (decision === false || ["deny", "denied", "reject", "rejected"].includes(String(decision))) return "审批已拒绝。";
    if (decision === true || ["allow", "allowed", "approve", "approved"].includes(String(decision))) return "审批已允许。";
    return allow ? "审批已允许。" : "审批已拒绝。";
  }
  // Independent keyed caches per approval container preserve expanded requests across polling.
  const approvalCaches = new WeakMap<HTMLElement, typeof approvalNodes>();
  function renderApprovals(root: HTMLElement, list: Data[]): void {
    let cache = approvalCaches.get(root); if (!cache) { cache = new Map(); approvalCaches.set(root, cache); }
    syncNodes(root, cache, list.map(a => ({ key: String(a.id), signature: JSON.stringify(a), make: () => approvalNode(a) })));
  }
  function updateSnapshot(s: Data): void {
    const decisions = (s.events ?? []).filter((event: Data) => event.kind === "tool_decision" && event.payload?.decision_source === "auto_rule").slice(0, 30);
    const signature = JSON.stringify([s.approvals ?? [], decisions]);
    if (signature !== lastSnapshot) { lastSnapshot = signature; approvals = s.approvals ?? []; autoDecisions = decisions; for (const v of views.values()) renderView(v); renderGlobal(); renderSessions(); }
    $("approval-count").textContent = approvals.length ? String(approvals.length) : ""; $("approval-count").hidden = !approvals.length;
  }
  async function loadGlobal(more = false): Promise<void> {
    if (globalBusy) return; globalBusy = true; globalMore.disabled = true;
    try { const page = await api("GET", `/api/tasks?limit=30${more && globalCursor ? `&cursor=${encodeURIComponent(globalCursor)}` : ""}`) as Page<Data>; for (const t of page.items) globalTasks.set(String(t.id), t); if (more || !globalLoaded) globalCursor = page.next_cursor ?? null; globalLoaded = true; renderGlobal(); for (const [id, task] of globalTasks) if (taskOpen.has(id) || !terminal.has(String(task.state))) void loadTaskDetail(id); }
    catch (e) { notice(`任务列表读取失败：${(e as Error).message}`, true); }
    finally { globalBusy = false; globalMore.disabled = false; }
  }
  globalMore.addEventListener("click", () => void loadGlobal(true));
  function renderGlobal(): void {
    if (route !== "tasks") return;
    renderApprovals(globalApprovalRoot, approvals);
    $("global-approval-empty").hidden = !!approvals.length;
    syncNodes(globalTaskRoot, globalTaskNodes, [...globalTasks.values()].sort((a, b) => stamp(b.created_at) - stamp(a.created_at)).map(t => ({ key: String(t.id), signature: JSON.stringify([t, details.get(String(t.id))]), make: () => taskCard(t) })));
    $("global-task-empty").hidden = !!globalTasks.size; globalMore.hidden = !globalCursor;
  }
  async function refresh(): Promise<void> {
    if (refreshBusy || document.hidden) return; refreshBusy = true;
    try { await Promise.all([loadSessions(), route === "session" && selected ? loadView(view(selected)) : route === "tasks" ? loadGlobal() : Promise.resolve()]); }
    finally { refreshBusy = false; }
  }
  function wake(): void { window.clearTimeout(wakeTimer); wakeTimer = window.setTimeout(() => void refresh(), 150); }
  document.addEventListener("visibilitychange", () => { if (!document.hidden) { void refresh(); if (selected && route === "session" && current()?.bottom) markRead(selected); } });
  void (async () => { await loadSessions(); await navigate(); })();
  window.setInterval(() => void refresh(), 2000);
  return { refresh, wake, updateSnapshot, openSecondary };
}
