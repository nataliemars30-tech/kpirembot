/* REN flowers — Mini App: День · Заказы · Календарь · Прогресс */
const tg = window.Telegram?.WebApp;
tg?.ready();
tg?.expand();
tg?.setHeaderColor?.("#f6f4f1");
tg?.setBackgroundColor?.("#f6f4f1");

const testMode = window.location.pathname.replace(/\/$/, "") === "/test";
const initData = tg?.initData || "";
const H = { "X-Init-Data": initData, "Content-Type": "application/json" };

let ME = null;

const BONUS_STEPS = [
  { rub: 500,  pts: 15,  name: "Росток" },
  { rub: 1000, pts: 30,  name: "Побег" },
  { rub: 1500, pts: 45,  name: "Стебель" },
  { rub: 2000, pts: 60,  name: "Лист" },
  { rub: 2500, pts: 75,  name: "Бутон" },
  { rub: 3000, pts: 90,  name: "Цветок" },
  { rub: 3500, pts: 105, name: "Соцветие" },
  { rub: 4000, pts: 120, name: "Композиция" },
  { rub: 4500, pts: 135, name: "Мастерская" },
  { rub: 5000, pts: 150, name: "Полный расцвет" },
];

const state = {
  tab: "day",
  role: "all",          // 'all' | 'my' | florist_id
  selectedDay: null,    // 'YYYY-MM-DD'
  calendarMode: "month",
  calCellHeight: 92,
  tasks: [],            // на выбранный день
  sales: [],
  statsCache: {},
};

// ── Утилиты ───────────────────────────────────────────────

async function api(path, options = {}) {
  const res = await fetch((testMode ? "/test" : "") + path, {
    ...options,
    headers: { ...H, ...options.headers },
  });
  if (res.status === 401 || res.status === 403) {
    document.body.innerHTML =
      `<div style="max-width:400px;margin:60px auto;text-align:center;color:#767068;font-family:sans-serif">` +
      `Откройте приложение из Telegram.<br>Новый сотрудник — напишите боту /start.</div>`;
    throw new Error("auth");
  }
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    throw new Error(err.detail || `Ошибка ${res.status}`);
  }
  if (options.method && options.method !== "GET") state.statsCache = {};
  return res.json();
}

const fmt = (n) => (n || 0).toLocaleString("ru-RU");
function dayLabel(ds) {
  const d = new Date(ds + "T00:00:00");
  return d.toLocaleDateString("ru-RU", { weekday: "long", day: "numeric", month: "long" });
}
function shortDay(ds) {
  const d = new Date(ds + "T00:00:00");
  return d.toLocaleDateString("ru-RU", { day: "numeric", month: "long" });
}
function addDays(ds, n) {
  const d = new Date(ds + "T00:00:00");
  d.setDate(d.getDate() + n);
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}
function esc(s) { return String(s ?? "").replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c])); }

function getBaseCap(pct) {
  if (pct >= 95) return 5000;
  if (pct >= 85) return 3500;
  if (pct >= 75) return 2000;
  return 0;
}
function rawBonusByPoints(points) {
  let bonus = 0;
  for (const s of BONUS_STEPS) if (points >= s.pts) bonus = s.rub;
  return bonus;
}
function saleMins(price) { return 15 + Math.round((price || 0) / 300); }

// назначение срочности карточки
function urgencyOf(t) {
  if (t.kind === "adhoc") return { label: "⚡ Внеплан", cls: "urg-idea" };
  if (t.mandatory || t.overdue) return { label: "Сегодня !", cls: "urg-today" };
  if (t.difficulty === "light") return { label: "Окно", cls: "urg-win" };
  return { label: "Важно", cls: "urg-imp" };
}

function isWorkingDay(fid, ds) {
  const fl = (ME.florists || []).find(f => f.id === fid);
  if (!fl || !fl.schedule_start) return true;
  const start = fl.schedule_start;
  const a = new Date(start + "T00:00:00"), b = new Date(ds + "T00:00:00");
  const diff = Math.round((b - a) / 86400000);
  return diff >= 0 && diff % 2 === 0;
}

function openModal(html) {
  document.getElementById("modalSheet").innerHTML = html;
  document.getElementById("modalBackdrop").classList.add("open");
}
function closeModal() { document.getElementById("modalBackdrop").classList.remove("open"); }

// ── Шапка и роли ──────────────────────────────────────────

function renderHeader() {
  document.getElementById("currentDateLabel").textContent =
    dayLabel(state.selectedDay || ME.today);
  document.getElementById("on-shift").textContent =
    ME.on_shift?.length ? "На смене: " + ME.on_shift.join(", ") : "Смена не открыта";

  const bar = document.getElementById("roleBar");
  if (ME.role !== "director") {
    bar.classList.add("hidden");
    if (state.role === "all" || state.role === "my") state.role = "florist";
    return;
  }
  const names = { all: "Все", my: "Мои" };
  let html = `<button class="role-btn ${state.role === "all" ? "active" : ""}" data-role="all">Все</button>`;
  html += `<button class="role-btn ${state.role === "my" ? "active" : ""}" data-role="my">Мои</button>`;
  for (const f of ME.florists) {
    const active = String(state.role) === String(f.id);
    const on = ME.on_shift?.includes(f.name) ? `<span class="on-dot"></span>` : "";
    html += `<button class="role-btn ${active ? "active" : ""}" data-role="${f.id}">${esc(f.name)} ${on}</button>`;
  }
  bar.innerHTML = html;
  bar.querySelectorAll(".role-btn").forEach(b => {
    b.onclick = () => { state.role = b.dataset.role === "my" ? "my" : b.dataset.role; render(); };
  });
}

function roleFloristId() {
  // id флориста для текущей роли (или null)
  if (state.role === "all" || state.role === "my") return null;
  return parseInt(state.role, 10);
}

// ── Загрузка данных ───────────────────────────────────────

async function loadDayData() {
  const ds = state.selectedDay;
  const data = await api(`/api/tasks?date=${ds}`);
  let tasks = data.day_tasks.filter(t => ["standard", "custom", "project", "adhoc"].includes(t.kind));
  const fid = roleFloristId();
  if (state.role === "my") tasks = tasks.filter(t => t.florist_id === ME.id || t.visibility === "private");
  else if (fid) tasks = tasks.filter(t => t.florist_id === fid);
  tasks = tasks.filter(t => fid && !isWorkingDay(fid, ds) ? false : true);
  tasks.sort((a, b) => Number(a.done) - Number(b.done) || a.scheduled_time.localeCompare(b.scheduled_time));
  state.tasks = tasks;

  const sdata = await api(`/api/sales?date=${ds}`);
  state.sales = fid ? sdata.sales.filter(s => s.florist_id === fid) : sdata.sales;

  state.statsCache = {};
  return data.notification_test;
}

