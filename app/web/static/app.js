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
  calendarDay: null,
  ordersDay: null,
  viewVersion: 0,
  tasks: [],            // на выбранный день
  dayFilter: null,
  weekLayout: "list",
  progressMonth: null,
};

// ── Утилиты ───────────────────────────────────────────────

const readCache = new Map();
const readsInFlight = new Map();
const pendingTasks = new Set();
const pendingOrders = new Set();
const CACHE_TTL = 25000;
const CACHE_LIMIT = 48;
let cacheEpoch = 0;
let cardRequest = 0;

function clearDataCache() {
  cacheEpoch++;
  readCache.clear();
  readsInFlight.clear();
}

function ensureAccount() {
  if ((tg?.initData || "") === initData) return;
  clearDataCache();
  state.tasks = [];
  state.dayProjection = null;
  document.getElementById("viewContainer").replaceChildren();
  closeModal();
  location.reload();
  throw new Error("auth");
}

function resetTaskView() {
  state.dayFilter = null;
  clearDataCache();
  closeModal();
  state.openTask = null;
  state.tasks = [];
  state.dayProjection = null;
}

function api(path, options = {}) {
  ensureAccount();
  const method = options.method || "GET";
  const cacheable = method === "GET" && !testMode &&
    /^\/api\/(?:orders(?:\?|$)|month\?|stats\?|sales\?|standards(?:\?|$)|kpi(?:\?|$)|integrations\/moysklad\/(?:shipments\?|showcase(?:\?|$)))/.test(path);
  if (!cacheable) {
    return requestApi(path, options).then(result => {
      if (method !== "GET") clearDataCache();
      return result;
    });
  }
  const cached = readCache.get(path);
  if (cached && Date.now() - cached.at < CACHE_TTL) return Promise.resolve(cached.data);
  if (readsInFlight.has(path)) return readsInFlight.get(path);
  const epoch = cacheEpoch;
  const request = requestApi(path, options).then(data => {
    if (epoch === cacheEpoch) {
      readCache.delete(path);
      readCache.set(path, {data, at: Date.now()});
      if (readCache.size > CACHE_LIMIT) readCache.delete(readCache.keys().next().value);
    }
    return data;
  }).finally(() => {
    if (readsInFlight.get(path) === request) readsInFlight.delete(path);
  });
  readsInFlight.set(path, request);
  return request;
}

async function requestApi(path, options = {}) {
  const res = await fetch((testMode ? "/test" : "") + path, {
    ...options,
    cache: "no-store",
    headers: { ...H, ...options.headers },
  });
  if (res.status === 401 || (res.status === 403 && path === "/api/me")) {
    document.body.innerHTML =
      `<div style="max-width:400px;margin:60px auto;text-align:center;color:#767068;font-family:sans-serif">` +
      `Откройте приложение из Telegram.<br>Новый сотрудник — напишите боту /start.</div>`;
    throw new Error("auth");
  }
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    throw new Error(err.detail || `Ошибка ${res.status}`);
  }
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
function hoursAndMinutes(minutes) {
  const hours = Math.floor(minutes / 60), remainder = minutes % 60;
  return [hours ? hours + " ч" : "", remainder ? remainder + " мин" : ""].filter(Boolean).join(" ") || "0 мин";
}

function salesSyncNotice(status) {
  if (status === "stale") return '<div class="summary-stat-label">МойСклад временно недоступен. Показаны последние подтверждённые данные.</div>';
  if (status === "unavailable") return '<div class="summary-stat-label">Данные продаж ещё не получены из МоегоСклада.</div>';
  return "";
}

// назначение срочности карточки
function urgencyOf(t) {
  if (t.urgency === "today") return {label:"Сегодня",cls:"urg-today"};
  if (t.urgency === "important") return {label:"Важно",cls:"urg-imp"};
  if (t.urgency === "window") return {label:"Окно",cls:"urg-win"};
  if (t.kind === "adhoc") return { label: "⚡ Внеплан", cls: "urg-idea" };
  if (t.mandatory || t.overdue) return { label: "Сегодня !", cls: "urg-today" };
  if (t.difficulty === "light") return { label: "Окно", cls: "urg-win" };
  return { label: "Важно", cls: "urg-imp" };
}

function matchesTaskRole(task) {
  if (state.role === "my") return task.florist_id === ME.id;
  if (state.role === "all") return true;
  return task.florist_id === roleFloristId();
}

function openModal(html) {
  document.getElementById("modalSheet").innerHTML = html;
  document.getElementById("modalBackdrop").classList.add("open");
}
function closeModal() { cardRequest++; document.getElementById("modalBackdrop").classList.remove("open"); }

// ── Шапка и роли ──────────────────────────────────────────

function renderHeader() {
  document.getElementById("currentDateLabel").textContent =
    dayLabel(ME.today || state.selectedDay);
  document.getElementById("on-shift").textContent =
    ME.on_shift?.length ? "На смене: " + ME.on_shift.join(", ") : "Смена не открыта";

  const bar = document.getElementById("roleBar");
  bar.classList.remove("hidden");
  let html = `<button class="role-btn ${state.role === "all" ? "active" : ""}" data-role="all">Все</button>`;
  html += `<button class="role-btn ${state.role === "my" ? "active" : ""}" data-role="my">Мои</button>`;
  for (const f of ME.role === "director" ? ME.florists : []) {
    const active = String(state.role) === String(f.id);
    const on = ME.on_shift?.includes(f.name) ? `<span class="on-dot"></span>` : "";
    html += `<button class="role-btn ${active ? "active" : ""}" data-role="${f.id}">${esc(f.name)} ${on}</button>`;
  }
  bar.innerHTML = html;
  bar.querySelectorAll(".role-btn").forEach(b => {
    b.onclick = () => {
      if (state.role === b.dataset.role) return;
      resetTaskView();
      state.role = b.dataset.role;
      render();
    };
  });
}

function roleFloristId() {
  // id флориста для текущей роли (или null)
  if (state.role === "all" || state.role === "my") return null;
  return parseInt(state.role, 10);
}

function dayShiftSettings() {
  const fid = roleFloristId();
  const wholeShift = ME.role === "director" && state.role === "all";
  const ownShift = ME.shift_staff || ["Аня", "Кристина"].includes(ME.name);
  const isFlorist = wholeShift || (fid
    ? Boolean(ME.florists.find(person => person.id === fid)?.shift_staff)
    : ownShift);
  return {wholeShift, isFlorist, isOffice: !isFlorist, shiftMinutes: isFlorist ? 660 : 720};
}

function daySales(sales, fid) {
  const owner = fid || (state.role === "my" ? ME.id : null);
  return owner ? sales.filter(sale => sale.florist_id === owner) : sales;
}

function dayOrderStage(order, day) {
  if (order.source === "flowwow") return order.date === day ? "flowwow" : null;
  if (order.date === addDays(day, 1)) return "assembly";
  return order.date === day ? "dispatch" : null;
}

function dayOrders(orders, day) {
  return orders.map(order => ({...order, day_stage: dayOrderStage(order, day)})).filter(order => order.day_stage);
}

// ── Загрузка данных ───────────────────────────────────────

async function loadDayData(ds, fid) {
  const [data, salesData, orderData, showcaseData] = await Promise.all([
    api(`/api/tasks?date=${ds}&scope=${state.role === "my" ? "my" : "all"}`),
    api(`/api/sales?date=${ds}`),
    api(`/api/orders?date_from=${ds}&date_to=${addDays(ds, 1)}`),
    api(`/api/showcase/due?date=${ds}`).catch(() => ({rows:[], unavailable:true})),
  ]);
  const tasks = data.day_tasks.filter(t => ["standard", "custom", "project", "adhoc"].includes(t.kind));
  const sales = daySales(salesData.sales, fid);
  return { ...data, tasks, sales, allSales: salesData.sales, salesSync: salesData.sync, orders: dayOrders(orderData.orders, ds), showcaseRows:showcaseData.rows || [], showcaseUnavailable:showcaseData.unavailable };
}

function loadStats(fid) {
  const params = new URLSearchParams({florist_id: fid, month: state.progressMonth || ME.today.slice(0, 7)});
  return api(`/api/stats?${params}`);
}

// ── ВИД: День ─────────────────────────────────────────────

async function renderDay(version = state.viewVersion) {
  const container = document.getElementById("viewContainer");
  const ds = state.selectedDay;
  const fid = roleFloristId();
  const {isFlorist, wholeShift, isOffice, shiftMinutes} = dayShiftSettings();

  const data = await loadDayData(ds, fid);
  if (version !== state.viewVersion) return;
  const { notification_test: notificationTest } = data;
  const isOff = isFlorist && (wholeShift ? !data.shift_ids?.length : !data.shift_ids?.includes(fid || ME.id));
  const sales = data.sales;
  const approvals = (data.order_approvals || []).filter(order =>
    state.role === "all" ||
    order.assignee === (state.role === "my" ? ME.id : fid));
  state.dayProjection = { ds, version, original: data.tasks, approvals, orders: data.orders, showcaseRows:data.showcaseRows, isFlorist, isOff,
                          salesMins: sales.reduce((total, sale) => total + (sale.minutes || 0), 0) };
  const tasks = visibleDayTasks(state.dayProjection);
  state.tasks = tasks;
  const doneCount = tasks.filter(t => t.done).length + approvals.filter(order => order.done).length;
  const taskCount = tasks.length + approvals.length;
  const { salesMins } = state.dayProjection;
  const daysOrders = data.orders;
  const deliveryOrders = daysOrders.filter(order => order.date === ds);
  const completedOrders = deliveryOrders.filter(order => order.status === "done").length;
  const notDone = taskCount ? Math.round((taskCount - doneCount) * 100 / taskCount) : 0;
  const tiles = `
    <div class="day-metrics" aria-label="Показатели дня">
      <button type="button" class="day-metric metric-tasks" data-day-filter="tasks" aria-pressed="${state.dayFilter !== "open"}" data-flower="✳">
        <span>Задачи</span><strong>${doneCount} из ${taskCount}</strong><small>выполнено за день</small>
      </button>
      <button type="button" class="day-metric metric-sales" data-day-filter="open" aria-pressed="${state.dayFilter === "open"}" data-flower="✿">
        <span>Не выполнено</span><strong>${notDone}%</strong><small>не выполнено за день</small>
      </button>
      <button type="button" class="day-metric metric-points" data-day-filter="orders" aria-pressed="${state.dayFilter === "orders"}" data-flower="✦">
        <span>Заказы</span><strong>${completedOrders} из ${deliveryOrders.length}</strong><small>выполнено за день</small>
      </button>
    </div>`;

  const shiftTasks = state.role === "my" && ME.role === "director"
    ? tasks.filter(task => task.florist_id === ME.id) : tasks;
  const shiftTaskMins = shiftTasks.reduce((total, task) => total + (task.done && task.actual_minutes ? task.actual_minutes : (task.duration_min || 30)), 0);
  const shiftHtml = renderShiftTime(shiftTaskMins, isOffice ? 0 : salesMins, isOff, shiftMinutes);

  if (version !== state.viewVersion) return;
  container.innerHTML = `
    <div style="display:flex;justify-content:space-between;margin-bottom:10px;">
      <button class="btn-secondary day-arrow" aria-label="Предыдущий день" onclick="shiftDay(-1)">‹</button>
      <strong class="day-selected-date">${esc(dayLabel(ds))}</strong>
      <button class="btn-secondary day-arrow" aria-label="Следующий день" onclick="shiftDay(1)">›</button>
    </div>
    ${tiles}
    <div id="dayShiftBlock" data-minutes="${shiftTaskMins}">${shiftHtml}</div>
    ${isFlorist ? salesSyncNotice(data.salesSync) : ""}
    ${notificationTest && !fid ? notificationTestCard(notificationTest) : ""}
    <div class="section-head">
      <div class="section-title">${state.dayFilter === "open" ? "Не выполнено" : "Задачи"}</div>
    </div>
    <div id="dayTaskRows">${dayTaskRows(tasks, approvals, isOff, daysOrders, data.showcaseRows)}</div>
    ${data.showcaseUnavailable ? '<div class="summary-stat-label">Не удалось загрузить проверки витрины. Обновите экран.</div>' : ""}
    ${!testMode ? `
      <section class="card" id="shipmentPanel" aria-label="Отгрузки МойСклад">
        <strong>Отгрузки МойСклад</strong>
        <div class="summary-stat-label">Загрузка…</div>
        <div id="shipmentBody"></div>
      </section>` : ""}`;

  const shipmentPanel = container.querySelector("#shipmentPanel");
  if (shipmentPanel) loadShipments(ds, null, data.allSales);
  container.querySelectorAll("[data-day-filter]").forEach(button => button.onclick = () => {
    const filter = button.dataset.dayFilter;
    if (filter === "orders") {
      state.ordersDay = ds;
      document.querySelector('[data-tab="orders"]').click();
      return;
    }
    state.dayFilter = filter === "open" && state.dayFilter !== "open" ? "open" : null;
    container.querySelector(".section-head .section-title").textContent = state.dayFilter === "open" ? "Не выполнено" : "Задачи";
    const rows = document.getElementById("dayTaskRows");
    rows.innerHTML = dayTaskRows(state.tasks, approvals, isOff, daysOrders, state.dayProjection?.showcaseRows || []);
    container.querySelector('[data-day-filter="open"]').setAttribute("aria-pressed", state.dayFilter === "open");
    container.querySelector('[data-day-filter="tasks"]').setAttribute("aria-pressed", state.dayFilter !== "open");
    if (state.dayFilter === "open") rows.scrollIntoView({block:"start", behavior:"smooth"});
  });
  const testButton = container.querySelector("[data-complete-notification-test]");
  if (testButton) testButton.onclick = () => completeNotificationTest(notificationTest, testButton);
  document.getElementById("dayTaskRows").onclick = event => {
    const showcaseCard = event.target.closest("[data-showcase-day]");
    if (showcaseCard) {
      const row = state.dayProjection?.showcaseRows?.find(item => String(item.id) === showcaseCard.dataset.showcaseDay);
      if (row) return openShowcaseItem(row);
      return;
    }
    const statusButton = event.target.closest("[data-day-order-status]");
    if (statusButton) {
      event.stopPropagation();
      return changeOrderStatus(statusButton.dataset.dayOrderStatus, statusButton.dataset.nextStatus, statusButton);
    }
    const approval = event.target.closest("[data-approval-order]");
    if (approval) return openEditOrderModal(approval.dataset.approvalOrder);
    const order = event.target.closest("[data-fworder]");
    if (order) return openFlowwowInfo(order.dataset.fworder, daysOrders.find(item => String(item.flowwow_id) === order.dataset.fworder));
    const localOrder = event.target.closest("[data-day-order]");
    if (localOrder) return openEditOrderModal(localOrder.dataset.dayOrder);
    const toggle = event.target.closest("[data-toggle]");
    if (toggle) return toggleTaskDone(toggle.dataset.toggle);
    const card = event.target.closest("[data-taskmodal]");
    if (card) openTaskModal(card.dataset.taskmodal);
  };
}

function visibleDayTasks(projection) {
  return projection.original.filter(matchesTaskRole)
    .sort((a,b) => Number(a.done) - Number(b.done) || a.scheduled_time.localeCompare(b.scheduled_time));
}

function dayTaskRows(tasks, approvals, isOff, orders = [], showcaseRows = []) {
  const entries = tasks.map(task => ({kind:"task", time:task.scheduled_time, done:task.done, data:task}));
  const localIds = new Set(orders.filter(order => order.source !== "flowwow").map(order => String(order.id)));
  approvals.filter(order => !localIds.has(String(order.order_id))).forEach(order => entries.push({
    kind:"approval", time:order.scheduled_time || order.time, done:order.status === "done", data:order,
  }));
  orders.forEach(order => entries.push({
    kind:order.source === "flowwow" ? "order" : "assembly", time:order.day_stage === "assembly" ? "" : order.time,
    done:order.status === "done", data:order,
  }));
  showcaseRows.forEach(row => entries.push({kind:"showcase", time:row.phase === "dismantle" ? "00:00" : "19:00", done:false, data:row}));
  entries.sort((a,b) => Number(["task","showcase"].includes(a.kind)) - Number(["task","showcase"].includes(b.kind)) ||
    (a.time || "99:99").localeCompare(b.time || "99:99"));
  const pending = entries.filter(entry => !entry.done);
  const completed = state.dayFilter === "open" ? [] : entries.filter(entry => entry.done);
  const card = entry => entry.kind === "order" ? flowwowDayCardHtml(entry.data)
    : entry.kind === "assembly" ? localOrderDayCardHtml(entry.data)
    : entry.kind === "approval" ? approvalCard(entry.data) : entry.kind === "showcase" ? showcaseDayCardHtml(entry.data) : taskCardHtml(entry.data);
  let html = pending.map(card).join("");
  if (completed.length) {
    html += `<div class="section-title task-group">Выполнено (${completed.length})</div>` + completed.map(entry => {
      if (entry.kind === "order") return flowwowDayCardHtml(entry.data);
      if (entry.kind === "assembly") return localOrderDayCardHtml(entry.data);
      if (entry.kind === "approval") return approvalCard(entry.data);
      return completedTaskRow(entry.data);
    }).join("");
  }
  return html || `<div class="empty-state">${isOff ? "Выходной день — задач нет" : "На этот день задач нет"}</div>`;
}

async function refreshDayOrders() {
  const projection = state.dayProjection;
  if (state.tab !== "day" || document.visibilityState === "hidden" || !projection || pendingOrders.size) return;
  try {
    const [data, salesData, showcaseData] = await Promise.all([
      api(`/api/orders?date_from=${projection.ds}&date_to=${addDays(projection.ds, 2)}`),
      api(`/api/sales?date=${projection.ds}`).catch(() => null),
      api(`/api/showcase/due?date=${projection.ds}`).catch(() => null),
    ]);
    if (state.tab !== "day" || projection !== state.dayProjection || pendingOrders.size) return;
    const orders = dayOrders(data.orders, projection.ds);
    const approvals = (projection.approvals || []).map(approval => {
      const saved = data.orders.find(order => order.source !== "flowwow" && String(order.id) === String(approval.order_id));
      return saved ? {...approval, status:saved.status, done:saved.status !== "new", delivery_mode:saved.delivery_mode, delivery:saved.delivery} : approval;
    });
    if (JSON.stringify(orders) !== JSON.stringify(projection.orders) || JSON.stringify(approvals) !== JSON.stringify(projection.approvals || [])) {
      projection.orders = orders;
      projection.approvals = approvals;
      state.ordersCache = null;
      refreshDayListOnly();
      const metric = document.querySelector('[data-day-filter="orders"] strong');
      const delivery = orders.filter(order => order.date === projection.ds);
      if (metric) metric.textContent = `${delivery.filter(order => order.status === "done").length} из ${delivery.length}`;
    }
    if (Array.isArray(showcaseData?.rows) && JSON.stringify(showcaseData.rows) !== JSON.stringify(projection.showcaseRows || [])) {
      projection.showcaseRows = showcaseData.rows;
      refreshDayListOnly();
    }
    if (salesData) {
      const salesMins = daySales(salesData.sales, roleFloristId()).reduce((total, sale) => total + (sale.minutes || 0), 0);
      if (salesMins !== projection.salesMins) {
        projection.salesMins = salesMins;
        const block = document.getElementById("dayShiftBlock");
        const {isOffice, shiftMinutes} = dayShiftSettings();
        if (block) block.innerHTML = renderShiftTime(Number(block.dataset.minutes), isOffice ? 0 : salesMins, projection.isOff, shiftMinutes);
        if (document.getElementById("shipmentPanel")) loadShipments(projection.ds, null, salesData.sales);
      }
    }
  } catch (_) {
    // Keep the last confirmed state; the next background read will retry.
  }
}

