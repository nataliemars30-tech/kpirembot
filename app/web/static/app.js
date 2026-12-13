/* REN Florist App — Mini App frontend: День (v1) · Месяц (v4) · Стандарты (v6) */
const tg = window.Telegram?.WebApp;
tg?.ready();
tg?.expand();

const initData = tg?.initData || "";
const headers = { "X-Init-Data": initData, "Content-Type": "application/json" };

let ME = null;
let currentMonth = null;   // "YYYY-MM"
let monthFilter = 0;       // florist_id или 0 = все
let taskKind = "custom";

const CAT_COLORS = {
  "уборка": "#4caf50", "вода": "#3fa7c9", "контент": "#8a5fd0",
  "инвентаризация": "#ffc107", "ежедневные": "#4a7fb5", "общее": "#7d8b99",
};
const catColor = (c) => CAT_COLORS[c] || CAT_COLORS["общее"];

async function api(path, options = {}) {
  const res = await fetch(path, { ...options, headers });
  if (res.status === 401 || res.status === 403) {
    document.querySelector("main").innerHTML =
      `<div class="empty">Нужно открыть приложение из Telegram.<br>Новый сотрудник — напишите боту /start.</div>`;
    throw new Error("auth");
  }
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    throw new Error(err.detail || `Ошибка ${res.status}`);
  }
  return res.json();
}

function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined) e.textContent = text;
  return e;
}

// ── Табы ──────────────────────────────────────────────────

const TITLES = { day: "День", month: "Месяц", standards: "Стандарты", vitrina: "Витрина", kpi: "KPI", ai: "AI" };
const LOADERS = { day: loadDay, month: loadMonth, standards: loadStandards, vitrina: loadVitrina, kpi: loadKpi };

document.querySelectorAll(".tab").forEach(btn => {
  btn.addEventListener("click", () => switchTab(btn.dataset.tab));
});

function switchTab(name) {
  document.querySelectorAll(".tab").forEach(b => b.classList.toggle("active", b.dataset.tab === name));
  document.querySelectorAll(".tab-page").forEach(p => p.classList.toggle("hidden", p.id !== `tab-${name}`));
  document.getElementById("page-title").textContent = TITLES[name] || "REN";
  LOADERS[name]?.();
}

// ── ДЕНЬ (v1) ─────────────────────────────────────────────

async function loadDay() {
  const data = await api("/api/tasks");
  const box = document.getElementById("day-content");
  box.innerHTML = "";

  // Брифинг
  const b = data.briefing;
  const brief = document.getElementById("day-brief");
  brief.classList.remove("hidden");
  brief.innerHTML =
    `<b>${greet()}, ${ME.name}! ${new Date(data.date + "T00:00:00").toLocaleDateString("ru-RU", { weekday: "long", day: "numeric", month: "long" })}</b><br>` +
    `🔄 Стандарты сегодня: <b>${b.standards.length ? b.standards.join(", ") : "нет"}</b><br>` +
    `📋 Открыто задач: ${b.open_count} · можно взять <span class="pts">${b.points_open} б.</span><br>` +
    `Дисциплина месяца: <span class="disc">${b.discipline.pct}%</span> · рейтинг: ${b.rating} б.`;

  const kinds = ["standard", "custom", "project"];
  const q = data.quadrants;

  const addSection = (title, tasks, cls) => {
    if (!tasks.length) return;
    const sec = el("div", "section");
    sec.append(el("span", null, title), el("span", null, String(tasks.length)));
    box.appendChild(sec);
    tasks.forEach(t => box.appendChild(taskCard(t)));
  };

  addSection("🔴 Сейчас / просрочено", q.now);
  addSection("🟡 По плану", q.today);
  addSection("🟢 Когда-нибудь", q.later);

  const adhoc = data.day_tasks.filter(t => t.kind === "adhoc");
  if (adhoc.length) {
    const sec = el("div", "section");
    sec.append(el("span", null, "⚡ Внеплановые"), el("span", null, `+${adhoc.reduce((s, t) => s + t.points, 0)} б.`));
    box.appendChild(sec);
    adhoc.forEach(t => box.appendChild(taskCard(t, true)));
  }

  const doneToday = data.day_tasks.filter(t => t.done && kinds.includes(t.kind) || t.kind === "adhoc" && t.done);
  const doneList = data.day_tasks.filter(t => t.done);
  if (doneList.length) {
    const sec = el("div", "section");
    sec.append(el("span", null, "✓ Выполнено"), el("span", null, String(doneList.length)));
    box.appendChild(sec);
    doneList.forEach(t => box.appendChild(taskCard(t)));
  }
  if (!box.children.length) box.appendChild(el("div", "empty", "Задач на сегодня нет 🌸"));
}