async function loadStats(fid) {
  if (!state.statsCache[fid]) state.statsCache[fid] = await api(`/api/stats?florist_id=${fid}`);
  return state.statsCache[fid];
}

// ── ВИД: День ─────────────────────────────────────────────

async function renderDay() {
  const container = document.getElementById("viewContainer");
  const ds = state.selectedDay;
  const fid = roleFloristId();
  const isFlorist = ME.role !== "director" || (fid && ME.florists.find(f => f.id === fid)?.shift_staff !== false);

  const notificationTest = await loadDayData();

  const tasks = state.tasks;
  const doneCount = tasks.filter(t => t.done).length;
  const pctDone = tasks.length ? Math.round((doneCount / tasks.length) * 100) : 0;
  const taskMins = tasks.reduce((a, t) => a + (t.duration_min || 30), 0);
  const salesMins = state.sales.reduce((a, s) => a + saleMins(s.price), 0);
  const planHours = ((taskMins + salesMins) / 60).toFixed(1).replace(".0", "");

  let headerHtml = "";
  if (!isFlorist) {
    headerHtml = `
      <div class="card summary-compact">
        <div>
          <div class="summary-stat-label">Выполнено задач</div>
          <div class="summary-stat-val">${doneCount} из ${tasks.length} (${pctDone}%)</div>
        </div>
        <div style="text-align:right">
          <div class="summary-stat-label">План по времени</div>
          <div class="summary-stat-val">${planHours} ч</div>
        </div>
      </div>`;
  } else {
    const stats = await loadStats(fid || ME.id);
    const p = stats.points, base = stats.base;
    const basePct = base.total ? (base.done / base.total) * 100 : 100;
    const cap = getBaseCap(basePct);
    const bonus = Math.min(rawBonusByPoints(p.total), cap);

    const shiftMins = 660, breakMins = 60;
    const tPct = Math.min(60, Math.round((taskMins / shiftMins) * 100));
    const sPct = Math.min(30, Math.round((salesMins / shiftMins) * 100));
    const bPct = Math.round((breakMins / shiftMins) * 100);

    headerHtml = `
      <div class="card">
        <div class="shift-top-grid">
          <div class="mini-box">
            <div class="summary-stat-label">Премия (${esc(stats.florist)})</div>
            <div class="summary-stat-val">${fmt(bonus)} ₽</div>
            <div class="summary-stat-label">потолок базы: ${fmt(cap)} ₽ (${fmt(Math.floor(basePct * 10) / 10)}%)</div>
          </div>
          <div class="mini-box">
            <div class="summary-stat-label">Задачи выполнено</div>
            <div class="summary-stat-val">${doneCount} из ${tasks.length} (${pctDone}%)</div>
            <div class="summary-stat-label">план дел: ${planHours} ч</div>
          </div>
        </div>
        <div style="display:flex;justify-content:space-between;font-size:12px;font-weight:600;">
          <span>Смена 11 ч</span><span>Задачи ${taskMins} мин · Продажи ${salesMins} мин · Перерыв 1 ч</span>
        </div>
        <div class="shift-timeline-bar">
          <div class="bar-tasks" style="width:${tPct}%"></div>
          <div class="bar-sales" style="width:${sPct}%"></div>
          <div class="bar-break" style="width:${bPct}%"></div>
        </div>
        <div class="legend-inline">
          <span class="legend-item"><span class="sq" style="background:var(--task-bar)"></span>Задачи</span>
          <span class="legend-item"><span class="sq" style="background:var(--sale-bar)"></span>Продажи (по сумме)</span>
          <span class="legend-item"><span class="sq" style="background:var(--break-bar)"></span>Перерыв 1 ч</span>
        </div>
        ${state.sales.length ? `
          <div style="margin-top:10px;padding-top:8px;border-top:1px solid var(--line);">
            <div class="summary-stat-label" style="margin-bottom:4px;">Продажи за смену</div>
            ${state.sales.map(s => `
              <div style="display:flex;justify-content:space-between;font-size:12px;padding:3px 0;">
                <span><span class="sq" style="background:var(--sale-bar);margin-right:6px;"></span>${esc(s.kind)} №${s.id} (${fmt(s.price)} ₽)</span>
                <span style="color:var(--muted);font-weight:600;">~${saleMins(s.price)} мин</span>
              </div>`).join("")}
          </div>` : ""}
      </div>`;
  }

  let tasksHtml = "";
  if (!tasks.length) {
    tasksHtml = `<div class="empty-state">${isFlorist && fid && !isWorkingDay(fid, ds) ? "Выходной день — задач нет" : "На этот день задач нет"}</div>`;
  } else if (ME.role === "director" && state.role === "all") {
    const myTasks = tasks.filter(t => t.visibility === "private");
    const teamTasks = tasks.filter(t => t.visibility !== "private");
    if (myTasks.length) {
      tasksHtml += `<div class="section-title" style="margin:6px 2px;">Мои задачи 🔒</div>` + myTasks.map(taskCardHtml).join("");
    }
    if (teamTasks.length) {
      tasksHtml += `<div class="section-title" style="margin:10px 2px 6px;">Задачи команды</div>` + teamTasks.map(taskCardHtml).join("");
    }
  } else {
    tasksHtml = tasks.map(taskCardHtml).join("");
  }

  if (state.tab !== "day" || state.selectedDay !== ds || roleFloristId() !== fid) return;
  container.innerHTML = `
    <div style="display:flex;justify-content:space-between;margin-bottom:10px;">
      <button class="btn-secondary" onclick="shiftDay(-1)">‹ ${esc(shortDay(addDays(ds, -1)))}</button>
      <button class="btn-secondary" onclick="shiftDay(1)">${esc(shortDay(addDays(ds, 1)))} ›</button>
    </div>
    ${headerHtml}
    ${notificationTest && !fid ? notificationTestCard(notificationTest) : ""}
    <div class="section-head">
      <div class="section-title">Задачи · ${esc(shortDay(ds))}</div>
      ${ME.role === "director" ? `<button class="btn-primary" onclick="openNewTaskModal('${ds}')">+ Задача</button>` : ""}
    </div>
    ${tasksHtml}`;

  const testButton = container.querySelector("[data-complete-notification-test]");
  if (testButton) testButton.onclick = () => completeNotificationTest(notificationTest, testButton);
  container.querySelectorAll("[data-toggle]").forEach(b => b.onclick = (e) => { e.stopPropagation(); toggleTaskDone(b.dataset.toggle); });
  container.querySelectorAll("[data-taskmodal]").forEach(elm => elm.onclick = () => openTaskModal(elm.dataset.taskmodal));
}

