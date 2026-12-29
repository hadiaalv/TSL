async function api(path, opts = {}) {
  const { silent = false, ...requestOptions } = opts;
  const method = String(requestOptions.method || "GET").toUpperCase();
  const res = await fetch(path, {
    ...requestOptions,
    headers: {
      "Content-Type": "application/json",
      "ngrok-skip-browser-warning": "true",
      ...(requestOptions.headers || {}),
    },
    credentials: "same-origin",
  });
  if (res.status === 401) {
    window.location.href = "/login";
    throw new Error("Unauthorized");
  }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || res.statusText);
  if (!silent && ["POST", "PUT", "PATCH", "DELETE"].includes(method)) {
    showAdminToast("Action completed successfully");
  }
  return data;
}

const $ = (sel) => document.querySelector(sel);
let adminToastTimer = null;
function showAdminToast(message, type = "success") {
  let toast = $("#action-feedback");
  if (!toast) {
    toast = document.createElement("div");
    toast.id = "action-feedback";
    toast.className = "action-feedback";
    toast.setAttribute("role", "status");
    toast.setAttribute("aria-live", "polite");
    document.body.append(toast);
  }
  toast.className = `action-feedback ${type === "error" ? "is-error" : "is-success"} is-visible`;
  toast.textContent = `${type === "error" ? "!" : "✓"} ${message}`;
  window.clearTimeout(adminToastTimer);
  adminToastTimer = window.setTimeout(() => toast.classList.remove("is-visible"), 3200);
}

let adminNotificationSeen = null;
let adminNotificationTimer = null;
const adminNotificationToastQueue = [];
const activeAdminNotificationToastIds = new Set();

function showAdminNotificationToast(item) {
  const root = $("#admin-notification-toasts");
  if (!root || root.querySelector(`[data-notification-id="${CSS.escape(item.id)}"]`)) return;
  const now = Date.now();
  let claims = {};
  try {
    claims = JSON.parse(localStorage.getItem("tsl.notification-toast-claims") || "{}");
    claims = Object.fromEntries(Object.entries(claims).filter(([, expires]) => expires > now));
    if (claims[item.id]) return;
    claims[item.id] = now + 24 * 60 * 60 * 1000;
    localStorage.setItem("tsl.notification-toast-claims", JSON.stringify(claims));
  } catch {
    // Keep the notification visible for this page session if browser storage is unavailable.
  }
  const toast = document.createElement("article");
  toast.className = "reminder-toast";
  toast.dataset.notificationId = item.id;
  toast.dataset.priority = item.title.startsWith("Task overdue") ? "high" : "normal";
  toast.innerHTML = `<div class="reminder-toast-copy">
      <strong>${escapeHtml(item.title)}</strong>
      <p>${escapeHtml(item.body || "You have a new workspace notification.")}</p>
      ${item.actor_name || item.task_title ? `<small>${item.actor_name ? `From ${escapeHtml(item.actor_name)}` : ""}${item.actor_name && item.task_title ? " · " : ""}${item.task_title ? `Task: ${escapeHtml(item.task_title)}` : ""}</small>` : ""}
      <time>${escapeHtml(fmtWhen(item.created_at))}</time>
    </div>
    <div class="reminder-toast-actions">
      <button type="button" data-open-notification>Open</button>
      <button type="button" data-dismiss-notification aria-label="Dismiss notification banner">Dismiss</button>
    </div>`;
  root.append(toast);
  activeAdminNotificationToastIds.add(item.id);
  let removed = false;
  const removeToast = () => {
    if (removed) return;
    removed = true;
    window.clearTimeout(timeout);
    toast.remove();
    activeAdminNotificationToastIds.delete(item.id);
    drainAdminNotificationToasts();
  };
  const timeout = window.setTimeout(removeToast, 12_000);
  toast.querySelector("[data-dismiss-notification]").addEventListener("click", () => {
    removeToast();
  });
  toast.querySelector("[data-open-notification]").addEventListener("click", async () => {
    try {
      await api(`/api/notifications/${encodeURIComponent(item.id)}/read`, {
        method: "POST",
        body: "{}",
        silent: true,
      });
      if (item.target_url) {
        const target = new URL(item.target_url, window.location.origin);
        if (target.origin === window.location.origin) window.location.assign(target.href);
      }
      await refreshAdminNotifications();
    } catch (error) {
      showAdminToast(`Could not open notification: ${error.message}`, "error");
    } finally {
      removeToast();
    }
  });
  return true;
}

function queueAdminNotificationToasts(items) {
  let queued = false;
  for (const item of items) {
    if (
      activeAdminNotificationToastIds.has(item.id)
      || adminNotificationToastQueue.some((queued) => queued.id === item.id)
    ) continue;
    adminNotificationToastQueue.push(item);
    queued = true;
  }
  return drainAdminNotificationToasts() || queued;
}