function greet() {
  const h = new Date().getHours();
  return h < 12 ? "Доброе утро" : h < 18 ? "Добрый день" : "Добрый вечер";
}

function taskCard(t, noActions = false) {
  const card = el("div", `task${t.done ? " done" : ""}${t.overdue ? " overdue" : ""}`);
  const chip = el("i", "chip");
  chip.style.background = catColor(t.category);
  const body = el("div", "body");
  body.appendChild(el("div", "nm", t.title));
  const meta = el("div", "meta");
  const kindBadge = el("span", "badge", `${t.kind === "standard" ? "🔄" : t.kind === "adhoc" ? "⚡" : "📋"} ${t.kind_label}`);
  meta.appendChild(kindBadge);
  if (t.mandatory) meta.appendChild(el("span", "badge dl", "🔴 день в день"));
  if (t.overdue) meta.appendChild(el("span", "badge dl", `⏰ ${t.scheduled_time} · просрочено`));
  else if (t.kind === "standard") meta.appendChild(el("span", "badge soon", `⏰ ${t.scheduled_time}`));
  else if (t.kind !== "adhoc") meta.appendChild(el("span", "badge soon", `⏰ ${t.date === ME.today ? "" : t.date.slice(8) + "." + t.date.slice(5, 7) + " "}${t.scheduled_time}`));
  if (t.require_photo) meta.appendChild(el("span", "badge", "📷"));
  if (t.points) meta.appendChild(el("span", "badge pts", `${t.points} б.`));
  if (ME.role === "director" && t.florist_name) meta.appendChild(el("span", "badge", `👤 ${t.florist_name}`));
  body.appendChild(meta);
  card.append(chip, body);

  if (!t.done && !noActions && (t.kind === "custom" || t.kind === "standard")) {
    const btn = el("button", "donebtn", "✓");
    btn.onclick = async () => {
      try {
        const r = await api(`/api/tasks/${t.id}/status`, { method: "POST", body: JSON.stringify({ action: "done" }) });
        tg?.HapticFeedback?.notificationOccurred("success");
        if (t.points) tg?.showAlert?.(`+${t.points} б. · рейтинг месяца: ${r.rating_total}`);
        loadDay();
      } catch (e) { tg?.showAlert?.(e.message); }
    };
    card.appendChild(btn);
  } else if (t.done) {
    card.appendChild(el("button", "donebtn", "✓"));
  }
  return card;
}

// ── Форма постановки задачи ───────────────────────────────