function notificationTestCard(test) {
  return `
    <div class="task-item ${test.done ? "done" : ""}">
      <div class="task-row-1">
        <div class="task-name">${esc(test.scheduled_time)} · ${esc(test.title)}</div>
      </div>
      <div class="task-row-2">
        <span class="task-meta-plain">${test.duration_min} мин · 0 баллов</span>
        ${test.done ? '<span class="task-meta-plain">✓ Выполнено</span>' :
          '<button class="btn-secondary" data-complete-notification-test>Выполнено</button>'}
      </div>
    </div>`;
}

async function completeNotificationTest(test, button) {
  button.disabled = true;
  try {
    await api("/api/notification-test/complete", {
      method: "POST",
      body: JSON.stringify({ token: test.token }),
    });
    if (state.tab === "day") await renderDay();
  } catch (e) {
    if (tg?.showAlert) tg.showAlert(e.message);
    else window.alert(e.message);
  } finally {
    button.disabled = false;
  }
}

function shiftDay(n) {
  state.selectedDay = addDays(state.selectedDay, n);
  render();
}

function taskCardHtml(t) {
  const urg = urgencyOf(t);
  const flName = (ME.florists || []).find(f => f.id === t.florist_id)?.name || (t.florist_id === ME.id ? "Мои" : "");
  const photoMark = t.require_photo ? " · 📷 фото" : "";
  const privMark = t.visibility === "private" ? " · 🔒 только мне" : "";
  const carryText = t.carried > 0 ? `<span class="carry-note">перенос ${t.carried}/1</span>` : "";
  const repeatMark = t.template_id ? `<span class="task-repeat" title="Повторяющаяся задача">↻</span>` : "";
  const pts = t.points ? ` · ${t.points} б.` : "";
  const clickable = ME.role === "director" ? `data-taskmodal="${t.id}"` : "";

  return `
    <div class="task-item ${t.done ? "done" : ""}" ${clickable}>
      <div class="task-row-1">
        <button class="check-btn ${t.done ? "checked" : ""}" data-toggle="${t.id}">${t.done ? "✓" : ""}</button>
        <div class="task-name">${esc(t.title)}${repeatMark}</div>
      </div>
      <div class="task-row-2">
        <div class="task-tags">
          <span class="badge-urg ${urg.cls}">${urg.label}</span>
          <span class="task-meta-plain">${t.scheduled_time} (${t.duration_min || 30} мин)${photoMark}${pts} · ${esc(flName)}${privMark}</span>
        </div>
        ${carryText}
      </div>
    </div>`;
}

async function toggleTaskDone(id) {
  const t = state.tasks.find(x => x.id === Number(id));
  if (!t || t.done) return;
  if (t.require_photo) {
    openModal(`
      <div style="font-weight:700;font-size:15px;margin-bottom:8px;">Фотоотчёт · ${esc(t.title)}</div>
      <div class="field"><label>Эта задача закрывается только с фото.</label>
      ${testMode ? `<div class="field"><label for="testPhoto">Выберите пробное фото</label>
        <input id="testPhoto" type="file" accept="image/jpeg,image/png,image/webp,image/heic,image/heif" /></div>
        <div class="modal-actions"><button class="btn-secondary" onclick="closeModal()">Отмена</button>
        <button class="btn-primary" onclick="submitTestPhoto(${t.id}, this)">Подтвердить</button></div>` :
        `<div class="summary-stat-label">Пришлите фото в чат с ботом для проверки директором.</div>
        <div class="modal-actions"><button class="btn-primary" onclick="closeModal()">Понятно</button></div>`}`);
    return;
  }
  try {
    await api(`/api/tasks/${id}/status`, { method: "POST", body: JSON.stringify({ action: "done" }) });
    tg?.HapticFeedback?.notificationOccurred("success");
    render();
  } catch (e) { tg?.showAlert?.(e.message); }
}

async function submitTestPhoto(id, button) {
  const file = document.getElementById("testPhoto").files[0];
  if (!file) return tg?.showAlert?.("Выберите пробное фото");
  button.disabled = true;
  try {
    await api(`/api/tasks/${id}/test-photo`, {
      method: "POST",
      body: file,
      headers: { "Content-Type": file.type || "application/octet-stream" },
    });
    closeModal();
    render();
  } catch (e) {
    tg?.showAlert?.(e.message);
  } finally {
    button.disabled = false;
  }
}

// ── ВИД: Заказы ───────────────────────────────────────────

async function renderOrders() {
  const container = document.getElementById("viewContainer");
  const from = state.selectedDay;
  const to = addDays(from, 5);
  const data = await api(`/api/orders?date_from=${from}&date_to=${to}`);
  const byDay = {};
  data.orders.forEach(o => (byDay[o.date] = byDay[o.date] || []).push(o));

  let days = [];
  for (let i = 0; i < 5; i++) days.push(addDays(from, i));

  container.innerHTML = `
    <div class="section-head">
      <div class="section-title">Заказы · ${esc(shortDay(from))} — ${esc(shortDay(to))}</div>
      ${ME.role === "director" ? `<button class="btn-primary" onclick="openNewOrderModal('${from}')">+ Заказ</button>` : ""}
    </div>
    <div class="kanban-track">
      ${days.map(ds => {
        const list = byDay[ds] || [];
        return `
        <div class="kanban-col">
          <div class="col-date-header">
            <span>${esc(shortDay(ds))}${ds === ME.today ? " · сегодня" : ""}</span>
            <span style="font-size:12px;color:var(--muted);">${list.length} заказ(ов)</span>
          </div>
          ${list.length ? list.map(orderCardHtml).join("") : `<div class="empty-state">Свободный день — заказов нет</div>`}
        </div>`;
      }).join("")}
    </div>`;

  container.querySelectorAll("[data-order]").forEach(elm => elm.onclick = () => openEditOrderModal(elm.dataset.order));
  container.querySelectorAll("[data-ref]").forEach(elm => elm.onclick = (e) => {
    e.stopPropagation();
    openModal(`
      <div style="font-weight:700;font-size:14px;margin-bottom:8px;">${esc(elm.dataset.cap)}</div>
      <img src="${esc(elm.dataset.ref)}" style="width:100%;max-height:60vh;object-fit:contain;border-radius:12px;background:#f6f4f1;" />
      <div class="modal-actions"><button class="btn-primary" onclick="closeModal()">Закрыть</button></div>`);
  });
}