setInterval(refreshDayOrders, 30000);

function flowwowDayCardHtml(order) {
  const clock = order.time ? order.time + (order.end_time ? "–" + order.end_time : "") : "Время уточняется";
  if (order.status === "done") return `<button type="button" class="completed-task-row completed-order-row is-done" data-fworder="${esc(order.flowwow_id)}">
    <span aria-hidden="true">✓</span><time>${esc(clock)}</time><s>Заказ Flowwow №${esc(order.flowwow_id)} · ${esc(order.client || "Клиент не указан")}</s>
  </button>`;
  return `<button type="button" class="day-order-card" data-fworder="${esc(order.flowwow_id)}">
    <time>${esc(clock)}</time>
    ${order.refs?.[0] ? `<img src="${esc(order.refs[0])}" alt="" loading="lazy">` : ""}
    <span class="day-order-copy"><span class="day-order-name">${esc(order.client || "Клиент не указан")}</span>
      <small>💐 Заказ Flowwow №${esc(order.flowwow_id)} · ${esc(order.flowwow_status_label)}</small>
      ${order.delivery ? `<small>${esc(order.delivery)}</small>` : ""}</span>
    <span aria-hidden="true">›</span>
  </button>`;
}

function orderPickup(order) {
  return order.delivery_mode === "pickup" || (!order.delivery_mode && /^Самовывоз/i.test(order.delivery || ""));
}

function orderStateLabel(status, order = {}) {
  if (status === "sent" && orderPickup(order)) return "Выдан";
  return {new:"Новый", confirmed:"Согласовано", assembled:"Собран", sent:"Отправлен", done:"Выполнен"}[status] || "Новый";
}

function localOrderDayCardHtml(order) {
  const dispatch = order.day_stage === "dispatch";
  const pickup = orderPickup(order);
  const handoff = pickup ? "Выдать" : "Отправить";
  const status = order.status || "new";
  const action = status === "new" ? "Согласовать состав" : status === "confirmed" ? "Собрать"
    : status === "sent" ? "Завершить" : handoff;
  const title = `${action} · ${order.type === "wedding" ? "свадебный букет" : "обычный заказ"}`;
  const deliveryClock = order.time ? order.time + (order.end_time ? "–" + order.end_time : "") : "";
  const clock = dispatch ? (deliveryClock || "Время уточняется") : "Днём";
  const client = order.client || "Клиент не указан";
  if (status === "done") return `<button type="button" class="completed-task-row completed-order-row is-done" data-day-order="${esc(order.id)}">
    <span aria-hidden="true">✓</span><time>${esc(clock)}</time><s>Выполнен · ${esc(client)}</s>
  </button>`;
  const next = {new:"confirmed", confirmed:"assembled", assembled:"sent", sent:"done"}[status];
  return `<div class="day-order-card day-local-order task-tone-${order.type === "wedding" ? "pink" : "red"}" data-local-order-id="${esc(order.id)}">
    <button type="button" class="day-local-details" data-day-order="${esc(order.id)}">
      ${order.refs?.[0] ? `<img src="${esc(order.refs[0])}" alt="" loading="lazy">` : ""}
      <span class="day-order-copy"><span class="day-order-name">${esc(title)}</span>
        <small>${esc(client)} · выдача ${esc(shortDay(order.date))}${deliveryClock ? " · " + esc(deliveryClock) : ""}</small>
        <small>${esc(clock)} · ${esc(orderStateLabel(status, order))}</small></span>
    </button>
    <button type="button" class="btn-secondary day-order-action" data-day-order-status="${esc(order.id)}"
      data-next-status="${next}" aria-label="${esc(orderStateLabel(next, order))} · ${esc(client)}">${esc(orderStateLabel(next, order))}</button>
  </div>`;
}

function completedTaskRow(task) {
  const content = `<span aria-hidden="true">✓</span><time>${esc(task.scheduled_time)}</time><s>${esc(task.title)}</s>`;
  return task.id
    ? `<button type="button" class="completed-task-row" data-taskmodal="${task.id}">${content}</button>`
    : `<div class="completed-task-row">${content}</div>`;
}

function showActionError(error) {
  if (error.message === "auth") return;
  const message = error?.message || String(error);
  if (typeof tg?.showAlert === "function") tg.showAlert(message);
  else {
    const status = document.querySelector("#modalSheet [role=status]");
    if (status) status.textContent = message;
    else window.alert(message);
  }
}

async function saveTask(task, request, { refresh = true } = {}) {
  if (pendingTasks.has(task.id)) return;
  pendingTasks.add(task.id);
  const control = document.querySelector(`[data-toggle="${task.id}"]`);
  if (control) {
    control.disabled = true;
    control.setAttribute("aria-busy", "true");
  }
  try {
    await request();
  } finally {
    pendingTasks.delete(task.id);
    if (control) {
      control.disabled = false;
      control.removeAttribute("aria-busy");
    }
    if (refresh) render();
  }
}

function refreshDayListOnly() {
  if (state.tab !== "day" || !state.dayProjection) return;
  const rows = document.getElementById("dayTaskRows");
  if (!rows) return;
  rows.innerHTML = dayTaskRows(state.tasks, state.dayProjection.approvals, state.dayProjection.isOff, state.dayProjection.orders || [], state.dayProjection.showcaseRows || []);
}

function renderShiftTime(taskMins, salesMins, isOff, shiftMinutes = 660) {
  const capacity = isOff ? 0 : shiftMinutes;
  const breakMins = isOff ? 0 : 60;
  const occupied = taskMins + salesMins + breakMins;
  const free = capacity - occupied;
  const total = Math.max(occupied, capacity, 1);
  const segments = [
    { label: "Задачи", minutes: taskMins, css: "bar-tasks" },
    { label: "Продажи", minutes: salesMins, css: "bar-sales" },
    { label: "Перерыв", minutes: breakMins, css: "bar-break" },
  ].filter(item => item.minutes > 0);
  return `<div class="card day-shift">
    <div class="shift-summary">
      <strong>${isOff ? "Выходной по графику" : "Смена " + shiftMinutes / 60 + " ч"}</strong>
      ${isOff ? "" : `<span>${free < 0 ? "Сверх плана " : "Свободно "}${hoursAndMinutes(Math.abs(free))}</span>`}
    </div>
    ${isOff ? "" : `<div class="day-plan">Занято ${hoursAndMinutes(occupied)} · включая перерыв 1 ч</div>`}
    ${segments.length ? `<div class="shift-timeline-bar" role="img"
      aria-label="${segments.map(item => item.label + ": " + hoursAndMinutes(item.minutes)).join(", ")}">
      ${segments.map(item => `<div class="shift-segment ${item.css}"
        style="flex-basis:${item.minutes / total * 100}%"
        title="${item.label} · ${hoursAndMinutes(item.minutes)}"><span>${item.label}</span></div>`).join("")}
    </div><div class="shift-legend">${segments.map(item => `<span>${item.label} · ${hoursAndMinutes(item.minutes)}</span>`).join("")}</div>` : ""}
  </div>`;
}

function shiftLateMinutes(report) {
  if (!report.receipt_time) return null;
  if (report.late_minutes != null) return report.late_minutes;
  const [hours, minutes] = report.receipt_time.split(":").map(Number);
  return report.late_type ? Math.max(0, hours * 60 + minutes - 600) : 0;
}

function shiftReportCard(report) {
  const opening = report.receipt_time ? `Открыта в ${esc(report.receipt_time)}${report.late_type ? ` · опоздание ${fmt(shiftLateMinutes(report))} мин` : ""}` : "Чек открытия ожидается";
  const closing = report.closed_at ? `Закрыта в ${esc(report.closed_at)}${report.overtime_minutes ? " · переработка " + hoursAndMinutes(report.overtime_minutes) : ""}` : report.report_step === "fridge" ? "" : "Чек закрытия ожидается";
  const photoReport = report.report_step === "done" ? "Чек и фото холодильника приняты" :
    report.report_step === "fridge" ? "Чек закрытия принят · ожидается фото холодильника" : "";
  return `<div class="card shift-receipts"><strong>${esc(report.name)}</strong>
    <div>${opening}</div>${closing ? `<div>${closing}</div>` : ""}${photoReport ? `<div>${photoReport}</div>` : ""}</div>`;
}

function approvalCard(order) {
  return localOrderDayCardHtml({...order, id:order.order_id, date:order.delivery_date,
    day_stage:"approval", status:order.status || (order.done ? "confirmed" : "new")});
}

async function loadShipments(day, fid, accounted, offset = 0) {
  const panel = document.getElementById("shipmentBody");
  if (!panel) return;
  const title = "<strong>Отгрузки МойСклад</strong>";
  const query = new URLSearchParams({day, offset, include_summary: true});
  if (fid) query.set("florist_id", fid);
  try {
    const page = await api(`/api/integrations/moysklad/shipments?${query}`);
    if (!panel.isConnected) return;
    const credits = new Map(accounted.filter(sale => sale.source === "moysklad").map(sale => [sale.id, sale]));
    const points = [...credits.values()].reduce((total, sale) => total + (sale.points || 0), 0);
    panel.innerHTML = `<div class="shipments-head"><span>${title} · <strong>${fmt(page.total_kopecks / 100)} ₽</strong></span></div>
        <small>${fmt(page.conducted_count)} продаж · ${fmt(points)} б. учтено</small>
      <div class="shipment-list"></div>`;
    const list = panel.querySelector(".shipment-list");
    list.innerHTML = page.rows.length ? page.rows.map((item, index) => {
      const credit = credits.get(item.id);
      const note = !item.conducted ? " · Черновик" : !credit || credit.price !== item.sum_kopecks / 100
        ? " · Ожидает учёта" : !credit.florist_id ? " · Сотрудник не определён" : "";
      return `<button class="shipment-row" data-shipment-index="${index}">
        <span class="shipment-origin">
          <span><strong class="shipment-time">${esc(item.document_time?.slice(11, 16) || "—")}</strong> <span>№${esc(item.number)}</span></span>
          <small>${esc(item.channel || item.shipment_type || "Канал не указан")}${item.order_number ? " · Заказ №" + esc(item.order_number) : ""}${note}</small>
        </span>
        <span class="shipment-amount"><span>${fmt(item.sum_kopecks / 100)} ₽</span><small>${fmt(item.points)} б.${item.minutes ? " · " + hoursAndMinutes(item.minutes) : ""}</small></span>
      </button>`;
    }).join("") : '<div class="summary-stat-label">На эту дату отгрузок нет.</div>';
    panel.querySelectorAll("[data-shipment-index]").forEach(button => {
      button.onclick = () => openShipment(page.rows[Number(button.dataset.shipmentIndex)]);
    });
    if (offset > 0) addPageButton(list, "Назад", () => loadShipments(day, fid, accounted, Math.max(0, offset - page.limit)));
    if (page.has_more) addPageButton(list, "Дальше", () => loadShipments(day, fid, accounted, offset + page.limit));
  } catch (e) {
    if (!panel.isConnected || e.message === "auth") return;
    panel.innerHTML = title + `<div class="summary-stat-label">${esc(e.message)}</div>`;
    addPageButton(panel, "Обновить", () => loadShipments(day, fid, accounted, offset));
  }
}

function addPageButton(container, text, action) {
  const button = document.createElement("button");
  button.className = "btn-secondary";
  button.textContent = text;
  button.onclick = action;
  container.append(button);
}

async function openShipment(shipment, offset = 0) {
  openModal(`<div class="section-title">${esc(shipment.channel || shipment.shipment_type || "Канал не указан")}</div>
    <div class="shipment-detail-meta">Отгрузка №${esc(shipment.number)}${shipment.document_time ? " · " + esc(shipment.document_time.slice(11, 16)) : ""}${shipment.order_number ? " · Заказ №" + esc(shipment.order_number) : ""} · ${fmt(shipment.points)} б.</div>
    <div id="shipmentPositions" class="summary-stat-label">Загрузка…</div>
    <div class="modal-actions"><button class="btn-primary" onclick="closeModal()">Закрыть</button></div>`);
  const positions = document.getElementById("shipmentPositions");
  try {
    const page = await api(`/api/integrations/moysklad/shipments/${encodeURIComponent(shipment.id)}/positions?offset=${offset}`);
    if (!positions.isConnected) return;
    positions.innerHTML = page.rows.map(item => `
      <div class="shipment-row"><span>${esc(item.name || "Позиция")}</span>
        <strong>${fmt(item.quantity)} × ${fmt(item.unit_price_kopecks / 100)} ₽</strong>
      </div>`).join("") || "Позиций нет.";
    if (offset > 0) addPageButton(positions, "Назад", () => openShipment(shipment, Math.max(0, offset - page.limit)));
    if (page.has_more) addPageButton(positions, "Дальше", () => openShipment(shipment, offset + page.limit));
  } catch (e) {
    if (positions.isConnected) positions.textContent = e.message;
  }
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
    if (state.tab === "day") render();
  } catch (e) {
    if (tg?.showAlert) tg.showAlert(e.message);
    else window.alert(e.message);
  } finally {
    button.disabled = false;
  }
}

function shiftDay(n) {
  state.dayFilter = null;
  state.selectedDay = addDays(state.selectedDay, n);
  render();
}

const TASK_COLOR_OPTIONS = [
  {value:"", label:"Без цвета", dot:"#ffffff"},
  {value:"yellow", label:"Жёлтый", dot:"#eac55b"},
  {value:"orange", label:"Оранжевый", dot:"#e9a160"},
  {value:"green", label:"Зелёный", dot:"#9caf6a"},
  {value:"turquoise", label:"Бирюзовый", dot:"#67b6ad"},
  {value:"blue", label:"Голубой", dot:"#88aee0"},
  {value:"purple", label:"Сиреневый", dot:"#b09ad6"},
  {value:"gray", label:"Серый", dot:"#a5a9ae"},
  {value:"neutral", label:"Белый", dot:"#ffffff"},
];
const tColors = TASK_COLOR_OPTIONS.map(option => option.value).filter(Boolean);

function taskColorPicker(id, value = "") {
  const selected = TASK_COLOR_OPTIONS.find(option => option.value === value) || TASK_COLOR_OPTIONS[0];
  const choice = option => `<span class="task-color-dot" style="background:${option.dot}" aria-hidden="true"></span><span>${option.label}</span>`;
  return `<div class="field"${id === "nwTColor" ? ' id="nwTColorField"' : ""}>
    <label id="${id}Label">Цвет карточки</label>
    <details class="task-color-picker">
      <input id="${id}" type="hidden" value="${selected.value}">
      <summary aria-labelledby="${id}Label ${id}Value"><span id="${id}Value" data-color-current>${choice(selected)}</span></summary>
      <div class="task-color-options" role="group" aria-label="Цвета карточки">
        ${TASK_COLOR_OPTIONS.map(option => `<button type="button" class="task-color-option" data-color-value="${option.value}"
          aria-pressed="${option.value === selected.value}" onclick="selectTaskColor(this)">${choice(option)}</button>`).join("")}
      </div>
    </details>
  </div>`;
}

function selectTaskColor(button) {
  const picker = button.closest(".task-color-picker");
  const input = picker.querySelector("input");
  input.value = button.dataset.colorValue;
  picker.querySelector("[data-color-current]").innerHTML = button.innerHTML;
  picker.querySelectorAll("[data-color-value]").forEach(option =>
    option.setAttribute("aria-pressed", String(option === button)));
  picker.open = false;
  picker.querySelector("summary").focus();
  input.dispatchEvent(new Event("change", {bubbles:true}));
}

function taskCardColor(task) {
  return tColors.includes(task.card_color) ? task.card_color : "neutral";
}

function taskCardHtml(t) {
  const comment = String(t.comment || "").trim();
  const urgency = urgencyOf(t);
  const person = (ME.florists || []).find(f => f.id === t.florist_id)?.name ||
    (t.florist_id === ME.id ? "Мои" : t.florist_name);
  const label = { "urg-today": "🔥 Сегодня", "urg-imp": "📌 Важно", "urg-win": "🌿 Окно" }[urgency.cls] || urgency.label;
  const duration = t.duration_min ? hoursAndMinutes(t.duration_min) : "";
  const transfer = t.carried > 0
    ? `перенос ${fmt(t.carried)}${t.move_limit != null ? "/" + fmt(t.move_limit) : ""}` : "";
  return `
    <div class="task-item day-task-card task-tone-${taskCardColor(t)} ${t.done ? "done" : ""}" data-taskmodal="${t.id}">
      <div class="task-row-1">
        <time class="task-time ${t.scheduled_time ? "" : "task-time-window"}" title="${t.scheduled_time ? "" : "Днём"}">${esc(t.scheduled_time || "Днём")}</time>
        <div class="task-name">${esc(t.title)}${t.mandatory ? ' <span class="card-base">БАЗА</span>' : ""}</div>
        <span class="card-points" title="Длительность задачи">${esc(duration)}</span>
        <button type="button" class="check-btn ${t.done ? "checked" : ""} ${!t.can_complete ? "check-unavailable" : ""}" data-toggle="${t.id}"
          aria-label="${t.done ? "Задача выполнена" : !t.can_complete ? "Почему задача недоступна" : t.require_photo ? "Загрузить фотоотчёт" : "Отметить выполненной"}"
          ${pendingTasks.has(t.id) ? "disabled" : ""} ${pendingTasks.has(t.id) ? 'aria-busy="true"' : ""} aria-pressed="${t.done}">${t.done ? "✓" : ""}</button>
      </div>
      <div class="task-row-2">
        <span class="badge-urg ${urgency.cls}">${label}</span>
        <span class="card-person" title="${esc(person || "")}">${esc(person || "—")}</span>
        <span class="card-visibility">${t.visibility === "private" ? "Только мне" : "Видно всем"}</span>
        <span class="card-tail">${[transfer, t.require_photo ? "📷 Фото" : ""].filter(Boolean).join(" · ")}</span>
      </div>
      ${comment ? `<p class="day-task-comment" aria-label="Комментарий к задаче">${esc(comment)}</p>` : ""}
      ${t.from_yesterday || t.needs_assignee ? `<div class="day-task-notes">
        ${t.from_yesterday ? "Просрочено · не выполнено вчера" : ""}${t.from_yesterday && t.needs_assignee ? " · " : ""}
        ${t.needs_assignee ? "Нужен исполнитель" : ""}
      </div>` : ""}
    </div>`;
}

async function toggleTaskDone(id) {
  const task = state.tasks.find(item => item.id === Number(id));
  if (task) await completeTask(task);
}