function drainAdminNotificationToasts() {
  let shown = false;
  while (activeAdminNotificationToastIds.size < 3 && adminNotificationToastQueue.length) {
    const item = adminNotificationToastQueue.shift();
    if (showAdminNotificationToast(item)) shown = true;
  }
  return shown;
}

async function refreshAdminNotifications() {
  const data = await api("/api/notifications?limit=30", { silent: true });
  const items = data.items || [];
  const unreadIds = new Set(items.filter((item) => !item.read_at).map((item) => item.id));
  for (let index = adminNotificationToastQueue.length - 1; index >= 0; index -= 1) {
    if (!unreadIds.has(adminNotificationToastQueue[index].id)) adminNotificationToastQueue.splice(index, 1);
  }
  const toastRoot = $("#admin-notification-toasts");
  Array.from(toastRoot?.querySelectorAll(".reminder-toast") || []).forEach((toast) => {
    if (!unreadIds.has(toast.dataset.notificationId)) {
      toast.querySelector("[data-dismiss-notification]")?.click();
    }
  });
  const badge = $("#admin-notification-badge");
  const unreadCount = Number(data.unread_count || 0);
  if (badge) {
    badge.textContent = String(unreadCount);
    badge.classList.toggle("hidden", unreadCount < 1);
  }
  $("#admin-notification-status").textContent = unreadCount
    ? `${unreadCount} unread · updates for your account`
    : "You’re all caught up";
  const list = $("#admin-notification-list");
  if (list) {
    list.innerHTML = items.length
      ? items.slice(0, 15).map((item) => `<button type="button" class="admin-notification-item ${item.read_at ? "" : "unread"}"
          data-notification-id="${escapeHtml(item.id)}" data-target-url="${escapeHtml(item.target_url || "")}">
          <strong>${escapeHtml(item.title)}</strong>
          ${item.body ? `<p>${escapeHtml(item.body)}</p>` : ""}
          <time>${escapeHtml(fmtWhen(item.created_at))}</time>
        </button>`).join("")
      : `<p class="admin-notification-empty">No notifications yet.</p>`;
    list.querySelectorAll("[data-notification-id]").forEach((button) => {
      button.addEventListener("click", async () => {
        const targetUrl = button.dataset.targetUrl;
        try {
          await api(`/api/notifications/${encodeURIComponent(button.dataset.notificationId)}/read`, {
            method: "POST",
            body: "{}",
            silent: true,
          });
          if (targetUrl) {
            const target = new URL(targetUrl, window.location.origin);
            if (target.origin === window.location.origin) window.location.assign(target.href);
          }
          await refreshAdminNotifications();
        } catch (error) {
          $("#admin-notification-status").textContent = `Could not open notification: ${error.message}`;
        }
      });
    });
  }
  const newItems = adminNotificationSeen
    ? items.filter((item) => !adminNotificationSeen.has(item.id) && !item.read_at)
    : items.filter((item) => !item.read_at);
  queueAdminNotificationToasts(newItems);
  adminNotificationSeen = new Set(items.map((item) => item.id));
}

function startAdminNotificationPolling() {
  if (adminNotificationTimer) return;
  const poll = () => refreshAdminNotifications().catch((error) => {
    const status = $("#admin-notification-status");
    if (status) status.textContent = "Connection interrupted · retrying automatically";
    console.warn("Admin notification refresh failed:", error.message);
  });
  poll();
  adminNotificationTimer = window.setInterval(poll, 10_000);
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") poll();
  });
}

