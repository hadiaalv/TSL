async function api(path, opts = {}) {
  const method = String(opts.method || "GET").toUpperCase();
  const res = await fetch(path, {
    ...opts,
    headers: {
      "Content-Type": "application/json",
      "ngrok-skip-browser-warning": "true",
      ...(opts.headers || {}),
    },
    credentials: "same-origin",
  });
  if (res.status === 401) {
    window.location.href = "/login";
    throw new Error("Unauthorized");
  }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || res.statusText);
  if (["POST", "PUT", "PATCH", "DELETE"].includes(method)) {
    showAdminToast("Action completed successfully");
  }
  return data;
}

const $ = (sel) => document.querySelector(sel);
let adminToastTimer = null;
function showAdminToast(message) {
  let toast = $("#action-feedback");
  if (!toast) {
    toast = document.createElement("div");
    toast.id = "action-feedback";
    toast.className = "action-feedback";
    toast.setAttribute("role", "status");
    toast.setAttribute("aria-live", "polite");
    document.body.append(toast);
  }
  toast.className = "action-feedback is-success is-visible";
  toast.textContent = `✓ ${message}`;
  window.clearTimeout(adminToastTimer);
  adminToastTimer = window.setTimeout(() => toast.classList.remove("is-visible"), 3200);
}

const TITLES = {
  overview: ["Control room", "Overview"],
  users: ["Access", "Users"],
  businesses: ["Portfolio", "Businesses"],
  work: ["Tracking", "Open work"],
  approvals: ["Queue", "Approvals"],
  google: ["Integrations", "Google sync"],
  settings: ["Workspace", "Settings"],
};

let overview = null;
let currentAdminUserId = null;