async function prepareTaskReport(file) {
  if (!file || !file.size) throw new Error("Выберите фотографию работы.");
  if (file.size > 30 * 1024 * 1024) throw new Error("Исходное фото должно быть до 30 МБ.");
  const url = URL.createObjectURL(file);
  try {
    const image = new Image();
    image.src = url;
    await image.decode();
    const scale = Math.min(1, 2048 / Math.max(image.naturalWidth, image.naturalHeight));
    const canvas = document.createElement("canvas");
    canvas.width = Math.max(1, Math.round(image.naturalWidth * scale));
    canvas.height = Math.max(1, Math.round(image.naturalHeight * scale));
    const context = canvas.getContext("2d");
    if (!context) throw new Error("canvas");
    context.fillStyle = "#fff";
    context.fillRect(0, 0, canvas.width, canvas.height);
    context.drawImage(image, 0, 0, canvas.width, canvas.height);
    const photo = await new Promise(resolve => canvas.toBlob(resolve, "image/jpeg", 0.9));
    if (!photo || photo.size > 10 * 1024 * 1024) throw new Error("size");
    return photo;
  } catch (_) {
    throw new Error("Не удалось подготовить фото. Выберите JPG или PNG либо сохраните фото в этом формате и повторите.");
  } finally {
    URL.revokeObjectURL(url);
  }
}

async function completeTask(task) {
  if (!task || pendingTasks.has(task.id)) return;
  if (!task.can_complete) {
    openModal(`<div class="section-title">${esc(task.title)}</div>
      <p role="status">${esc(task.completion_unavailable || "Задача недоступна для завершения.")}</p>
      <div class="modal-actions"><button type="button" class="btn-primary" onclick="closeModal()">Закрыть</button></div>`);
    return;
  }
  if (task.require_photo) {
    openModal(`
      <div class="section-title">Фотоотчёт · ${esc(task.title)}</div>
      <form id="taskReportForm">
        <div class="field"><label>Загрузите фото работы</label>
          <input id="taskReportFile" type="file" accept="image/*" hidden>
          <button id="taskReportChoose" type="button" class="btn-secondary report-choose">📷 Выбрать фото</button>
          <small id="taskReportFilename">Фото не выбрано</small>
          <small>Фото будет подготовлено для отправки автоматически.</small>
        </div>
        <p id="taskReportMessage" role="status"></p>
        <div class="modal-actions">
          <button type="button" class="btn-secondary" onclick="closeModal()">Отмена</button>
          <button type="submit" class="btn-primary">Отправить и завершить</button>
        </div>
      </form>`);
    const form = document.getElementById("taskReportForm");
    const fileInput = form.querySelector("#taskReportFile");
    const choose = form.querySelector("#taskReportChoose");
    choose.onclick = () => fileInput.click();
    fileInput.onchange = () => {
      form.querySelector("#taskReportFilename").textContent = fileInput.files[0]?.name || "Фото не выбрано";
      form.querySelector("[role=status]").textContent = "";
    };
    form.onsubmit = async event => {
      event.preventDefault();
      if (pendingTasks.has(task.id)) return;
      const input = form.querySelector("input");
      const file = input.files[0];
      const message = form.querySelector("[role=status]");
      if (!file) {
        message.textContent = "Выберите фотографию работы.";
        return;
      }
      const button = form.querySelector("button[type=submit]");
      button.disabled = true;
      input.disabled = true;
      choose.disabled = true;
      message.textContent = "Подготавливаю фото…";
      try {
        const photo = await prepareTaskReport(file);
        message.textContent = "Отправляю фото…";
        await saveTask(task, async () => {
          await api(`/api/tasks/${task.id}/report`, {
            method: "POST", body: photo,
            headers: { "Content-Type": photo.type },
          });
          if (form.isConnected) closeModal();
        }, {refresh: false});
        await render();
      } catch (error) {
        message.textContent = error.message;
      } finally {
        button.disabled = false;
        input.disabled = false;
        choose.disabled = false;
      }
    };
    return;
  }
  const wasDone = task.done;
  task.done = true;
  task.status = "done";
  task.can_complete = false;
  refreshDayListOnly();
  try {
    await saveTask(task, async () => {
      await api(`/api/tasks/${task.id}/status`, { method: "POST", body: JSON.stringify({ action: "done" }) });
      if (state.openTask === task) closeModal();
    }, { refresh: false });
    tg?.HapticFeedback?.notificationOccurred("success");
    const metric = document.querySelector('[data-day-filter="tasks"] strong');
    if (metric) {
      const done = state.tasks.filter(item => item.done).length + (state.dayProjection?.approvals || []).filter(o => o.done).length;
      const total = state.tasks.length + (state.dayProjection?.approvals || []).length;
      metric.textContent = `${done} из ${total}`;
    }
  } catch (error) {
    task.done = wasDone;
    task.status = "pending";
    showActionError(error);
    render();
  }
}

// ── ВИД: Заказы ───────────────────────────────────────────

async function renderOrders(version, forceRefresh = false) {
  const container = document.getElementById("viewContainer");
  const day = state.ordersDay;
  const from = addDays(day, -7), to = addDays(day, 7);
  const cached = !forceRefresh && state.ordersCache && state.ordersCache.day === day && state.ordersCache.data;
  let data;
  if (cached) {
    data = state.ordersCache.data;
  } else {
    data = await api(`/api/orders?date_from=${from}&date_to=${to}`);
    state.ordersCache = { day, data, at: Date.now() };
    prefetchOrderDay(addDays(day, 1));
    prefetchOrderDay(addDays(day, -1));
  }
  if (version !== state.viewVersion) return;
  const byDay = {};
  data.orders.forEach(o => (byDay[o.date] = byDay[o.date] || []).push(o));
  const visibleFrom = addDays(day, -1), visibleTo = addDays(day, 1);

  container.innerHTML = `
    <div class="section-head">
      <div class="section-title">Заказы · ${esc(shortDay(day))}</div>
      ${ME.role === "director" ? `<div class="order-tools"><button class="btn-secondary" onclick="openReminderImport()">Импорт</button><button class="btn-primary" onclick="openNewOrderModal('${day}')">+ Заказ</button></div>` : ""}
    </div>
    <label class="order-date-jump">Перейти к дате <input id="ordersDateJump" type="date" value="${esc(day)}"></label>
    <div class="kanban-track" tabindex="0" aria-label="Заказы по дням">
      ${[visibleFrom, day, visibleTo].map(ds => {
        const list = byDay[ds] || [];
        return `
        <div class="kanban-col">
          <div class="col-date-header">
            <span>${esc(shortDay(ds))}${ds === ME.today ? " · сегодня" : ""}</span>
            <span class="summary-stat-label">${list.length} заказ(ов)</span>
          </div>
          ${list.length ? list.map(orderCardHtml).join("") : `<div class="empty-state">На этот день заказов нет</div>`}
        </div>`;
      }).join("")}
    </div>`;

  container.querySelector("#ordersDateJump").onchange = event => {
    if (!event.target.value) return;
    state.ordersDay = event.target.value;
    state.ordersCache = null;
    render();
  };
  const track = container.querySelector(".kanban-track");
  const stride = track.children[1].offsetLeft - track.children[0].offsetLeft;
  track.scrollLeft = stride;
  track.onkeydown = event => {
    if (event.target !== track || !["ArrowLeft","ArrowRight"].includes(event.key)) return;
    event.preventDefault();
    shiftOrderDay(event.key === "ArrowLeft" ? -1 : 1);
  };
  let scrollTimer;
  track.addEventListener("scroll", () => {
    clearTimeout(scrollTimer);
    scrollTimer = setTimeout(() => {
      if (version !== state.viewVersion || !stride) return;
      const step = Math.round(track.scrollLeft / stride) - 1;
      if (step) shiftOrderDay(step);
    }, 120);
  }, {passive: true});

  container.querySelectorAll("[data-order]").forEach(elm => elm.onclick = () => openEditOrderModal(elm.dataset.order));
  container.querySelectorAll("[data-fworder]").forEach(elm => elm.onclick = () =>
    openFlowwowInfo(elm.dataset.fworder, data.orders.find(order => String(order.flowwow_id) === elm.dataset.fworder)));
  bindOrderPhotos(container);
}