function formatBudget(o) {
  if (o.budget_mode === "from") return `от ${fmt(o.amount)} ₽`;
  if (o.budget_mode === "up_to") return `до ${fmt(o.amount)} ₽`;
  if (o.budget_mode === "range") return `${fmt(o.amount)}–${fmt(o.amount_max || o.amount)} ₽`;
  return `${fmt(o.amount)} ₽`;
}
function formatReminder(o) {
  if (o.budget_mode === "range") {
    const lo = Math.max(0, o.amount - (o.prepaid || 0));
    const hi = Math.max(0, (o.amount_max || o.amount) - (o.prepaid || 0));
    return `${fmt(lo)}–${fmt(hi)} ₽`;
  }
  if (o.budget_mode === "from") return `от ${fmt(Math.max(0, o.amount - (o.prepaid || 0)))} ₽`;
  return `${fmt(Math.max(0, o.amount - (o.prepaid || 0)))} ₽`;
}

function orderCardHtml(o) {
  const editable = ME.role === "director" ? `<span style="font-size:11px;color:var(--muted);">Изменить</span>` : "";
  return `
    <div class="order-card" ${ME.role === "director" ? `data-order="${o.id}"` : ""}>
      <div class="order-top">
        <div class="order-type">
          <span class="type-dot ${o.type === "wedding" ? "wedding" : "regular"}"></span>
          <span>${esc(o.time)} · ${esc(o.type_label)}</span>
        </div>
        ${editable}
      </div>
      <div class="order-client">${esc(o.client)}${o.phone ? " · " + esc(o.phone) : ""}</div>
      <div class="order-delivery">${esc(o.delivery)}</div>
      ${(o.refs || []).length ? `
        <div class="ref-strip">
          ${o.refs.map((url, i) => `
            <div class="ref-thumb" data-ref="${esc(url)}" data-cap="Референс ${i + 1} · ${esc(o.client)}">
              <img src="${esc(url)}" alt="Референс ${i + 1}" />
            </div>`).join("")}
        </div>` : ""}
      ${o.composition ? `<div class="order-field"><strong>Состав:</strong> ${esc(o.composition)}</div>` : ""}
      <div class="order-field"><strong>Открытка:</strong> ${o.has_card ? `✓ «${esc(o.card_text)}»` : "— без открытки"}</div>
      ${o.call_note ? `<div class="order-field"><strong>Звонок:</strong> ${esc(o.call_note)}</div>` : ""}
      ${o.comment ? `<div class="order-field"><strong>Комментарий:</strong> ${esc(o.comment)}</div>` : ""}
      <div class="order-fin">
        <div class="fin-cell"><span>Сумма / бюджет</span><strong>${formatBudget(o)}</strong></div>
        <div class="fin-cell"><span>Предоплата</span><strong>${fmt(o.prepaid)} ₽</strong></div>
        <div class="fin-cell"><span>Остаток</span><strong>${formatReminder(o)}</strong></div>
      </div>
    </div>`;
}

// ── ВИД: Календарь ────────────────────────────────────────