function escapeHtml(s) {
  return String(s ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function fmtWhen(ts) {
  if (!ts) return "Never";
  const d = new Date(ts.endsWith("Z") ? ts : ts + "Z");
  if (Number.isNaN(d.getTime())) return ts;
  return d.toLocaleString(undefined, {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

function setView(name) {
  document.querySelectorAll(".nav-item").forEach((b) => {
    b.classList.toggle("active", b.dataset.view === name);
  });
  document.querySelectorAll(".view").forEach((v) => {
    v.classList.toggle("active", v.id === `view-${name}`);
  });
  const [eye, title] = TITLES[name] || ["Admin", name];
  $("#view-eyebrow").textContent = eye;
  $("#view-title").textContent = title;
  history.replaceState({}, "", `#${name}`);
}

function renderStats(stats) {
  const cards = [
    { n: stats.users_active ?? 0, l: "Active users", cls: "" },
    { n: stats.google_connected ?? 0, l: "Google connected", cls: "ok" },
    { n: stats.businesses ?? 0, l: "Businesses", cls: "" },
    { n: stats.open_tasks ?? 0, l: "Open tasks", cls: "" },
    { n: stats.overdue ?? 0, l: "Overdue", cls: stats.overdue ? "hot" : "" },
    { n: stats.due_today ?? 0, l: "Due today", cls: stats.due_today ? "warn" : "" },
    { n: stats.followups_due ?? 0, l: "Follow-ups due", cls: stats.followups_due ? "warn" : "" },
    { n: stats.pending_approvals ?? 0, l: "Pending approvals", cls: stats.pending_approvals ? "warn" : "" },
  ];
  $("#stat-grid").innerHTML = cards
    .map(
      (c) =>
        `<div class="stat-card ${c.cls}"><b>${c.n}</b><span>${escapeHtml(c.l)}</span></div>`
    )
    .join("");
}

function renderAttention(attn) {
  const blocks = [
    ["Overdue", attn.overdue],
    ["Due today", attn.due_today],
    ["Follow-ups due", attn.followups_due],
    ["Waiting / delegated", attn.waiting_on],
    ["Decisions", attn.decisions],
  ];
  $("#attention-lists").innerHTML = blocks
    .map(([label, items]) => {
      const list = items || [];
      if (!list.length) {
        return `<div class="attn-block"><h3>${label}</h3><div class="empty">None</div></div>`;
      }
      return `<div class="attn-block"><h3>${label}</h3>${list
        .slice(0, 6)
        .map(
          (t) =>
            `<div class="attn-item">${escapeHtml(t.title)} <span class="row-sub">· ${escapeHtml(
              t.business_name || ""
            )}</span></div>`
        )
        .join("")}</div>`;
    })
    .join("");
}

function renderByBusiness(map) {
  const entries = Object.entries(map || {}).sort((a, b) => b[1] - a[1]);
  if (!entries.length) {
    $("#by-business").innerHTML = `<div class="empty">No open work yet.</div>`;
    return;
  }
  const max = Math.max(...entries.map(([, n]) => n), 1);
  $("#by-business").innerHTML = entries
    .map(
      ([name, n]) => `<div class="biz-bar-row">
        <span>${escapeHtml(name)}</span>
        <strong>${n}</strong>
        <div class="biz-bar-track"><div class="biz-bar-fill" style="width:${Math.round(
          (n / max) * 100
        )}%"></div></div>
      </div>`
    )
    .join("");
}

function renderUsers(users) {
  $("#users-count").textContent = `${users.length} total`;
  if (!users.length) {
    $("#users-table").innerHTML = `<div class="empty">No users yet.</div>`;
    return;
  }
  $("#users-table").innerHTML = users
    .map((u) => {
      const google = u.google_connected
        ? `<span class="badge on">Google on</span>`
        : `<span class="badge off">Google off</span>`;
      const statusCls = u.status === "active" ? "on" : "off";
      return `<div class="user-row" data-id="${escapeHtml(u.id)}">
        <div class="user-ident">
          <div class="row-title">${escapeHtml(u.username)}</div>
          <input data-field="display_name" maxlength="120" value="${escapeHtml(u.display_name || "")}" aria-label="Display name" />
        </div>
        <select data-field="role">
          ${["operator", "admin", "super_admin"]
            .map((r) => `<option value="${r}" ${u.role === r ? "selected" : ""}>${r}</option>`)
            .join("")}
        </select>
        <select data-field="status">
          <option value="active" ${u.status === "active" ? "selected" : ""}>active</option>
          <option value="disabled" ${u.status === "disabled" ? "selected" : ""}>deactivated</option>
        </select>
        <input data-field="password" type="password" minlength="8" autocomplete="new-password" placeholder="New password (optional)" aria-label="Set a new password" />
        <div><span class="badge ${statusCls}">${escapeHtml(u.status)}</span>${google}</div>
        <div class="user-actions">
          <button type="button" class="ghost save-btn" data-save>Save</button>
          ${
            u.id !== currentAdminUserId
              ? `<button type="button" class="danger-btn" data-delete>Delete</button>`
              : `<span class="row-sub">Your account</span>`
          }
        </div>
      </div>`;
    })
    .join("");

  $("#users-table").querySelectorAll("[data-save]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const row = btn.closest(".user-row");
      const id = row.dataset.id;
      const role = row.querySelector('[data-field="role"]').value;
      const status = row.querySelector('[data-field="status"]').value;
      const display_name = row.querySelector('[data-field="display_name"]').value.trim();
      const password = row.querySelector('[data-field="password"]').value;
      try {
        await api(`/api/admin/users/${id}`, {
          method: "PATCH",
          body: JSON.stringify({ role, status, display_name, ...(password ? { password } : {}) }),
        });
        await refresh();
      } catch (e) {
        alert(e.message);
      }
    });
  });
  $("#users-table").querySelectorAll("[data-delete]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const row = btn.closest(".user-row");
      const id = row.dataset.id;
      const username = row.querySelector(".row-title").textContent;
      if (
        !window.confirm(
          `Permanently delete "${username}"? This removes the account and its personal records. This cannot be undone.`
        )
      ) {
        return;
      }
      btn.disabled = true;
      btn.textContent = "Deleting…";
      try {
        const result = await api(`/api/admin/users/${encodeURIComponent(id)}`, {
          method: "DELETE",
        });
        if (result.warning) alert(result.warning);
        await refresh();
      } catch (e) {
        alert(e.message);
        btn.disabled = false;
        btn.textContent = "Delete";
      }
    });
  });
}