// Resolve only alternate sizes of the SAME Flowwow asset. Stored URLs, signed
// query parameters and other providers are never rewritten.
function orderPhotoSources(source) {
  const result = [source];
  try {
    const url = new URL(source, window.location.href);
    if (url.protocol !== "https:" || !/(^|\.)flowwow\.com$/i.test(url.hostname)) return result;
    const size = url.pathname.match(/\/\d{2,4}x\d{2,4}\//);
    if (!size || !url.pathname.startsWith("/data/")) return result;
    for (const replacement of ["/", "/1000x1000/", "/1920x1920/"]) {
      const variant = new URL(url);
      variant.pathname = url.pathname.replace(size[0], replacement);
      if (!result.includes(variant.href)) result.push(variant.href);
    }
  } catch { /* local/data images retain their exact source */ }
  return result;
}

function loadOrderPhoto(source) {
  return new Promise(resolve => {
    const image = new Image();
    let finished = false;
    const finish = value => {
      if (finished) return;
      finished = true;
      clearTimeout(timer);
      image.onload = image.onerror = null;
      resolve(value);
    };
    const timer = setTimeout(() => { finish(null); image.src = ""; }, 8000);
    image.onload = () => finish(image.naturalWidth && image.naturalHeight ?
      {url:source, width:image.naturalWidth, height:image.naturalHeight} : null);
    image.onerror = () => finish(null);
    image.src = source;
  });
}

async function openOrderPhoto(source, caption) {
  const hadModal = document.getElementById("modalBackdrop").classList.contains("open");
  const previous = document.getElementById("modalSheet").innerHTML;
  openModal(`<div class="section-title">${esc(caption || "Фото заказа")}</div>
    <div class="order-photo-view"><img src="${esc(source)}" alt="Фото заказа"></div>
    <p class="summary-stat-label" data-photo-status role="status">Загружаем доступную полную версию…</p>
    <div class="modal-actions"><button class="btn-secondary" type="button" data-photo-file hidden>Открыть файл</button>
      <button class="btn-primary" type="button" data-photo-back>Назад</button></div>`);
  const sheet = document.getElementById("modalSheet");
  const image = sheet.querySelector(".order-photo-view img");
  sheet.querySelector("[data-photo-back]").onclick = () => {
    if (!hadModal) { closeModal(); return; }
    openModal(previous); bindOrderPhotos(sheet);
  };
  const sources = orderPhotoSources(source);
  const primary = await Promise.all(sources.slice(0, 2).map(loadOrderPhoto));
  // When the unresized file exists, avoid downloading more derived sizes.
  const results = primary[1] ? primary : primary.concat(await Promise.all(sources.slice(2).map(loadOrderPhoto)));
  if (sheet.querySelector(".order-photo-view img") !== image || !document.getElementById("modalBackdrop").classList.contains("open")) return;
  const best = results.filter(Boolean).sort((a,b) => b.width*b.height - a.width*a.height)[0];
  const status = sheet.querySelector("[data-photo-status]");
  if (!best) { status.textContent = "Фото не загрузилось. Вернитесь назад и попробуйте ещё раз."; return; }
  image.src = best.url;
  status.textContent = `${best.width} × ${best.height} · без дополнительного сжатия` +
    (Math.max(best.width, best.height) < 800 ? ". Источник передал небольшое фото." : "");
  const button = sheet.querySelector("[data-photo-file]");
  const target = new URL(best.url, window.location.href);
  if (["https:", "http:"].includes(target.protocol)) {
    button.hidden = false;
    button.onclick = () => tg?.openLink ? tg.openLink(target.href) : window.open(target.href, "_blank", "noopener,noreferrer");
  }
}

function bindOrderPhotos(root) {
  root.querySelectorAll("[data-ref]").forEach(element => element.onclick = event => {
    event.stopPropagation();
    openOrderPhoto(element.dataset.ref, element.dataset.cap);
  });
}

function prefetchOrderDay(day) {
  api(`/api/orders?date_from=${addDays(day, -1)}&date_to=${addDays(day, 1)}`).catch(() => {});
}

function shiftOrderDay(step) {
  state.ordersDay = addDays(state.ordersDay, step);
  render();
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
  if (o.source === "flowwow") return flowwowCardHtml(o);
  const phone = String(o.phone || "").trim();
  const dial = phone.replace(/[^+\d]/g, "");
  const address = o.address || (o.delivery_mode === "delivery" ? o.delivery : "");
  const mapHref = address && `https://yandex.ru/maps/?text=${encodeURIComponent(address)}`;
  const editable = ME.role === "director" ? `<span style="font-size:11px;color:var(--muted);">Изменить</span>` : "";
  return `
    <div class="order-card order-${o.type === "wedding" ? "wedding" : "regular"}" ${ME.role === "director" ? `data-order="${o.id}"` : ""}>
      <div class="order-top">
        <div class="order-type">
          <span class="type-dot ${o.type === "wedding" ? "wedding" : "regular"}"></span>
          <span>${esc(o.time && o.end_time ? o.time + "–" + o.end_time : o.time ? o.time + " · конец уточняется" : "Время уточняется")} · ${esc(o.type_label)}</span>
        </div>
        ${editable}
      </div>
      <div class="order-client">${esc(o.client)}${phone ? " · " + (/^\+?\d{5,}$/.test(dial)
        ? `<a href="tel:${esc(dial)}" onclick="event.stopPropagation()">${esc(phone)}</a>` : esc(phone)) : ""}</div>
      <div class="order-delivery">${mapHref
        ? `<a href="${esc(mapHref)}" target="_blank" rel="noopener" onclick="event.stopPropagation()">${esc(o.delivery || address)}</a>`
        : esc(o.delivery)}</div>
      ${(o.refs || []).length ? `
        <div class="ref-strip">
          ${o.refs.map((url, i) => `
            <div class="ref-thumb" data-ref="${esc(url)}" data-cap="Референс ${i + 1} · ${esc(o.client)}">
              <img src="${esc(url)}" alt="Референс ${i + 1}" />
            </div>`).join("")}
        </div>` : ""}
      ${o.composition ? `<div class="order-field"><strong>Состав:</strong> ${esc(o.composition)}</div>` : ""}
      ${o.type === "wedding" ? `<div class="order-field">Бутоньерка · ${o.boutonniere ? "Есть" : "Нет"}<br>Транспортировочный набор · ${o.transport_kit ? "Есть" : "Нет"}</div>` :
        o.has_card ? `<div class="order-field order-card-note"><strong>Открытка</strong><br>${esc(o.card_text)}</div>` : ""}
      ${o.comment ? `<div class="order-field"><strong>Комментарий:</strong> ${esc(o.comment)}</div>` : ""}
      <div class="order-workflow">
        <div class="order-status-buttons" data-order-status-for="${o.id}" aria-label="Статус заказа" onclick="event.stopPropagation()">
          ${Object.entries(ORDER_STATES).map(([id,label], idx, arr) => {
            const currentIdx = arr.findIndex(([k]) => k === (o.status || "new"));
            const disabled = idx === currentIdx || (ME.role !== "director" && idx < currentIdx);
            return `<button type="button" class="order-status-chip" data-status="${id}" ${disabled ? "disabled" : ""}
              aria-pressed="${(o.status || "new") === id}" onclick="changeOrderStatus(${o.id},'${id}',this)">${orderStateLabel(id, o)}</button>`;
          }).join("")}
        </div>
        <div class="order-status-feedback" data-order-status-feedback="${o.id}" role="status" aria-live="polite"></div>
      </div>
      ${!(o.refs || []).length ? '<div class="order-field order-photo-empty">Фото пока нет</div>' : ""}
      <div class="order-fin">
        <div class="fin-cell"><span>Бюджет</span><strong>${formatBudget(o)}</strong></div>
        <div class="fin-cell fin-prepaid"><span>Предоплата</span><strong>${fmt(o.prepaid)} ₽</strong></div>
        <div class="fin-cell"><span>Остаток</span><strong>${o.balance_paid ? "Оплачен" : o.balance != null ? fmt(o.balance) + " ₽" : formatReminder(o)}</strong></div>
      </div>
      ${!o.balance_paid ? `<button type="button" class="btn-secondary order-pay"
        onclick="event.stopPropagation(); openBalanceModal(${o.id})">Указать остаток / оплатить</button>` : ""}
    </div>`;
}

function flowwowCardHtml(o) {
  const phone = String(o.phone || "").trim();
  const dial = phone.replace(/[^+\d]/g, "");
  return `
    <div class="order-card order-flowwow" data-fworder="${o.flowwow_id}">
      <div class="order-top">
        <div class="order-type">
          <span class="type-dot flowwow"></span>
          <span>${esc(o.time ? o.time + (o.end_time ? "–" + o.end_time : "") : "Время уточняется")} · Flowwow</span>
        </div>
        <span class="task-pill fw-pill">${esc(o.flowwow_status_label)}</span>
      </div>
      <div class="order-client">№${o.flowwow_id} · ${esc(o.client)}${phone ? ` · <a href="tel:${esc(dial)}" onclick="event.stopPropagation()">${esc(phone)}</a>` : ""}</div>
      <div class="order-delivery">${esc(o.delivery)}${o.address ? " · " + esc(o.address) : ""}</div>
      ${o.refs?.length ? `<div class="ref-strip">${o.refs.map((url, i) => `
        <div class="ref-thumb" data-ref="${esc(url)}" data-cap="Фото заказа Flowwow №${o.flowwow_id}">
          <img src="${esc(url)}" alt="Фото ${i + 1}" /></div>`).join("")}</div>` : ""}
      ${o.composition ? `<div class="order-field"><strong>Состав:</strong> ${esc(o.composition)}</div>` : ""}
      ${o.has_card ? `<div class="order-field order-card-note"><strong>Открытка</strong><br>${esc(o.card_text)}</div>` : ""}
      ${o.comment ? `<div class="order-field"><strong>Комментарий:</strong> ${esc(o.comment)}</div>` : ""}
      <div class="order-fin">
        <div class="fin-cell"><span>Сумма заказа</span><strong>${fmt(o.amount)} ₽</strong></div>
        <div class="fin-cell"><span>МойСклад</span><strong>${o.ms_demand_id ? "Отгружен ✓" : o.flowwow_status === 6 || o.flowwow_status === 9 ? "Отменён" : "Синхронизация…"}</strong></div>
        <div class="fin-cell"><span>Источник</span><strong>Flowwow</strong></div>
      </div>
    </div>`;
}

function openFlowwowInfo(id, order = null) {
  const card = document.querySelector(`[data-fworder="${id}"]`);
  if (!card && !order) return;
  openModal(`<div class="section-title">Заказ Flowwow №${esc(id)}</div>
    ${order ? flowwowCardHtml(order) : ""}
    <p class="summary-stat-label">Статус и состав синхронизируются из Flowwow автоматически. Изменения вносятся в кабинете Flowwow.</p>
    <div class="modal-actions"><button class="btn-primary" onclick="closeModal()">Закрыть</button></div>`);
  bindOrderPhotos(document.getElementById("modalSheet"));
}

function openBalanceModal(id) {
  api(`/api/orders/${id}`).then(o => {
    const calculated = o.balance != null ? o.balance : Math.max(0, (o.amount || 0) - (o.prepaid || 0));
    openModal(`
      <div class="section-title">Остаток по заказу · ${esc(o.client)}</div>
      <form id="balanceForm">
        <div class="field"><label for="actualBalance">Фактический остаток (₽)</label>
          <input id="actualBalance" type="number" min="0" step="1" value="${calculated}"></div>
        <label class="flag"><input id="balancePaidFlag" type="checkbox" ${o.balance_paid ? "checked" : ""}> Остаток оплачен</label>
        <p role="status"></p>
        <div class="modal-actions">
          <button type="button" class="btn-secondary" onclick="closeModal()">Отмена</button>
          <button type="submit" class="btn-primary">Сохранить</button>
        </div>
      </form>`);
    document.getElementById("balanceForm").onsubmit = async e => {
      e.preventDefault();
      const button = e.target.querySelector('[type="submit"]');
      button.disabled = true;
      try {
        await api(`/api/orders/${id}`, { method: "PUT", body: JSON.stringify({
          balance: Number(document.getElementById("actualBalance").value) || 0,
          balance_paid: document.getElementById("balancePaidFlag").checked,
        })});
        state.ordersCache = null;
        closeModal();
        render();
      } catch (error) {
        showActionError(error);
      } finally { button.disabled = false; }
    };
  }).catch(showActionError);
}

async function settleOrder(id, button) {
  button.disabled = true;
  try {
    await api(`/api/orders/${id}`, {method:"PUT", body:JSON.stringify({balance_paid:true})});
    render();
  } catch (error) {
    (tg?.showAlert || window.alert)(error.message);
  } finally { button.disabled = false; }
}

// ── ВИД: Календарь ────────────────────────────────────────

async function renderCalendar(version) {
  const container = document.getElementById("viewContainer");
  const ds = state.calendarDay;
  const fid = roleFloristId();

  const calendarPerson = fid || (ME.role !== "director" ? ME.id : null);
  const shiftStaff = (ME.role !== "director" && ["Аня", "Кристина"].includes(ME.name)) || ME.florists.some(f => f.id === calendarPerson && f.shift_staff);

  if (state.calendarMode === "year") {
    const year = ds.slice(0, 4);
    const months = Array.from({length: 12}, (_, index) => {
      const month = `${year}-${String(index + 1).padStart(2, "0")}`;
      const first = new Date(Number(year), index, 1);
      const label = first.toLocaleDateString("ru-RU", {month:"long"});
      const offset = (first.getDay() + 6) % 7;
      const count = new Date(Number(year), index + 1, 0).getDate();
      return `<button class="calendar-mini-month" onclick="selectCalendarMonth('${month}')">
        <strong>${esc(label)}</strong>
        <span class="calendar-mini-grid" aria-hidden="true">
          ${Array.from({length: offset}, () => "<span></span>").join("")}
          ${Array.from({length: count}, (_, i) => {
            const day = `${month}-${String(i + 1).padStart(2, "0")}`;
            return `<span class="${day === ME.today ? "mini-today" : ""}">${i + 1}</span>`;
          }).join("")}
        </span>
      </button>`;
    }).join("");
    container.innerHTML = `${calendarNavigation(year)}
      <label class="progress-month">Перейти к месяцу <input id="calendarMonthJump" type="month" value="${esc(ds.slice(0, 7))}"></label>
      <div class="calendar-year-grid">${months}</div>`;
    container.querySelector("#calendarMonthJump").onchange = event => {
      if (/^\d{4}-\d{2}$/.test(event.target.value)) selectCalendarMonth(event.target.value);
    };
    return;
  }
  if (state.calendarMode === "week") {
    const start = ds;
    const last = addDays(start, 6);
    const [month, lastMonth] = [start.slice(0, 7), last.slice(0, 7)];
    const [data, next, odata] = await Promise.all([
      api(`/api/month?month=${month}`),
      month !== lastMonth ? api(`/api/month?month=${lastMonth}`) : null,
      api(`/api/orders?date_from=${start}&date_to=${last}`),
    ]);
    if (version !== state.viewVersion) return;
    const week = {
      days: {...data.days, ...next?.days},
      shift_days: {...data.shift_days, ...next?.shift_days},
    };
    const ordersByDay = {};
    odata.orders.filter(order => order.status !== "done").forEach(o => (ordersByDay[o.date] = ordersByDay[o.date] || []).push(o));

    let days = [];
    for (let i = 0; i < 7; i++) days.push(addDays(start, i));

    container.innerHTML = `
      ${calendarNavigation(`${shortDay(start)} — ${shortDay(last)}`)}
      <div class="seg-switch calendar-layout" aria-label="Вид расписания">
        ${[["list", "Список"], ["timeline", "Шкала времени"]].map(([value, label]) =>
          `<button class="seg-btn ${state.weekLayout === value ? "active" : ""}" type="button"
            aria-pressed="${state.weekLayout === value}" data-week-layout="${value}">${label}</button>`).join("")}
      </div>
      ${days.map(day => {
        const off = shiftStaff && !(week.shift_days[day] || []).includes(calendarPerson);
        return `<section class="card calendar-week-card ${off ? "off-shift" : ""}">
          <div class="calendar-date">${esc(shortDay(day))}${day === ME.today ? " · сегодня" : ""}
            ${off ? '<span class="calendar-shift-label">Выходной</span>' : ""}
          </div>
          ${renderDayEventsList(day, week, ordersByDay, state.weekLayout === "timeline")}
        </section>`;
      }).join("")}`;

    container.querySelectorAll("[data-week-layout]").forEach(button => button.onclick = () => {
      state.weekLayout = button.dataset.weekLayout;
      render();
    });
    updateCalendarNow();
    container.querySelectorAll("[data-orderid]").forEach(elm => elm.onclick = () => String(elm.dataset.orderid).startsWith("fw-") ? openFlowwowInfo(String(elm.dataset.orderid).slice(3), odata.orders.find(order => String(order.id) === elm.dataset.orderid)) : openEditOrderModal(elm.dataset.orderid));
    container.querySelectorAll("[data-taskid]").forEach(elm => elm.onclick = () => openTaskModal(elm.dataset.taskid));
    return;
  }

  return renderScrollingCalendar(version, calendarPerson, shiftStaff);
}

function calendarMonthOffset(month, offset) {
  const [year, number] = month.split("-").map(Number);
  const date = new Date(year, number - 1 + offset, 1);
  return date.getFullYear() + "-" + String(date.getMonth()+1).padStart(2,"0");
}

async function calendarMonthSection(month, calendarPerson, shiftStaff) {
  const [y,m] = month.split("-").map(Number);
  const first = new Date(y,m-1,1);
  const dim = new Date(y,m,0).getDate();
  const offset = (first.getDay()+6)%7;
  const [data,odata] = await Promise.all([
    api(`/api/month?month=${month}`),
    api(`/api/orders?date_from=${month}-01&date_to=${month}-${String(dim).padStart(2,"0")}`),
  ]);
  const ordersByDay = {};
  odata.orders.filter(order => order.status !== "done").forEach(order => (ordersByDay[order.date] ||= []).push(order));
  const cells = Array(offset).fill(null);
  for(let day=1;day<=dim;day++) cells.push(day);
  while(cells.length%7) cells.push(null);
  return `<section class="calendar-scroll-month" data-month="${month}">
    <h3>${esc(first.toLocaleDateString("ru-RU",{month:"long",year:"numeric"}))}</h3>
    <div class="cal-grid">${cells.map(d => {
        if (!d) return `<div class="cal-cell" style="background:#faf8f5;cursor:default;"></div>`;
        const dstr = `${month}-${String(d).padStart(2, "0")}`;
        const off = shiftStaff && !(data.shift_days[dstr] || []).includes(calendarPerson);
        const dayTasks = (data.days[dstr] || []).filter(calendarTaskVisible);
        const dayOrders = ordersByDay[dstr] || [];
        const score = dayTasks.filter(task => calendarSequenceVisible(task)).length + dayOrders.length * 2;
        const load = score >= 4 ? "high" : score >= 2 ? "mid" : "low";
        const pills = [];
        dayOrders.forEach(o => pills.push(`<div data-calendar-item class="cal-pill ${o.type === "wedding" ? "wedding-pill" : "regular-order-pill"}">${esc(o.source === "flowwow" ? "FW · " : o.type === "wedding" ? "Свад. " : "") + (o.last_name || o.client?.trim().split(/\s+/).pop() || "Заказ")}</div>`));
        dayTasks.filter(t => !t.done).forEach(t => {
          pills.push(`<div data-calendar-item ${calendarSequenceAttributes(t)} class="cal-pill task-tone-${taskCardColor(t)} ${t.future_occurrence && !t.recurrence_times?.length ? "future-occurrence" : ""}" data-calendar-task="${t.id}" title="${esc(t.title)}">${esc(t.title.split(" · ", 1)[0])}</div>`);
        });
        return `
          <button type="button" class="cal-cell ${off ? "off-shift" : ""} ${""}" data-calday="${dstr}"
            aria-label="${esc(shortDay(dstr) + (off ? " · выходной" : ""))}">
            <div class="cal-cell-top">
              <span class="load-dot load-${load}"></span>
              <span class="cal-day-num ${dstr === ME.today ? "today-circle" : ""}">${d}</span>
            </div>
            ${pills.join("")}
          </button>`;
      }).join("")}
    </div></section>`;
}

async function renderScrollingCalendar(version, person, shiftStaff) {
  const container = document.getElementById("viewContainer");
  const center = state.calendarDay.slice(0,7);
  const months = [-1,0,1].map(offset => calendarMonthOffset(center,offset));
  const sections = await Promise.all(months.map(month => calendarMonthSection(month,person,shiftStaff)));
  if(version !== state.viewVersion) return;
  container.innerHTML = `${calendarNavigation(new Date(center+"-01T12:00:00").toLocaleDateString("ru-RU",{month:"long",year:"numeric"}))}
    <div class="legend-inline"><span class="legend-item"><span class="load-dot load-low"></span>Свободно</span>
      <span class="legend-item"><span class="load-dot load-mid"></span>Средне</span>
      <span class="legend-item"><span class="load-dot load-high"></span>Плотно</span></div>
    <div class="cal-weekdays"><span>Пн</span><span>Вт</span><span>Ср</span><span>Чт</span><span>Пт</span><span>Сб</span><span>Вс</span></div>
    <div class="calendar-scroll" id="calendarScroll">${sections.join("")}</div>
    <div id="calendarSelectedEvents"></div>`;
  const scroll = container.querySelector("#calendarScroll");
  updateCalendarSequence();
  const target = scroll.querySelector(`[data-calday="${state.calendarDay}"]`);
  if(target) scroll.scrollTop = target.getBoundingClientRect().top-scroll.getBoundingClientRect().top+scroll.scrollTop-scroll.clientHeight/2+target.clientHeight/2;
  let loading = false;
  scroll.onscroll = async () => {
    const visible = [...scroll.children].find(section => section.getBoundingClientRect().bottom > scroll.getBoundingClientRect().top+scroll.clientHeight/2);
    if(visible) container.querySelector(".calendar-period").textContent = visible.querySelector("h3").textContent;
    const before = scroll.scrollTop < 160;
    const after = scroll.scrollHeight-scroll.scrollTop-scroll.clientHeight < 160;
    if(loading || (!before && !after)) return;
    loading = true;
    const month = calendarMonthOffset(before ? scroll.firstElementChild.dataset.month : scroll.lastElementChild.dataset.month,before ? -1 : 1);
    try {
      const html = await calendarMonthSection(month,person,shiftStaff);
      if(version !== state.viewVersion || !scroll.isConnected) return;
      const height = scroll.scrollHeight, top = scroll.scrollTop;
      scroll.insertAdjacentHTML(before ? "afterbegin" : "beforeend",html);
      updateCalendarSequence();
      if(before) scroll.scrollTop = top + scroll.scrollHeight-height;
    } catch(error) { showActionError(error); }
    finally { loading = false; }
  };
  scroll.onclick = async event => {
    const cell = event.target.closest("[data-calday]");
    if(!cell) return;
    state.calendarDay = cell.dataset.calday;
    const day = state.calendarDay;
    const [data,orders] = await Promise.all([api(`/api/month?month=${day.slice(0,7)}`),api(`/api/orders?date_from=${day}&date_to=${day}`)]);
    if(version !== state.viewVersion || state.calendarDay !== day) return;
    const detail = container.querySelector("#calendarSelectedEvents");
    detail.innerHTML = `<div class="section-title">${esc(shortDay(day))}</div>${renderDayEventsList(day,data,{[day]:orders.orders})}`;
    detail.querySelectorAll("[data-taskid]").forEach(button => button.onclick=()=>openTaskModal(button.dataset.taskid));
    detail.querySelectorAll("[data-orderid]").forEach(button => button.onclick=()=>{
      const order=orders.orders.find(order=>String(order.id)===button.dataset.orderid);
      if(order?.source==="flowwow") openFlowwowInfo(order.flowwow_id,order);
      else openEditOrderModal(button.dataset.orderid);
    });
  };
}

function calendarTaskVisible(task) {
  return matchesTaskRole(task) && !(task.template_id && task.done);
}

function calendarSequenceVisible(task, now = new Date()) {
  if (!(task.recurrence_times?.length > 1) || !task.future_occurrence) return true;
  const day = new Intl.DateTimeFormat("sv-SE", {timeZone:"Europe/Moscow", year:"numeric", month:"2-digit", day:"2-digit"}).format(now);
  const clock = now.toLocaleTimeString("ru-RU", {timeZone:"Europe/Moscow", hour:"2-digit", minute:"2-digit"});
  return task.date < day || (task.date === day && !!task.scheduled_time && task.scheduled_time <= clock);
}

function calendarSequenceAttributes(task) {
  if (!(task.recurrence_times?.length > 1)) return "";
  return `data-sequence-date="${esc(task.date)}" data-sequence-time="${esc(task.scheduled_time)}" data-sequence-first="${!task.future_occurrence}" ${calendarSequenceVisible(task) ? "" : "hidden"}`;
}

function updateCalendarSequence() {
  document.querySelectorAll("[data-sequence-date]").forEach(element => {
    element.hidden = !calendarSequenceVisible({recurrence_times:[1,2], date:element.dataset.sequenceDate,
      scheduled_time:element.dataset.sequenceTime, future_occurrence:element.dataset.sequenceFirst !== "true"});
  });
  document.querySelectorAll(".cal-cell[data-calday]").forEach(cell => {
    let visible = 0;
    cell.querySelectorAll("[data-calendar-item]").forEach(item => {
      const eligible = !item.dataset.sequenceDate || !item.hidden;
      item.hidden = !eligible || visible >= 3;
      if (eligible) visible++;
    });
  });
}

function calendarNavigation(label) {
  return `<div class="calendar-controls ${state.calendarMode === "month" ? "scrolling-month-controls" : ""}">
    <div class="calendar-controls-row calendar-period-row">
      <button class="btn-secondary" onclick="shiftCalendar(-1)" aria-label="Предыдущий период">‹</button>
      <strong class="calendar-period">${esc(label)}</strong>
      <button class="btn-secondary" onclick="shiftCalendar(1)" aria-label="Следующий период">›</button>
      <button class="calendar-today btn-secondary" onclick="goToToday()">Сегодня</button>
    </div>
    ${calendarModes()}
  </div>`;
}

function shiftCalendar(step) {
  if (state.calendarMode === "week") {
    state.calendarDay = addDays(state.calendarDay, step * 7);
  } else if (state.calendarMode === "year") {
    const year = Number(state.calendarDay.slice(0, 4)) + step;
    if (year < 1000 || year > 9999) return;
    state.calendarDay = `${year}-01-01`;
  } else {
    const [year, month] = state.calendarDay.split("-").map(Number);
    const next = new Date(year, month - 1 + step, 1);
    state.calendarDay = `${next.getFullYear()}-${String(next.getMonth() + 1).padStart(2, "0")}-01`;
  }
  render();
}

function goToToday() {
  state.calendarDay = ME.today;
  render();
}

function calendarPhoto(ref) {
  try {
    const url = new URL(ref, location.origin);
    return url.protocol === "https:" || url.origin === location.origin ? url.href : "";
  } catch {
    return "";
  }
}

function renderDayEventsList(ds, monthData, ordersByDay, timeline = false) {
  const items = (ordersByDay[ds] || []).filter(order => order.status !== "done").map(order => ({
    kind:"order", wedding:order.type==="wedding", id:order.id, time:order.time, title:`${order.type_label} · ${order.client}`,
    subtitle:order.delivery, photo:order.refs?.[0] ? calendarPhoto(order.refs[0]) : "", done:order.status === "done",
  }));
  (monthData.days[ds] || []).filter(calendarTaskVisible).forEach(task => items.push({
    kind:"task", id:task.id, time:task.scheduled_time, title:task.title,
    subtitle:task.mandatory && !task.done ? "БАЗА" : "", done:task.done, tone:taskCardColor(task),
    future:task.future_occurrence && !task.recurrence_times?.length,
    sequence:calendarSequenceAttributes(task),
  }));
  items.sort((a, b) => Number(a.done) - Number(b.done) || (a.time || "99:99").localeCompare(b.time || "99:99"));
  if (!items.length && !(timeline && ds === ME.today)) return '<div class="empty-state">Событий нет</div>';
  return `<div class="${timeline ? "calendar-time-axis" : "calendar-event-list"}" data-event-day="${esc(ds)}">
    ${items.map(item => `
      <button type="button" class="week-row ${item.kind === "order" ? (item.wedding ? "is-order wedding-order" : "is-order regular-order") : `task-tone-${item.tone}`} ${item.done ? "is-done" : ""} ${item.future ? "future-occurrence" : ""}"
        ${item.sequence || ""} data-event-time="${esc(item.time || "")}" data-${item.kind}id="${item.id}">
        <time class="week-time">${esc(item.time || (item.kind === "task" ? "днём" : "—"))}</time>
        ${item.photo ? `<img class="calendar-order-photo" src="${esc(item.photo)}" alt="" loading="lazy">` : ""}
        <span class="calendar-event-description">${esc(item.title)}
          ${item.subtitle ? `<small>${esc(item.subtitle)}</small>` : ""}</span>
      </button>`).join("")}
  </div>`;
}

function updateCalendarNow() {
  updateCalendarSequence();
  const now = new Date();
  const day = new Intl.DateTimeFormat("sv-SE", {timeZone:"Europe/Moscow", year:"numeric", month:"2-digit", day:"2-digit"}).format(now);
  const axis = document.querySelector(`.calendar-time-axis[data-event-day="${day}"]`);
  if (!axis) return;
  const clock = now.toLocaleTimeString("ru-RU", {timeZone:"Europe/Moscow", hour:"2-digit", minute:"2-digit"});
  let marker = axis.querySelector(".calendar-now");
  if (!marker) {
    marker = document.createElement("div");
    marker.className = "calendar-now";
  }
  marker.textContent = clock;
  marker.setAttribute("aria-label", `Сейчас ${clock}`);
  const following = Array.from(axis.querySelectorAll("[data-event-time]")).find(event =>
    event.classList.contains("is-done") || !event.dataset.eventTime || event.dataset.eventTime > clock);
  if (marker.parentElement !== axis || marker.nextElementSibling !== (following || null)) {
    axis.insertBefore(marker, following || null);
  }
}

setInterval(updateCalendarNow, 15000);

function calendarModes() {
  return `<div class="seg-switch">${Object.entries({month:"Месяц", week:"Неделя", year:"Год"}).map(([mode, label]) =>
    `<button class="seg-btn ${state.calendarMode === mode ? "active" : ""}" onclick="setCalMode('${mode}')">${label}</button>`
  ).join("")}</div>`;
}

function setCalMode(mode) {
  if (mode === "week" && state.calendarMode !== "week") state.calendarDay = ME.today;
  state.calendarMode = mode;
  render();
}

function selectCalendarMonth(month) {
  state.calendarDay = month + "-01";
  setCalMode("month");
}

// ── ВИД: Прогресс ─────────────────────────────────────────

async function renderProgress(version) {
  const container = document.getElementById("viewContainer");
  const shiftStaff = (ME.florists || []).filter(f => f.shift_staff !== false);
  let fid = roleFloristId();
  if (!fid && ME.role !== "director") fid = ME.id;
  if (ME.role === "director" && !shiftStaff.some(f => f.id === fid)) fid = shiftStaff[0]?.id;
  if (!fid) { container.innerHTML = `<div class="empty-state">Нет флористов</div>`; return; }

  const isManager = ME.role === "director";
  const showTeamSummary = isManager && (state.role === "all" || state.role === "my");
  const [stats, day, teamStats] = await Promise.all([
    loadStats(fid),
    api(`/api/tasks?date=${encodeURIComponent(ME.today)}`),
    showTeamSummary ? Promise.all(shiftStaff.map(f => loadStats(f.id))) : Promise.resolve([]),
  ]);
  if (version !== state.viewVersion) return;
  const p = stats.points, base = stats.base;
  const teamSummaryHtml = showTeamSummary && teamStats.length ? `
    <div class="card">
      <div style="font-size:13px;font-weight:700;margin-bottom:8px;">Прогресс команды за месяц</div>
      ${teamStats.map(ts => {
        const tp = ts.points, tb = ts.base;
        const pct = tb.total ? (tb.done / tb.total) * 100 : 100;
        return `<div class="shipment-row">
          <span><strong>${esc(ts.florist)}</strong><br><small>${tb.done}/${tb.total} базы · ${pct.toFixed(0)}%</small></span>
          <span style="text-align:right"><strong>${fmt(tp.total)} б.</strong><br><small>премия ${fmt(ts.bonus)} ₽</small></span>
        </div>`;
      }).join("")}
    </div>` : "";
  const basePct = base.total ? (base.done / base.total) * 100 : 100;
  const cap = getBaseCap(basePct);
  const rawBonus = rawBonusByPoints(p.total);
  const bonus = stats.bonus ?? Math.min(rawBonus, cap);
  const shifts = stats.shifts || [];
  const avgShift = shifts.length ? (shifts.reduce((a, s) => a + s.pts, 0) / shifts.length).toFixed(1) : "0";
  const nextStep = BONUS_STEPS.find(s => s.pts > p.total && s.rub <= cap);
  const needPts = nextStep ? Math.max(0, nextStep.pts - p.total) : 0;
  const maxScale = Math.max(15, ...shifts.map(shift => Math.ceil(shift.pts)));
  const ringDeg = Math.min(360, Math.round((basePct / 100) * 360));

  container.innerHTML = `
    ${ME.role === "director" && shiftStaff.length ? `
      <div class="seg-switch" style="margin-bottom:10px;display:flex;">
        ${shiftStaff.map(f => `<button class="seg-btn ${f.id === fid ? "active" : ""}" data-pfid="${f.id}">${esc(f.name)}</button>`).join("")}
      </div>` : ""}

    ${(day.shift_reports || []).filter(report => report.user_id === fid).map(shiftReportCard).join("")}
    ${!testMode ? '<button class="btn-secondary" onclick="openShiftJournal()">Учёт смен и опозданий</button>' : ""}
    <label class="progress-month">Месяц <input type="month" id="progressMonth" value="${esc(stats.month || ME.today.slice(0, 7))}"></label>
    ${attendanceCard(stats.lateness)}
    ${salesSyncNotice(stats.sales_sync)}
    ${teamSummaryHtml}
    <div class="hero-bonus">
      <div>
        <div class="summary-stat-label">Премия за месяц · ${esc(stats.florist)}</div>
        <div class="hero-amount">${fmt(bonus)} ₽</div>
        <div style="font-size:12px;color:var(--muted);">
          Набрано ${fmt(p.total)} б. · ${nextStep ? `до ${fmt(nextStep.rub)} ₽ («${nextStep.name}») осталось ${fmt(needPts)} б.` : `максимум для базы (${fmt(cap)} ₽)`}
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
            <span class="ring-label">${base.total ? fmt(Math.floor(basePct * 10) / 10) + "%" : "—"}</span>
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
        ${[
          ["Продажи · МойСклад", p.sales],
          ["База", p.standard],
          ["Дополнительные дела", p.custom + p.adhoc + p.kaizen],
        ].map(([label, points]) => {
          const earned = p.total + p.penalty;
          return `<div style="font-size:11px;margin-bottom:4px;">${label} · <strong>${fmt(points)} б.</strong>${earned > 0 ? " (" + Math.round(points / earned * 100) + "%)" : ""}</div>`;
        }).join("")}
        ${p.penalty ? `<div style="font-size:11px;">Снижения · −${fmt(p.penalty)} б.</div>` : ""}
      </div>
    </div>

    <div class="card" style="margin-top:10px;">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px;">
        <span style="font-size:13px;font-weight:700;">Баллы по сменам</span>
        <span style="font-size:11px;color:var(--muted);">Отметка · 10 б.</span>
      </div>
      ${shifts.length ? `<div class="shift-score-grid">
        ${shifts.map(sh => {
          const pct = Math.max(0, Math.min(100, sh.pts / maxScale * 100));
          const label = shortDay(sh.date);
          const tone = sh.pts >= 10 ? "score-green" : sh.pts >= 9 ? "score-yellow" : sh.pts < 0 ? "score-pink" : "score-blue";
          return `<div class="shift-score ${tone}">
            <span>${esc(label)}</span><strong>${fmt(sh.pts)} <small>б.</small></strong>
            <div class="score-track" aria-hidden="true"><i style="width:${pct}%"></i><b style="left:${10 / maxScale * 100}%"></b></div>
          </div>`;
        }).join("")}
      </div>` : `<div class="empty-state">В этом месяце пока нет начислений</div>`}
    </div>

    <div class="card">
      <div style="font-size:13px;font-weight:700;margin-bottom:8px;">Лестница премии (шаг 500 ₽)</div>
      <div class="bonus-flowers" aria-label="Достигнуто ${Math.floor(bonus / 500)} из 10 ступеней">
        ${BONUS_STEPS.map(step => `<span aria-hidden="true" class="${step.rub <= bonus ? "reached" : ""}">✿</span>`).join("")}
      </div>
      <div class="bonus-steps-grid">${BONUS_STEPS.map(s => {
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
      }).join("")}</div>
    </div>

    <details class="card progress-rules">
      <summary>Как устроена премия и базовые задачи</summary>
      <h3>Баллы за месяц</h3>
      <p>В итог входят проведённые продажи, выполненные задачи базы и дополнительные дела. При пропуске учитывается снижение. В «Баллах по сменам» 10 баллов — ориентир рабочего дня.</p>
      <h3>Баллы за продажи</h3>
      <table><thead><tr><th>Сумма отгрузки</th><th>Баллы</th></tr></thead><tbody>
        <tr><td>Меньше 2 000 ₽</td><td>0,25</td></tr>
        <tr><td>От 2 000 до 3 999,99 ₽</td><td>0,5</td></tr>
        <tr><td>От 4 000 до 9 999,99 ₽</td><td>1</td></tr>
        <tr><td>От 10 000 до 19 999,99 ₽</td><td>2</td></tr>
        <tr><td>От 20 000 ₽</td><td>1 за каждые полные 10 000 ₽</td></tr>
      </tbody></table>
      <h3>База</h3>
      <p>Сюда входят назначенные обязательные задачи, например ТОП‑18, витрина с фотоотчётом, смена воды, приёмка поставки и выкладка Flowwow. До получения обязательного фото задача остаётся открытой. Отменённые и неназначенные задачи исключаются.</p>
      <p>Процент базы — число выполненных обязательных задач, делённое на число назначенных. Пропущенная задача остаётся в статистике исходного дня, а её карточка появляется на следующий день. Для потолка используется точный процент. При 94,6% потолок составляет 3 500 ₽.</p>
      <table><thead><tr><th>Выполнение базы</th><th>Потолок</th></tr></thead><tbody>
        <tr><td>От 95%</td><td>5 000 ₽</td></tr><tr><td>От 85% до 95%</td><td>3 500 ₽</td></tr>
        <tr><td>От 75% до 85%</td><td>2 000 ₽</td></tr><tr><td>Меньше 75%</td><td>0 ₽</td></tr>
      </tbody></table>
      <h3>Как считается выплата</h3>
      <p>Лестница показывает, какую ступень дают баллы. Каждая ступень составляет 500 ₽. Выплата равна меньшей из двух сумм — достигнутой ступени и потолка базы. Например, если баллов хватает на 4 000 ₽, а база выполнена на 90%, премия составит 3 500 ₽.</p>
    </details>`;

  container.querySelector("#progressMonth").onchange = event => {
    if (!event.target.value) return;
    state.progressMonth = event.target.value;
    render();
  };
  container.querySelectorAll("[data-pfid]").forEach(b => b.onclick = () => {
    state.role = parseInt(b.dataset.pfid, 10);
    render();
  });
}

function attendanceCard(summary) {
  if (!summary) return "";
  const fines = Object.entries(summary.events || {}).filter(([, event]) => event.fine_rub > 0).sort();
  return `<details class="card progress-rules">
    <summary>Опоздания и штрафы · <strong>${fmt(summary.fine_rub)} ₽</strong></summary>
    <p>1-я категория: ${fmt(summary.light_count)} · 2-я категория: ${fmt(summary.heavy_count)}</p>
    <p>Серия рабочих отрезков с опозданиями: ${fmt(summary.streak_count)}</p>
    ${fines.length ? `<ul>${fines.map(([day, event]) =>
      `<li>${esc(shortDay(day))} · ${fmt(event.fine_rub)} ₽</li>`).join("")}</ul>` : ""}
    <p>Эти суммы учитываются отдельно от баллов и премии.</p>
  </details>`;
}

// ── Модалки: задачи ───────────────────────────────────────

function assigneeOptions(current) {
  let opts = `<option value="my" ${(String(current) === "my" || current === ME.id) ? "selected" : ""}>Мои (Директор)</option>`;
  for (const f of ME.florists || []) {
    opts += `<option value="${f.id}" ${String(current) === String(f.id) ? "selected" : ""}>${esc(f.name)}</option>`;
  }
  return opts + `<option value="shift" ${current === "shift" ? "selected" : ""}>Флорист на смене</option>`;
}

function taskDuration(prefix, minutes = 30) {
  const options = [15, 30, 45, 60, 90, 120];
  const custom = !options.includes(minutes);
  return `<div class="field"><label for="${prefix}DurPreset">Длительность</label>
    <select id="${prefix}DurPreset" onchange="this.nextElementSibling.hidden = this.value !== 'custom'">
      ${options.map(n => `<option value="${n}" ${n === minutes ? "selected" : ""}>${n} мин</option>`).join("")}
      <option value="custom" ${custom ? "selected" : ""}>Другая…</option>
    </select>
    <input id="${prefix}Dur" aria-label="Длительность в минутах" type="number" min="1" max="660" value="${minutes}" ${custom ? "" : "hidden"}>
  </div>`;
}

function readTaskDuration(prefix) {
  const preset = document.getElementById(prefix + "DurPreset").value;
  return Number(preset === "custom" ? document.getElementById(prefix + "Dur").value : preset);
}

const taskCloseButton = '<button type="button" class="task-form-close" aria-label="Закрыть" onclick="closeModal()">×</button>';

function openTaskModal(id) {
  const request = ++cardRequest;
  let t = state.tab === "day" ? state.tasks.find(x => x.id === Number(id) && x.date === state.selectedDay) : null;
  const build = () => {
    if (!t || request !== cardRequest) return;
    state.openTask = t;
    if (ME.role !== "director") {
      openModal(`<div class="form-hero form-edit task-form-head">${taskCloseButton}<h2>${esc(t.title)}</h2>
        <p>${esc(shortDay(t.date))} · ${esc(t.scheduled_time || "В течение дня")} · ${t.points ? esc(t.points) + " б." : ""}</p></div>
        ${t.comment ? `<div class="field"><label>Комментарий</label><p class="task-comment">${esc(t.comment)}</p></div>` : ""}${taskDetailsButtons(t)}`);
      return;
    }
    openModal(`
    <div class="form-hero form-edit task-form-head">${taskCloseButton}<h2>Редактирование задачи</h2><p>${esc(t.title)}</p></div>
    <div class="field"><label>Название</label><input id="edTTitle" value="${esc(t.title)}" /></div>
    <div class="shift-top-grid">
      <div class="field"><label>Дата</label><input id="edTDate" type="date" value="${t.date}" /></div>
      <div class="field"><label>Время</label><input id="edTTime" type="time" value="${t.scheduled_time}" /></div>
    </div>
    ${noTimeToggle("edT", t.scheduled_time)}
    ${taskDuration("edT", t.duration_min)}
    <div class="shift-top-grid">
      <div class="field"><label>Исполнитель</label><select id="edTAssignee">${assigneeOptions(t.assign_mode === "shift" ? "shift" : t.florist_id)}</select></div>
      <div class="field"><label>Видимость</label>
        <select id="edTVis">
          <option value="all" ${t.visibility === "all" ? "selected" : ""}>Видно всем</option>
          <option value="private" ${t.visibility === "private" ? "selected" : ""}>Только мне</option>
        </select>
      </div>
    </div>
    <div class="shift-top-grid">
      <div class="field"><label for="edTUrg">Срочность</label><select id="edTUrg">
        ${Object.entries({today:"🔥 Сегодня",important:"📌 Важно",window:"🌿 Окно"}).map(([v,label]) =>
          `<option value="${v}" ${(t.urgency || "important")===v?"selected":""}>${label}</option>`).join("")}
      </select></div>
      ${taskColorPicker("edTColor", t.card_color)}
    </div>
    <label class="flag task-form-flag"><input id="edTBase" type="checkbox" ${t.mandatory?"checked":""}> База</label>
    <label class="flag task-form-flag"><input id="edTRequirePhoto" type="checkbox" ${t.require_photo?"checked":""}> Обязательное фото</label>
    <div class="field"><label for="edTRepeat">Повтор</label><select id="edTRepeat">
      ${t.template_id ? '<option value="keep" selected>Сохранить текущий повтор</option>' : ""}
      <option value="">Без повтора</option><option value="daily">Каждый день</option>
      <option value="daily_multi">Несколько раз в день</option>
      <option value="weekdays">По дням недели</option>
      <option value="monthdays">По числам месяца</option>
      <option value="interval">Каждые N дней</option>
    </select></div>
    ${repeatExtraFields("edT")}
    <div class="field"><label for="edTComment">Комментарий</label><textarea id="edTComment" maxlength="2000">${esc(t.comment || "")}</textarea></div>
    ${reminderFields("edT", t.reminder_minutes)}
    <div class="field"><label for="edTPhoto">${t.has_attachment ? "Заменить фото" : "Прикрепить фото"}</label>
      <input id="edTPhoto" type="file" accept="image/jpeg,image/png,image/webp"></div>
    <div class="task-bottom-controls">
      ${t.can_complete ? `<div class="task-button-grid">
        <button type="button" class="btn-secondary" onclick="moveTaskTomorrow(${t.id})">На завтра</button>
        <button type="button" class="btn-secondary" onclick="openDirectorTransfer()">Перенести…</button>
      </div>` : ""}
      <div class="field"><label>Затраченное время</label>
        <button type="button" class="btn-secondary actual-time-control" onclick="openActualMinutesModal(${t.id})">
          <span>${t.actual_minutes ? t.actual_minutes + " мин" : "Не указано"}</span><span>${t.actual_minutes ? "Изменить" : "Указать"}</span>
        </button>
      </div>
      ${t.has_report || t.has_attachment ? `<div class="task-button-grid">
        ${t.has_report ? `<button type="button" class="btn-secondary" onclick="openTaskPhoto(${t.id}, true)">Фотоотчёт</button>` : ""}
        ${t.has_attachment ? `<button type="button" class="btn-secondary" onclick="openTaskPhoto(${t.id})">Фото задачи</button>` : ""}
      </div>` : ""}
      <div class="task-button-grid">
        <button type="button" class="btn-secondary" onclick="openTaskHistory(${t.id})">История изменений</button>
        <button type="button" class="btn-danger" id="deleteTaskButton">Удалить задачу</button>
      </div>
    </div>
    <div class="modal-actions task-form-actions">
      <button class="btn-secondary" onclick="closeModal()">Отмена</button>
      <button class="btn-primary" onclick="saveTaskEdit(${t.id}, ${t.reminder_minutes !== null})">Сохранить</button>
    </div>`);
    document.getElementById("deleteTaskButton").onclick = () => confirmTaskDeletion(t);
    bindRepeatToggle("edT", t.recurrence_times || []);
    bindNoTimeToggle("edT", t.scheduled_time);
  };
  if (t) return build();
  openModal('<div class="summary-stat-label" role="status">Загрузка задачи…</div>');
  api(`/api/task/${id}`).then(remote => {
    if (request !== cardRequest) { closeModal(); return; }
    t = remote;
    build();
  }).catch(error => {
    if (request === cardRequest) { closeModal(); showActionError(error); }
  });
}

function taskDetailsButtons(task) {
  const canEditActual = ME.role === "director" || task.florist_id === ME.id;
  return `<div class="task-detail-links">
    ${task.can_request_transfer ? '<button class="btn-secondary" onclick="openTaskTransfer()">Попросить перенос</button>' : ""}
    ${canEditActual ? `<button class="btn-secondary" onclick="openActualMinutesModal(${task.id})">Факт. время: ${task.actual_minutes ? task.actual_minutes + " мин" : "не указано"}</button>` : ""}
    ${task.can_complete ? `<button class="btn-secondary" onclick="completeTask(state.openTask)">${task.require_photo ? "Загрузить фотоотчёт" : "Завершить задачу"}</button>` : ""}
    ${!task.can_complete && task.completion_unavailable ? `<span class="summary-stat-label">${esc(task.completion_unavailable)}</span>` : ""}
    ${task.has_report ? `<button class="btn-secondary" onclick="openTaskPhoto(${task.id}, true)">Фотоотчёт</button>` : ""}
    ${task.has_attachment ? `<button class="btn-secondary" onclick="openTaskPhoto(${task.id})">Фото задачи</button>` : ""}
    ${ME.role === "director" ? `<button class="btn-secondary" onclick="openTaskHistory(${task.id})">История изменений</button>` : ""}
  </div>`;
}

function openActualMinutesModal(id) {
  const task = state.openTask || state.tasks.find(item => item.id === Number(id));
  if (!task) return;
  openModal(`
    <div class="section-title">Фактическое время · ${esc(task.title)}</div>
    <form id="actualMinutesForm">
      <div class="field"><label for="actualMinutesInput">Сколько минут заняла задача?</label>
        <input id="actualMinutesInput" type="number" min="1" max="1440" value="${task.actual_minutes || ""}" required>
        <small>План: ${task.duration_min || 30} мин. Баллы считаются по плановой длительности.</small></div>
      <p role="status"></p>
      <div class="modal-actions">
        <button type="button" class="btn-secondary" onclick="openTaskModal(${task.id})">Назад</button>
        <button type="submit" class="btn-primary">Сохранить</button>
      </div>
    </form>`);
  document.getElementById("actualMinutesForm").onsubmit = async e => {
    e.preventDefault();
    const button = e.target.querySelector('[type="submit"]');
    button.disabled = true;
    try {
      await api(`/api/tasks/${task.id}/status`, { method: "POST", body: JSON.stringify({
        action: "actual_minutes", minutes: Number(document.getElementById("actualMinutesInput").value),
      })});
      task.actual_minutes = Number(document.getElementById("actualMinutesInput").value);
      closeModal();
      render();
    } catch (error) { showActionError(error); }
    finally { button.disabled = false; }
  };
}

function openDirectorTransfer() {
  const task = state.openTask;
  if (!task || ME.role !== "director" || !task.can_complete) return;
  const first = addDays(ME.today, 1);
  openModal(`<div class="section-title">Перенести задачу</div><p>${esc(task.title)}</p>
    <form id="directorTransferForm">
      <div class="field"><label for="directorTransferDate">Новая дата</label>
        <input id="directorTransferDate" type="date" min="${first}" value="${first}" required></div>
      <p role="status"></p><div class="modal-actions">
        <button type="button" class="btn-secondary" onclick="openTaskModal(${task.id})">Назад</button>
        <button type="submit" class="btn-primary">Перенести</button>
      </div>
    </form>`);
  document.getElementById("directorTransferForm").onsubmit = async event => {
    event.preventDefault();
    const button = event.target.querySelector('[type="submit"]');
    button.disabled = true;
    try {
      await saveTask(task, async () => {
        await api(`/api/tasks/${task.id}`, {method:"PUT", body:JSON.stringify({date:document.getElementById("directorTransferDate").value})});
        closeModal();
      });
    } catch (error) { showActionError(error); }
    finally { button.disabled = false; }
  };
}

function openTaskTransfer() {
  const task = state.openTask;
  if (!task?.can_request_transfer) return;
  const first = addDays(task.date, 1);
  openModal(`<div class="section-title">Попросить перенос</div><p>${esc(task.title)}</p>
    <form id="taskTransferForm">
      <div class="field"><label for="transferDate">Новая дата</label>
        <input id="transferDate" type="date" min="${esc(first)}" value="${esc(first)}" required></div>
      <div class="field"><label for="transferReason">Почему нужен перенос</label>
        <textarea id="transferReason" maxlength="500" required></textarea></div>
      <p role="status"></p><div class="modal-actions">
        <button type="button" class="btn-secondary" onclick="openTaskModal(${task.id})">Назад</button>
        <button type="submit" class="btn-primary">Отправить Директору</button>
      </div>
    </form>`);
  const form = document.getElementById("taskTransferForm");
  form.onsubmit = async event => {
    event.preventDefault();
    const button = form.querySelector('[type="submit"]');
    const status = form.querySelector('[role="status"]');
    button.disabled = true;
    try {
      await api(`/api/tasks/${task.id}/transfer-request`, {method:"POST", body:JSON.stringify({
        date: document.getElementById("transferDate").value,
        reason: document.getElementById("transferReason").value.trim(),
      })});
      status.textContent = "Запрос отправлен. Дата задачи изменится после одобрения.";
    } catch (error) {
      status.textContent = error.message;
      button.disabled = false;
    }
  };
}

async function openTaskPhoto(id, report = false) {
  const request = ++cardRequest;
  try {
    const prefix = testMode ? "/test" : "";
    ensureAccount();
    const label = report ? "Фотоотчёт" : "Фото задачи";
    const response = await fetch(`${prefix}/api/tasks/${id}/${report ? "report" : "attachment"}`, {headers: H, cache: "no-store"});
    if (!response.ok) throw new Error("Фото недоступно");
    const blob = await response.blob();
    if (request !== cardRequest) return;
    const url = URL.createObjectURL(blob);
    openModal(`<div class="section-title">${label}</div><img id="taskAttachment" alt="${label}" style="width:100%;max-height:60vh;object-fit:contain">
      <div class="modal-actions"><button class="btn-primary" onclick="closeModal()">Закрыть</button></div>`);
    const img = document.getElementById("taskAttachment");
    img.onload = img.onerror = () => URL.revokeObjectURL(url);
    img.src = url;
  } catch (e) { tg?.showAlert?.(e.message); }
}

async function openTaskHistory(id) {
  try {
    const {history} = await api(`/api/tasks/${id}/history`);
    const labels = {title:"Название", comment:"Комментарий", date:"Дата", scheduled_time:"Время", duration_min:"Длительность", assigned_to:"Исполнитель",
      status:"Статус", visibility:"Видимость", reminder_minutes:"Напоминания", attachment_id:"Фото", difficulty:"Срочность",
      mandatory:"Обязательная", snoozed_until:"Отложена до"};
    const values = {pending:"К выполнению", done:"Выполнено", submitted:"Фото отправлено", rated:"Оценено",
      cancelled:"Отменено", missed:"Пропущено", in_hour:"Отложено", waiting_photo:"Ждёт фото", yes:"Да", no:"Нет",
      light:"Окно", normal:"Важно", hard:"Сегодня", all:"Видно всем", private:"Только мне"};
    const display = (v) => esc(typeof v === "boolean" ? (v ? "Да" : "Нет") :
      Array.isArray(v) ? v.length ? v.join(", ") + " мин" : "Нет" : values[v] || v || "—");
    openModal(`<div class="section-title">История изменений</div><div class="task-history">
      ${history.map(entry => `<div><strong>${esc(new Date(entry.at).toLocaleString("ru-RU", {timeZone:"Europe/Moscow"}))}</strong>
        ${entry.created ? "<div>Задача создана</div>" : Object.entries(entry.changes).map(([field, change]) =>
           `<div>${labels[field]} · ${display(change[0])} → ${display(change[1])}</div>`).join("")}</div>`).join("") || "Изменений пока нет."}
      </div><div class="modal-actions"><button class="btn-primary" onclick="closeModal()">Закрыть</button></div>`);
  } catch (e) { tg?.showAlert?.(e.message); }
}

function confirmTaskDeletion(task) {
  openModal(`<div class="section-title">Удалить «${esc(task.title)}»?</div>
    <div class="summary-stat-label">${esc(shortDay(task.date))} · ${esc(task.scheduled_time)}</div>
    <div class="modal-actions">
      <button class="btn-secondary" onclick="closeModal()">Отмена</button>
      <button class="btn-danger" id="confirmTaskDeletion">${task.template_id ? "Удалить только эту" : "Удалить"}</button>
      ${task.template_id ? '<button class="btn-danger" id="confirmSeriesDeletion">Удалить эту и все следующие</button>' : ""}
    </div>`);
  const buttons = ["confirmTaskDeletion", "confirmSeriesDeletion"].map(id => document.getElementById(id)).filter(Boolean);
  const remove = async (following) => {
    buttons.forEach(button => button.disabled = true);
    try {
      await api(`/api/tasks/${task.id}${following ? "?following=true" : ""}`, { method: "DELETE" });
      closeModal();
      render();
    } catch (e) {
      tg?.showAlert?.(e.message);
      buttons.forEach(button => button.disabled = false);
    }
  };
  buttons.forEach((button, index) => button.onclick = () => remove(index === 1));
}

async function saveTaskEdit(id, explicitReminders) {
  try {
    const repeat = document.getElementById("edTRepeat").value;
    const recurrence = repeat === "keep" ? undefined : readRepeatConfig("edT", repeat);
    const payload = {
      title: document.getElementById("edTTitle").value,
      date: document.getElementById("edTDate").value,
      scheduled_time: document.getElementById("edTNoTime").checked ? "" : document.getElementById("edTTime").value,
      duration_min: readTaskDuration("edT"),
      urgency: document.getElementById("edTUrg").value,
      card_color: document.getElementById("edTColor").value || null,
      comment: document.getElementById("edTComment").value,
      mandatory: document.getElementById("edTBase").checked,
      require_photo: document.getElementById("edTRequirePhoto").checked,
      ...(repeat === "keep" ? {} : {recurrence}),
      ...(readReminders("edT").length || explicitReminders
        ? {reminder_minutes: readReminders("edT")} : {}),
      attachment: await readTaskPhoto("edTPhoto"),
      assigned_to: document.getElementById("edTAssignee").value === "my" ? ME.id : document.getElementById("edTAssignee").value,
      visibility: document.getElementById("edTVis").value,
    };
    const task = state.openTask;
    if (!task || task.id !== Number(id) || pendingTasks.has(task.id)) return;
    await saveTask(task, async () => {
      await api(`/api/tasks/${id}`, { method: "PUT", body: JSON.stringify(payload) });
      if (state.openTask === task) closeModal();
    });
  } catch (e) { showActionError(e); }
}

async function moveTaskTomorrow(id) {
  const task = state.openTask;
  if (!task || task.id !== Number(id) || pendingTasks.has(task.id)) return;
  try {
    await saveTask(task, async () => {
      await api(`/api/tasks/${id}`, { method: "PUT", body: JSON.stringify({ action: "move_tomorrow" }) });
      if (state.openTask === task) closeModal();
    });
  } catch (e) { showActionError(e); }
}

function reminderFields(prefix, offsets = []) {
  const presets = {"":"Без напоминания", 1440:"За день", 60:"За час", 30:"За 30 мин", 15:"За 15 мин", 0:"В момент задачи", custom:"Вручную"};
  return `<div class="summary-stat-label">Напоминания в Telegram</div>
    <div class="shift-top-grid">
      ${[0, 1].map(i => {
        const value = offsets?.[i] ?? "";
        const selected = Object.hasOwn(presets, String(value)) ? String(value) : "custom";
        const id = prefix + "Rem" + i;
        return `<div class="field"><label for="${id}">${i + 1}-е напоминание</label>
          <select id="${id}" onchange="this.nextElementSibling.hidden = this.value !== 'custom'">
            ${["", "1440", "60", "30", "15", "0", "custom"].map(key =>
              `<option value="${key}" ${key === selected ? "selected" : ""}>${presets[key]}</option>`).join("")}</select>
          <input type="number" min="0" max="1440" step="1" aria-label="Минут до задачи"
            value="${selected === "custom" ? value : ""}" ${selected === "custom" ? "" : "hidden"}></div>`;
      }).join("")}
    </div>`;
}

function readReminders(prefix) {
  return [0, 1].map(i => {
    const field = document.getElementById(`${prefix}Rem${i}`);
    const value = field.value === "custom" ? field.nextElementSibling.value : field.value;
    if (field.value === "custom" && (value === "" || !field.nextElementSibling.checkValidity())) {
      throw new Error("Укажите от 0 до 1440 минут");
    }
    return value;
  }).filter(value => value !== "").map(Number);
}

function readTaskPhoto(id) {
  const file = document.getElementById(id).files[0];
  if (!file) return Promise.resolve(null);
  if (file.size > 3_000_000) throw new Error("Фото должно быть до 3 МБ");
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result.split(",", 2)[1]);
    reader.onerror = () => reject(new Error("Не удалось прочитать фото"));
    reader.readAsDataURL(file);
  });
}

