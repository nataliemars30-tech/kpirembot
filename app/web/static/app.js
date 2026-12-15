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
  calCellHeight: 92,
  tasks: [],            // на выбранный день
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
  if (t.kind === "adhoc") return { label: "⚡ Внеплан", cls: "urg-idea" };
  if (t.mandatory || t.overdue) return { label: "Сегодня !", cls: "urg-today" };
  if (t.difficulty === "light") return { label: "Окно", cls: "urg-win" };
  return { label: "Важно", cls: "urg-imp" };
}

function matchesTaskRole(task) {
  if (state.role === "all" || ME.role !== "director") return true;
  if (state.role === "my") return task.florist_id === ME.id || task.visibility === "private";
  return task.florist_id === roleFloristId();
}

function openModal(html) {
  document.getElementById("modalSheet").innerHTML = html;
  document.getElementById("modalBackdrop").classList.add("open");
}
function closeModal() { document.getElementById("modalBackdrop").classList.remove("open"); }

// ── Шапка и роли ──────────────────────────────────────────

function renderHeader() {
  document.getElementById("currentDateLabel").textContent =
    dayLabel((state.tab === "calendar" ? state.calendarDay : state.tab === "orders" ? state.ordersDay : state.selectedDay) || ME.today);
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

async function loadDayData(ds, fid) {
  const [data, salesData] = await Promise.all([
    api(`/api/tasks?date=${ds}`),
    api(`/api/sales?date=${ds}`),
  ]);
  const tasks = data.day_tasks.filter(t => ["standard", "custom", "project", "adhoc"].includes(t.kind));
  const sales = fid ? salesData.sales.filter(s => s.florist_id === fid)
    : state.role === "my" ? [] : salesData.sales;
  return { ...data, tasks, sales, salesSync: salesData.sync };
}

function loadStats(fid) {
  return api(`/api/stats?florist_id=${fid}`);
}

// ── ВИД: День ─────────────────────────────────────────────

async function renderDay(version = state.viewVersion) {
  const container = document.getElementById("viewContainer");
  const ds = state.selectedDay;
  const fid = roleFloristId();
  const isFlorist = ME.role !== "director" || (fid && ME.florists.find(f => f.id === fid)?.shift_staff !== false);

  const data = await loadDayData(ds, fid);
  if (version !== state.viewVersion) return;
  const { notification_test: notificationTest } = data;
  const tasks = data.tasks.filter(matchesTaskRole);
  tasks.sort((a, b) => Number(a.done) - Number(b.done) || a.scheduled_time.localeCompare(b.scheduled_time));
  const isOff = isFlorist && !data.shift_ids?.includes(fid || ME.id);
  state.tasks = tasks;
  const sales = data.sales;
  const doneCount = tasks.filter(t => t.done).length;
  const pctDone = tasks.length ? Math.round((doneCount / tasks.length) * 100) : 0;
  const taskMins = tasks.reduce((a, t) => a + (t.duration_min || 30), 0);
  const salesMins = sales.reduce((a, sale) => a + (sale.minutes || 0), 0);
  const salesPoints = sales.reduce((a, sale) => a + (sale.points || 0), 0);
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
    const shiftMins = isOff ? 0 : 660;
    const breakMins = isOff ? 0 : 60;
    const freeMins = Math.max(0, shiftMins - breakMins - taskMins - salesMins);
    const overMins = Math.max(0, breakMins + taskMins + salesMins - shiftMins);
    const percentBase = Math.max(1, shiftMins, taskMins + salesMins + breakMins);
    const pct = minutes => minutes / percentBase * 100;
    const showLocalList = ME.role !== "director" || data.salesSync === "test" ||
      data.salesSync === "unconfigured" || isOff;

    headerHtml = `
      <div class="card">
        <div class="mini-box" style="margin-bottom:10px">
          <div class="summary-stat-label">Выполнено задач${ds === ME.today ? " сегодня" : ""}</div>
          <div class="summary-stat-val">${doneCount} из ${tasks.length} (${pctDone}%)</div>
        </div>
        <div class="shipments-head">
          <strong>${isOff ? "Выходной по графику" : "Смена 11 ч"}</strong>
          ${isOff ? "" : `<strong>${overMins ? "Сверх плана " + hoursAndMinutes(overMins) : "Свободно " + hoursAndMinutes(freeMins)}</strong>`}
        </div>
        <div class="shift-timeline-bar">
          <div class="bar-tasks" style="width:${pct(taskMins)}%"></div>
          <div class="bar-sales" style="width:${pct(salesMins)}%"></div>
          <div class="bar-break" style="width:${pct(breakMins)}%"></div>
        </div>
        <div class="legend-inline">
          <span class="legend-item"><span class="sq" style="background:var(--task-bar)"></span>Задачи · ${hoursAndMinutes(taskMins)}</span>
          <span class="legend-item"><span class="sq" style="background:var(--sale-bar)"></span>Продажи · ${hoursAndMinutes(salesMins)}</span>
          ${breakMins ? '<span class="legend-item"><span class="sq" style="background:var(--break-bar)"></span>Перерыв · 1 ч</span>' : ""}
        </div>
        ${sales.length ? `
          <div class="summary-stat-label" style="margin-top:8px">Продажи за смену · ${fmt(salesPoints)} б. · время расчётное</div>
          ${showLocalList ? sales.map(s => `
            <div class="shipment-row"><span>${esc(s.kind)} №${esc(s.number)}<small>${esc(s.channel || "")}</small></span>
              <span class="shipment-amount"><strong>${fmt(s.price)} ₽</strong><small>${hoursAndMinutes(s.minutes)}${s.points ? " · " + fmt(s.points) + " б." : ""}</small></span>
            </div>`).join("") : ""}` : ""}
        ${salesSyncNotice(data.salesSync)}
      </div>`;
  }

  let tasksHtml = "";
  if (!tasks.length) {
    tasksHtml = `<div class="empty-state">${isOff ? "Выходной день — задач нет" : "На этот день задач нет"}</div>`;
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

  if (version !== state.viewVersion) return;
  container.innerHTML = `
    <div style="display:flex;justify-content:space-between;margin-bottom:10px;">
      <button class="btn-secondary" onclick="shiftDay(-1)">‹ ${esc(shortDay(addDays(ds, -1)))}</button>
      <button class="btn-secondary" onclick="shiftDay(1)">${esc(shortDay(addDays(ds, 1)))} ›</button>
    </div>
    ${headerHtml}
    ${!isFlorist ? salesSyncNotice(data.salesSync) : ""}
    ${notificationTest && !fid ? notificationTestCard(notificationTest) : ""}
    <div class="section-head">
      <div class="section-title">Задачи · ${esc(shortDay(ds))}</div>
      ${ME.role === "director" ? `<button class="btn-primary" onclick="openNewTaskModal('${ds}')">+ Задача</button>` : ""}
    </div>
    ${tasksHtml}
    ${!testMode && ME.role === "director" &&
      (state.role === "all" || (fid && data.shift_ids?.length === 1 && data.shift_ids[0] === fid)) ? `
      <section class="card" id="shipmentPanel" aria-label="Отгрузки МойСклад">
        <strong>Отгрузки МойСклад</strong>
        <div class="summary-stat-label">Загрузка…</div>
      </section>` : ""}`;

  if (container.querySelector("#shipmentPanel")) loadShipments(ds, fid, sales);
  const testButton = container.querySelector("[data-complete-notification-test]");
  if (testButton) testButton.onclick = () => completeNotificationTest(notificationTest, testButton);
  container.querySelectorAll("[data-toggle]").forEach(b => b.onclick = (e) => { e.stopPropagation(); toggleTaskDone(b.dataset.toggle); });
  container.querySelectorAll("[data-taskmodal]").forEach(elm => elm.onclick = () => openTaskModal(elm.dataset.taskmodal));
}

async function loadShipments(day, fid, accounted, offset = 0) {
  const panel = document.getElementById("shipmentPanel");
  if (!panel) return;
  const title = "<strong>Отгрузки МойСклад</strong>";
  const query = new URLSearchParams({day, offset, include_summary: true});
  if (fid) query.set("florist_id", fid);
  try {
    const page = await api(`/api/integrations/moysklad/shipments?${query}`);
    if (!panel.isConnected) return;
    const credits = new Map(accounted.filter(sale => sale.source === "moysklad").map(sale => [sale.id, sale]));
    panel.innerHTML = `<div class="shipments-head">${title}<strong>${fmt(page.total_kopecks / 100)} ₽</strong></div>` + (page.rows.length ? page.rows.map((item, index) => {
      const credit = credits.get(item.id);
      const note = !item.conducted ? " · Черновик" : !credit || credit.price !== item.sum_kopecks / 100
        ? " · Ожидает учёта" : !credit.florist_id ? " · Сотрудник не определён" : "";
      return `<button class="shipment-row" data-shipment-index="${index}">
        <span>${esc(item.document_time?.slice(11, 16))} · №${esc(item.number)}
          <small>${esc(item.channel || "Канал не указан")}${item.order_number ? " · Заказ №" + esc(item.order_number) : ""}${note}</small></span>
        <span class="shipment-amount"><strong>${fmt(item.sum_kopecks / 100)} ₽</strong><small>${fmt(item.points)} б.${item.minutes ? " · " + hoursAndMinutes(item.minutes) : ""}</small></span>
      </button>`;
    }).join("") : '<div class="summary-stat-label">На эту дату отгрузок нет.</div>');
    panel.querySelectorAll("[data-shipment-index]").forEach(button => {
      button.onclick = () => openShipment(page.rows[Number(button.dataset.shipmentIndex)]);
    });
    if (offset > 0) addPageButton(panel, "Назад", () => loadShipments(day, fid, accounted, Math.max(0, offset - page.limit)));
    if (page.has_more) addPageButton(panel, "Дальше", () => loadShipments(day, fid, accounted, offset + page.limit));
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
  openModal(`<div class="section-title">Отгрузка №${esc(shipment.number)}</div>
    <div class="summary-stat-label">${esc(shipment.channel || "Канал не указан")}${shipment.order_number ? " · Заказ №" + esc(shipment.order_number) : ""} · ${fmt(shipment.points)} б.</div>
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
  const clickable = `data-taskmodal="${t.id}"`;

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

async function renderOrders(version) {
  const container = document.getElementById("viewContainer");
  const day = state.ordersDay;
  const from = addDays(day, -1), to = addDays(day, 1);
  const data = await api(`/api/orders?date_from=${from}&date_to=${to}`);
  if (version !== state.viewVersion) return;
  const byDay = {};
  data.orders.forEach(o => (byDay[o.date] = byDay[o.date] || []).push(o));

  container.innerHTML = `
    <div class="section-head">
      <button class="btn-secondary" onclick="shiftOrderDay(-1)" aria-label="Предыдущий день">‹</button>
      <div class="section-title">Заказы · ${esc(shortDay(day))}</div>
      <button class="btn-secondary" onclick="shiftOrderDay(1)" aria-label="Следующий день">›</button>
      ${ME.role === "director" ? `<button class="btn-primary" onclick="openNewOrderModal('${day}')">+ Заказ</button>` : ""}
    </div>
    <div class="kanban-track">
      ${[from, day, to].map(ds => {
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

  const track = container.querySelector(".kanban-track");
  const stride = track.children[1].offsetLeft - track.children[0].offsetLeft;
  track.scrollLeft = stride;
  let scrollTimer;
  track.addEventListener("scroll", () => {
    clearTimeout(scrollTimer);
    scrollTimer = setTimeout(() => {
      if (version !== state.viewVersion || !stride) return;
      const step = Math.round(track.scrollLeft / stride) - 1;
      if (step) shiftOrderDay(step);
    }, 140);
  }, {passive: true});

  container.querySelectorAll("[data-order]").forEach(elm => elm.onclick = () => openEditOrderModal(elm.dataset.order));
  container.querySelectorAll("[data-ref]").forEach(elm => elm.onclick = (e) => {
    e.stopPropagation();
    openModal(`
      <div style="font-weight:700;font-size:14px;margin-bottom:8px;">${esc(elm.dataset.cap)}</div>
      <img src="${esc(elm.dataset.ref)}" style="width:100%;max-height:60vh;object-fit:contain;border-radius:12px;background:#f6f4f1;" />
      <div class="modal-actions"><button class="btn-primary" onclick="closeModal()">Закрыть</button></div>`);
  });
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

async function renderCalendar(version) {
  const container = document.getElementById("viewContainer");
  const ds = state.calendarDay;
  const fid = roleFloristId();

  const calendarPerson = fid || (ME.role !== "director" ? ME.id : null);
  const shiftStaff = ME.role !== "director" || ME.florists.some(f => f.id === calendarPerson && f.shift_staff);

  if (state.calendarMode === "week") {
    const dayOfWeek = new Date(ds + "T12:00:00").getDay();
    const start = addDays(ds, -((dayOfWeek + 6) % 7));
    const last = addDays(start, 6);
    const [month, lastMonth] = [start.slice(0, 7), last.slice(0, 7)];
    const [data, next, odata] = await Promise.all([
      api(`/api/month?month=${month}`),
      month !== lastMonth ? api(`/api/month?month=${lastMonth}`) : null,
      api(`/api/orders?date_from=${start}&date_to=${last}`),
    ]);
    if (version !== state.viewVersion) return;
    if (next) {
      Object.assign(data.days, next.days);
      Object.assign(data.shift_days, next.shift_days);
    }
    const ordersByDay = {};
    odata.orders.forEach(o => (ordersByDay[o.date] = ordersByDay[o.date] || []).push(o));

    let days = [];
    for (let i = 0; i < 7; i++) days.push(addDays(start, i));

    container.innerHTML = `
      ${calendarNavigation()}
      <div class="cal-toolbar">
        <div class="section-title" style="margin:0">Неделя · ${esc(shortDay(start))} — ${esc(shortDay(last))}</div>
        <div class="seg-switch">
          <button class="seg-btn" onclick="setCalMode('month')">Месяц</button>
          <button class="seg-btn active" onclick="setCalMode('week')">Неделя</button>
        </div>
      </div>
      ${days.map(d => {
        const items = [];
        (ordersByDay[d] || []).forEach(o => items.push({ kind: "order", id: o.id, time: o.time, title: `${o.type_label}: ${o.client} (${formatBudget(o)})`, done: false }));
        (data.days[d] || []).filter(matchesTaskRole).forEach(t => {
          items.push({ kind: "task", id: t.id, time: t.scheduled_time, title: `${t.title}${t.template_id ? " ↻" : ""}`, done: t.done });
        });
        items.sort((a, b) => a.time.localeCompare(b.time));
        return `
          <div class="card" style="padding:10px;">
            <div style="font-weight:700;font-size:13px;margin-bottom:6px;">${esc(shortDay(d))}${d === ME.today ? " · сегодня" : ""}
              ${shiftStaff && calendarPerson && !data.shift_days[d]?.includes(calendarPerson)
                ? '<span class="summary-stat-label"> · Выходной</span>' : ""}
            </div>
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
  const [y, m] = ds.slice(0, 7).split("-").map(Number);
  const first = new Date(y, m - 1, 1);
  const offset = (first.getDay() + 6) % 7;
  const dim = new Date(y, m, 0).getDate();

  const month = ds.slice(0, 7);
  const [data, odata] = await Promise.all([
    api(`/api/month?month=${month}`),
    api(`/api/orders?date_from=${month}-01&date_to=${month}-${String(dim).padStart(2, "0")}`),
  ]);
  if (version !== state.viewVersion) return;
  const ordersByDay = {};
  odata.orders.forEach(o => (ordersByDay[o.date] = ordersByDay[o.date] || []).push(o));

  let cells = [];
  for (let i = 0; i < offset; i++) cells.push(null);
  for (let d = 1; d <= dim; d++) cells.push(d);

  while (cells.length % 7) cells.push(null);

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
        const off = shiftStaff && calendarPerson && !data.shift_days[dstr]?.includes(calendarPerson);
        const dayTasks = (data.days[dstr] || []).filter(matchesTaskRole);
        const dayOrders = ordersByDay[dstr] || [];
        const score = dayTasks.length + dayOrders.length * 2;
        const load = score >= 4 ? "high" : score >= 2 ? "mid" : "low";
        const pills = [];
        dayOrders.forEach(o => pills.push(`<div class="cal-pill order-pill">${esc(o.time)} ${esc(o.type_label)}</div>`));
        dayTasks.filter(t => !t.done).slice(0, 3).forEach(t => {
          const dimmed = t.template_id && dstr !== ME.today && !activeTopDay ? "dimmed" : "";
          pills.push(`<div class="cal-pill ${dimmed}" title="${esc(t.title)}">${esc(t.title.split(" · ", 1)[0])}</div>`);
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
    ${renderDayEventsList(ds, data, ordersByDay)}`;

  attachPinchZoom(document.getElementById("monthGrid"));
  container.querySelectorAll("[data-calday]").forEach(elm => elm.onclick = () => { state.calendarDay = elm.dataset.calday; render(); });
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
    state.calendarDay = addDays(state.calendarDay, step * 7);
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

function renderDayEventsList(ds, monthData, ordersByDay) {
  const items = [];
  (ordersByDay[ds] || []).forEach(o => items.push({ kind: "order", id: o.id, time: o.time, title: `${o.type_label} · ${o.client} (${formatBudget(o)})`, done: false }));
  (monthData.days[ds] || []).filter(matchesTaskRole).forEach(t => {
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

async function renderProgress(version) {
  const container = document.getElementById("viewContainer");
  const shiftStaff = (ME.florists || []).filter(f => f.shift_staff !== false);
  let fid = roleFloristId();
  if (!fid && ME.role !== "director") fid = ME.id;
  if (ME.role === "director" && !shiftStaff.some(f => f.id === fid)) fid = shiftStaff[0]?.id;
  if (!fid) { container.innerHTML = `<div class="empty-state">Нет флористов</div>`; return; }

  const stats = await loadStats(fid);
  if (version !== state.viewVersion) return;
  const p = stats.points, base = stats.base;
  const basePct = base.total ? (base.done / base.total) * 100 : 100;
  const cap = getBaseCap(basePct);
  const rawBonus = rawBonusByPoints(p.total);
  const bonus = Math.min(rawBonus, cap);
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

    ${salesSyncNotice(stats.sales_sync)}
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
          ["Обязательная база", p.standard],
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
        <span style="font-size:11px;color:var(--muted);">Линия = 10 б. (норма смены)</span>
      </div>
      ${shifts.length ? `
      <div class="chart-box">
        <div class="target-line-10" style="bottom: ${10 / maxScale * 100}%"><span>10 б.</span></div>
        ${shifts.map(sh => {
          const hPct = Math.max(0, Math.round((sh.pts / maxScale) * 100));
          const color = sh.pts >= 10 ? "#1b6b3a" : sh.pts >= 9 ? "#d9822b" : "#b8b2a8";
          const dLbl = new Date(sh.date + "T00:00:00").toLocaleDateString("ru-RU", { day: "numeric", month: "short" });
          return `
            <div class="bar-col">
              <div class="bar-val">${fmt(sh.pts)}</div>
              <div class="bar-fill" style="height:${hPct}%;background:${color};"></div>
              <div class="bar-day">${dLbl}</div>
            </div>`;
        }).join("")}
      </div>` : `<div class="empty-state">В этом месяце пока нет начислений</div>`}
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
  let opts = `<option value="my" ${(String(current) === "my" || current === ME.id) ? "selected" : ""}>Мои (Директор)</option>`;
  for (const f of ME.florists || []) {
    opts += `<option value="${f.id}" ${String(current) === String(f.id) ? "selected" : ""}>${esc(f.name)}</option>`;
  }
  return opts;
}

function openTaskModal(id) {
  let t = state.tab === "day" ? state.tasks.find(x => x.id === Number(id) && x.date === state.selectedDay) : null;
  const build = () => {
    if (!t) return;
    if (ME.role !== "director") {
      openModal(`<div class="section-title">${esc(t.title)}</div>
        <div class="summary-stat-label">${esc(shortDay(t.date))} · ${esc(t.scheduled_time)}</div>${taskDetailsButtons(t)}`);
      return;
    }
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
    ${reminderFields("edT", t.reminder_minutes)}
    <div class="field"><label for="edTPhoto">${t.has_attachment ? "Заменить фото" : "Прикрепить фото"}</label>
      <input id="edTPhoto" type="file" accept="image/jpeg,image/png,image/webp"></div>
    <div class="modal-actions">
      <button class="btn-secondary" onclick="moveTaskTomorrow(${t.id})">На завтра</button>
      <button class="btn-secondary" onclick="closeModal()">Отмена</button>
      <button class="btn-primary" onclick="saveTaskEdit(${t.id}, ${t.reminder_minutes !== null})">Сохранить</button>
    </div>
    ${taskDetailsButtons(t)}
    <button class="btn-danger" id="deleteTaskButton">Удалить задачу</button>`);
    document.getElementById("deleteTaskButton").onclick = () => confirmTaskDeletion(t);
  };
  if (t) return build();
  api(`/api/task/${id}`).then(remote => { t = remote; build(); }).catch(() => {});
}

function taskDetailsButtons(task) {
  return `<div class="task-detail-links">
    ${task.has_attachment ? `<button class="btn-secondary" onclick="openTaskPhoto(${task.id})">Фото задачи</button>` : ""}
    <button class="btn-secondary" onclick="openTaskHistory(${task.id})">История изменений</button>
  </div>`;
}

async function openTaskPhoto(id) {
  try {
    const prefix = testMode ? "/test" : "";
    const response = await fetch(`${prefix}/api/tasks/${id}/attachment`, {headers: H});
    if (!response.ok) throw new Error("Фото недоступно");
    const url = URL.createObjectURL(await response.blob());
    openModal(`<div class="section-title">Фото задачи</div><img id="taskAttachment" alt="Фото задачи" style="width:100%;max-height:60vh;object-fit:contain">
      <div class="modal-actions"><button class="btn-primary" onclick="closeModal()">Закрыть</button></div>`);
    const img = document.getElementById("taskAttachment");
    img.onload = img.onerror = () => URL.revokeObjectURL(url);
    img.src = url;
  } catch (e) { tg?.showAlert?.(e.message); }
}

async function openTaskHistory(id) {
  try {
    const {history} = await api(`/api/tasks/${id}/history`);
    const labels = {title:"Название", date:"Дата", scheduled_time:"Время", duration_min:"Длительность", assigned_to:"Исполнитель",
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
    <div class="summary-stat-label">${esc(shortDay(task.date))} · ${esc(task.scheduled_time)}${task.template_id ? " · Только эта дата" : ""}</div>
    <div class="modal-actions">
      <button class="btn-secondary" onclick="closeModal()">Отмена</button>
      <button class="btn-danger" id="confirmTaskDeletion">Удалить</button>
    </div>`);
  const button = document.getElementById("confirmTaskDeletion");
  button.onclick = async () => {
    button.disabled = true;
    try {
      await api(`/api/tasks/${task.id}`, { method: "DELETE" });
      closeModal();
      render();
    } catch (e) {
      tg?.showAlert?.(e.message);
      button.disabled = false;
    }
  };
}

async function saveTaskEdit(id, explicitReminders) {
  try {
    await api(`/api/tasks/${id}`, { method: "PUT", body: JSON.stringify({
      title: document.getElementById("edTTitle").value,
      date: document.getElementById("edTDate").value,
      scheduled_time: document.getElementById("edTTime").value,
      duration_min: Number(document.getElementById("edTDur").value),
      ...(readReminders("edT").length || explicitReminders
        ? {reminder_minutes: readReminders("edT")} : {}),
      attachment: await readTaskPhoto("edTPhoto"),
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

function reminderFields(prefix, offsets = []) {
  return `<div class="summary-stat-label">Напоминания в Telegram · 0 = в момент задачи</div>
    <div class="shift-top-grid">
      ${[0, 1].map(i => `<div class="field"><label for="${prefix}Rem${i}">${i + 1}-е, мин до задачи</label>
        <input id="${prefix}Rem${i}" type="number" min="0" max="1440"
          placeholder="Без напоминания" value="${offsets?.[i] ?? ""}"></div>`).join("")}
    </div>`;
}

function readReminders(prefix) {
  return [0, 1].map(i => document.getElementById(`${prefix}Rem${i}`).value)
    .filter(value => value !== "").map(Number);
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
      <div class="field"><label>Кому</label><select id="nwTAssignee">${assigneeOptions("my") + '<option value="shift">Флорист на смене</option>'}</select></div>
      <div class="field"><label>Видимость</label>
        <select id="nwTVis">
          <option value="all">Видно всем</option>
          <option value="private">Только мне</option>
        </select>
      </div>
    </div>
    <div class="field"><label for="nwTRepeat">Повтор</label><select id="nwTRepeat" onchange="document.getElementById('nwTIntervalField').hidden = this.value !== 'interval'">
      <option value="">Без повтора</option>
      <option value="daily">Каждый день</option>
      <option value="weekdays">Каждый будний день</option>
      <option value="interval">Каждые N дней</option>
    </select></div>
    <div class="field" id="nwTIntervalField" hidden><label for="nwTInterval">Каждые сколько дней</label>
      <input id="nwTInterval" type="number" min="1" max="365" value="2"></div>
    ${reminderFields("nwT")}
    <div class="field"><label for="nwTPhoto">Прикрепить фото</label>
      <input id="nwTPhoto" type="file" accept="image/jpeg,image/png,image/webp"></div>
    <div class="modal-actions">
      <button class="btn-secondary" onclick="closeModal()">Отмена</button>
      <button class="btn-primary" onclick="createTask(this)">Добавить</button>
    </div>`);
}

async function createTask(button) {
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
  button.disabled = true;
  try {
    body.reminder_minutes = readReminders("nwT");
    const repeat = document.getElementById("nwTRepeat").value;
    if (repeat) body.recurrence = { type: repeat, days: Number(document.getElementById("nwTInterval").value) };
    body.attachment = await readTaskPhoto("nwTPhoto");
    await api("/api/tasks", { method: "POST", body: JSON.stringify(body) });
    closeModal(); render();
  } catch (e) { tg?.showAlert?.(e.message); }
  finally { button.disabled = false; }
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
  const version = ++state.viewVersion;
  renderHeader();
  document.querySelectorAll(".nav-btn").forEach(b => b.classList.toggle("active", b.dataset.tab === state.tab));
  const views = { day: renderDay, orders: renderOrders, calendar: renderCalendar, progress: renderProgress };
  views[state.tab](version).catch(e => {
    if (version === state.viewVersion && e.message !== "auth") {
      document.getElementById("viewContainer").innerHTML =
        `<div class="empty-state">${esc(e.message)} <button class="btn-secondary" onclick="render()">Повторить</button></div>`;
    }
  });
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
  if (!document.hidden && ME && ["day", "progress"].includes(state.tab)) {
    render();
  }
});

(async function init() {
  try {
    ME = await api("/api/me");
  } catch (e) { return; }
  document.getElementById("testWorkspaceLabel").hidden = !testMode;
  document.getElementById("brand-title").textContent =
    "REN flowers · " + (ME.role === "director" ? "Директор" : ME.name);
  state.ordersDay = state.calendarDay = state.selectedDay = ME.test_sample_date || ME.today;
  if (ME.role !== "director") state.role = "florist";
  render();
})();