$("#admin-notification-toggle")?.addEventListener("click", () => {
  const button = $("#admin-notification-toggle");
  const panel = $("#admin-notification-panel");
  const open = panel.classList.toggle("hidden") === false;
  button.setAttribute("aria-expanded", String(open));
});
$("#admin-notification-read-all")?.addEventListener("click", async () => {
  try {
    await api("/api/notifications/read-all", { method: "POST", body: "{}", silent: true });
    await refreshAdminNotifications();
  } catch (error) {
    $("#admin-notification-status").textContent = `Could not mark notifications read: ${error.message}`;
  }
});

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
      const accountControl = u.status === "pending_verification"
        ? `<div class="user-control"><span>Account</span><strong>Verification pending</strong></div>`
        : `<label class="user-control"><span>Account</span><select data-field="status">
          <option value="active" ${u.status === "active" ? "selected" : ""}>Active</option>
          <option value="disabled" ${u.status === "disabled" ? "selected" : ""}>Deactivated</option>
        </select></label>`;
      return `<div class="user-row" data-id="${escapeHtml(u.id)}">
        <div class="user-ident">
          <div class="row-title">${escapeHtml(u.username)}</div>
          <label class="user-control"><span>Display name</span><input data-field="display_name" maxlength="120" value="${escapeHtml(u.display_name || "")}" aria-label="Display name" /></label>
        </div>
        <label class="user-control"><span>Role</span><select data-field="role">
          ${["operator", "admin", "super_admin"]
            .map((r) => {
              const label = { operator: "Operator", admin: "Admin", super_admin: "Super admin" }[r];
              return `<option value="${r}" ${u.role === r ? "selected" : ""}>${label}</option>`;
            })
            .join("")}
        </select></label>
        ${accountControl}
        <label class="user-control user-password"><span>Reset password</span><input data-field="password" type="password" minlength="8" autocomplete="new-password" placeholder="Leave blank to keep" aria-label="Set a new password" /></label>
        <div class="user-status"><span class="badge ${statusCls}">${u.status === "active" ? "Active" : u.status === "pending_verification" ? "Verification pending" : "Deactivated"}</span>${google}</div>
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
      const statusControl = row.querySelector('[data-field="status"]');
      const status = statusControl ? statusControl.value : null;
      const display_name = row.querySelector('[data-field="display_name"]').value.trim();
      const password = row.querySelector('[data-field="password"]').value;
      try {
        await api(`/api/admin/users/${id}`, {
          method: "PATCH",
          body: JSON.stringify({ role, ...(status ? { status } : {}), display_name, ...(password ? { password } : {}) }),
        });
        await refresh();
      } catch (e) {
        showAdminToast(e.message, "error");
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
        if (result.warning) showAdminToast(result.warning, "error");
        await refresh();
      } catch (e) {
        showAdminToast(e.message, "error");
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
  await renderAuthorizedEmails();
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

async function renderAuthorizedEmails() {
  const root = $("#authorized-email-list");
  if (!root) return;
  root.innerHTML = `<p class="muted">Loading authorized emails…</p>`;
  try {
    const result = await api("/api/admin/authorized-emails");
    const emails = result.emails || [];
    root.innerHTML = emails.length ? emails.map((item) => `
      <article class="authorized-email-row" data-email="${escapeHtml(item.email)}">
        <div><strong>${escapeHtml(item.email)}</strong><span class="badge ${item.status === "approved" ? "on" : item.status === "deactivated" ? "off" : "warn"}">${escapeHtml(item.status)}</span></div>
        <label>Status
          <select data-email-status aria-label="Status for ${escapeHtml(item.email)}">
            ${["pending", "approved", "deactivated"].map((status) => `<option value="${status}" ${status === item.status ? "selected" : ""}>${status}</option>`).join("")}
          </select>
        </label>
        <div class="user-actions">
          <button type="button" class="ghost" data-email-save>Save</button>
          <button type="button" class="danger-btn" data-email-remove>Remove</button>
        </div>
      </article>`).join("") : `<p class="muted">No company emails have been added.</p>`;
    root.querySelectorAll("[data-email-save]").forEach((button) => {
      button.addEventListener("click", async () => {
        const row = button.closest("[data-email]");
        button.disabled = true;
        try {
          await api(`/api/admin/authorized-emails/${encodeURIComponent(row.dataset.email)}`, {
            method: "PATCH",
            body: JSON.stringify({ status: row.querySelector("[data-email-status]").value }),
          });
          showAdminToast("Authorized email updated");
          await renderAuthorizedEmails();
        } catch (error) {
          showAdminToast(error.message, "error");
        } finally {
          button.disabled = false;
        }
      });
    });
    root.querySelectorAll("[data-email-remove]").forEach((button) => {
      button.addEventListener("click", async () => {
        const row = button.closest("[data-email]");
        if (!window.confirm(`Remove ${row.dataset.email} from the company email allowlist?`)) return;
        button.disabled = true;
        try {
          await api(`/api/admin/authorized-emails/${encodeURIComponent(row.dataset.email)}`, { method: "DELETE" });
          await renderAuthorizedEmails();
        } catch (error) {
          showAdminToast(error.message, "error");
          button.disabled = false;
        }
      });
    });
  } catch (error) {
    root.innerHTML = `<p class="form-msg err" role="alert">Could not load email authorization: ${escapeHtml(error.message)}</p>`;
  }
}

$("#authorize-email-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const message = $("#authorized-email-msg");
  const save = $("#authorized-email-save");
  message.className = "form-msg";
  message.textContent = "";
  save.disabled = true;
  save.textContent = "Adding…";
  try {
    await api("/api/admin/authorized-emails", {
      method: "POST",
      body: JSON.stringify({
        email: $("#authorized-email-input").value.trim(),
        status: $("#authorized-email-status").value,
      }),
    });
    form.reset();
    message.textContent = "Company email added.";
    message.classList.add("ok");
    await renderAuthorizedEmails();
  } catch (error) {
    message.textContent = error.message;
    message.classList.add("err");
  } finally {
    save.disabled = false;
    save.textContent = "Add email";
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
  startAdminNotificationPolling();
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