function repeatExtraFields(prefix) {
  return `
    <div class="shift-top-grid">
      <div class="field" id="${prefix}WeekdaysField" hidden><label for="${prefix}Weekdays">Дни недели</label>
        <input id="${prefix}Weekdays" type="text" placeholder="0,3 (пн=0 … вс=6) или пн,ср,вс"></div>
      <div class="field" id="${prefix}MonthdaysField" hidden><label for="${prefix}Monthdays">Числа месяца</label>
        <input id="${prefix}Monthdays" type="text" placeholder="Например: 1,15"></div>
    </div>
    <div class="field" id="${prefix}IntervalField" hidden><label for="${prefix}Interval">Каждые сколько дней</label>
      <input id="${prefix}Interval" type="number" min="1" max="365" value="2"></div>
    <div class="field" id="${prefix}TimesField" hidden><label>Время каждой проверки</label>
      <div id="${prefix}Times" class="repeat-times"></div>
      <button type="button" class="btn-secondary" data-add-repeat onclick="addRepeatTime('${prefix}')">+ Время</button>
      <small>Каждая проверка выполняется и учитывается отдельно. В календаре видна ближайшая; просроченные остаются видны.</small>
    </div>`;
}

function addRepeatTime(prefix, clock = "") {
  const list = document.getElementById(prefix + "Times");
  if (list.children.length >= 6) return;
  const row = document.createElement("div");
  row.className = "repeat-time-row";
  row.innerHTML = `<input type="time" aria-label="Время проверки" value="${esc(clock)}"><button type="button" class="btn-secondary" aria-label="Убрать время проверки">×</button>`;
  const sync = () => {
    list.querySelectorAll("button").forEach(button => button.disabled = list.children.length <= 2);
    list.parentElement.querySelector("[data-add-repeat]").disabled = list.children.length >= 6;
  };
  row.querySelector("button").onclick = () => { if (list.children.length > 2) row.remove(); sync(); };
  list.append(row);
  sync();
}