async function renderCalendar() {
  const container = document.getElementById("viewContainer");
  const ds = state.selectedDay;
  const fid = roleFloristId();

  if (state.calendarMode === "week") {
    const last = addDays(ds, 6);
    const [month, lastMonth] = [ds.slice(0, 7), last.slice(0, 7)];
    const [data, next, odata] = await Promise.all([
      api(`/api/month?month=${month}`),
      month !== lastMonth ? api(`/api/month?month=${lastMonth}`) : null,
      api(`/api/orders?date_from=${ds}&date_to=${last}`),
    ]);
    if (next) Object.assign(data.days, next.days);
    const ordersByDay = {};
    odata.orders.forEach(o => (ordersByDay[o.date] = ordersByDay[o.date] || []).push(o));

    let days = [];
    for (let i = 0; i < 7; i++) days.push(addDays(ds, i));

    container.innerHTML = `
      ${calendarNavigation()}
      <div class="cal-toolbar">
        <div class="section-title" style="margin:0">Неделя · ${esc(shortDay(ds))} — ${esc(shortDay(addDays(ds, 6)))}</div>
        <div class="seg-switch">
          <button class="seg-btn" onclick="setCalMode('month')">Месяц</button>
          <button class="seg-btn active" onclick="setCalMode('week')">Неделя</button>
        </div>
      </div>
      ${days.map(d => {
        const items = [];
        (ordersByDay[d] || []).forEach(o => items.push({ kind: "order", id: o.id, time: o.time, title: `${o.type_label}: ${o.client} (${formatBudget(o)})`, done: false }));
        (data.days[d] || []).filter(t => state.role === "all" || t.florist_id === fid || (state.role === "my" && t.visibility === "private")).forEach(t => {
          items.push({ kind: "task", id: t.id, time: t.scheduled_time, title: `${t.title}${t.template_id ? " ↻" : ""}`, done: t.done });
        });
        items.sort((a, b) => a.time.localeCompare(b.time));
        return `
          <div class="card" style="padding:10px;">
            <div style="font-weight:700;font-size:13px;margin-bottom:6px;">${esc(shortDay(d))}${d === ME.today ? " · сегодня" : ""}</div>
            ${items.length ? items.map(it => `
              <div class="week-row ${it.kind === "order" ? "is-order" : ""} ${it.done ? "is-done" : ""}"
                   data-${it.kind}id="${it.id}">
                <span class="week-time">${esc(it.time)}</span>
                <span style="flex:1">${esc(it.title)}</span>
              </div>`).join("") : `<div style="font-size:12px;color:var(--muted);">Нет событий</div>`}
          </div>`;
      }).join("")}`;

    container.querySelectorAll("[data-orderid]").forEach(elm => elm.onclick = () => openEditOrderModal(elm.dataset.orderid));
    container.querySelectorAll("[data-taskid]").forEach(elm => elm.onclick = () => openTaskModal(elm.dataset.taskid));
    return;
  }

  // Месяц
  const data = await api(`/api/month?month=${ds.slice(0, 7)}`);
  const [y, m] = ds.slice(0, 7).split("-").map(Number);
  const first = new Date(y, m - 1, 1);
  const offset = (first.getDay() + 6) % 7;
  const dim = new Date(y, m, 0).getDate();

  const odata = await api(`/api/orders?date_from=${ds.slice(0, 7)}-01&date_to=${ds.slice(0, 7)}-${String(dim).padStart(2, "0")}`);
  const ordersByDay = {};
  odata.orders.forEach(o => (ordersByDay[o.date] = ordersByDay[o.date] || []).push(o));

  let cells = [];
  for (let i = 0; i < offset; i++) cells.push(null);
  for (let d = 1; d <= dim; d++) cells.push(d);

  const activeTopDay = (data.days[ME.today] || []).some(t => t.template_id && !t.done);

  container.innerHTML = `
    ${calendarNavigation()}
    <div class="cal-toolbar">
      <div class="section-title" style="margin:0">${first.toLocaleDateString("ru-RU", { month: "long", year: "numeric" })}</div>
      <div class="seg-switch">
        <button class="seg-btn active" onclick="setCalMode('month')">Месяц</button>
        <button class="seg-btn" onclick="setCalMode('week')">Неделя</button>
      </div>
    </div>
    <div class="legend-inline" style="margin-bottom:8px;">
      <span class="legend-item"><span class="load-dot load-low"></span>Свободно</span>
      <span class="legend-item"><span class="load-dot load-mid"></span>Средне</span>
      <span class="legend-item"><span class="load-dot load-high"></span>Плотно</span>
      <span style="margin-left:auto;font-size:11px;color:var(--muted);">Щипок 2 пальцами — масштаб</span>
    </div>
    <div class="cal-weekdays"><span>Пн</span><span>Вт</span><span>Ср</span><span>Чт</span><span>Пт</span><span>Сб</span><span>Вс</span></div>
    <div class="cal-grid" id="monthGrid" style="--cal-cell-h:${state.calCellHeight}px">
      ${cells.map(d => {
        if (!d) return `<div class="cal-cell" style="background:#faf8f5;cursor:default;"></div>`;
        const dstr = `${ds.slice(0, 7)}-${String(d).padStart(2, "0")}`;
        const off = fid && !isWorkingDay(fid, dstr);
        const dayTasks = (data.days[dstr] || []).filter(t => state.role === "all" || t.florist_id === fid);
        const dayOrders = ordersByDay[dstr] || [];
        const score = dayTasks.length + dayOrders.length * 2;
        const load = score >= 4 ? "high" : score >= 2 ? "mid" : "low";
        const pills = [];
        dayOrders.forEach(o => pills.push(`<div class="cal-pill order-pill">${esc(o.time)} ${esc(o.type_label)}</div>`));
        dayTasks.filter(t => !t.done).slice(0, 3).forEach(t => {
          const dimmed = t.template_id && dstr !== ME.today && !activeTopDay ? "dimmed" : "";
          pills.push(`<div class="cal-pill ${dimmed}">${esc(t.title)}</div>`);
        });
        return `
          <div class="cal-cell ${off ? "off-shift" : ""} ${ds === dstr ? "selected" : ""}" data-calday="${dstr}">
            <div class="cal-cell-top">
              <span class="cal-day-num ${dstr === ME.today ? "today-circle" : ""}">${d}</span>
              <span class="load-dot load-${load}"></span>
            </div>
            ${pills.slice(0, 3).join("")}
            ${pills.length > 3 ? `<div style="font-size:9px;color:var(--muted);">+${pills.length - 3}</div>` : ""}
          </div>`;
      }).join("")}
    </div>
    <div class="section-head">
      <div class="section-title">${esc(shortDay(ds))}</div>
      ${ME.role === "director" ? `<button class="btn-primary" onclick="openNewTaskModal('${ds}')">+ Задача на день</button>` : ""}
    </div>
    ${await renderDayEventsList(ds, data, ordersByDay)}`;

  attachPinchZoom(document.getElementById("monthGrid"));
  container.querySelectorAll("[data-calday]").forEach(elm => elm.onclick = () => { state.selectedDay = elm.dataset.calday; render(); });
  container.querySelectorAll("[data-orderid]").forEach(elm => elm.onclick = () => openEditOrderModal(elm.dataset.orderid));
  container.querySelectorAll("[data-taskid]").forEach(elm => elm.onclick = () => openTaskModal(elm.dataset.taskid));
}

function calendarNavigation() {
  const period = state.calendarMode === "week" ? "неделя" : "месяц";
  return `<div class="cal-toolbar">
    <button class="btn-secondary" onclick="shiftCalendar(-1)" aria-label="Назад">‹</button>
    <button class="btn-secondary" onclick="goToToday()">Сегодня</button>
    <button class="btn-secondary" onclick="shiftCalendar(1)" aria-label="Вперёд, ${period}">›</button>
  </div>`;
}

function shiftCalendar(step) {
  if (state.calendarMode === "week") {
    state.selectedDay = addDays(state.selectedDay, step * 7);
  } else {
    const [year, month] = state.selectedDay.split("-").map(Number);
    const next = new Date(year, month - 1 + step, 1);
    state.selectedDay = `${next.getFullYear()}-${String(next.getMonth() + 1).padStart(2, "0")}-01`;
  }
  render();
}

function goToToday() {
  state.selectedDay = ME.today;
  render();
}

async function renderDayEventsList(ds, monthData, ordersByDay) {
  const fid = roleFloristId();
  const items = [];
  (ordersByDay[ds] || []).forEach(o => items.push({ kind: "order", id: o.id, time: o.time, title: `${o.type_label} · ${o.client} (${formatBudget(o)})`, done: false }));
  (monthData.days[ds] || []).filter(t => state.role === "all" || t.florist_id === fid || (state.role === "my" && t.visibility === "private")).forEach(t => {
    items.push({ kind: "task", id: t.id, time: t.scheduled_time, title: `${t.title}${t.template_id ? " ↻" : ""}`, done: t.done });
  });
  items.sort((a, b) => a.time.localeCompare(b.time));
  if (!items.length) return `<div class="empty-state">Событий нет</div>`;
  return items.map(it => `
    <div class="week-row ${it.kind === "order" ? "is-order" : ""} ${it.done ? "is-done" : ""}" data-${it.kind}id="${it.id}">
      <span class="week-time">${esc(it.time)}</span>
      <span style="flex:1">${esc(it.title)}</span>
    </div>`).join("");
}

function setCalMode(mode) { state.calendarMode = mode; render(); }