function setupTaskForm() {
  document.getElementById("show-task-form").onclick = () => {
    document.getElementById("task-form").classList.toggle("hidden");
    document.getElementById("show-task-form").classList.toggle("hidden");
  };
  document.getElementById("tf-cancel").onclick = () => {
    document.getElementById("task-form").classList.add("hidden");
    document.getElementById("show-task-form").classList.remove("hidden");
  };

  if (ME.role === "director") {
    const sel = document.getElementById("tf-florist");
    sel.innerHTML = "";
    sel.appendChild(new Option("👥 Кто в смене (по графику)", "shift"));
    ME.florists.forEach(f => sel.appendChild(new Option(`👤 ${f.name}`, f.id)));
  } else {
    document.getElementById("tf-target-row").classList.add("hidden");
  }
  document.getElementById("tf-date").value = ME.today;

  document.querySelectorAll(".kind-btn").forEach(b => {
    b.onclick = () => {
      document.querySelectorAll(".kind-btn").forEach(x => x.classList.toggle("on", x === b));
      taskKind = b.dataset.kind;
      document.getElementById("tf-custom-fields").classList.toggle("hidden", taskKind !== "custom");
      document.getElementById("tf-standard-fields").classList.toggle("hidden", taskKind !== "standard");
      document.getElementById("tf-adhoc-fields").classList.toggle("hidden", taskKind !== "adhoc");
      document.getElementById("tf-title").placeholder =
        taskKind === "standard" ? "Название стандарта, например: Замена воды" :
        taskKind === "adhoc" ? "Что уже сделано, например: Срочный букет клиенту" :
        "Описание (списком — каждая с новой строки)";
    };
  });

  const recSel = document.getElementById("tf-recurrence");
  const recVal = document.getElementById("tf-rec-value");
  const recPlaceholders = {
    interval: "Интервал: 3 или 3-5",
    monthdays: "Числа: 1,15",
    weekdays: "Дни: 0,3 (0=пн … 6=вс) или пн,чт",
  };
  const updateRec = () => {
    const v = recSel.value;
    recVal.classList.toggle("hidden", v === "daily");
    recVal.placeholder = recPlaceholders[v] || "";
  };
  recSel.onchange = updateRec;
  updateRec();

  document.getElementById("tf-submit").onclick = async () => {
    const title = document.getElementById("tf-title").value.trim();
    if (!title) { tg?.showAlert?.("Введите описание"); return; }
    const body = { kind: taskKind, title };
    if (ME.role === "director") body.assigned_to = document.getElementById("tf-florist").value;

    if (taskKind === "custom") {
      body.date = document.getElementById("tf-date").value;
      body.scheduled_time = document.getElementById("tf-time").value;
      body.difficulty = document.getElementById("tf-difficulty").value;
      body.mandatory = document.getElementById("tf-mandatory").checked;
      body.require_photo = document.getElementById("tf-photo").checked;
    } else if (taskKind === "standard") {
      body.category = document.getElementById("tf-category").value;
      body.scheduled_time = document.getElementById("tf-std-time").value;
      body.points = +document.getElementById("tf-points").value;
      const rtype = recSel.value;
      const raw = recVal.value.trim();
      let value = null;
      if (rtype === "interval") {
        const m = raw.match(/^(\d{1,2})(?:\s*[-–]\s*(\d{1,2}))?$/);
        if (!m) { tg?.showAlert?.("Интервал: 3 или 3-5"); return; }
        value = Math.round((+m[1] + +(m[2] || m[1])) / 2);
      } else if (rtype === "monthdays") {
        value = raw.split(",").map(s => parseInt(s.trim(), 10)).filter(n => n >= 1 && n <= 31);
        if (!value.length) { tg?.showAlert?.("Числа месяца: 1,15"); return; }
      } else if (rtype === "weekdays") {
        const names = { "пн": 0, "вт": 1, "ср": 2, "чт": 3, "пт": 4, "сб": 5, "вс": 6 };
        value = raw.split(",").map(s => {
          s = s.trim().toLowerCase();
          if (s in names) return names[s];
          const n = parseInt(s, 10);
          return Number.isInteger(n) && n >= 0 && n <= 6 ? n : NaN;
        }).filter(n => !Number.isNaN(n));
        if (!value.length) { tg?.showAlert?.("Дни недели: пн,чт или 0,3"); return; }
      }
      body.recurrence = { type: rtype };
      if (rtype === "interval") body.recurrence.days = value;
      if (rtype === "monthdays") body.recurrence.monthdays = value;
      if (rtype === "weekdays") body.recurrence.weekdays = value;
    } else if (taskKind === "adhoc") {
      body.points = +document.getElementById("tf-adhoc-points").value;
    }

    try {
      await api("/api/tasks", { method: "POST", body: JSON.stringify(body) });
      tg?.HapticFeedback?.notificationOccurred("success");
      document.getElementById("tf-title").value = "";
      document.getElementById("task-form").classList.add("hidden");
      document.getElementById("show-task-form").classList.remove("hidden");
      tg?.showAlert?.(taskKind === "standard" ? "✅ Стандарт создан — задачи будут появляться сами" : "✅ Готово");
      loadDay();
    } catch (e) { tg?.showAlert?.(e.message); }
  };
}