function renderBusinesses(list) {
  if (!list.length) {
    $("#biz-table").innerHTML = `<div class="empty">No brands yet. Create one from The Social Links.</div>`;
    return;
  }
  $("#biz-table").innerHTML = list
    .map((b) => {
      const active = (b.status || "active") === "active";
      return `<div class="data-row biz">
        <div>
          <div class="row-title">${escapeHtml(b.name)}</div>
          <div class="row-sub">${escapeHtml(b.slug || "")}</div>
        </div>
        <div class="row-sub">${escapeHtml((b.description || "").slice(0, 120))}</div>
        <div><span class="badge ${active ? "on" : "off"}">${escapeHtml(
          b.status || "active"
        )}</span></div>
      </div>`;
    })
    .join("");
}

function renderTasks(tasks) {
  $("#tasks-count").textContent = `${tasks.length} open`;
  if (!tasks.length) {
    $("#tasks-table").innerHTML = `<div class="empty">No open tasks.</div>`;
    return;
  }
  $("#tasks-table").innerHTML = tasks
    .map(
      (t) => `<div class="data-row task">
        <div>
          <div class="row-title">${escapeHtml(t.title)}</div>
          <div class="row-sub">${escapeHtml(t.business_name || "")}${
            t.deadline ? ` · due ${escapeHtml(String(t.deadline).slice(0, 10))}` : ""
          }</div>
        </div>
        <div><span class="badge">${escapeHtml(t.category || "task")}</span></div>
        <div class="row-sub">${escapeHtml(t.status || "")}</div>
      </div>`
    )
    .join("");
}

function renderApprovals(list) {
  $("#approvals-count").textContent = `${list.length} pending`;
  if (!list.length) {
    $("#approvals-table").innerHTML = `<div class="empty">None pending.</div>`;
    return;
  }
  $("#approvals-table").innerHTML = list
    .map(
      (a) => `<div class="data-row approval">
        <div>
          <div class="row-title">${escapeHtml(a.action_type || "Approval")}</div>
          <div class="row-sub">${escapeHtml((a.summary || "").slice(0, 140))}</div>
          ${a.approver_name ? `<div class="row-sub">External approver: ${escapeHtml(a.approver_name)}</div>` : ""}
        </div>
        <div class="row-sub">${escapeHtml(a.created_at || "")}</div>
        <div><span class="badge warn">pending</span></div>
      </div>`
    )
    .join("");
}

function renderGoogle(users) {
  $("#google-table").innerHTML = users
    .map((u) => {
      const on = u.google_connected;
      return `<div class="data-row google">
        <div>
          <div class="row-title">${escapeHtml(u.username)}</div>
          <div class="row-sub">${escapeHtml(u.role)}</div>
        </div>
        <div>
          ${
            on
              ? `<div class="row-title">${escapeHtml(u.google_email || "Connected")}</div>`
              : `<div class="row-sub">Not connected</div>`
          }
          <div>${on ? `<span class="badge on">Connected</span>` : `<span class="badge off">Off</span>`}</div>
        </div>
        <div class="row-sub">Gmail<br/><strong>${
          on ? `${fmtWhen(u.last_email_pull_at)} · ${u.last_email_count || 0}` : "—"
        }</strong></div>
        <div class="row-sub">Calendar<br/><strong>${
          on ? `${fmtWhen(u.last_calendar_pull_at)} · ${u.last_calendar_count || 0}` : "—"
        }</strong></div>
      </div>`;
    })
    .join("");
}

function paint() {
  if (!overview) return;
  const { stats, users, businesses, tasks, approvals, attention } = overview;
  renderStats(stats || {});
  renderAttention(attention || {});
  renderByBusiness(stats?.by_business || {});
  renderUsers(users || []);
  renderBusinesses(businesses || []);
  renderTasks(tasks || []);
  renderApprovals(approvals || []);
  renderGoogle(users || []);
}

async function refresh() {
  overview = await api("/api/admin/overview");
  paint();
}