function attachPinchZoom(el) {
  if (!el) return;
  let startDist = 0, startH = state.calCellHeight;
  el.addEventListener("touchstart", e => {
    if (e.touches.length === 2) {
      startDist = Math.hypot(e.touches[0].clientX - e.touches[1].clientX, e.touches[0].clientY - e.touches[1].clientY);
      startH = state.calCellHeight;
    }
  }, { passive: true });
  el.addEventListener("touchmove", e => {
    if (e.touches.length === 2 && startDist > 0) {
      const dist = Math.hypot(e.touches[0].clientX - e.touches[1].clientX, e.touches[0].clientY - e.touches[1].clientY);
      const nextH = Math.max(76, Math.min(138, Math.round(startH * (dist / startDist))));
      state.calCellHeight = nextH;
      el.style.setProperty("--cal-cell-h", `${nextH}px`);
    }
  }, { passive: true });
}

// ── ВИД: Прогресс ─────────────────────────────────────────

async function renderProgress() {
  const container = document.getElementById("viewContainer");
  const shiftStaff = (ME.florists || []).filter(f => f.shift_staff !== false);
  let fid = roleFloristId();
  if (!fid && ME.role !== "director") fid = ME.id;
  if (ME.role === "director" && !shiftStaff.some(f => f.id === fid)) fid = shiftStaff[0]?.id;
  if (!fid) { container.innerHTML = `<div class="empty-state">Нет флористов</div>`; return; }

  const stats = await loadStats(fid);
  const p = stats.points, base = stats.base;
  const basePct = base.total ? (base.done / base.total) * 100 : 100;
  const cap = getBaseCap(basePct);
  const rawBonus = rawBonusByPoints(p.total);
  const bonus = Math.min(rawBonus, cap);
  const shifts = stats.shifts || [];
  const avgShift = shifts.length ? (shifts.reduce((a, s) => a + s.pts, 0) / shifts.length).toFixed(1) : "0";
  const nextStep = BONUS_STEPS.find(s => s.pts > p.total && s.rub <= cap);
  const needPts = nextStep ? Math.max(0, nextStep.pts - p.total) : 0;
  const maxScale = 15;
  const ringDeg = Math.min(360, Math.round((basePct / 100) * 360));

  container.innerHTML = `
    ${ME.role === "director" && shiftStaff.length ? `
      <div class="seg-switch" style="margin-bottom:10px;display:flex;">
        ${shiftStaff.map(f => `<button class="seg-btn ${f.id === fid ? "active" : ""}" data-pfid="${f.id}">${esc(f.name)}</button>`).join("")}
      </div>` : ""}

    <div class="hero-bonus">
      <div>
        <div class="summary-stat-label">Премия за месяц · ${esc(stats.florist)}</div>
        <div class="hero-amount">${fmt(bonus)} ₽</div>
        <div style="font-size:12px;color:var(--muted);">
          Набрано ${p.total} б. · ${nextStep ? `до ${fmt(nextStep.rub)} ₽ («${nextStep.name}») осталось ${needPts} б.` : `максимум для базы (${fmt(cap)} ₽)`}
        </div>
      </div>
      <div style="text-align:right;">
        <div style="font-size:11px;color:var(--muted);">Средний темп смены</div>
        <div style="font-size:18px;font-weight:800;">${avgShift} б.</div>
        <div style="font-size:10px;color:var(--muted);">ориентир 10 б.</div>
      </div>
    </div>

    <div class="prog-grid-2">
      <div class="card" style="margin-bottom:0;display:flex;align-items:center;gap:10px;">
        <div class="ring-wrap" style="background:conic-gradient(#1b6b3a ${ringDeg}deg, #ece7df 0deg);border-radius:50%;padding:7px;">
          <div style="width:100%;height:100%;background:#fff;border-radius:50%;display:flex;align-items:center;justify-content:center;">
            <span class="ring-label">${fmt(Math.floor(basePct * 10) / 10)}%</span>
          </div>
        </div>
        <div>
          <div style="font-size:12px;font-weight:700;">Базовые задачи</div>
          <div style="font-size:11px;color:var(--muted);">${base.done} из ${base.total}</div>
          <div style="font-size:11px;font-weight:600;margin-top:2px;">Потолок: ${fmt(cap)} ₽</div>
        </div>
      </div>
      <div class="card" style="margin-bottom:0;">
        <div style="font-size:12px;font-weight:700;margin-bottom:6px;">Баллы по источникам</div>
        <div style="font-size:11px;margin-bottom:4px;">Разовые и проекты: <strong>${p.custom}</strong></div>
        <div style="font-size:11px;margin-bottom:4px;">Стандарты: <strong>${p.standard}</strong></div>
        <div style="font-size:11px;margin-bottom:4px;">Внеплановые: <strong>+${p.adhoc}</strong> · Кайдзен: <strong>+${p.kaizen}</strong></div>
        <div style="font-size:11px;">Штрафы: <strong>−${p.penalty}</strong></div>
      </div>
    </div>

    <div class="card" style="margin-top:10px;">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px;">
        <span style="font-size:13px;font-weight:700;">Баллы по сменам</span>
        <span style="font-size:11px;color:var(--muted);">Линия = 10 б. (норма смены)</span>
      </div>
      ${shifts.length ? `
      <div class="chart-box">
        <div class="target-line-10"><span>10 б.</span></div>
        ${shifts.map(sh => {
          const hPct = Math.max(8, Math.min(100, Math.round((sh.pts / maxScale) * 100)));
          const color = sh.pts >= 10 ? "#1b6b3a" : sh.pts >= 9 ? "#d9822b" : "#b8b2a8";
          const dLbl = new Date(sh.date + "T00:00:00").toLocaleDateString("ru-RU", { day: "numeric", month: "short" });
          return `
            <div class="bar-col">
              <div class="bar-val">${sh.pts}</div>
              <div class="bar-fill" style="height:${hPct}%;background:${color};"></div>
              <div class="bar-day">${dLbl}</div>
            </div>`;
        }).join("")}
      </div>` : `<div class="empty-state">Пока нет закрытых задач в этом месяце</div>`}
      <div style="font-size:11px;color:var(--muted);margin-top:8px;">
        Смены выше 10 б. дают запас, просадки ниже 9 б. — сколько нужно добрать в следующих сменах.
      </div>
    </div>

    <div class="card">
      <div style="font-size:13px;font-weight:700;margin-bottom:8px;">Лестница премии (шаг 500 ₽)</div>
      ${BONUS_STEPS.map(s => {
        const unlocked = s.rub <= cap;
        const reached = p.total >= s.pts && unlocked;
        const cls = !unlocked ? "locked" : reached ? "reached" : "";
        return `
          <div class="step-row ${cls}">
            <div><strong>${fmt(s.rub)} ₽</strong> · ${s.name}</div>
            <div style="font-weight:600;color:${unlocked ? "var(--ink)" : "var(--muted)"}">
              ${s.pts} б. ${!unlocked ? "🔒" : reached ? "✓" : ""}
            </div>
          </div>`;
      }).join("")}
    </div>

    <div class="card">
      <div style="font-size:13px;font-weight:700;margin-bottom:6px;">Как устроена премия и базовые задачи</div>
      <div style="font-size:12px;color:var(--muted);line-height:1.45;">
        За задачи и продажи начисляются баллы (ориентир смены — 10 б.), каждая ступень открывает +500 ₽.
        Обязательные задачи смены (ТОП-18, витрина с фото, вода, поставки, готовые товары, выкладка Flowwow)
        задают потолок: <strong>95–100%</strong> базы → до <strong>5 000 ₽</strong>,
        <strong>85–94%</strong> → до <strong>3 500 ₽</strong>, <strong>75–84%</strong> → до <strong>2 000 ₽</strong>,
        ниже <strong>75%</strong> → <strong>0 ₽</strong>.
      </div>
    </div>`;

  container.querySelectorAll("[data-pfid]").forEach(b => b.onclick = () => {
    state.role = parseInt(b.dataset.pfid, 10);
    render();
  });
}