// ── МЕСЯЦ (v4) ────────────────────────────────────────────

function monthKey(d) { return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`; }

function setupMonthNav() {
  document.getElementById("mn-prev").onclick = () => {
    const [y, m] = currentMonth.split("-").map(Number);
    currentMonth = monthKey(new Date(y, m - 2, 1));
    loadMonth();
  };
  document.getElementById("mn-next").onclick = () => {
    const [y, m] = currentMonth.split("-").map(Number);
    currentMonth = monthKey(new Date(y, m, 1));
    loadMonth();
  };
  if (ME.role === "director") {
    const f = document.getElementById("mn-filter");
    f.classList.remove("hidden");
    f.innerHTML = "";
    const all = el("button", "filter-pill on", "Все");
    all.onclick = () => { monthFilter = 0; setFilter(f, all); loadMonth(); };
    f.appendChild(all);
    ME.florists.forEach(fl => {
      const b = el("button", "filter-pill", fl.name);
      b.onclick = () => { monthFilter = fl.id; setFilter(f, b); loadMonth(); };
      f.appendChild(b);
    });
  }
}

function setFilter(container, activeBtn) {
  container.querySelectorAll(".filter-pill").forEach(b => b.classList.toggle("on", b === activeBtn));
}

async function loadMonth() {
  if (!currentMonth) currentMonth = ME.today.slice(0, 7);
  const [y, m] = currentMonth.split("-").map(Number);
  document.getElementById("mn-title").textContent =
    new Date(y, m - 1, 1).toLocaleDateString("ru-RU", { month: "long", year: "numeric" });

  const q = monthFilter ? `&florist_id=${monthFilter}` : "";
  const data = await api(`/api/month?month=${currentMonth}${q}`);
  const done = data.done, total = data.total;
  document.getElementById("mn-summary").innerHTML =
    `выполнено <b>${done} из ${total}</b> · до конца месяца ${daysLeft(y, m)} дн.`;

  const wd = document.getElementById("mn-wd");
  wd.innerHTML = "";
  ["ПН", "ВТ", "СР", "ЧТ", "ПТ", "СБ", "ВС"].forEach(d => wd.appendChild(el("span", null, d)));

  const grid = document.getElementById("mn-grid");
  grid.innerHTML = "";
  const first = new Date(y, m - 1, 1);
  const startOffset = (first.getDay() + 6) % 7;
  const dim = new Date(y, m, 0).getDate();

  const prevDim = new Date(y, m - 1, 0).getDate();
  for (let i = startOffset - 1; i >= 0; i--) grid.appendChild(dayCell(prevDim - i, true));
  for (let d = 1; d <= dim; d++) {
    const ds = `${currentMonth}-${String(d).padStart(2, "0")}`;
    grid.appendChild(dayCell(d, false, ds, data.days[ds] || []));
  }
  const totalCells = startOffset + dim;
  for (let d = 1; totalCells + d <= Math.ceil(totalCells / 7) * 7; d++) grid.appendChild(dayCell(d, true));

  const panel = document.getElementById("mn-day-panel");
  panel.classList.add("hidden");
}

function daysLeft(y, m) {
  const now = new Date();
  return new Date(y, m, 0).getDate() - now.getDate() + 1;
}

function dayCell(num, off, dateStr, tasks = []) {
  const c = el("div", `day${off ? " off" : ""}${dateStr === ME.today ? " today" : ""}`);
  c.appendChild(el("span", "dnum", String(num)));
  tasks.slice(0, 3).forEach(t => {
    const tag = el("div", `tl ${t.category}${t.done ? " done" : ""}`, t.title);
    c.appendChild(tag);
  });
  if (tasks.length > 3) c.appendChild(el("div", "tl", `+${tasks.length - 3} ещё`));
  if (!off) c.onclick = () => showDayPanel(dateStr, tasks);
  return c;
}

function showDayPanel(dateStr, tasks) {
  const panel = document.getElementById("mn-day-panel");
  panel.classList.remove("hidden");
  const d = new Date(dateStr + "T00:00:00");
  panel.innerHTML = `<h3>${d.toLocaleDateString("ru-RU", { weekday: "long", day: "numeric", month: "long" })}</h3>`;
  if (!tasks.length) {
    panel.appendChild(el("div", "empty", "Задач нет"));
    return;
  }
  tasks.forEach(t => {
    const row = el("div", `daypanel-task${t.done ? " done" : ""}`);
    const chip = el("i", "chip");
    chip.style.background = catColor(t.category);
    row.appendChild(chip);
    row.appendChild(el("span", "nm", t.title));
    const who = el("span", "who", `${t.kind_label} · ${t.scheduled_time}${t.points ? " · " + t.points + " б." : ""}`);
    row.appendChild(who);
    if (!t.done && (t.kind === "custom" || t.kind === "standard")) {
      const btn = el("button", "donebtn", "✓");
      btn.onclick = async () => {
        await api(`/api/tasks/${t.id}/status`, { method: "POST", body: JSON.stringify({ action: "done" }) });
        tg?.HapticFeedback?.notificationOccurred("success");
        loadMonth();
      };
      row.appendChild(btn);
    }
    panel.appendChild(row);
  });
}

// ── СТАНДАРТЫ (v6) ────────────────────────────────────────

async function loadStandards() {
  const data = await api("/api/standards");
  const d = data.discipline;
  const disc = document.getElementById("st-disc");
  const pct = d.pct || 0;
  disc.className = `disc-line ${pct >= 90 ? "ok" : "warn"}`;
  disc.innerHTML = `${pct}% <small>дисциплина месяца · ${d.done}/${d.total} стандартов · цель ≥ 90%</small>`;

  const list = document.getElementById("st-list");
  list.innerHTML = "";
  if (!data.templates.length) list.appendChild(el("div", "empty", "Стандарты не созданы — поставьте через «Новая задача → 🔄 Стандарт»"));
  data.templates.forEach(t => {
    const card = el("div", "std");
    const top = el("div", "top");
    top.appendChild(el("span", null, t.title));
    const pctEl = el("span", `pct ${t.progress.pct >= 80 ? "ok" : "warn"}`, `${t.progress.pct}%`);
    top.appendChild(pctEl);
    card.appendChild(top);
    card.appendChild(el("div", "sub",
      `${t.schedule} · ${t.assign_mode === "shift" ? "👥 кто в смене" : "👤 " + t.assignee}`));
    const bar = el("div", "bar");
    const fill = el("i");
    fill.style.width = `${t.progress.pct}%`;
    fill.style.background = catColor(t.category);
    bar.appendChild(fill);
    card.appendChild(bar);
    const foot = el("div", "foot");
    foot.appendChild(el("span", "next", `${t.progress.done} из ${t.progress.total} в этом месяце`));
    if (t.progress.pct < 50 && t.progress.total > 0) foot.appendChild(el("span", "miss", "⚠️ отставание"));
    card.appendChild(foot);
    list.appendChild(card);
  });

  const kz = document.getElementById("kz-list");
  kz.innerHTML = "";
  data.ideas.forEach(i => {
    const card = el("div", "idea");
    card.appendChild(el("div", null, i.text));
    const by = el("div", "by", `${i.author} · `);
    const st = el("span", `st-${i.status}`,
      i.status === "accepted" ? `✓ принято · +${i.points} б.` : i.status === "rejected" ? "отклонено" : "на рассмотрении");
    by.appendChild(st);
    card.appendChild(by);
    kz.appendChild(card);
  });
}

function setupKaizen() {
  document.getElementById("kz-send").onclick = async () => {
    const text = document.getElementById("kz-text").value.trim();
    if (!text) return;
    try {
      await api("/api/kaizen", { method: "POST", body: JSON.stringify({ text }) });
      document.getElementById("kz-text").value = "";
      tg?.HapticFeedback?.notificationOccurred("success");
      tg?.showAlert?.("💡 Идея отправлена директору!");
      loadStandards();
    } catch (e) { tg?.showAlert?.(e.message); }
  };
}

// ── KPI ───────────────────────────────────────────────────

async function loadKpi() {
  const data = await api("/api/kpi");
  const box = document.getElementById("kpi-list");
  box.innerHTML = "";
  data.florists.forEach(f => {
    const card = el("div", "card");
    card.appendChild(el("h3", "sec-title", `${f.florist} · ${f.year_month}`));
    const overall = f.kpi_passed
      ? el("div", "kpi-pass", `✅ KPI засчитан · смен: ${f.num_shifts}`)
      : el("div", "kpi-fail", `❌ KPI не засчитан · смен: ${f.num_shifts}`);
    card.appendChild(overall);
    if (f.points) {
      const p = f.points, d = f.discipline || {};
      const line = el("div", "kpi-criterion");
      line.innerHTML = `🏆 Рейтинг: <b>${p.total} б.</b> / норма ${f.points_norm} · ` +
        `дисциплина ${d.pct || 0}%<br>` +
        `<span style="color:var(--hint);font-size:12px">разовые ${p.custom} · внеплановые +${p.adhoc} · кайдзен +${p.kaizen} · штрафы −${p.penalty}</span>`;
      card.appendChild(line);
    }
    const c = f.criteria;
    [["🌸 Витрина букетов", c.vitrina_bouquets], ["🎋 Витрина композиций", c.vitrina_compositions],
     ["🛍 Flowwow", c.flowwow], ["🌹 Качество букетов", c.bouquet_quality], ["⏰ Опоздания", c.lates]]
      .forEach(([label, r]) => {
        const line = el("div", "kpi-criterion");
        const mark = r.failed ? "❌" : "✅";
        line.textContent = r.fine ? `${mark} ${label}: штраф —${r.fine} ₽`
          : r.skips !== undefined ? `${mark} ${label}: пропусков ${r.skips}/3`
          : r.quality ? `${mark} ${label}: отл ${r.excellent} / норм ${r.norm} / плохо ${r.bad}`
          : `${mark} ${label}`;
        card.appendChild(line);
      });
    box.appendChild(card);
  });
}

// ── Витрина ───────────────────────────────────────────────

async function loadVitrina() {
  const data = await api("/api/vitrina");
  document.getElementById("vitrina-summary").textContent =
    `На витрине: ${data.total_bouquets} букетов · ${data.total_compositions} композиций`;
  const fill = (boxId, items) => {
    const box = document.getElementById(boxId);
    box.innerHTML = "";
    if (!items.length) box.appendChild(el("div", "empty", "Нет активных"));
    items.forEach(it => {
      const card = el("div", "item");
      if (it.photo_file_id) {
        const img = el("img");
        img.src = `/api/photo/${it.photo_file_id}`;
        img.loading = "lazy";
        card.appendChild(img);
      }
      card.appendChild(el("div", null, `#${it.id} · ${it.florist_name}`));
      card.appendChild(el("div", null, `Цена: ${(it.price || 0).toLocaleString("ru-RU")} ₽`));
      const days = el("div", null, `В витрине: ${it.days} дн.`);
      if (it.days >= 4) { days.classList.add("warn"); days.textContent += " ⚠️"; }
      card.appendChild(days);
      box.appendChild(card);
    });
  };
  fill("vitrina-bouquets", data.bouquets);
  fill("vitrina-compositions", data.compositions);
}

// ── AI ────────────────────────────────────────────────────

function setupAi() {
  if (ME.role !== "director" || !ME.ai_enabled) return;
  document.getElementById("tab-ai").classList.remove("hidden");
  document.getElementById("ai-ask").onclick = async () => {
    const q = document.getElementById("ai-question").value.trim();
    if (!q) return;
    const ansBox = document.getElementById("ai-answer");
    ansBox.classList.remove("hidden");
    ansBox.textContent = "Анализирую…";
    try {
      const res = await api("/api/ai", { method: "POST", body: JSON.stringify({ question: q }) });
      ansBox.textContent = res.answer;
    } catch (e) { ansBox.textContent = e.message; }
  };
}

// ── Старт ─────────────────────────────────────────────────

(async function init() {
  try {
    ME = await api("/api/me");
  } catch (e) { return; }
  document.getElementById("user-badge").textContent =
    `${ME.name} · ${ME.role === "director" ? "директор" : "флорист"}`;
  setupTaskForm();
  setupMonthNav();
  setupKaizen();
  setupAi();
  switchTab("day");
})();