function noTimeToggle(prefix, clock) {
  return `<label class="flag task-form-flag"><input id="${prefix}NoTime" type="checkbox" ${clock ? "" : "checked"}> Без точного времени (в течение дня)</label>`;
}

function bindNoTimeToggle(prefix, clock) {
  const box = document.getElementById(prefix + "NoTime");
  const input = document.getElementById(prefix + "Time");
  if (!box || !input) return;
  const update = () => { input.disabled = box.checked; if (box.checked) input.value = ""; else if (!input.value) input.value = "15:00"; };
  box.onchange = update;
  if (clock) input.value = clock;
  update();
}

function bindRepeatToggle(prefix, existingTimes = []) {
  const select = document.getElementById(prefix + "Repeat");
  const clock = document.getElementById(prefix + "Time");
  const times = existingTimes.length > 1 ? existingTimes : [clock.value || "11:15", clock.value === "20:00" ? "11:15" : "20:00"];
  times.forEach(time => addRepeatTime(prefix, time));
  if (existingTimes.length > 1 && select.value === "keep") select.value = "daily_multi";
  const update = () => {
    document.getElementById(prefix + "TimesField").hidden = select.value !== "daily_multi";
    clock.closest(".field")?.classList.toggle("hidden", select.value === "daily_multi");
    document.getElementById(prefix + "NoTime").closest("label")?.classList.toggle("hidden", select.value === "daily_multi");
    if (select.value === "daily_multi") {
      document.getElementById(prefix + "NoTime").checked = false;
      clock.disabled = false;
      if (!clock.value) clock.value = times[0];
    }
    document.getElementById(prefix + "IntervalField").hidden = select.value !== "interval";
    document.getElementById(prefix + "WeekdaysField").hidden = select.value !== "weekdays";
    document.getElementById(prefix + "MonthdaysField").hidden = select.value !== "monthdays";
  };
  select.onchange = update;
  update();
}

function readRepeatConfig(prefix, repeat) {
  if (!repeat || repeat === "keep") return null;
  const cfg = { type: repeat === "daily_multi" ? "daily" : repeat };
  if (repeat === "daily_multi") {
    const times = [...document.querySelectorAll(`#${prefix}Times input`)].map(input => input.value);
    if (times.length < 2 || times.length > 6 || times.some(time => !/^([01]\d|2[0-3]):[0-5]\d$/.test(time)) || new Set(times).size !== times.length)
      throw new Error("Укажите разное время каждой проверки (от 2 до 6 за день).");
    cfg.times = times.sort();
  }
  if (repeat === "interval") cfg.days = Number(document.getElementById(prefix + "Interval").value);
  if (repeat === "weekdays") {
    const names = { "пн": 0, "вт": 1, "ср": 2, "чт": 3, "пт": 4, "сб": 5, "вс": 6 };
    const raw = document.getElementById(prefix + "Weekdays").value.trim().toLowerCase();
    const days = raw ? raw.split(",").map(s => {
      s = s.trim();
      return s in names ? names[s] : Number(s);
    }).filter(n => Number.isInteger(n) && n >= 0 && n <= 6) : [0, 1, 2, 3, 4];
    if (!days.length) throw new Error("Укажите дни недели (например: пн,ср,вс)");
    cfg.weekdays = [...new Set(days)];
  }
  if (repeat === "monthdays") {
    const nums = document.getElementById(prefix + "Monthdays").value.split(",")
      .map(s => parseInt(s.trim(), 10)).filter(n => n >= 1 && n <= 31);
    if (!nums.length) throw new Error("Укажите числа месяца (например: 1,15)");
    cfg.monthdays = [...new Set(nums)];
  }
  return cfg;
}

function openNewTaskModal(ds) {
  const isManager = ME.role === "director";
  openModal(`
    <div class="form-hero task-form-head">${taskCloseButton}<h2>Новая задача</h2></div>
    <div class="field"><label>Название задачи</label><input id="nwTTitle" placeholder="Например: Проверить остатки ленты" /></div>
    <div class="shift-top-grid">
      <div class="field"><label>Дата</label><input id="nwTDate" type="date" value="${ds || state.selectedDay}" /></div>
      <div class="field"><label>Время</label><input id="nwTTime" type="time" value="15:00" /></div>
    </div>
    ${noTimeToggle("nwT", "15:00")}
    <div class="shift-top-grid">
      ${taskDuration("nwT")}
      <div class="field"><label>Срочность</label>
        <select id="nwTUrg">
          <option value="today">🔥 Сегодня</option>
          <option value="imp" selected>📌 Важно</option>
          <option value="win">🌿 Окно</option>
        </select>
      </div>
    </div>
    <div class="shift-top-grid">
      ${isManager ? `<div class="field"><label>Кому</label><select id="nwTAssignee">${assigneeOptions("my")}</select></div>` : ""}
      <div class="field"><label>Видимость</label>
        <select id="nwTVis">
          <option value="all">Видно всем</option>
          <option value="private">Только мне</option>
        </select>
      </div>
    </div>
    <div class="task-form-card"><label class="flag task-form-flag"><input id="nwTBase" type="checkbox"> База</label>
      ${taskColorPicker("nwTColor")}
    </div>
    <div class="field"><label for="nwTRepeat">Повтор</label><select id="nwTRepeat">
      <option value="">Без повтора</option>
      <option value="daily">Каждый день</option>
      <option value="daily_multi">Несколько раз в день</option>
      <option value="weekdays">По дням недели</option>
      <option value="monthdays">По числам месяца</option>
      <option value="interval">Каждые N дней</option>
    </select></div>
    ${repeatExtraFields("nwT")}
    <div class="field"><label for="nwTComment">Комментарий</label><textarea id="nwTComment" maxlength="2000"></textarea></div>
    <label class="flag task-form-flag"><input id="nwTRequirePhoto" type="checkbox"> Обязательное фото</label>
    ${reminderFields("nwT")}
    <div class="field"><label for="nwTPhoto">Прикрепить фото</label>
      <input id="nwTPhoto" type="file" accept="image/jpeg,image/png,image/webp"></div>
    <div class="modal-actions task-form-actions">
      <button class="btn-secondary" onclick="closeModal()">Отмена</button>
      <button class="btn-primary" onclick="createTask(this)">Добавить</button>
    </div>`);
  bindRepeatToggle("nwT");
  bindNoTimeToggle("nwT", "15:00");
}