// ── Модалки: задачи ───────────────────────────────────────

function assigneeOptions(current) {
  let opts = `<option value="my" ${String(current) === "my" ? "selected" : ""}>Мои (Директор)</option>`;
  for (const f of ME.florists || []) {
    opts += `<option value="${f.id}" ${String(current) === String(f.id) ? "selected" : ""}>${esc(f.name)}</option>`;
  }
  return opts;
}

function openTaskModal(id) {
  if (ME.role !== "director") return;
  let t = state.tasks.find(x => x.id === Number(id) && x.date === state.selectedDay);
  const build = () => {
    if (!t) return;
    openModal(`
    <div style="font-weight:700;font-size:15px;margin-bottom:10px;">Редактирование задачи</div>
    <div class="field"><label>Название</label><input id="edTTitle" value="${esc(t.title)}" /></div>
    <div class="shift-top-grid">
      <div class="field"><label>Дата</label><input id="edTDate" type="date" value="${t.date}" /></div>
      <div class="field"><label>Время</label><input id="edTTime" type="time" value="${t.scheduled_time}" /></div>
    </div>
    <div class="field"><label for="edTDur">Длительность (мин)</label>
      <input id="edTDur" type="number" min="1" max="660" value="${t.duration_min}" /></div>
    <div class="shift-top-grid">
      <div class="field"><label>Исполнитель</label><select id="edTAssignee">${assigneeOptions(t.florist_id)}</select></div>
      <div class="field"><label>Видимость</label>
        <select id="edTVis">
          <option value="all" ${t.visibility === "all" ? "selected" : ""}>Видно всем</option>
          <option value="private" ${t.visibility === "private" ? "selected" : ""}>Только мне</option>
        </select>
      </div>
    </div>
    <div class="modal-actions">
      <button class="btn-secondary" onclick="moveTaskTomorrow(${t.id})">На завтра</button>
      <button class="btn-secondary" onclick="closeModal()">Отмена</button>
      <button class="btn-primary" onclick="saveTaskEdit(${t.id})">Сохранить</button>
    </div>`);
  };
  if (t) return build();
  api(`/api/task/${id}`).then(remote => { t = remote; build(); }).catch(() => {});
}

async function saveTaskEdit(id) {
  try {
    await api(`/api/tasks/${id}`, { method: "PUT", body: JSON.stringify({
      title: document.getElementById("edTTitle").value,
      date: document.getElementById("edTDate").value,
      scheduled_time: document.getElementById("edTTime").value,
      duration_min: Number(document.getElementById("edTDur").value),
      assigned_to: document.getElementById("edTAssignee").value === "my" ? ME.id : document.getElementById("edTAssignee").value,
      visibility: document.getElementById("edTVis").value,
    })});
    closeModal(); render();
  } catch (e) { tg?.showAlert?.(e.message); }
}

async function moveTaskTomorrow(id) {
  try {
    await api(`/api/tasks/${id}`, { method: "PUT", body: JSON.stringify({ action: "move_tomorrow" }) });
    closeModal(); render();
  } catch (e) { tg?.showAlert?.(e.message); }
}

function openNewTaskModal(ds) {
  if (ME.role !== "director") return;
  openModal(`
    <div style="font-weight:700;font-size:15px;margin-bottom:10px;">Новая задача</div>
    <div class="field"><label>Название задачи</label><input id="nwTTitle" placeholder="Например: Проверить остатки ленты" /></div>
    <div class="shift-top-grid">
      <div class="field"><label>Дата</label><input id="nwTDate" type="date" value="${ds || state.selectedDay}" /></div>
      <div class="field"><label>Время</label><input id="nwTTime" type="time" value="15:00" /></div>
    </div>
    <div class="shift-top-grid">
      <div class="field"><label>Длительность (мин)</label><input id="nwTDur" type="number" min="5" step="5" value="30" /></div>
      <div class="field"><label>Срочность</label>
        <select id="nwTUrg">
          <option value="today">🔥 Сегодня !</option>
          <option value="imp" selected>📌 Важно</option>
          <option value="win">🌿 Окно</option>
        </select>
      </div>
    </div>
    <div class="shift-top-grid">
      <div class="field"><label>Кому</label><select id="nwTAssignee">${assigneeOptions("my")}</select></div>
      <div class="field"><label>Видимость</label>
        <select id="nwTVis">
          <option value="all">Видно всем</option>
          <option value="private">Только мне</option>
        </select>
      </div>
    </div>
    <div class="modal-actions">
      <button class="btn-secondary" onclick="closeModal()">Отмена</button>
      <button class="btn-primary" onclick="createTask()">Добавить</button>
    </div>`);
}

async function createTask() {
  const title = document.getElementById("nwTTitle").value.trim();
  if (!title) return;
  const urg = document.getElementById("nwTUrg").value;
  const body = {
    kind: "custom",
    title,
    date: document.getElementById("nwTDate").value,
    scheduled_time: document.getElementById("nwTTime").value,
    duration_min: parseInt(document.getElementById("nwTDur").value, 10) || 30,
    visibility: document.getElementById("nwTVis").value,
    mandatory: urg === "today",
    difficulty: urg === "win" ? "light" : urg === "today" ? "hard" : "normal",
  };
  const asg = document.getElementById("nwTAssignee").value;
  body.assigned_to = asg === "my" ? ME.id : asg;
  try {
    await api("/api/tasks", { method: "POST", body: JSON.stringify(body) });
    closeModal(); render();
  } catch (e) { tg?.showAlert?.(e.message); }
}

