/* REN Florist App — Mini App frontend */
const tg = window.Telegram?.WebApp;
tg?.ready();
tg?.expand();

const initData = tg?.initData || "";
const headers = { "X-Init-Data": initData, "Content-Type": "application/json" };

let ME = null;

const STATUS_LABELS = {
  pending: "⏳ ждёт", in_hour: "⏳ через час", waiting_photo: "📷 ждём фото",
  submitted: "✅ сдано", done: "✅ сделано", rated: "✅ оценено",
  missed: "❌ пропущено", no: "❌ не сделано", missed_mandatory: "🔴 просрочено",
  ack: "👌 ознакомлена", waiting_reason: "❓ ждём причину", cancelled: "🚫 отменена",
};

const DIFF_LABELS = { light: "🌱", normal: "⭐️", hard: "❗️" };

async function api(path, options = {}) {
  const res = await fetch(path, { ...options, headers });
  if (res.status === 401 || res.status === 403) {
    document.querySelector("main").innerHTML =
      `<div class="empty">Нужно открыть приложение из Telegram.<br>Если вы новый сотрудник — напишите боту /start.</div>`;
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

function fmtMoney(n) {
  return (n || 0).toLocaleString("ru-RU") + " ₽";
}

// ── Табы ──────────────────────────────────────────────────

const TITLES = { tasks: "Задачи", kpi: "KPI", vitrina: "Витрина", sales: "Продажи", ai: "AI-аналитика" };

document.querySelectorAll(".tab").forEach(btn => {
  btn.addEventListener("click", () => switchTab(btn.dataset.tab));
});

function switchTab(name) {
  document.querySelectorAll(".tab").forEach(b => b.classList.toggle("active", b.dataset.tab === name));
  document.querySelectorAll(".tab-page").forEach(p => p.classList.toggle("hidden", p.id !== `tab-${name}`));
  document.getElementById("page-title").textContent = TITLES[name] || "REN";
  LOADERS[name]?.();
}

// ── Задачи ────────────────────────────────────────────────

async function loadTasks() {
  const data = await api("/api/tasks");
  const dayBox = document.getElementById("day-tasks");
  const openBox = document.getElementById("open-custom");
  dayBox.innerHTML = "";
  openBox.innerHTML = "";

  document.getElementById("day-tasks-title").textContent =
    `Задачи на ${new Date(data.date + "T00:00:00").toLocaleDateString("ru-RU", { day: "numeric", month: "long" })}`;

  if (!data.day_tasks.length) dayBox.appendChild(el("div", "empty", "Задач на сегодня нет 🌸"));
  data.day_tasks.forEach(t => dayBox.appendChild(taskCard(t, true)));

  const open = data.open_custom.filter(t => t.date !== data.date);
  if (!open.length) openBox.appendChild(el("div", "empty", "Открытых разовых задач нет"));
  open.forEach(t => openBox.appendChild(taskCard(t, false)));
}

function taskCard(t, isToday) {
  const card = el("div", "task");
  const title = el("div", "title", (t.type === "custom" ? t.title : ({ vitrina_bouquets: "🌸 Витрина букетов", vitrina_compositions: "🎋 Витрина композиций", flowwow: "🛍 Flowwow", flowwow_copy: "🛍 Копия на Flowwow" }[t.type] || t.type)));
  const meta = el("div", "meta");
  const parts = [];
  if (ME.role === "director" && t.florist_name) parts.push(t.florist_name);
  if (!isToday) parts.push(t.date);
  parts.push(t.scheduled_time);
  if (t.type === "custom") parts.push(`${DIFF_LABELS[t.difficulty] || ""}${t.mandatory ? " 🔴" : ""}${t.require_photo ? " 📷" : ""}`);
  parts.push(STATUS_LABELS[t.status] || t.status);
  meta.textContent = parts.join(" · ");
  card.append(title, meta);

  if (ME.role === "florist" && ["pending", "in_hour"].includes(t.status)) {
    const actions = el("div", "actions");
    const doneBtn = el("button", "small", "✅ Сделано");
    doneBtn.onclick = async () => {
      await api(`/api/tasks/${t.id}/status`, { method: "POST", body: JSON.stringify({ action: "done" }) });
      tg?.HapticFeedback?.notificationOccurred("success");
      loadTasks();
    };
    const snoozeBtn = el("button", "small ghost", "⏰ 30 мин");
    snoozeBtn.onclick = async () => {
      await api(`/api/tasks/${t.id}/status`, { method: "POST", body: JSON.stringify({ action: "snooze", minutes: 30 }) });
      loadTasks();
    };
    actions.append(doneBtn, snoozeBtn);
    card.appendChild(actions);
  }
  return card;
}

function setupTaskForm() {
  if (ME.role !== "director") return;
  document.getElementById("task-form").classList.remove("hidden");
  const select = document.getElementById("tf-florist");
  select.innerHTML = "";
  ME.florists.forEach(f => select.appendChild(new Option(f.name, f.id)));
  document.getElementById("tf-date").value = ME.today;
  document.getElementById("tf-submit").onclick = async () => {
    const body = {
      title: document.getElementById("tf-title").value,
      assigned_to: +select.value,
      date: document.getElementById("tf-date").value,
      scheduled_time: document.getElementById("tf-time").value,
      difficulty: document.getElementById("tf-difficulty").value,
      mandatory: document.getElementById("tf-mandatory").checked,
      require_photo: document.getElementById("tf-photo").checked,
    };
    try {
      await api("/api/tasks", { method: "POST", body: JSON.stringify(body) });
      document.getElementById("tf-title").value = "";
      tg?.HapticFeedback?.notificationOccurred("success");
      loadTasks();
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
    const overall = f.kpi_passed
      ? el("div", "kpi-pass", `✅ KPI засчитан · смен: ${f.num_shifts}`)
      : el("div", "kpi-fail", `❌ KPI не засчитан · смен: ${f.num_shifts}`);
    card.appendChild(el("h3", null, `${f.florist} · ${f.year_month}`));
    card.appendChild(overall);
    const c = f.criteria;
    const rows = [
      ["🌸 Витрина букетов", c.vitrina_bouquets],
      ["🎋 Витрина композиций", c.vitrina_compositions],
      ["🛍 Flowwow", c.flowwow],
      ["🌹 Качество букетов", c.bouquet_quality],
      ["⏰ Опоздания", c.lates],
    ];
    rows.forEach(([label, r]) => {
      const line = el("div", "kpi-criterion");
      const mark = r.failed ? "❌" : "✅";
      if (r.fine) {
        line.textContent = `${mark} ${label}: штраф —${fmtMoney(r.fine)}`;
      } else if (r.skips !== undefined) {
        line.textContent = `${mark} ${label}: пропусков ${r.skips}/3`;
      } else if (r.quality) {
        line.textContent = `${mark} ${label}: отл ${r.excellent} / норм ${r.norm} / плохо ${r.bad}`;
      } else {
        line.textContent = `${mark} ${label}`;
      }
      card.appendChild(line);
    });
    const m = c.mandatory_tasks;
    if (m?.missed) card.appendChild(el("div", "kpi-criterion", `🔴 Обязательных просрочено: ${m.missed}`));
    box.appendChild(card);
  });
}

// ── Витрина ───────────────────────────────────────────────

async function loadVitrina() {
  const data = await api("/api/vitrina");
  document.getElementById("vitrina-summary").textContent =
    `На витрине: ${data.total_bouquets} букетов · ${data.total_compositions} композиций`;
  const bBox = document.getElementById("vitrina-bouquets");
  const cBox = document.getElementById("vitrina-compositions");
  bBox.innerHTML = "";
  cBox.innerHTML = "";
  if (!data.bouquets.length) bBox.appendChild(el("div", "empty", "Букетов нет"));
  if (!data.compositions.length) cBox.appendChild(el("div", "empty", "Композиций нет"));
  bBox.className = "item-grid";
  cBox.className = "item-grid";
  data.bouquets.forEach(b => bBox.appendChild(itemCard(b)));
  data.compositions.forEach(c => cBox.appendChild(itemCard(c)));
}

function itemCard(item) {
  const card = el("div", "item");
  if (item.photo_file_id) {
    const img = el("img");
    img.src = `/api/photo/${item.photo_file_id}`;
    img.loading = "lazy";
    card.appendChild(img);
  }
  card.appendChild(el("div", null, `#${item.id} · ${item.florist_name}`));
  card.appendChild(el("div", null, `Цена: ${fmtMoney(item.price)}`));
  const days = el("div", null, `В витрине: ${item.days} дн.`);
  if (item.days >= 4) { days.classList.add("warn"); days.textContent += " ⚠️"; }
  card.appendChild(days);
  return card;
}

// ── Продажи ───────────────────────────────────────────────

async function loadSales() {
  const data = await api("/api/sales");
  document.getElementById("sales-summary").innerHTML =
    `<h3>${data.month}</h3><div style="font-size:18px">Выручка: <b>${fmtMoney(data.revenue)}</b></div>` +
    `<div style="font-size:18px">Прибыль: <b>${fmtMoney(data.profit)}</b></div>`;
  const box = document.getElementById("sales-by-florist");
  box.innerHTML = "";
  if (!data.by_florist.length) box.appendChild(el("div", "empty", "Данных нет"));
  data.by_florist.forEach(f => {
    const line = el("div", "card");
    line.innerHTML = `<b>${f.name}</b><br>Выручка: ${fmtMoney(f.revenue)} · Прибыль: ${fmtMoney(f.profit)}`;
    box.appendChild(line);
  });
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
    } catch (e) {
      ansBox.textContent = e.message;
    }
  };
}

// ── Старт ─────────────────────────────────────────────────

const LOADERS = { tasks: loadTasks, kpi: loadKpi, vitrina: loadVitrina, sales: loadSales };

(async function init() {
  try {
    ME = await api("/api/me");
  } catch (e) {
    return; // сообщение об ошибке уже показано
  }
  document.getElementById("user-badge").textContent = `${ME.name} · ${ME.role === "director" ? "директор" : "флорист"}`;
  setupTaskForm();
  setupAi();
  switchTab("tasks");
})();