async function createTask(button) {
  const title = document.getElementById("nwTTitle").value.trim();
  if (!title) return;
  const urg = document.getElementById("nwTUrg").value;
  const body = {
    kind: "custom",
    title,
    comment: document.getElementById("nwTComment").value,
    date: document.getElementById("nwTDate").value,
    scheduled_time: document.getElementById("nwTNoTime").checked ? "" : document.getElementById("nwTTime").value,
    duration_min: readTaskDuration("nwT"),
    visibility: document.getElementById("nwTVis").value,
    mandatory: document.getElementById("nwTBase").checked,
    require_photo: document.getElementById("nwTRequirePhoto").checked,
    urgency: {today:"today",imp:"important",win:"window"}[urg],
    card_color: document.getElementById("nwTColor").value || null,
    difficulty: urg === "win" ? "light" : urg === "today" ? "hard" : "normal",
  };
  const asgEl = document.getElementById("nwTAssignee");
  const asg = asgEl ? asgEl.value : String(ME.id);
  body.assigned_to = asg === "my" ? ME.id : asg;
  button.disabled = true;
  try {
    body.reminder_minutes = readReminders("nwT");
    const recurrence = readRepeatConfig("nwT", document.getElementById("nwTRepeat").value);
    if (recurrence) body.recurrence = recurrence;
    body.attachment = await readTaskPhoto("nwTPhoto");
    await api("/api/tasks", { method: "POST", body: JSON.stringify(body) });
    closeModal(); render();
  } catch (e) { tg?.showAlert?.(e.message); }
  finally { button.disabled = false; }
}

// ── Модалки: заказы ───────────────────────────────────────

const ORDER_STATES = {new:"Новый",confirmed:"Согласовано",assembled:"Собран",sent:"Отправлен",done:"Выполнен"};

async function changeOrderStatus(id, status, button) {
  if (pendingOrders.has(String(id)) || !ORDER_STATES[status]) return;
  pendingOrders.add(String(id));
  const groups = [...document.querySelectorAll(`[data-order-status-for="${id}"]`)];
  const chips = groups.flatMap(group => [...group.querySelectorAll("[data-status]")]);
  const previous = chips.map(chip => ({chip, pressed:chip.getAttribute("aria-pressed"), disabled:chip.disabled}));
  const feedback = [...document.querySelectorAll(`[data-order-status-feedback="${id}"]`)];
  const form = document.getElementById("orderForm");
  const field = form?.dataset.orderId === String(id) ? form.elements.status : null;
  const submit = field ? form.querySelector('[type="submit"]') : null;
  const submitDisabled = submit?.disabled;
  if (submit) submit.disabled = true;
  const plainButton = button && !chips.includes(button);
  const oldText = plainButton ? button.textContent : "";
  for (const chip of chips) {
    chip.disabled = true;
    chip.setAttribute("aria-pressed", String(chip.dataset.status === status));
    chip.classList.toggle("is-pending", chip.dataset.status === status);
  }
  feedback.forEach(node => { node.textContent = "Сохраняю статус…"; });
  if (plainButton) {
    button.textContent = "Сохраняю…";
    button.classList?.add("is-pending");
    button.setAttribute?.("aria-busy", "true");
  }
  if (button) button.disabled = true;
  try {
    const result = await api(`/api/orders/${id}/status`, {method:"POST",body:JSON.stringify({status})});
    let confirmed = result.status || status;
    let readback = true;
    try {
      const saved = await api(`/api/orders/${id}`);
      if (ORDER_STATES[saved.status]) confirmed = saved.status;
    } catch (_) { readback = false; }
    const index = Object.keys(ORDER_STATES).indexOf(confirmed);
    chips.forEach(chip => {
      const selected = chip.dataset.status === confirmed;
      chip.setAttribute("aria-pressed", String(selected));
      chip.disabled = selected || (ME.role !== "director" && Object.keys(ORDER_STATES).indexOf(chip.dataset.status) < index);
    });
    if (field) {
      field.value = confirmed;
      if (form.orderRecord) form.orderRecord.status = confirmed;
    }
    const savedOrder = field && form.orderRecord || state.dayProjection?.orders?.find(order => String(order.id) === String(id))
      || state.dayProjection?.approvals?.find(order => String(order.order_id) === String(id)) || {};
    feedback.forEach(node => { node.textContent = readback ? `Сохранено: ${orderStateLabel(confirmed, savedOrder)}` : "Статус сохранён. Обновите карточку для проверки."; });
    state.ordersCache = null;
    const projection = state.dayProjection;
    if (projection) {
      (projection.orders || []).forEach(order => { if (String(order.id) === String(id)) order.status = confirmed; });
      (projection.approvals || []).forEach(order => {
        if (String(order.order_id) === String(id)) { order.status = confirmed; order.done = confirmed !== "new"; }
      });
    }
    try { tg?.HapticFeedback?.notificationOccurred?.("success"); } catch (_) {}
    if (plainButton) {
      const record = projection?.orders?.find(order => String(order.id) === String(id))
        || projection?.approvals?.find(order => String(order.order_id) === String(id)) || {};
      button.classList?.remove("is-pending");
      button.classList?.add("is-saved");
      button.textContent = `✓ ${orderStateLabel(confirmed, record)}`;
      await new Promise(resolve => setTimeout(resolve, 450));
    }
    if (state.tab === "day") {
      refreshDayListOnly();
      const {done, total} = {done:state.tasks.filter(task => task.done).length + (state.dayProjection?.approvals || []).filter(order => order.done).length,
        total:state.tasks.length + (state.dayProjection?.approvals || []).length};
      const taskMetric = document.querySelector('[data-day-filter="tasks"] strong');
      const openMetric = document.querySelector('[data-day-filter="open"] strong');
      if (taskMetric) taskMetric.textContent = `${done} из ${total}`;
      if (openMetric) openMetric.textContent = `${total ? Math.round((total - done) * 100 / total) : 0}%`;
      const metric = document.querySelector('[data-day-filter="orders"] strong');
      const delivery = (state.dayProjection?.orders || []).filter(order => order.date === state.dayProjection.ds);
      if (metric) metric.textContent = `${delivery.filter(order => order.status === "done").length} из ${delivery.length}`;
    } else render();
  } catch (error) {
    previous.forEach(({chip, pressed, disabled}) => { chip.setAttribute("aria-pressed", pressed); chip.disabled = disabled; });
    feedback.forEach(node => { node.textContent = `Не сохранено: ${error.message}`; });
    showActionError(error);
  } finally {
    pendingOrders.delete(String(id));
    chips.forEach(chip => chip.classList.remove("is-pending"));
    if (submit) submit.disabled = submitDisabled;
    if (plainButton) {
      button.disabled = false; button.textContent = oldText;
      button.classList?.remove("is-pending", "is-saved");
      button.removeAttribute?.("aria-busy");
    }
  }
}

async function renderInventory(version) {
  const container = document.getElementById("viewContainer");
  const section = state.inventory || "display";
  const title = section === "display" ? "Витрина" : "Низкие остатки";
  container.innerHTML = `<div class="section-head"><h2>${title}</h2><button class="btn-secondary" onclick="returnToProgress()">Назад</button></div>
    <div class="inventory-links"><button class="btn-secondary" onclick="showInventory('display')">Витрина</button><button class="btn-secondary" onclick="showInventory('low')">Низкие остатки</button></div>
    <div class="card" id="inventoryRows">Загрузка…</div>`;
  await loadInventory(section, version);
}

async function loadInventory(section, version, offset=0) {
  const list=document.getElementById("inventoryRows");
  try {
    const page=await api(`/api/integrations/moysklad/inventory/${section}?offset=${offset}`);
    if(version!==state.viewVersion) return;
    list.innerHTML=page.rows.map(row=>`<div class="shipment-row"><span>${esc(row.name)}</span><span>${fmt(row.available)} доступно</span></div>`).join("") || "Позиций нет.";
    if(offset) addPageButton(list,"Назад",()=>loadInventory(section,version,Math.max(0,offset-page.limit)));
    if(page.has_more) addPageButton(list,"Дальше",()=>loadInventory(section,version,offset+page.limit));
  } catch(error) {
    if(version===state.viewVersion && list.isConnected) list.textContent=error.message;
  }
}

function showInventory(section) { state.inventory=section; state.tab="inventory"; render(); }
function returnToProgress() { state.tab="progress"; render(); }

function openReminderImport() {
  openModal(`<div class="form-hero"><h2>Заказы из «Напоминаний»</h2></div>
    <div class="field"><label for="reminderFile">Файл JSON</label><input id="reminderFile" type="file" accept=".json,application/json"></div>
    <div class="summary-stat-label" id="reminderResult"></div>
    <div class="modal-actions"><button class="btn-secondary" onclick="closeModal()">Закрыть</button><button class="btn-primary" onclick="importReminderFile(this)">Импортировать</button></div>`);
}

async function importReminderFile(button) {
  const file=document.getElementById("reminderFile").files[0];
  const result=document.getElementById("reminderResult");
  if(!file) return;
  button.disabled=true;
  try {
    const content=JSON.parse(await file.text());
    const report=await api("/api/orders/import/reminders", {method:"POST",body:JSON.stringify(Array.isArray(content)?{orders:content}:content)});
    result.textContent = `Добавлено: ${report.created.length}. Уже есть: ${report.duplicates.length}. Новых без времени: ${report.needs_time.length}.`;
    if (report.dates?.length) {
      const heading = document.createElement("p");
      heading.textContent = "Открыть заказы по дате";
      result.append(heading);
      for (const {date, count} of report.dates) {
        addPageButton(result, `${shortDay(date)} ${date.slice(0, 4)} · ${count}`, () => {
          state.ordersDay = date;
          closeModal();
          render();
        });
      }
    }
    render();
  } catch(error) { result.textContent=error.message; }
  finally {button.disabled=false;}
}

async function openEditOrderModal(id, focusReminder = false) {
  try {
    const order = await api(`/api/orders/${id}`);
    if (ME.role !== "director") {
      openModal(orderCardHtml(order) + '<div class="modal-actions"><button class="btn-primary" onclick="closeModal()">Закрыть</button></div>');
      return;
    }
    showOrderForm(order);
    if(focusReminder) document.getElementById("order-reminder_minutes").focus();
  } catch (e) { tg?.showAlert?.(e.message); }
}

function openNewOrderModal(ds) {
  if (ME.role !== "director") return;
  showOrderForm({ date: ds || state.selectedDay, time: "15:00", end_time:"16:00", type: "regular", budget_mode: "exact" });
}

function showOrderForm(order) {
  const values = {
    date: order.date, time: order.time, end_time: order.end_time,
    last_name: order.last_name ?? (order.client || "").split(/\s+/)[0],
    first_name: order.first_name ?? (order.client || "").split(/\s+/).slice(1).join(" "),
    phone: order.phone, balance: order.balance, address: order.address ?? (order.delivery?.startsWith("Доставка") ? order.delivery.replace(/^Доставка\s*·?\s*/, "") : ""),
    boutonniere_note: order.boutonniere_note,
    delivery: order.delivery, composition: order.composition, card_text: order.card_text,
    call_note: order.call_note, comment: order.comment, amount: order.amount,
    amount_max: order.amount_max, prepaid: order.prepaid,
    refs: (order.refs || []).join("\n"), reminder_minutes: order.reminder_minutes,
  };
  const input = (key, label, type = "text") =>
    `<div class="field"><label for="order-${key}">${label}</label>
      <input id="order-${key}" name="${key}" type="${type}" value="${esc(values[key])}" /></div>`;
  const select = (key, label, options) =>
    `<div class="field"><label for="order-${key}">${label}</label>
      <select id="order-${key}" name="${key}">${Object.entries(options).map(([v, text]) =>
        `<option value="${v}" ${String(order[key] ?? "") === v ? "selected" : ""}>${text}</option>`).join("")}</select></div>`;
  openModal(`
    <div class="form-hero form-edit"><h2>${order.id ? "Редактирование заказа" : "Новый заказ"}</h2></div>
    <form id="orderForm" data-order-id="${esc(order.id || "")}">
      <div class="shift-top-grid">${input("date", "Дата", "date")}${input("time", "С", "time")}${input("end_time", "До", "time")}</div>
      ${select("type", "Тип заказа", { regular: "Обычный", wedding: "Свадебный" })}
      ${order.id ? `<fieldset class="order-state-controls"><legend>Статус</legend>
        <input type="hidden" name="status" value="${esc(order.status || "new")}">
        <div class="order-status-buttons" data-order-status-for="${order.id}">
          ${Object.entries(ORDER_STATES).map(([id,label]) => `<button type="button" class="order-status-chip" data-status="${id}"
            aria-pressed="${(order.status || "new") === id}" ${(order.status || "new") === id ? "disabled" : ""}
            onclick="changeOrderStatus(${order.id},'${id}',this)">${orderStateLabel(id, order)}</button>`).join("")}
        </div><div class="order-status-feedback" data-order-status-feedback="${order.id}" role="status" aria-live="polite"></div>
      </fieldset>` : ""}
      ${select("assigned_to", "Исполнитель", {"":"Флорист по графику", ...Object.fromEntries((ME.florists||[]).map(f=>[String(f.id),esc(f.name)]))})}
      <div class="field"><label for="order-reminder-preset">Напомнить за</label>
        <select id="order-reminder-preset">
          <option value="">Без напоминания</option><option value="2880">За 2 дня</option>
          <option value="1440">За день</option><option value="60">За час</option>
          <option value="30">За 30 минут</option><option value="0">В момент заказа</option>
          <option value="custom">Вручную</option>
        </select></div>
      <div id="order-reminder-custom">${input("reminder_minutes", "Минут до заказа", "number")}</div>
      <div class="shift-top-grid">${input("last_name", "Фамилия")}${input("first_name", "Имя")}</div>
      ${input("phone", "Телефон", "tel")}
      <fieldset><legend>Получение</legend>
        <label><input type="radio" name="delivery_mode" value="delivery"> Доставка</label>
        <label><input type="radio" name="delivery_mode" value="pickup"> Самовывоз</label>
        <div id="order-address-field">${input("address", "Адрес")}</div>
      </fieldset>
      ${input("composition", "Состав")}
      <div class="field"><label for="order-photos">📎 Фото из галереи</label>
        <input id="order-photos" type="file" accept="image/jpeg,image/png,image/webp" multiple>
        ${order.refs?.length ? `<small>Сохранено фото: ${order.refs.length}</small>` : ""}</div>
      <fieldset id="order-regular-fields">
        <label><input name="has_card" type="checkbox" ${order.has_card ? "checked" : ""}> Открытка</label>
        ${input("card_text", "Текст открытки")}
      </fieldset>
      <fieldset id="order-wedding-fields">
        <label><input name="boutonniere" type="checkbox" ${order.boutonniere ? "checked" : ""}> Бутоньерка</label>
        ${input("boutonniere_note", "Комментарий к бутоньерке")}
        <label><input name="transport_kit" type="checkbox" ${order.transport_kit ? "checked" : ""}> Транспортировочный набор</label>
      </fieldset>
      ${input("comment", "Комментарий")}
      ${select("budget_mode", "Формат бюджета", { exact: "Точная сумма", from: "От суммы", up_to: "До суммы", range: "Вилка" })}
      <div class="shift-top-grid">
        ${input("amount", "Сумма (₽)", "number")}
        ${input("amount_max", "Верхняя граница вилки (₽)", "number")}
      </div>
      ${input("prepaid", "Предоплата (₽)", "number")}
      ${input("balance", "Фактический остаток (₽)", "number")}
      <label><input name="balance_paid" type="checkbox" ${order.balance_paid ? "checked" : ""}> Остаток оплачен</label>
      ${order.id && ME.role === "director" ? `<div style="margin-bottom:10px"><button type="button" class="btn-danger" id="deleteOrderBtn">Удалить заказ</button></div>` : ""}
      <div class="modal-actions">
        <button type="button" class="btn-secondary" onclick="closeModal()">Отмена</button>
        <button type="submit" class="btn-primary">${order.id ? "Сохранить" : "Создать"}</button>
      </div>
    </form>`);
  if (order.id && ME.role === "director") {
    document.getElementById("deleteOrderBtn").onclick = () => {
      openModal(`
        <div class="section-title">Удалить заказ «${esc(order.client)}»?</div>
        <p>Заказ будет удалён безвозвратно.</p>
        <div class="modal-actions">
          <button class="btn-secondary" id="cancelDeleteOrder">Отмена</button>
          <button class="btn-danger" id="confirmDeleteOrder">Удалить</button>
        </div>`);
      document.getElementById("cancelDeleteOrder").onclick = () => showOrderForm(order);
      document.getElementById("confirmDeleteOrder").onclick = async e => {
        e.target.disabled = true;
        try {
          await api(`/api/orders/${order.id}`, { method: "DELETE" });
          state.ordersCache = null;
          closeModal();
          render();
        } catch (error) { showActionError(error); }
      };
    };
  }
  const form = document.getElementById("orderForm");
  form.orderRecord = order;
  const mode = form.elements.budget_mode;
  const maxAmount = form.elements.amount_max;
  const updateBudget = () => { maxAmount.closest(".field").hidden = mode.value !== "range"; };
  mode.onchange = updateBudget;
  updateBudget();
  form.elements.delivery_mode.value = order.delivery_mode || (values.address ? "delivery" : "pickup");
  const reminder = form.querySelector("#order-reminder-preset");
  const offset = String(order.reminder_minutes ?? "");
  reminder.value = Array.from(reminder.options).some(option => option.value === offset) ? offset : "custom";
  const updateFields = () => {
    form.querySelector("#order-address-field").hidden = form.elements.delivery_mode.value !== "delivery";
    form.querySelector("#order-wedding-fields").hidden = form.elements.type.value !== "wedding";
    form.querySelector("#order-regular-fields").hidden = form.elements.type.value === "wedding";
    form.querySelector("#order-reminder-custom").hidden = reminder.value !== "custom";
  };
  form.addEventListener("change", updateFields);
  updateFields();
  form.onsubmit = (e) => { e.preventDefault(); saveOrder(form, order); };
}

async function saveOrder(form, order) {
  if (pendingOrders.has(String(order.id))) return;
  const id = order.id;
  const payload = Object.fromEntries(new FormData(form));
  payload.client = [payload.last_name, payload.first_name].map(v => v.trim()).filter(Boolean).join(" ");
  payload.has_card = payload.type !== "wedding" && form.elements.has_card.checked;
  if (!payload.has_card) payload.card_text = "";
  payload.boutonniere = payload.type === "wedding" && form.elements.boutonniere.checked;
  if (!payload.boutonniere) payload.boutonniere_note = "";
  payload.transport_kit = payload.type === "wedding" && form.elements.transport_kit.checked;
  payload.delivery = payload.delivery_mode === "delivery" ? "Доставка · " + payload.address.trim() : "Самовывоз · Студия";
  if (payload.delivery_mode !== "delivery") payload.address = "";
  const preset = form.querySelector("#order-reminder-preset").value;
  const offset = preset === "custom" ? payload.reminder_minutes : preset;
  payload.reminder_minutes = offset === "" ? null : Number(offset);
  payload.balance = payload.balance === "" ? null : Number(payload.balance);
  payload.balance_paid = form.elements.balance_paid.checked;
  payload.amount = Number(payload.amount);
  payload.amount_max = payload.budget_mode === "range" ? Number(payload.amount_max) : 0;
  if (!payload.time) payload.end_time = "";
  else if (payload.end_time && (new Date("2000-01-01T" + payload.end_time) - new Date("2000-01-01T" + payload.time)) < 3600000) {
    return tg?.showAlert?.("Интервал заказа должен быть не меньше часа (или оставьте время пустым)");
  }
  payload.prepaid = Number(payload.prepaid);
  if (!payload.client) return tg?.showAlert?.("Укажите клиента");
  if (payload.budget_mode === "range" && payload.amount_max < payload.amount) {
    return tg?.showAlert?.("Верхняя граница должна быть не меньше начальной суммы");
  }
  const button = form.querySelector('button[type="submit"]');
  button.disabled = true;
  try {
    const photos = Array.from(form.querySelector("#order-photos").files);
    if (photos.length) {
      if (photos.length + (order.refs?.length || 0) > 10 || photos.some(file => file.size > 2_000_000))
        throw new Error("Можно прикрепить до 10 фото, до 2 МБ каждое");
      const added = await Promise.all(photos.map(file => new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(reader.result);
        reader.onerror = reject;
        reader.readAsDataURL(file);
      })));
      payload.refs = [...(order.refs || []), ...added];
    }
    await api(id ? `/api/orders/${id}` : "/api/orders", {
      method: id ? "PUT" : "POST", body: JSON.stringify(payload),
    });
    state.ordersCache = null;
    closeModal();
    render();
  } catch (e) {
    tg?.showAlert?.(e.message);
  } finally {
    button.disabled = false;
  }
}