// ── Модалки: заказы ───────────────────────────────────────

async function openEditOrderModal(id) {
  if (ME.role !== "director") return;
  try {
    const order = await api(`/api/orders/${id}`);
    showOrderForm(order);
  } catch (e) { tg?.showAlert?.(e.message); }
}

function openNewOrderModal(ds) {
  if (ME.role !== "director") return;
  showOrderForm({ date: ds || state.selectedDay, time: "15:00", type: "regular", budget_mode: "exact" });
}

function showOrderForm(order) {
  const values = {
    date: order.date, time: order.time, client: order.client, phone: order.phone,
    delivery: order.delivery, composition: order.composition, card_text: order.card_text,
    call_note: order.call_note, comment: order.comment, amount: order.amount,
    amount_max: order.amount_max, prepaid: order.prepaid,
    refs: (order.refs || []).join("\n"),
  };
  const input = (key, label, type = "text") =>
    `<div class="field"><label for="order-${key}">${label}</label>
      <input id="order-${key}" name="${key}" type="${type}" value="${esc(values[key])}" /></div>`;
  const select = (key, label, options) =>
    `<div class="field"><label for="order-${key}">${label}</label>
      <select id="order-${key}" name="${key}">${Object.entries(options).map(([v, text]) =>
        `<option value="${v}" ${order[key] === v ? "selected" : ""}>${text}</option>`).join("")}</select></div>`;
  openModal(`
    <div style="font-weight:700;font-size:15px;margin-bottom:10px;">${order.id ? "Редактирование заказа" : "Новый заказ"}</div>
    <form id="orderForm">
      <div class="shift-top-grid">${input("date", "Дата", "date")}${input("time", "Время", "time")}</div>
      ${select("type", "Тип заказа", { regular: "Обычный", wedding: "Свадебный" })}
      ${input("client", "Клиент")}
      ${input("phone", "Телефон", "tel")}
      ${input("delivery", "Доставка или самовывоз")}
      ${input("composition", "Состав")}
      <div class="field"><label for="order-refs">Ссылки на фото, по одной на строку</label>
        <textarea id="order-refs" name="refs" rows="2">${esc(values.refs)}</textarea></div>
      <div class="field"><label for="order-has-card"><input id="order-has-card" name="has_card" type="checkbox"
        ${order.has_card ? "checked" : ""} /> Открытка</label></div>
      ${input("card_text", "Текст открытки")}
      ${input("call_note", "Звонок")}
      ${input("comment", "Комментарий")}
      ${select("budget_mode", "Формат бюджета", { exact: "Точная сумма", from: "От суммы", up_to: "До суммы", range: "Вилка" })}
      <div class="shift-top-grid">
        ${input("amount", "Сумма (₽)", "number")}
        ${input("amount_max", "Верхняя граница вилки (₽)", "number")}
      </div>
      ${input("prepaid", "Предоплата (₽)", "number")}
      <div class="modal-actions">
        <button type="button" class="btn-secondary" onclick="closeModal()">Отмена</button>
        <button type="submit" class="btn-primary">${order.id ? "Сохранить" : "Создать"}</button>
      </div>
    </form>`);
  const form = document.getElementById("orderForm");
  const mode = form.elements.budget_mode;
  const maxAmount = form.elements.amount_max;
  const updateBudget = () => { maxAmount.closest(".field").hidden = mode.value !== "range"; };
  mode.onchange = updateBudget;
  updateBudget();
  form.onsubmit = (e) => { e.preventDefault(); saveOrder(form, order.id); };
}

async function saveOrder(form, id) {
  const payload = Object.fromEntries(new FormData(form));
  payload.client = payload.client.trim();
  payload.refs = payload.refs.split(/\r?\n/).map(s => s.trim()).filter(Boolean);
  payload.has_card = form.elements.has_card.checked;
  payload.amount = Number(payload.amount);
  payload.amount_max = payload.budget_mode === "range" ? Number(payload.amount_max) : 0;
  payload.prepaid = Number(payload.prepaid);
  if (!payload.client) return tg?.showAlert?.("Укажите клиента");
  if (payload.refs.some(ref => !ref.startsWith("https://") && !ref.startsWith("/static/test-bouquet-"))) {
    return tg?.showAlert?.("Ссылки на фото должны начинаться с https://");
  }
  if (payload.budget_mode === "range" && payload.amount_max < payload.amount) {
    return tg?.showAlert?.("Верхняя граница должна быть не меньше начальной суммы");
  }
  const button = form.querySelector('button[type="submit"]');
  button.disabled = true;
  try {
    await api(id ? `/api/orders/${id}` : "/api/orders", {
      method: id ? "PUT" : "POST", body: JSON.stringify(payload),
    });
    closeModal();
    render();
  } catch (e) {
    tg?.showAlert?.(e.message);
  } finally {
    button.disabled = false;
  }
}

// ── Рендер и навигация ────────────────────────────────────

function render() {
  renderHeader();
  document.querySelectorAll(".nav-btn").forEach(b => b.classList.toggle("active", b.dataset.tab === state.tab));
  const c = document.getElementById("viewContainer");
  if (state.tab === "day") renderDay();
  else if (state.tab === "orders") renderOrders();
  else if (state.tab === "calendar") renderCalendar();
  else if (state.tab === "progress") renderProgress();
}

document.getElementById("bottomNav").addEventListener("click", e => {
  const btn = e.target.closest(".nav-btn");
  if (!btn) return;
  state.tab = btn.dataset.tab;
  render();
});
document.getElementById("modalBackdrop").addEventListener("click", e => {
  if (e.target.id === "modalBackdrop") closeModal();
});

document.addEventListener("visibilitychange", () => {
  if (!document.hidden && ME?.role === "director" && state.tab === "day") {
    renderDay().catch(console.error);
  }
});

(async function init() {
  try {
    ME = await api("/api/me");
  } catch (e) { return; }
  document.getElementById("testWorkspaceLabel").hidden = !testMode;
  document.getElementById("brand-title").textContent =
    "REN flowers · " + (ME.role === "director" ? "Директор" : ME.name);
  state.selectedDay = ME.test_sample_date || ME.today;
  if (ME.role !== "director") state.role = "florist";
  render();
})();