document.querySelectorAll(".nav-item").forEach((btn) => {
  btn.addEventListener("click", () => {
    setView(btn.dataset.view);
    if (btn.dataset.view === "settings") loadTaskReminderSettings();
  });
});

async function loadTaskReminderSettings() {
  const message = $("#task-reminder-msg");
  message.className = "form-msg";
  message.textContent = "Loading…";
  try {
    const settings = await api("/api/admin/task-reminder-settings");
    $("#task-reminder-interval").value = settings.interval_minutes;
    message.textContent = "";
  } catch (error) {
    message.textContent = error.message;
    message.classList.add("err");
  }
}

$("#task-reminder-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const save = $("#task-reminder-save");
  const message = $("#task-reminder-msg");
  save.disabled = true;
  save.textContent = "Saving…";
  message.className = "form-msg";
  message.textContent = "";
  try {
    const result = await api("/api/admin/task-reminder-settings", {
      method: "PUT",
      body: JSON.stringify({ interval_minutes: Number($("#task-reminder-interval").value) }),
    });
    $("#task-reminder-interval").value = result.interval_minutes;
    message.textContent = "Reminder settings saved.";
    message.classList.add("ok");
  } catch (error) {
    message.textContent = error.message;
    message.classList.add("err");
  } finally {
    save.disabled = false;
    save.textContent = "Save reminder settings";
  }
});

document.querySelectorAll(".pw-toggle").forEach((btn) => {
  btn.addEventListener("click", () => {
    const input = document.getElementById(btn.dataset.target);
    if (!input) return;
    const show = input.type === "password";
    input.type = show ? "text" : "password";
    btn.textContent = show ? "Hide" : "Show";
    btn.setAttribute("aria-label", show ? "Hide password" : "Show password");
  });
});

$("#create-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const form = e.currentTarget;
  if (form.dataset.submitting === "true") return;
  form.dataset.submitting = "true";
  const msg = $("#create-msg");
  const save = $("#c-save");
  const pw = $("#c-password").value;
  const pw2 = $("#c-password2").value;
  msg.className = "form-msg";
  if (pw !== pw2) {
    msg.textContent = "Passwords do not match.";
    msg.classList.add("err");
    delete form.dataset.submitting;
    return;
  }
  if (pw.length < 8) {
    msg.textContent = "Password must be at least 8 characters.";
    msg.classList.add("err");
    delete form.dataset.submitting;
    return;
  }
  save.disabled = true;
  save.textContent = "Creating…";
  msg.textContent = "Creating…";
  try {
    const result = await api("/api/admin/users", {
      method: "POST",
      body: JSON.stringify({
        username: $("#c-username").value.trim(),
        display_name: $("#c-display").value.trim(),
        password: pw,
        role: $("#c-role").value,
      }),
    });
    form.reset();
    document.querySelectorAll(".pw-toggle").forEach((b) => {
      b.textContent = "Show";
    });
    msg.textContent = result.warning || "User created.";
    msg.classList.add(result.warning ? "err" : "ok");
    setView("users");
    try {
      await refresh();
    } catch (error) {
      msg.textContent = `User created, but the users list could not be refreshed: ${error.message}`;
      msg.className = "form-msg err";
    }
  } catch (err) {
    msg.textContent = err.message;
    msg.classList.add("err");
  } finally {
    save.disabled = false;
    save.textContent = "Create user";
    delete form.dataset.submitting;
  }
});

$("#admin-logout").addEventListener("click", async () => {
  await api("/api/auth/logout", { method: "POST", body: "{}" });
  window.location.href = "/login";
});

(async () => {
  const me = await api("/api/auth/me");
  if (!me.user?.can_manage_users) {
    window.location.href = "/";
    return;
  }
  currentAdminUserId = me.user.id;
  $("#admin-user").textContent = `${me.user.display_name || me.user.username} · ${me.user.role}`;
  await refresh();
  const hash = (location.hash || "#overview").replace("#", "");
  setView(TITLES[hash] ? hash : "overview");
  if (hash === "settings") await loadTaskReminderSettings();
})().catch((e) => {
  const msg = $("#create-msg");
  if (msg) {
    msg.textContent = e.message;
    msg.classList.add("err");
  }
});