// ── Рендер и навигация ────────────────────────────────────

const showcaseMoney = value => value == null ? "—" : fmt(value / 100);
const showcaseStatus = row => ({
  check:"5-й день · Проверить",
  extended:"Продлено +2 дня",
  overdue:"Срок проверки истёк",
  dismantle:"Обязательно разобрать",
})[row.phase] || `${row.age}-й день`;

function showcaseDayCardHtml(row) {
  const dismantle = row.phase === "dismantle";
  const label = row.category === "composition" ? "композицию" : "букет";
  return `<button type="button" class="task-item day-showcase-card task-tone-${dismantle || row.phase === "overdue" ? "red" : "yellow"}"
    data-showcase-day="${esc(row.id)}">
    <span class="day-showcase-clock">${dismantle ? "Сейчас" : "До 19:00"}</span>
    <span class="day-showcase-copy"><strong>${dismantle ? "Разобрать" : "Проверить"} · ${label} №${esc(row.number)}</strong>
      <small>Витрина · ${esc(showcaseStatus(row))}</small></span><span aria-hidden="true">›</span>
  </button>`;
}

async function showcasePhoto(id, index) {
  const response = await fetch(`/api/showcase/${id}/photos/${index}`, {headers:H});
  if (!response.ok) throw new Error("Фото недоступно");
  return URL.createObjectURL(await response.blob());
}

function loadShowcasePhotos(root) {
  root.querySelectorAll("img[data-showcase-photo]").forEach(async image => {
    try {
      const url = await showcasePhoto(image.dataset.showcasePhoto, image.dataset.index || 0);
      if (!image.isConnected) { URL.revokeObjectURL(url); return; }
      image.onload = image.onerror = () => URL.revokeObjectURL(url);
      image.src = url;
    } catch { image.replaceWith(Object.assign(document.createElement("span"), {textContent:"Фото недоступно"})); }
  });
}

async function showcaseAction(row, action, reason = "") {
  try {
    await api(`/api/integrations/moysklad/showcase/${row.id}/action`, {
      method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify({action,reason}),
    });
    closeModal();
    render();
  } catch (error) { showActionError(error); }
}

function openShowcaseItem(row) {
  openModal(`<div class="section-title">Отгрузка №${esc(row.number)}</div>
    <div class="showcase-gallery">${Array.from({length:row.photo_count}, (_, i) =>
      `<img data-showcase-photo="${esc(row.id)}" data-index="${i}" alt="Фото ${i+1}">`).join("") || "Фото пока нет"}</div>
    ${row.photo_count === 6 ? '<button id="showcaseDownload" class="btn-secondary">Скачать все 6 фото</button>' : ""}
    <p>${esc(new Date(row.created_at).toLocaleString("ru-RU",{timeZone:"Europe/Moscow"}))}<br>
      Цена: <strong>${showcaseMoney(row.price_kopecks)} ₽</strong> · Себестоимость: ${showcaseMoney(row.cost_kopecks)} ₽</p>
    <form id="showcasePhotoForm" class="showcase-upload">
      <input id="showcasePhotoFiles" type="file" accept="image/*" multiple hidden>
      <button id="showcasePhotoChoose" type="button" class="btn-secondary">${row.photo_count === 6 ? "Заменить 6 фото" : "Добавить фото"}</button>
      <span id="showcasePhotoStatus" role="status" aria-live="polite">${row.photo_count} из 6 фото</span>
      <div id="showcasePhotoPreview" class="showcase-upload-preview"></div>
      <button id="showcasePhotoSave" type="submit" class="btn-primary" hidden>Сохранить фото</button>
    </form>
    <div class="showcase-age">${showcaseStatus(row)}</div>
    <div class="showcase-actions">
      ${row.phase === "check" ? '<button data-action="extend">Проверено, всё ок (+2 дня)</button>' : ""}
      <button data-action="rebuild">Пересобрать</button><button data-action="dismantle">Разобрать</button>
      <button data-action="sold">Продано</button>
      ${row.phase === "check" ? '<button data-action="remind">Отложить на 30 мин</button>' : ""}
    </div><button class="btn-secondary" onclick="closeModal()">Закрыть</button>`);
  const modal = document.getElementById("modalSheet");
  loadShowcasePhotos(modal);
  setupShowcasePhotoUpload(row, modal);
  modal.querySelectorAll("button[data-action]").forEach(button => button.onclick = () => {
    const action = button.dataset.action;
    if (action === "rebuild" || action === "dismantle") {
      openShowcaseReason(row, action);
    } else {
      showcaseAction(row, action);
    }
  });
  const download = document.getElementById("showcaseDownload");
  if (download) download.onclick = async () => {
    try {
      const url = await showcasePhoto(row.id, "all");
      const link = Object.assign(document.createElement("a"), {href:url,download:`REN-${row.number}.zip`});
      link.click();
      setTimeout(() => URL.revokeObjectURL(url), 30000);
    } catch (error) { showActionError(error); }
  };
}

function setupShowcasePhotoUpload(row, modal) {
  const form = modal.querySelector("#showcasePhotoForm");
  const input = form.querySelector("#showcasePhotoFiles");
  const choose = form.querySelector("#showcasePhotoChoose");
  const save = form.querySelector("#showcasePhotoSave");
  const status = form.querySelector("#showcasePhotoStatus");
  const preview = form.querySelector("#showcasePhotoPreview");
  const replace = row.photo_count === 6;
  let prepared = [];
  choose.onclick = () => input.click();
  input.onchange = async () => {
    const files = [...input.files];
    prepared = [];
    save.hidden = true;
    preview.replaceChildren();
    if (!files.length) return;
    if (files.length > (replace ? 6 : 6 - row.photo_count) || (replace && files.length !== 6)) {
      status.textContent = replace ? "Для замены выберите все 6 фото." : `Можно добавить ещё ${6 - row.photo_count} фото.`;
      input.value = "";
      return;
    }
    choose.disabled = true;
    try {
      for (const [index, file] of files.entries()) {
        status.textContent = `Подготовка фото ${index + 1} из ${files.length}…`;
        const photo = await prepareTaskReport(file);
        if (photo.size > 3 * 1024 * 1024) throw new Error("Фото слишком большое. Выберите другое изображение.");
        const encoded = await new Promise((resolve, reject) => {
          const reader = new FileReader();
          reader.onload = () => resolve(reader.result);
          reader.onerror = () => reject(new Error("Не удалось прочитать фото."));
          reader.readAsDataURL(photo);
        });
        prepared.push(encoded.split(",")[1]);
        const image = new Image(); image.src = encoded; image.alt = `Выбрано фото ${index + 1}`;
        preview.append(image);
      }
      status.textContent = `Выбрано ${prepared.length} · после сохранения ${replace ? 6 : row.photo_count + prepared.length} из 6`;
      save.hidden = false;
    } catch (error) {
      prepared = []; preview.replaceChildren(); status.textContent = error.message;
    } finally { choose.disabled = false; }
  };
  form.onsubmit = async event => {
    event.preventDefault();
    if (save.disabled || !prepared.length) return;
    const controls = [...modal.querySelectorAll("button")];
    const disabled = controls.map(button => button.disabled);
    controls.forEach(button => { button.disabled = true; });
    status.textContent = "Сохраняю фото…";
    try {
      const result = await api(`/api/showcase/${row.id}/photos`, {method:"POST",body:JSON.stringify({
        photos:prepared, replace, expected_count:row.photo_count,
      })});
      row.photo_count = result.photo_count;
      if (form.isConnected) openShowcaseItem(row);
      const projection = state.dayProjection;
      projection?.showcaseRows?.forEach(item => { if (item.id === row.id) item.photo_count = row.photo_count; });
      if (state.tab === "showcase") render();
      try { tg?.HapticFeedback?.notificationOccurred?.("success"); } catch (_) {}
    } catch (error) { status.textContent = `Не сохранено: ${error.message}`; }
    finally { controls.forEach((button, index) => { button.disabled = disabled[index]; }); }
  };
}

function openShowcaseReason(row, action) {
  const title = action === "rebuild" ? "Пересобрать позицию" : "Разобрать позицию";
  openModal(`
    <div class="section-title">${title} · №${esc(row.number)}</div>
    <form id="showcaseReasonForm">
      <div class="field"><label for="showcaseReason">Причина непродажи</label>
        <textarea id="showcaseReason" required maxlength="500" placeholder="Например: завяли розы / изменился состав"></textarea></div>
      <div class="modal-actions">
        <button type="button" class="btn-secondary" id="showcaseReasonBack">Назад</button>
        <button type="submit" class="btn-primary">Подтвердить</button>
      </div>
    </form>`);
  document.getElementById("showcaseReasonBack").onclick = () => openShowcaseItem(row);
  document.getElementById("showcaseReasonForm").onsubmit = e => {
    e.preventDefault();
    const reason = document.getElementById("showcaseReason").value.trim();
    if (reason) showcaseAction(row, action, reason);
  };
}

async function renderShowcase(version) {
  const { rows, month, statistics, reasons } = await api("/api/integrations/moysklad/showcase" +
    (state.showcaseMonth ? "?" + new URLSearchParams({month:state.showcaseMonth}) : ""));
  if (version !== state.viewVersion) return;
  const [sold, total] = Object.values(statistics).reduce(([sold, total], [a, b]) => [sold + a, total + b], [0,0]);
  const percent = total ? Math.round(sold / total * 100) : 0;
  const root = document.getElementById("viewContainer");
  root.innerHTML = `
    <div class="showcase-head"><h2 class="section-title">Витрина</h2>
      <input id="showcaseMonth" type="month" aria-label="Месяц продаж" value="${esc(month)}"></div>
    <div class="showcase-metrics">
      <span>Продано</span><strong>${percent}% · ${sold} из ${total}</strong>
      <progress value="${percent}" max="100"></progress><small>Цель — не менее 50%</small>
      <small>Букеты ${statistics.bouquet.join(" из ")} · Композиции ${statistics.composition.join(" из ")}</small>
    </div>
    <details class="showcase-reasons"><summary>Причины непродаж</summary>
      ${Object.entries(reasons).map(([reason, count]) => `<p>${esc(reason)} · ${count}</p>`).join("") || "<p>Причины пока не указаны</p>"}
    </details>
    ${[["bouquet", "Букеты"], ["composition", "Композиции"]].map(([category, label]) => {
      const items = rows.filter(row => row.category === category);
      return `<section class="showcase-section"><h3>${label} <small>${items.length}</small></h3>
        ${items.length ? `<div class="showcase-grid">${items.map(row => `<article class="showcase-tile">
          <button type="button" class="showcase-details" data-showcase-open="${esc(row.id)}">
            ${row.photo_count ? `<img class="showcase-cover" data-showcase-photo="${esc(row.id)}" alt="Фото позиции">` : '<span class="showcase-no-photo">Фото пока нет</span>'}
            <small>№${esc(row.number)}</small>
            <span class="showcase-money"><strong>${showcaseMoney(row.price_kopecks)}</strong> / ${showcaseMoney(row.cost_kopecks)} ₽</span>
            <span class="showcase-age" data-phase="${row.phase}">${showcaseStatus(row)}</span>
          </button>
          <button type="button" class="showcase-sold" data-showcase-sold="${esc(row.id)}">Продано</button>
        </article>`).join("")}</div>` : '<div class="empty-state">Готовых позиций нет</div>'}</section>`;
    }).join("")}`;
  root.querySelector("#showcaseMonth").onchange = event => {
    state.showcaseMonth = event.target.value;
    render();
  };
  const lookup = new Map(rows.map(row => [row.id,row]));
  root.querySelectorAll("[data-showcase-open]").forEach(button => button.onclick = () => openShowcaseItem(lookup.get(button.dataset.showcaseOpen)));
  root.querySelectorAll("[data-showcase-sold]").forEach(button => button.onclick = () => {
    const row = lookup.get(button.dataset.showcaseSold);
    openModal(`
      <div class="section-title">Отметить продажу?</div>
      <p>Отгрузка №${esc(row.number)} будет отмечена как проданная.</p>
      <div class="modal-actions">
        <button class="btn-secondary" onclick="closeModal()">Отмена</button>
        <button class="btn-primary" id="confirmShowcaseSold">Подтвердить</button>
      </div>`);
    document.getElementById("confirmShowcaseSold").onclick = () => showcaseAction(row, "sold");
  });
  loadShowcasePhotos(root);
  if (state.openShowcaseId) {
    const row = lookup.get(state.openShowcaseId);
    state.openShowcaseId = null;
    if (row) openShowcaseItem(row);
  }
}

async function openShiftJournal() {
  openModal(`<div class="section-title">Учёт смен и опозданий</div>
    <div class="journal-dates">
      <label>С <input type="date" id="journalStart" value="${esc(ME.today.slice(0, 7))}-01"></label>
      <label>По <input type="date" id="journalEnd" value="${esc(ME.today)}"></label>
    </div><div id="journalRows" aria-live="polite"></div>`);
  const start = document.getElementById("journalStart");
  const end = document.getElementById("journalEnd");
  const target = document.getElementById("journalRows");
  let request = 0;
  async function load() {
    const current = ++request;
    target.textContent = "Загрузка…";
    try {
      const { rows } = await api("/api/shift-journal?" + new URLSearchParams({start:start.value,end:end.value}));
      if (current !== request) return;
      const late = {light:"Тип 1", heavy:"Тип 2", medium:"Среднее", no_show:"Критическое"};
      target.innerHTML = rows.length ? `<div class="journal-table"><table>
        <thead><tr><th>Дата</th><th>Сотрудник</th><th>Начало</th><th>Окончание</th>
        <th>Категория</th><th>Опоздание, мин</th><th>Переработка</th></tr></thead>
        <tbody>${rows.map(row => `<tr><td>${esc(shortDay(row.date))}</td><td>${esc(row.name)}</td>
          <td>${esc(row.receipt_time || "—")}</td><td>${esc(row.closed_at || "—")}</td>
          <td>${esc(late[row.late_type] || "—")}</td><td>${esc(shiftLateMinutes(row) ?? "—")}</td>
          <td>${row.closed_at ? fmt(row.overtime_minutes || 0) + " мин" : "—"}</td>
          </tr>`).join("")}</tbody></table></div>` : "За этот период смен нет.";
    } catch (error) {
      if (current === request) target.textContent = error.message;
    }
  }
  start.onchange = end.onchange = load;
  await load();
}

function render() {
  const addButton = document.getElementById("navAdd");
  addButton.hidden = ["inventory", "showcase"].includes(state.tab);
  addButton.setAttribute("aria-label", state.tab === "orders" ? "Добавить заказ" : "Добавить задачу");
  const version = ++state.viewVersion;
  cardRequest++;
  const root = document.getElementById("viewContainer");
  const key = [state.tab, state.role, state.tab === "day" ? state.selectedDay : state.tab === "orders"
    ? state.ordersDay : state.tab === "calendar" ? state.calendarDay + state.calendarMode : ""].join("|");
  if (root.dataset.viewKey !== key) {
    root.dataset.viewKey = key;
    root.innerHTML = '<div class="view-loading" role="status">Загрузка…</div>';
  }
  root.setAttribute("aria-busy","true");
  renderHeader();
  document.querySelectorAll(".nav-btn").forEach(b => b.classList.toggle("active", b.dataset.tab === state.tab));
  const views = { day: renderDay, orders: renderOrders, calendar: renderCalendar, progress: renderProgress, inventory: renderInventory, showcase: renderShowcase };
  views[state.tab](version).catch(e => {
    if (version === state.viewVersion && e.message !== "auth") {
      document.getElementById("viewContainer").innerHTML =
        `<div class="empty-state">${esc(e.message)} <button class="btn-secondary" onclick="render()">Повторить</button></div>`;
    }
  }).finally(() => {
    if (version === state.viewVersion) root.removeAttribute("aria-busy");
  });
}

document.getElementById("refreshView").addEventListener("click", () => {
  if (!ME) return;
  clearDataCache();
  render();
});
document.getElementById("navAdd").addEventListener("click", () => {
  if (state.tab === "orders") openNewOrderModal(state.ordersDay);
  else openNewTaskModal(state.tab === "calendar" ? state.calendarDay : state.selectedDay);
});
document.getElementById("bottomNav").addEventListener("click", e => {
  const btn = e.target.closest(".nav-btn");
  if (!btn) return;
  const nextTab = btn.dataset.tab;
  if (nextTab === "calendar" && state.tab !== "calendar") state.calendarDay = ME.today;
  if (nextTab !== state.tab) {
    resetTaskView();
  } else if (nextTab === "day") state.selectedDay = ME.today;
  state.tab = nextTab;
  render();
});
document.getElementById("modalBackdrop").addEventListener("click", e => {
  if (e.target.id === "modalBackdrop") closeModal();
});

document.addEventListener("visibilitychange", () => {
  if (!document.hidden && ME) {
    clearDataCache();
    render();
  }
});

(async function init() {
  try {
    ME = await api("/api/me");
  } catch (e) { return; }
  document.getElementById("testWorkspaceLabel").hidden = !testMode;
  document.getElementById("brand-title").textContent =
    "REN flowers · " + (ME.role === "director" && !ME.assistant_manager ? "Директор" : ME.name);
  state.ordersDay = state.calendarDay = state.selectedDay = ME.test_sample_date || ME.today;
  const params = new URLSearchParams(location.search);
  if (/^[0-9a-f-]{36}$/i.test(params.get("showcase") || "")) {
    state.tab = "showcase";
    state.openShowcaseId = params.get("showcase");
    render();
    return;
  }
  if (params.get("shiftJournal") === "1" && ME.role === "director") {
    state.tab = "progress";
    render();
    await openShiftJournal();
    return;
  }
  const orderId = params.get("order");
  const orderDay = params.get("day");
  if (orderId && /^\d+$/.test(orderId) && /^\d{4}-\d{2}-\d{2}$/.test(orderDay || "")) {
    state.tab = "orders";
    state.ordersDay = orderDay;
    render();
    if (ME.role === "director") await openEditOrderModal(Number(orderId));
    return;
  }
  render();
})();
