const $ = (selector) => document.querySelector(selector);
const $$ = (selector) => Array.from(document.querySelectorAll(selector));
const json = (method, body) => ({ method, body: JSON.stringify(body || {}) });
const taskChecklistDrafts = { quick: [], board: [] };

function renderChecklistDraft(kind) {
  const list = $(`#${kind}-task-checklist-list`);
  if (!list) return;
  list.innerHTML = taskChecklistDrafts[kind].map((label, index) => `
    <li><span>${esc(label)}</span><button type="button" class="ghost mini" data-checklist-draft-remove="${index}" aria-label="Remove checklist item" ${taskChecklistDrafts[kind].length < 2 ? "disabled" : ""}>Remove</button></li>
  `).join("");
  list.querySelectorAll("[data-checklist-draft-remove]").forEach((button) => {
    button.addEventListener("click", () => {
      taskChecklistDrafts[kind].splice(Number(button.dataset.checklistDraftRemove), 1);
      renderChecklistDraft(kind);
    });
  });
}

function addChecklistDraftItem(kind) {
  const input = $(`#${kind}-task-checklist-input`);
  const label = input?.value.trim();
  if (!label) {
    input?.focus();
    return false;
  }
  taskChecklistDrafts[kind].push(label);
  input.value = "";
  renderChecklistDraft(kind);
  input.focus();
  return true;
}

let history = [];
let businessesCache = [];
let boardTasks = [];
let activeBoard = null;
let teamMembers = [];
let currentUserId = "";
let currentCanManage = false;
let currentCanManageTasks = false;
let currentUserRole = "";
let currentDepartmentIds = [];
let currentLedDepartmentIds = [];
let timeLogDepartments = [];
let timeLogMembers = [];
let timelogSummaryText = "";
let notificationSeen = null;
const notificationToastQueue = [];
const activeNotificationToastIds = new Set();
let notificationSoundEnabled = false;
let notificationAudioReady = false;
let notificationRefreshPromise = null;
let notificationPollTimer = null;
let notificationPollHandler = null;
let notificationVisibilityHandler = null;
let actionToastTimer = null;
let upcomingEventsCache = [];
let brandWorkloadCache = [];
let pwaRegistration = null;
let deferredInstallPrompt = null;
let pushConfig = null;
let slackUnreadPollInFlight = false;
const apiGetCache = new Map();
const apiGetInFlight = new Map();
const API_GET_CACHE_MS = 15_000;
let apiCacheGeneration = 0;

const SIDEBAR_STATE_KEY = "tsl.sidebar.collapsed";
const SIDEBAR_SECTION_KEY = "tsl.sidebar.sections";
const MAX_LOGO_SIZE = 4 * 1024 * 1024;
const NOTIFICATION_POLL_INTERVAL_MS = 10_000;

function pendingTasksPromptKey() {
  return `tsl.pending-tasks-prompt:${currentUserId}`;
}

function clearPendingTasksPrompt() {
  try {
    if (currentUserId) sessionStorage.removeItem(pendingTasksPromptKey());
  } catch {
    // The prompt will be eligible again after the next page load.
  }
}

async function api(path, opts = {}) {
  const headers = { ...(opts.headers || {}) };
  const isFormData = opts.body instanceof FormData;
  const method = String(opts.method || "GET").toUpperCase();
  const cacheable = method === "GET"
    && !/^\/api\/(auth\/me|notifications|announcements|attendance|time|google|slack|push|health)(?:\/|\?|$)/.test(path);
  if (cacheable) {
    const cached = apiGetCache.get(path);
    if (cached && cached.expiresAt > Date.now()) return cached.data;
    const pending = apiGetInFlight.get(path);
    if (pending) return pending;
  }
  if (!isFormData && !headers["Content-Type"]) {
    headers["Content-Type"] = "application/json";
  }
  headers["ngrok-skip-browser-warning"] = "true";
  const request = (async () => {
    const requestGeneration = apiCacheGeneration;
    const res = await fetch(path, {
      ...opts,
      headers,
      credentials: "same-origin",
    });
    if (res.status === 401) {
      apiCacheGeneration += 1;
      apiGetCache.clear();
      apiGetInFlight.clear();
      clearPendingTasksPrompt();
      stopNotificationPolling();
      window.location.href = "/login";
      throw new Error("Unauthorized");
    }
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || data.message || res.statusText);
    if (["POST", "PUT", "PATCH", "DELETE"].includes(method)) {
      apiCacheGeneration += 1;
      apiGetCache.clear();
      apiGetInFlight.clear();
      showActionToast("Action completed successfully");
    } else if (cacheable && requestGeneration === apiCacheGeneration) {
      apiGetCache.set(path, { data, expiresAt: Date.now() + API_GET_CACHE_MS });
      while (apiGetCache.size > 100) {
        apiGetCache.delete(apiGetCache.keys().next().value);
      }
    }
    return data;
  })();
  if (!cacheable) return request;
  apiGetInFlight.set(path, request);
  try {
    return await request;
  } finally {
    if (apiGetInFlight.get(path) === request) apiGetInFlight.delete(path);
  }
}

function setPushStatus(message, isError = false) {
  const status = $("#push-status");
  if (!status) return;
  status.textContent = message;
  status.dataset.state = isError ? "error" : "info";
}

function urlBase64ToUint8Array(value) {
  const padded = value + "=".repeat((4 - value.length % 4) % 4);
  const decoded = atob(padded.replace(/-/g, "+").replace(/_/g, "/"));
  return Uint8Array.from(decoded, (character) => character.charCodeAt(0));
}

async function setUpPushNotifications() {
  const button = $("#push-toggle");
  if (!button || !pwaRegistration || !pushConfig?.enabled) return;
  button.disabled = true;
  try {
    let subscription = await pwaRegistration.pushManager.getSubscription();
    if (subscription) {
      await api("/api/push/subscriptions", {
        method: "POST",
        body: JSON.stringify(subscription.toJSON()),
      });
      button.textContent = "Disable system notifications";
      setPushStatus("System notifications are enabled for this device.");
    } else {
      if (Notification.permission !== "granted") {
        const permission = await Notification.requestPermission();
        if (permission !== "granted") {
          setPushStatus("Browser permission was not granted; unread items remain in the notification center.", true);
          return;
        }
      }
      subscription = await pwaRegistration.pushManager.subscribe({
        userVisibleOnly: true,
        applicationServerKey: urlBase64ToUint8Array(pushConfig.public_key),
      });
      try {
        await api("/api/push/subscriptions", {
          method: "POST",
          body: JSON.stringify(subscription.toJSON()),
        });
      } catch (error) {
        await subscription.unsubscribe();
        throw error;
      }
      button.textContent = "Disable system notifications";
      setPushStatus("System notifications are enabled for this device.");
    }
  } catch (error) {
    setPushStatus(`Could not enable system notifications: ${error.message}`, true);
  } finally {
    button.disabled = false;
  }
}

async function togglePushNotifications() {
  const button = $("#push-toggle");
  if (!button || !pwaRegistration) return;
  button.disabled = true;
  try {
    const subscription = await pwaRegistration.pushManager.getSubscription();
    if (!subscription) {
      await setUpPushNotifications();
      return;
    }
    await api("/api/push/subscriptions", {
      method: "DELETE",
      body: JSON.stringify({ endpoint: subscription.endpoint }),
    });
    await subscription.unsubscribe();
    button.textContent = "Enable system notifications";
    setPushStatus("System notifications are off. Unread items remain in the notification center.");
  } catch (error) {
    setPushStatus(`Could not update notification settings: ${error.message}`, true);
  } finally {
    button.disabled = false;
  }
}

async function removePushSubscriptionForLogout() {
  if (!pwaRegistration) return;
  const subscription = await pwaRegistration.pushManager.getSubscription();
  if (!subscription) return;
  await api("/api/push/subscriptions", {
    method: "DELETE",
    body: JSON.stringify({ endpoint: subscription.endpoint }),
  });
  await subscription.unsubscribe();
}

async function initializePwa() {
  const installButton = $("#pwa-install");
  const pushButton = $("#push-toggle");
  if (!("serviceWorker" in navigator) || !window.isSecureContext) {
    if (pushButton) {
      pushButton.disabled = true;
      pushButton.textContent = "System notifications unavailable";
    }
    setPushStatus("Install and system notifications require a supported browser and secure HTTPS.");
    return;
  }

  try {
    pwaRegistration = await navigator.serviceWorker.register("/service-worker.js", { scope: "/" });
  } catch (error) {
    if (pushButton) {
      pushButton.disabled = true;
      pushButton.textContent = "System notifications unavailable";
    }
    setPushStatus(`Could not register the app for offline use: ${error.message}`, true);
    return;
  }

  if (!("Notification" in window) || !("PushManager" in window)) {
    if (pushButton) {
      pushButton.disabled = true;
      pushButton.textContent = "System notifications unsupported";
    }
    setPushStatus("This browser does not support background system notifications.");
  } else {
    try {
      pushConfig = await api("/api/push/config");
      if (!pushConfig.enabled) {
        pushButton.disabled = true;
        pushButton.textContent = "System notifications not configured";
        setPushStatus("Ask your administrator to configure Web Push on the server.");
      } else {
        const subscription = await pwaRegistration.pushManager.getSubscription();
        if (subscription) {
          await api("/api/push/subscriptions", {
            method: "POST",
            body: JSON.stringify(subscription.toJSON()),
          });
          pushButton.disabled = false;
          pushButton.textContent = "Disable system notifications";
          setPushStatus("System notifications are enabled for this device.");
        } else {
          pushButton.disabled = false;
          pushButton.textContent = "Enable system notifications";
          setPushStatus("Enable alerts on this device. Unread items are always kept in the notification center.");
        }
      }
    } catch (error) {
      pushButton.disabled = true;
      pushButton.textContent = "System notifications unavailable";
      setPushStatus(`Could not check notification support: ${error.message}`, true);
    }
  }

  if (/iphone|ipad|ipod/i.test(navigator.userAgent) && installButton) {
    installButton.classList.remove("hidden");
    installButton.textContent = "Install instructions";
  }
}

window.addEventListener("beforeinstallprompt", (event) => {
  event.preventDefault();
  deferredInstallPrompt = event;
  $("#pwa-install")?.classList.remove("hidden");
  $("#pwa-install").textContent = "Install app";
});

window.addEventListener("appinstalled", () => {
  deferredInstallPrompt = null;
  $("#pwa-install")?.classList.add("hidden");
  setPushStatus("The app was installed on this device.");
});

function esc(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function formatTimestamp(value) {
  const timestamp = String(value ?? "");
  if (!timestamp) return "Unknown";
  const normalized = /(?:Z|[+-]\d{2}:\d{2})$/.test(timestamp) ? timestamp : `${timestamp}Z`;
  const date = new Date(normalized);
  if (Number.isNaN(date.getTime())) return timestamp;
  return date.toLocaleString();
}

function formatEventDate(value) {
  if (!value) return "Date unavailable";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleString(undefined, {
    weekday: "short",
    month: "short",
    day: "numeric",
    hour: "numeric",
    minute: "2-digit",
  });
}

function brandInitials(name) {
  const parts = String(name || "")
    .trim()
    .split(/\s+/)
    .slice(0, 2);
  return parts.map((part) => part[0] || "").join("").toUpperCase() || "BR";
}

function logoMarkup(brand, cls = "brand-logo") {
  if (brand.logo_url) {
    return `<img class="${cls}" src="${esc(brand.logo_url)}" alt="${esc(brand.name)} logo" loading="lazy" />`;
  }
  return `<span class="${cls} is-fallback" aria-label="${esc(brand.name)} logo fallback">${esc(brandInitials(brand.name))}</span>`;
}

function showActionToast(message, kind = "success") {
  let toast = $("#action-feedback");
  if (!toast) {
    toast = document.createElement("div");
    toast.id = "action-feedback";
    toast.className = "action-feedback";
    toast.setAttribute("role", "status");
    toast.setAttribute("aria-live", "polite");
    document.body.append(toast);
  }
  toast.className = `action-feedback ${kind === "error" ? "is-error" : "is-success"}`;
  toast.textContent = `${kind === "error" ? "!" : "✓"} ${message}`;
  toast.classList.add("is-visible");
  window.clearTimeout(actionToastTimer);
  actionToastTimer = window.setTimeout(() => {
    toast.classList.remove("is-visible");
  }, 3200);
}

window.showActionToast = showActionToast;

function dateTimeLocalNowPlus(hours = 1) {
  const date = new Date(Date.now() + hours * 3600 * 1000);
  date.setSeconds(0, 0);
  const offset = date.getTimezoneOffset();
  const local = new Date(date.getTime() - offset * 60000);
  return local.toISOString().slice(0, 16);
}

function setStatus(message, kind) {
  const el = $("#status");
  if (!el) return;
  el.textContent = message || "";
  el.classList.remove("status-success", "status-error");
  if (!message) return;
  const errorMessage = kind === "error"
    || /\b(could not|error|failed|failure|unauthorized)\b/i.test(String(message).trim());
  el.classList.add(errorMessage ? "status-error" : "status-success");
  el.setAttribute("role", errorMessage ? "alert" : "status");
  el.setAttribute("aria-live", "polite");
}

function setPullMessage(message) {
  const el = $("#google-status");
  if (el) el.textContent = message;
}

function sidebarSectionState() {
  try {
    return JSON.parse(localStorage.getItem(SIDEBAR_SECTION_KEY) || "{}");
  } catch {
    return {};
  }
}

function saveSidebarSectionState(next) {
  localStorage.setItem(SIDEBAR_SECTION_KEY, JSON.stringify(next));
}

function applySidebarSectionState(section, expanded) {
  const content = section.querySelector(".sidebar-section-content");
  const toggle = section.querySelector(".sidebar-section-toggle");
  if (!content || !toggle) return;
  section.classList.toggle("collapsed", !expanded);
  toggle.setAttribute("aria-expanded", String(expanded));
  content.style.maxHeight = expanded ? `${content.scrollHeight + 16}px` : "0px";
}

function initSidebarState() {
  const collapsed = localStorage.getItem(SIDEBAR_STATE_KEY) === "1";
  document.body.classList.toggle("sidebar-collapsed", collapsed);
  $("#sidebar-collapse-toggle")?.setAttribute("aria-expanded", String(!collapsed));

  const savedSections = sidebarSectionState();
  $$("[data-sidebar-section]").forEach((section) => {
    const key = section.dataset.sidebarSection;
    const expanded = savedSections[key] !== false;
    applySidebarSectionState(section, expanded);
    section.querySelector(".sidebar-section-toggle")?.addEventListener("click", () => {
      const next = !section.classList.contains("collapsed");
      applySidebarSectionState(section, !next);
      const current = sidebarSectionState();
      current[key] = !next;
      saveSidebarSectionState(current);
    });
  });

  $("#sidebar-collapse-toggle")?.addEventListener("click", () => {
    const nextCollapsed = !document.body.classList.contains("sidebar-collapsed");
    document.body.classList.toggle("sidebar-collapsed", nextCollapsed);
    localStorage.setItem(SIDEBAR_STATE_KEY, nextCollapsed ? "1" : "0");
    $("#sidebar-collapse-toggle").setAttribute("aria-expanded", String(!nextCollapsed));
  });

  $("#mobile-sidebar-toggle")?.addEventListener("click", () => {
    const nextOpen = !document.body.classList.contains("mobile-sidebar-open");
    document.body.classList.toggle("mobile-sidebar-open", nextOpen);
    $("#mobile-sidebar-toggle").setAttribute("aria-expanded", String(nextOpen));
  });
  $("#mobile-sidebar-scrim")?.addEventListener("click", () => {
    document.body.classList.remove("mobile-sidebar-open");
    $("#mobile-sidebar-toggle")?.setAttribute("aria-expanded", "false");
  });
}

const PAGES = {
  home: "Dashboard", brands: "Brands", work: "Open Work", timelog: "Time Logs", attendance: "Office Timer", calendar: "Calendar",
  ai: "AI Assistant", chat: "Team Chat", approvals: "Approvals", integrations: "Settings",
  profile: "Profile Settings", workspace: "Tasks", notifications: "Notifications", announcements: "Announcements", reports: "Reports", deptmgmt: "Department Management",
  "brand-manual": "Brand Manual", requests: "Task Requests",
  "publishing-plan": "Publishing Plan",
};

function formatDuration(totalSeconds) {
  const seconds = Math.max(0, Math.floor(totalSeconds || 0));
  const h = Math.floor(seconds / 3600);
  const m = Math.floor((seconds % 3600) / 60);
  const s = seconds % 60;
  if (h) return `${h}h ${String(m).padStart(2, "0")}m`;
  if (m) return `${m}m ${String(s).padStart(2, "0")}s`;
  return `${s}s`;
}

function parseUtc(value) {
  return new Date(/(?:Z|[+-]\d{2}:\d{2})$/.test(value) ? value : `${value}Z`);
}

function taskTimerMarkup(task) {
  const tracked = Number(task.tracked_seconds || 0);
  if (!task.timer_started_at && !tracked) return "";
  const running = Boolean(task.timer_started_at);
  return `<span class="task-timer${running ? " running" : ""}" data-tracked="${tracked}"${running ? ` data-timer-start="${esc(task.timer_started_at)}"` : ""}>⏱ ${esc(formatDuration(tracked))}</span>`;
}

function tickTaskTimers() {
  $$(".task-timer[data-timer-start]").forEach((el) => {
    const started = parseUtc(el.dataset.timerStart).getTime();
    if (Number.isNaN(started)) return;
    const live = (Date.now() - started) / 1000;
    el.textContent = `⏱ ${formatDuration(Number(el.dataset.tracked || 0) + live)}`;
  });
}

setInterval(tickTaskTimers, 1000);

function currentRoute() {
  const hash = (location.hash || "#home").replace(/^#/, "");
  const internationalDaysRoute = hash.match(/^calendar\/international-days(?:\/([^/]+))?$/);
  if (internationalDaysRoute) {
    return { view: "calendar", tab: "international-days", eventId: internationalDaysRoute[1] || "" };
  }
  if (hash.startsWith("brand/")) return { view: "brand", businessId: hash.slice(6) };
  if (hash.startsWith("tasks/")) return { view: "workspace", scope: hash.slice(6), nav: hash };
  if (hash.startsWith("dept/")) return { view: "workspace", scope: "dept", departmentId: hash.slice(5), nav: hash };
  if (PAGES[hash]) return { view: hash };
  return { view: "home" };
}

function routeAllowedForRole(route) {
  if (!currentUserRole || currentUserRole === "super_admin") return true;
  if (currentUserRole === "admin") return !["deptmgmt", "integrations"].includes(route.view);
  if (route.view === "workspace") return true;
  if (route.view === "brand") {
    return businessesCache.some((business) => business.id === route.businessId);
  }
  return ["home", "brands", "work", "timelog", "attendance", "calendar", "notifications", "announcements", "profile", "publishing-plan", "brand-manual", "requests", "ai", "chat"].includes(route.view);
}

function setRoute(route, { replace = false } = {}) {
  const target = `#${route}`;
  if (replace) {
    history.replaceState({}, "", target);
  } else if (location.hash !== target) {
    location.hash = route;
  }
}

function applyRouteView(route) {
  Object.keys(PAGES).forEach((view) => {
    $(`#${view}-view`)?.classList.toggle("hidden", route.view !== view);
  });
  $("#board-modal")?.classList.toggle("hidden", route.view !== "brand");
  const navView = route.nav || (route.view === "brand" ? "brands" : route.view);
  $$("[data-route]").forEach((link) => link.classList.toggle("active", link.dataset.route === navView));
  const title = $("#page-title");
  if (title) title.textContent = route.view === "brand" ? (activeBoard?.name || "Brand") : PAGES[route.view];
  const crumb = $("#breadcrumb-current");
  if (crumb) crumb.textContent = route.view === "home" ? "Dashboard" : (title?.textContent || "");
  $("#home-welcome")?.classList.toggle("hidden", route.view !== "home");
  $("#notification-panel")?.classList.add("hidden");
  $("#notification-toggle")?.setAttribute("aria-expanded", "false");
  document.body.classList.remove("mobile-sidebar-open");
  window.scrollTo(0, 0);
}

function renderWorkSummary(brief) {
  const summary = brief?.summary || {};
  const target = $("#work-summary");
  if (!target) return;
  target.innerHTML = `
    <div class="summary-item"><strong>${summary.pending_tasks || 0}</strong><span>Pending</span></div>
    <div class="summary-item"><strong>${summary.in_progress_tasks || 0}</strong><span>In progress</span></div>
    <div class="summary-item is-alert"><strong>${summary.overdue || 0}</strong><span>Overdue</span></div>
    <div class="summary-item"><strong>${summary.completed_tasks || 0}</strong><span>Completed</span></div>
  `;
}

function mdInline(raw) {
  const codes = [];
  let t = esc(raw).replace(/`([^`\n]+)`/g, (_, c) => `\u0000${codes.push(c) - 1}\u0000`);
  t = t
    .replace(/\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>')
    .replace(/\*\*\*([^*\n]+)\*\*\*/g, "<strong><em>$1</em></strong>")
    .replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>")
    .replace(/__([^_\n]+)__/g, "<strong>$1</strong>")
    .replace(/(^|[^*\w])\*([^*\s][^*\n]*?)\*(?!\*)/g, "$1<em>$2</em>")
    .replace(/(^|[^_\w])_([^_\s][^_\n]*?)_(?![_\w])/g, "$1<em>$2</em>")
    .replace(/~~([^~\n]+)~~/g, "<del>$1</del>");
  return t.replace(/\u0000(\d+)\u0000/g, (_, i) => `<code>${codes[Number(i)]}</code>`);
}

function renderMarkdown(text) {
  const lines = String(text ?? "").replace(/\r\n?/g, "\n").split("\n");
  const out = [];
  const listStack = [];
  const closeLists = (to = 0) => {
    while (listStack.length > to) out.push(`</${listStack.pop().tag}>`);
  };
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (/^\s*```/.test(line)) {
      closeLists();
      const code = [];
      i += 1;
      while (i < lines.length && !/^\s*```/.test(lines[i])) code.push(lines[i++]);
      i += 1;
      out.push(`<pre><code>${esc(code.join("\n"))}</code></pre>`);
      continue;
    }
    if (/^\s*\|.*\|\s*$/.test(line) && /^\s*\|[\s:|-]+\|\s*$/.test(lines[i + 1] || "")) {
      closeLists();
      const cells = (row) => row.trim().replace(/^\||\|$/g, "").split("|").map((c) => c.trim());
      const head = cells(line);
      i += 2;
      const rows = [];
      while (i < lines.length && /^\s*\|.*\|\s*$/.test(lines[i])) rows.push(cells(lines[i++]));
      out.push(`<table class="md-table"><thead><tr>${head.map((c) => `<th>${mdInline(c)}</th>`).join("")}</tr></thead><tbody>${rows.map((r) => `<tr>${r.map((c) => `<td>${mdInline(c)}</td>`).join("")}</tr>`).join("")}</tbody></table>`);
      continue;
    }
    const heading = line.match(/^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$/);
    const rule = /^\s{0,3}([-*_])(\s*\1){2,}\s*$/.test(line);
    const item = line.match(/^(\s*)([-*+]|\d+[.)])\s+(.*)$/);
    const quote = line.match(/^\s*>\s?(.*)$/);
    if (heading) {
      closeLists();
      const level = Math.min(heading[1].length + 1, 6);
      out.push(`<h${level} class="md-h">${mdInline(heading[2])}</h${level}>`);
    } else if (rule) {
      closeLists();
      out.push("<hr />");
    } else if (item) {
      const depth = Math.floor(item[1].replace(/\t/g, "  ").length / 2);
      const tag = /\d/.test(item[2]) ? "ol" : "ul";
      while (listStack.length > depth + 1) out.push(`</${listStack.pop().tag}>`);
      if (listStack.length === depth + 1 && listStack[depth].tag !== tag) out.push(`</${listStack.pop().tag}>`);
      while (listStack.length < depth + 1) {
        out.push(`<${tag}>`);
        listStack.push({ tag });
      }
      out.push(`<li>${mdInline(item[3])}</li>`);
    } else if (quote) {
      closeLists();
      out.push(`<blockquote>${mdInline(quote[1])}</blockquote>`);
    } else if (!line.trim()) {
      closeLists();
    } else {
      closeLists();
      out.push(`<p>${mdInline(line)}</p>`);
    }
    i += 1;
  }
  closeLists();
  return out.join("");
}

function addBubble(role, text, tools) {
  const chatEl = $("#chat");
  if (!chatEl) return;
  const div = document.createElement("div");
  div.className = `bubble ${role}`;
  if (role === "assistant") div.classList.add("md");
  div.innerHTML = role === "assistant" ? renderMarkdown(text) : esc(text);
  if (tools?.length) {
    const t = document.createElement("div");
    t.className = "tools";
    t.textContent = "Tools: " + tools.map((x) => x.tool).join(", ");
    div.appendChild(t);
  }
  chatEl.appendChild(div);
  chatEl.scrollTop = chatEl.scrollHeight;
}

async function refreshBrief() {
  const brief = await api("/api/brief");
  brandWorkloadCache = brief.brand_workload || [];
  const s = brief.summary;
  const stats = $("#brief-stats");
  if (stats) {
    stats.innerHTML = [
      ["open", s.open_tasks, ""],
      ["overdue", s.overdue, "hot"],
      ["due today", s.due_today, "warn"],
      ["follow-ups", s.followups_due, "warn"],
      ["waiting", s.waiting_on, ""],
      ["decisions", s.decisions, ""],
      ["approvals", s.pending_approvals, ""],
    ]
      .map(([label, n, cls]) => `<div class="stat ${cls}"><b>${n}</b><span>${label}</span></div>`)
      .join("");
  }
  renderWorkSummary(brief);
  renderBrandSurface();
}

function buildSidebarBusinessRows() {
  const target = $("#biz-list");
  if (!target) return;
  target.innerHTML = businessesCache.length
    ? businessesCache
        .map(
          (business) => `
      <li>
        <button class="biz-open" type="button" data-id="${esc(business.id)}">
          <span class="biz-logo">${logoMarkup(business, "brand-logo-sm")}</span>
          <span class="biz-copy">
            <strong>${esc(business.name)}</strong>
            <span class="slug">${esc(business.status)} · ${esc(business.slug)}</span>
          </span>
        </button>
      </li>`
        )
        .join("")
    : `<li><p class="muted">No brands yet.</p></li>`;
  target.querySelectorAll(".biz-open").forEach((button) => {
    button.addEventListener("click", () => setRoute(`brand/${button.dataset.id}`));
  });
}

function pendingCount(businessId) {
  return (boardTasks || []).filter(
    (task) => task.business_id === businessId && !["done", "cancelled"].includes(task.status)
  ).length;
}

function pendingTaskCounts() {
  const counts = new Map();
  (boardTasks || []).forEach((task) => {
    if (!task.business_id || ["done", "cancelled"].includes(task.status)) return;
    counts.set(task.business_id, (counts.get(task.business_id) || 0) + 1);
  });
  return counts;
}

function pendingBadge(businessId) {
  const n = pendingCount(businessId);
  return n ? `<span class="pending-badge">${n} open</span>` : "";
}

function renderPendingBrandTiles(list, target, counts, workloadByBrand) {
  if (!target) return;
  target.innerHTML = list
    .map((business) => {
      const workload = workloadByBrand.get(business.id);
      const open = counts.get(business.id) || 0;
      const pending = workload ? workload.pending_tasks || 0 : 0;
      return `
        <article class="brand-tile pending-brand-tile" data-brand-card="${esc(business.id)}">
          <button type="button" class="brand-open-card" data-brand-id="${esc(business.id)}">
            <span class="brand-cover">${logoMarkup({ ...business, logo_url: business.logo_url || workload?.logo_url }, "brand-logo-lg")}</span>
            <span class="pending-brand-copy">
              <span class="brand-title">${esc(business.name)}</span>
              <span class="pending-brand-metrics">
                ${workload
                  ? (pending ? `<span class="pending-badge">${pending} pending</span>` : "")
                  : `<span class="pending-badge">${open} open</span>`}
                ${workload?.in_progress_tasks ? `<span class="workload-badge in-progress">${workload.in_progress_tasks} in progress</span>` : ""}
                ${workload?.overdue_tasks ? `<span class="workload-badge overdue">${workload.overdue_tasks} overdue</span>` : ""}
                ${workload?.completed_tasks ? `<span class="workload-badge completed">${workload.completed_tasks} completed</span>` : ""}
              </span>
            </span>
          </button>
        </article>`;
    })
    .join("");
}

function renderBrandTiles(list, target) {
  if (!target) return;
  if (!list.length) {
    target.innerHTML = `<p class="muted">No brands to show here yet.</p>`;
    return;
  }
  target.innerHTML = list
    .map(
      (business) => `
      <article class="brand-tile" data-brand-card="${esc(business.id)}">
        <button type="button" class="brand-open-card" data-brand-id="${esc(business.id)}">
          <span class="brand-cover">${logoMarkup(business, "brand-logo-lg")}</span>
          <span class="brand-title">${esc(business.name)}${pendingBadge(business.id)}</span>
        </button>
      </article>`
    )
    .join("");
}

function attachBrandTileEvents(scope = document) {
  scope.querySelectorAll("[data-brand-id]").forEach((button) => {
    button.addEventListener("click", () => setRoute(`brand/${button.dataset.brandId}`));
  });
  scope.querySelectorAll("[data-star-id]").forEach((button) => {
    button.addEventListener("click", async (event) => {
      event.stopPropagation();
      const businessId = button.dataset.starId;
      const current = businessesCache.find((item) => item.id === businessId);
      if (!current) return;
      button.disabled = true;
      try {
        await api(`/api/businesses/${encodeURIComponent(businessId)}/star`, {
          method: "PUT",
          body: JSON.stringify({ starred: !current.is_starred }),
        });
        current.is_starred = !current.is_starred;
        renderBrandSurface();
      } catch (error) {
        setStatus(`Could not update star: ${error.message}`);
      } finally {
        button.disabled = false;
      }
    });
  });
}

function renderBrandSurface() {
  const pendingCounts = pendingTaskCounts();
  const workloadByBrand = new Map(brandWorkloadCache.map((workload) => [workload.id, workload]));
  const query = ($("#brand-search")?.value || "").trim().toLowerCase();
  const filtered = businessesCache.filter((business) => {
    if (!query) return true;
    return (
      business.name.toLowerCase().includes(query)
      || String(business.slug || "").toLowerCase().includes(query)
    );
  });
  const pendingBrands = businessesCache
    .filter((business) => {
      const workload = workloadByBrand.get(business.id);
      return workload
        ? (workload.pending_tasks || 0) + (workload.in_progress_tasks || 0) > 0
        : pendingCount(business.id) > 0;
    })
    .sort((x, y) => {
      const xWorkload = workloadByBrand.get(x.id);
      const yWorkload = workloadByBrand.get(y.id);
      return (
        (yWorkload?.overdue_tasks || 0) - (xWorkload?.overdue_tasks || 0)
        || ((yWorkload?.pending_tasks || 0) + (yWorkload?.in_progress_tasks || 0))
          - ((xWorkload?.pending_tasks || 0) + (xWorkload?.in_progress_tasks || 0))
        || x.name.localeCompare(y.name, undefined, { sensitivity: "base" })
      );
    });
  const recent = businessesCache
    .filter((business) => business.last_visited_at)
    .sort((a, b) => String(b.last_visited_at || "").localeCompare(String(a.last_visited_at || "")))
    .slice(0, 8);

  renderPendingBrandTiles(pendingBrands, $("#pending-brands"), pendingCounts, workloadByBrand);
  const pendingSection = $("#pending-section");
  if (pendingSection) pendingSection.hidden = !pendingBrands.length;
  const pendingTotal = $("#pending-total");
  if (pendingTotal) {
    const taskTotal = pendingBrands.reduce((total, business) => {
      const workload = workloadByBrand.get(business.id);
      return total + (
        workload
          ? (workload.pending_tasks || 0) + (workload.in_progress_tasks || 0)
          : pendingCounts.get(business.id) || 0
      );
    }, 0);
    pendingTotal.textContent = `${taskTotal} open ${taskTotal === 1 ? "task" : "tasks"}`;
  }
  renderBrandTiles(recent, $("#recent-brands"));

  const allTarget = $("#all-brands");
  if (allTarget) {
    allTarget.innerHTML = filtered.length
      ? filtered
          .map(
            (business) => `
        <article class="brand-tile" data-brand-card="${esc(business.id)}">
          <button type="button" class="brand-open-card" data-brand-id="${esc(business.id)}">
            <span class="brand-cover">${logoMarkup(business, "brand-logo-lg")}</span>
            <span class="brand-title">${esc(business.name)}${pendingBadge(business.id)}</span>
          </button>
        </article>`
          )
          .join("")
      : `<p class="muted">No matching brands found.</p>`;
    if (currentCanManage) {
      allTarget.insertAdjacentHTML(
        "beforeend",
        `<article class="brand-tile add-brand-tile"><button id="add-brand-card" type="button">＋ Add brand</button></article>`
      );
    }
  }

  attachBrandTileEvents(document);
  $("#add-brand-card")?.addEventListener("click", () => openAddBrandModal());
  buildSidebarBusinessRows();
}

async function refreshBusinesses() {
  const list = await api("/api/businesses");
  businessesCache = list;
  renderBrandSurface();
  populateBrandSelects();
  return list;
}

function renderTaskCard(task) {
  const status = String(task.status || "").toLowerCase();
  const statusLabel = status.replace(/[_-]/g, " ");
  const due = task.deadline ? String(task.deadline).slice(0, 10) : "";
  const overdue = due && due < new Date().toISOString().slice(0, 10);
  const owner = task.owner_username || task.owner || "";
  return `<article class="card task-card ${esc(status)}${overdue ? " is-overdue" : ""}" data-task-id="${esc(task.id)}">
      <div class="task-card-top">
        <span class="task-brand">${esc(task.business_name)}</span>
      </div>
      <div class="title">${esc(task.title)}</div>
      <div class="meta">
        <span class="task-status ${esc(status)}">${esc(statusLabel)}</span>
        ${due ? `<span class="task-due${overdue ? " overdue" : ""}">${overdue ? "Overdue · " : "Due "}${esc(due)}</span>` : ""}
        ${owner ? `<span class="task-owner">@${esc(owner)}</span>` : ""}
      </div>
      <button type="button" class="task-done-btn" data-mark-done="${esc(task.id)}">✓ Mark done</button>
    </article>`;
}

async function setTaskStatus(taskId, status) {
  await api(`/api/tasks/${encodeURIComponent(taskId)}`, {
    method: "PATCH",
    body: JSON.stringify({ status }),
  });
  const jobs = [refreshTasks(), refreshBrief()];
  if (activeBoard) jobs.push(loadBoard(activeBoard));
  await Promise.all(jobs);
}

document.addEventListener("click", async (event) => {
  const button = event.target.closest("[data-mark-done]");
  if (!button) return;
  event.preventDefault();
  button.disabled = true;
  try {
    await setTaskStatus(button.dataset.markDone, "done");
  } catch (error) {
    button.disabled = false;
    setStatus(`Could not update task: ${error.message}`);
  }
});

document.addEventListener("change", async (event) => {
  const select = event.target.closest("[data-task-status]");
  if (!select) return;
  select.disabled = true;
  try {
    await setTaskStatus(select.dataset.taskStatus, select.value);
  } catch (error) {
    select.disabled = false;
    const el = $("#board-status");
    if (el) el.textContent = `Could not update status: ${error.message}`;
  }
});

function renderOpenWork(tasks) {
  const sidebar = $("#task-board");
  const list = $("#work-list");
  const count = $("#open-work-count");
  if (count) count.textContent = String(tasks.length);
  if (sidebar) {
    sidebar.innerHTML = tasks.length
      ? tasks.slice(0, 14).map(renderTaskCard).join("")
      : `<p class="muted">No open work.</p>`;
  }
  if (list) {
    list.innerHTML = tasks.length
      ? tasks.map(renderTaskCard).join("")
      : `<p class="muted">No in-progress or pending items right now.</p>`;
  }
}

async function refreshTasks() {
  const tasks = await api("/api/tasks?open_only=true");
  boardTasks = tasks;
  renderOpenWork(tasks);
  renderBrandSurface();
  if (activeBoard && currentRoute().view === "brand") {
    const fresh = businessesCache.find((item) => item.id === activeBoard.id);
    if (fresh) {
      activeBoard = fresh;
      await loadBoard(fresh);
      await renderBrandEvents(fresh.id);
    }
  }
}

function renderUpcomingEvents(events) {
  const target = $("#upcoming-events-list");
  if (!target) return;
  target.innerHTML = events.length
    ? events
        .map(
          (event) => `
      <article class="event-card">
        <span class="event-date">${esc(formatEventDate(event.starts_at))}${event.ends_at ? ` – ${esc(formatEventDate(event.ends_at))}` : ""}</span>
        <h3>${esc(event.title)}</h3>
        <p>${esc((event.business_names || [event.business_name]).join(", "))}</p>
        <p class="muted">${esc((event.event_type || "event").replace(/_/g, " "))}</p>
        ${currentCanManageTasks ? `<div class="drawer-actions"><button type="button" class="ghost" data-event-edit="${esc(event.id)}">Edit</button>${currentUserRole === "super_admin" ? `<button type="button" class="ghost" data-event-delete="${esc(event.id)}">Delete</button>` : ""}</div>` : ""}
      </article>`
        )
        .join("")
    : `<p class="muted">No upcoming events yet. Schedule one to get started.</p>`;
  target.querySelectorAll("[data-event-edit]").forEach((button) => button.addEventListener("click", async () => {
    try {
      openEventModal("", await api(`/api/events/${encodeURIComponent(button.dataset.eventEdit)}`));
    } catch (error) {
      setStatus(`Could not load event: ${error.message}`);
    }
  }));
  target.querySelectorAll("[data-event-delete]").forEach((button) => button.addEventListener("click", async () => {
    if (!window.confirm("Delete this event? This cannot be undone.")) return;
    button.disabled = true;
    try {
      await api(`/api/events/${encodeURIComponent(button.dataset.eventDelete)}`, { method: "DELETE" });
      setStatus("Event deleted");
      await refreshEvents();
      refreshNotifications().catch((error) => console.warn("Could not refresh event notifications:", error.message));
    } catch (error) {
      button.disabled = false;
      setStatus(`Could not delete event: ${error.message}`);
    }
  }));
}

async function renderBrandEvents(businessId) {
  const target = $("#brand-events-list");
  if (!target) return;
  const scoped = upcomingEventsCache.filter((item) => (item.business_ids || [item.business_id]).includes(businessId)).slice(0, 8);
  if (!scoped.length) {
    target.innerHTML = `<p class="muted">No upcoming events for this brand.</p>`;
    return;
  }
  target.innerHTML = scoped
    .map(
      (event) => `
      <article class="event-card">
        <span class="event-date">${esc(formatEventDate(event.starts_at))}${event.ends_at ? ` – ${esc(formatEventDate(event.ends_at))}` : ""}</span>
        <h3>${esc(event.title)}</h3>
        ${event.notes ? `<p>${esc(event.notes)}</p>` : ""}
      </article>`
    )
    .join("");
}

async function refreshEvents() {
  const result = await api("/api/events?limit=60");
  upcomingEventsCache = result || [];
  renderUpcomingEvents(upcomingEventsCache);
  if (activeBoard) {
    await renderBrandEvents(activeBoard.id);
  }
}

async function openEventDetails(eventId) {
  const event = await api(`/api/events/${encodeURIComponent(eventId)}`);
  $("#event-details-title").textContent = event.title;
  const range = event.ends_at
    ? `${formatEventDate(event.starts_at)} – ${formatEventDate(event.ends_at)}`
    : formatEventDate(event.starts_at);
  $("#event-details-date").textContent = range;
  $("#event-details-brands").textContent = (event.business_names || [event.business_name]).join(", ");
  $("#event-details-type").textContent = (event.event_type || "event").replace(/_/g, " ");
  $("#event-details-notes").textContent = event.notes || "";
  $("#event-details-modal").classList.remove("hidden");
}

function closeNotificationPanel() {
  $("#notification-panel")?.classList.add("hidden");
  $("#notification-toggle")?.setAttribute("aria-expanded", "false");
}

async function openNotificationTarget(targetUrl) {
  const url = String(targetUrl || "");
  const taskId = url.match(/[?&]task=([^&]+)/)?.[1];
  const eventId = url.match(/[?&]event=([^&]+)/)?.[1];
  const announcementId = url.match(/[?&]announcement=([^&]+)/)?.[1];
  closeNotificationPanel();
  if (taskId) {
    await window.TSLWorkspace.openTask(decodeURIComponent(taskId));
  } else if (eventId) {
    await openEventDetails(decodeURIComponent(eventId));
  } else if (announcementId) {
    await window.TSLWorkspace.openAnnouncement(decodeURIComponent(announcementId));
  } else if (url.endsWith("#chat")) {
    setRoute("chat");
  }
}

window.openNotificationTarget = openNotificationTarget;

async function refreshActivity() {
  const rows = await api("/api/activity");
  const target = $("#recent-activity");
  if (!target) return;
  target.innerHTML = rows.length
    ? rows
        .map(
          (row) => `
      <article class="activity-item">
        <div class="activity-logo">${logoMarkup({ name: row.business_name, logo_url: row.business_logo_url }, "brand-logo-xs")}</div>
        <div>
          <p><strong>${esc(row.business_name)}</strong> · ${esc(row.title)}</p>
          <p class="muted">${esc(row.status)} · ${esc(formatTimestamp(row.updated_at))}</p>
        </div>
      </article>`
        )
        .join("")
    : `<p class="muted">No recent activity yet.</p>`;
}

function boardStatus(status) {
  if (status === "in_progress" || status === "delegated") return "in_progress";
  if (status === "waiting_on" || status === "blocked") return "waiting_on";
  if (status === "done" || status === "cancelled") return "done";
  return "open";
}

function renderBoardTask(task) {
  const commentsId = `task-comments-${task.id}`;
  const canCheckChecklist = currentCanManage
    || currentCanManageTasks
    || (task.assignee_ids || []).includes(currentUserId);
  return `<article class="board-task" draggable="true" data-task-id="${esc(task.id)}">
    <h4>${esc(task.title)}</h4>
    <div class="board-task-meta">
      ${task.owner && task.owner !== "me" ? `<span>${esc(task.owner)}</span>` : ""}
      ${task.deadline ? `<span>Due ${esc(task.deadline.slice(0, 10))}</span>` : ""}
      ${taskTimerMarkup(task)}
    </div>
    ${task.checklist?.length ? `<ul class="board-task-checklist">${task.checklist.map((item, index) => `
      <li><label><input type="checkbox" data-board-check="${index}" ${item.done || item.checked ? "checked" : ""} ${canCheckChecklist ? "" : "disabled"} />
        <span>${esc(item.text || item.label)}</span></label></li>`).join("")}</ul>` : ""}
    ${task.notes ? `<p class="muted">${esc(task.notes)}</p>` : ""}
    <label class="task-status-control">Status
      <select data-task-status="${esc(task.id)}" aria-label="Change status">
        ${[["open", "To Do"], ["in_progress", "In Progress"], ["waiting_on", "Review"], ["done", "Completed"]]
          .map(([value, label]) => `<option value="${value}"${boardStatus(task.status) === value ? " selected" : ""}>${label}</option>`).join("")}
      </select>
    </label>
    <button class="task-comments-toggle" type="button" data-comments-toggle="${esc(task.id)}">Comments & mentions</button>
    <section id="${commentsId}" class="task-comments" data-comments-task="${esc(task.id)}">
      <div class="task-comments-list"><span class="muted">Loading comments…</span></div>
      <form class="task-comment-form" data-comment-form="${esc(task.id)}">
        <textarea aria-label="Add a comment, use @username to mention someone" placeholder="Add a comment… Use @username to mention a teammate" maxlength="2000" required></textarea>
        <div class="mention-suggestions" aria-live="polite"></div>
        <button type="submit">Comment</button>
      </form>
    </section>
  </article>`;
}

function taskColumn(title, value) {
  const items = boardTasks.filter((task) => task.business_id === activeBoard.id && boardStatus(task.status) === value);
  return `<section class="board-column" data-drop-status="${value}">
    <h3><span class="column-title">${title}</span><span class="column-count">${items.length}</span></h3>
    ${items.length ? items.map(renderBoardTask).join("") : `<p class="column-empty">Drop cards here</p>`}
  </section>`;
}

async function refreshTeamMembers() {
  teamMembers = await api("/api/team/members");
  const select = $("#board-task-owner");
  if (select) {
    select.innerHTML = `<option value="me">Unassigned / me</option>` + teamMembers
      .map((member) => `<option value="${esc(member.username)}">${esc(member.display_name)} (@${esc(member.username)})</option>`)
      .join("");
  }
  for (const selectId of ["#board-task-approver-user", "#quick-task-approver-user"]) {
    const approverSelect = $(selectId);
    if (approverSelect) {
      approverSelect.innerHTML = `<option value="">Select approver</option>` + teamMembers
        .map((member) => `<option value="${esc(member.id)}">${esc(member.display_name)} (@${esc(member.username)})</option>`)
        .join("");
    }
  }
  for (const checkboxId of ["#board-task-requires-approval", "#quick-task-requires-approval"]) {
    const checkbox = $(checkboxId);
    if (!checkbox || checkbox.dataset.bound) continue;
    checkbox.dataset.bound = "1";
    checkbox.addEventListener("change", () => {
      const select = $(`${checkboxId.replace("-requires-approval", "-approver-user")}`);
      if (select) {
        select.disabled = !checkbox.checked;
        if (!checkbox.checked) select.value = "";
      }
    });
  }
}

async function loadTaskComments(taskId) {
  const comments = await api(`/api/tasks/${encodeURIComponent(taskId)}/comments`);
  const container = $(`[data-comments-task="${CSS.escape(taskId)}"] .task-comments-list`);
  if (!container) return;
  container.innerHTML = comments.length
    ? comments.map((comment) => {
        const canEdit = String(comment.author_user_id) === String(currentUserId) || currentCanManageTasks;
        return `<article class="task-comment" data-comment-id="${esc(comment.id)}">
          <strong>${esc(comment.author_display_name || comment.author_username)}</strong>
          <time>${esc(formatTimestamp(comment.created_at))}</time>
          ${comment.edited_at ? `<span class="comment-edited">(edited ${esc(formatTimestamp(comment.edited_at))})</span>` : ""}
          ${canEdit ? `<button type="button" class="ghost mini task-comment-edit" data-comment-edit>Edit</button>` : ""}
          <p class="task-comment-content">${esc(comment.content)}</p>
          ${canEdit ? `<form class="task-comment-edit-form hidden" data-comment-edit-form>
            <textarea rows="3" maxlength="2000" required>${esc(comment.content)}</textarea>
            <div class="task-comment-edit-actions">
              <button type="submit" class="ghost mini">Save</button>
              <button type="button" class="ghost mini" data-comment-edit-cancel>Cancel</button>
            </div>
          </form>` : ""}
        </article>`;
      }).join("")
    : `<p class="muted task-comment">No comments yet.</p>`;
  container.querySelectorAll("[data-comment-edit]").forEach((button) => {
    button.addEventListener("click", () => {
      const article = button.closest(".task-comment");
      article.querySelector(".task-comment-content").classList.add("hidden");
      article.querySelector("[data-comment-edit-form]").classList.remove("hidden");
      article.querySelector("[data-comment-edit]").classList.add("hidden");
      article.querySelector("textarea").focus();
    });
  });
  container.querySelectorAll("[data-comment-edit-cancel]").forEach((button) => {
    button.addEventListener("click", () => loadTaskComments(taskId));
  });
  container.querySelectorAll("[data-comment-edit-form]").forEach((form) => {
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const article = form.closest(".task-comment");
      const content = form.querySelector("textarea").value.trim();
      if (!content) return;
      const save = form.querySelector("button[type=submit]");
      save.disabled = true;
      try {
        await api(`/api/tasks/${encodeURIComponent(taskId)}/comments/${encodeURIComponent(article.dataset.commentId)}`, {
          method: "PUT",
          body: JSON.stringify({ content }),
        });
        await loadTaskComments(taskId);
        await refreshNotifications();
      } catch (error) {
        save.disabled = false;
        $("#board-status").textContent = `Could not save comment: ${error.message}`;
      }
    });
  });
}

function bindBoardInteractions() {
  const columns = $("#board-columns");
  if (!columns) return;
  columns.querySelectorAll(".board-task").forEach((card) => {
    card.addEventListener("dragstart", (event) => {
      card.classList.add("dragging");
      event.dataTransfer.setData("text/plain", card.dataset.taskId);
      event.dataTransfer.effectAllowed = "move";
    });
    card.addEventListener("dragend", () => card.classList.remove("dragging"));
  });
  columns.querySelectorAll(".board-column").forEach((column) => {
    column.addEventListener("dragover", (event) => {
      event.preventDefault();
      event.dataTransfer.dropEffect = "move";
    });
    columns.querySelectorAll("[data-board-check]").forEach((box) => {
      box.addEventListener("change", async () => {
        const task = boardTasks.find((item) => item.id === box.closest("[data-task-id]")?.dataset.taskId);
        if (!task) return;
        const checklist = (task.checklist || []).map((item, index) => ({
          text: item.text || item.label,
          done: index === Number(box.dataset.boardCheck) ? box.checked : Boolean(item.done || item.checked),
        }));
        box.disabled = true;
        try {
          await api(`/api/tasks/${encodeURIComponent(task.id)}`, {
            method: "PATCH",
            body: JSON.stringify({ checklist }),
          });
          await Promise.all([loadBoard(activeBoard), refreshTasks(), refreshBrief()]);
        } catch (error) {
          box.checked = !box.checked;
          $("#board-status").textContent = `Could not update checklist: ${error.message}`;
          box.disabled = false;
        }
      });
    });
    column.addEventListener("drop", async (event) => {
      event.preventDefault();
      const taskId = event.dataTransfer.getData("text/plain");
      const task = boardTasks.find((item) => item.id === taskId);
      const nextStatus = column.dataset.dropStatus;
      if (!task || boardStatus(task.status) === nextStatus) return;
      try {
        await api(`/api/tasks/${encodeURIComponent(taskId)}`, {
          method: "PATCH",
          body: JSON.stringify({ status: nextStatus }),
        });
        await Promise.all([loadBoard(activeBoard), refreshTasks(), refreshBrief()]);
      } catch (error) {
        $("#board-status").textContent = `Could not move card: ${error.message}`;
      }
    });
  });
  columns.querySelectorAll("[data-comments-toggle]").forEach((button) => {
    button.addEventListener("click", async () => {
      const section = $(`[data-comments-task="${CSS.escape(button.dataset.commentsToggle)}"]`);
      section.classList.toggle("open");
      if (section.classList.contains("open")) {
        try {
          await loadTaskComments(button.dataset.commentsToggle);
        } catch (error) {
          section.querySelector(".task-comments-list").textContent = `Could not load comments: ${error.message}`;
        }
      }
    });
  });
  columns.querySelectorAll("[data-comment-form]").forEach((form) => {
    const textarea = form.querySelector("textarea");
    const suggestions = form.querySelector(".mention-suggestions");
    textarea.addEventListener("input", () => {
      const match = textarea.value.match(/(?:^|\s)@([A-Za-z0-9_.-]*)$/);
      if (!match) {
        suggestions.innerHTML = "";
        return;
      }
      const prefix = match[1].toLowerCase();
      const options = teamMembers.filter((member) =>
        member.username.toLowerCase().startsWith(prefix)
      );
      suggestions.innerHTML = options
        .slice(0, 5)
        .map((member) => `<button type="button" data-mention="${esc(member.username)}">@${esc(member.username)}</button>`)
        .join("");
      suggestions.querySelectorAll("button").forEach((chip) => {
        chip.addEventListener("click", () => {
          textarea.value = textarea.value.replace(/(?:^|\s)@([A-Za-z0-9_.-]*)$/, ` @${chip.dataset.mention} `);
          textarea.focus();
          suggestions.innerHTML = "";
        });
      });
    });
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const submit = form.querySelector("button[type=submit]");
      submit.disabled = true;
      const content = textarea.value.trim();
      if (!content) {
        submit.disabled = false;
        return;
      }
      try {
        await api(`/api/tasks/${encodeURIComponent(form.dataset.commentForm)}/comments`, {
          method: "POST",
          body: JSON.stringify({ content }),
        });
        textarea.value = "";
        suggestions.innerHTML = "";
        await loadTaskComments(form.dataset.commentForm);
        await refreshNotifications();
      } catch (error) {
        $("#board-status").textContent = `Could not save comment: ${error.message}`;
      } finally {
        submit.disabled = false;
      }
    });
  });
}

async function loadBoard(business) {
  const tasks = await api(`/api/tasks?business_id=${encodeURIComponent(business.id)}&open_only=false`);
  boardTasks = boardTasks.filter((task) => task.business_id !== business.id).concat(tasks);
  const columns = $("#board-columns");
  if (!columns) return;
  columns.innerHTML = [
    taskColumn("To Do", "open"),
    taskColumn("In Progress", "in_progress"),
    taskColumn("Review", "waiting_on"),
    taskColumn("Completed", "done"),
  ].join("");
  bindBoardInteractions();
}

async function openBoard(businessId, focusTaskId = "") {
  let business = businessesCache.find((item) => item.id === businessId);
  if (!business) {
    await refreshBusinesses();
    business = businessesCache.find((item) => item.id === businessId);
  }
  if (!business) throw new Error("Brand not found.");
  activeBoard = business;
  $("#board-title").textContent = business.name;
  $("#board-description").textContent = business.description || "Organize this brand's work together.";
  $("#board-brand-logo").innerHTML = logoMarkup(business, "brand-logo-header-mark");
  $("#board-status").textContent = "";
  setBrandTab("board");
  resetSopForm();
  resetChecklistCreateForm();
  $$(".biz-open").forEach((button) => button.classList.toggle("active", button.dataset.id === business.id));
  api(`/api/businesses/${encodeURIComponent(business.id)}/visit`, {
    method: "POST",
    body: "{}",
  }).catch((error) => console.warn("Could not record brand visit:", error.message));

  await Promise.all([
    refreshTeamMembers(),
    loadBoard(business),
    refreshEvents(),
    refreshBrandLinks(),
    refreshBrandSops(),
  ]);

  if (focusTaskId) {
    const task = $(`[data-task-id="${CSS.escape(focusTaskId)}"]`);
    if (task) {
      task.classList.add("notification-focus");
      task.scrollIntoView({ block: "center", behavior: "smooth" });
      task.querySelector(".task-comments-toggle")?.click();
    }
  }
}

const LINK_ICONS = {
  website: "🌐", instagram: "📷", facebook: "👍", tiktok: "🎵", youtube: "▶",
  linkedin: "💼", x: "✕", shop: "🛍", drive: "📁", other: "🔗",
};

async function refreshBrandLinks() {
  const target = $("#brand-links-list");
  if (!target || !activeBoard) return;
  const links = await api(`/api/businesses/${encodeURIComponent(activeBoard.id)}/links`);
  target.innerHTML = links.length
    ? links
        .map((link) => {
          const name = link.label || link.kind.charAt(0).toUpperCase() + link.kind.slice(1);
          return `<span class="brand-link-chip"><a href="${esc(link.url)}" target="_blank" rel="noopener noreferrer">${LINK_ICONS[link.kind] || "🔗"} ${esc(name)}</a><button type="button" data-remove-link="${esc(link.id)}" aria-label="Remove ${esc(name)}">×</button></span>`;
        })
        .join("")
    : `<p class="muted">No links yet. Add the website, Instagram, Facebook and more below.</p>`;
}

function bindBrandLinks() {
  $("#brand-link-form")?.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!activeBoard) return;
    try {
      await api(`/api/businesses/${encodeURIComponent(activeBoard.id)}/links`, {
        method: "POST",
        body: JSON.stringify({
          kind: $("#brand-link-kind").value,
          url: $("#brand-link-url").value,
          label: $("#brand-link-label").value,
        }),
      });
      $("#brand-link-url").value = "";
      $("#brand-link-label").value = "";
      await refreshBrandLinks();
    } catch (error) {
      $("#board-status").textContent = `Could not add link: ${error.message}`;
    }
  });
  $("#brand-links-list")?.addEventListener("click", async (event) => {
    const button = event.target.closest("[data-remove-link]");
    if (!button || !activeBoard) return;
    await api(`/api/businesses/${encodeURIComponent(activeBoard.id)}/links/${encodeURIComponent(button.dataset.removeLink)}`, { method: "DELETE" });
    await refreshBrandLinks();
  });
}

let brandSopsCache = [];
let editingSopId = "";

function setBrandTab(name) {
  $$(".brand-tab").forEach((tab) => {
    const on = tab.dataset.brandTab === name;
    tab.classList.toggle("active", on);
    tab.setAttribute("aria-selected", on ? "true" : "false");
  });
  $("#brand-tab-board")?.classList.toggle("hidden", name !== "board");
  $("#brand-tab-sops")?.classList.toggle("hidden", name !== "sops");
}

function resetSopForm() {
  editingSopId = "";
  const form = $("#brand-sop-form");
  form?.reset();
  form?.classList.add("hidden");
  $("#brand-sop-submit").textContent = "Add SOP";
  $("#brand-sop-cancel").classList.add("hidden");
}

function resetChecklistCreateForm() {
  const form = $("#brand-checklist-create-form");
  form?.reset();
  form?.classList.add("hidden");
  $("#brand-checklist-create-error")?.classList.add("hidden");
}

async function refreshBrandSops() {
  const target = $("#brand-sops-list");
  if (!target || !activeBoard) return;
  brandSopsCache = await api(`/api/businesses/${encodeURIComponent(activeBoard.id)}/sops`);
  const badge = $("#brand-sops-count");
  if (badge) badge.textContent = String(brandSopsCache.length);
  target.innerHTML = brandSopsCache.length
    ? brandSopsCache
        .map((sop) => {
          const link = sop.url
            ? `<a class="brand-sop-link" href="${esc(sop.url)}" target="_blank" rel="noopener noreferrer">🔗 Open document</a>`
            : "";
          const body = sop.content ? `<div class="brand-sop-body">${esc(sop.content)}</div>` : "";
          const actions = currentCanManage
            ? `<span class="brand-sop-actions"><button type="button" class="text-link" data-edit-sop="${esc(sop.id)}">Edit</button><button type="button" class="brand-checklist-delete" data-delete-sop="${esc(sop.id)}">Delete</button></span>`
            : "";
          const checklist = sop.checklist || [];
          const completedCount = checklist.filter((item) => item.completed).length;
          const progress = checklist.length
            ? Math.round((completedCount / checklist.length) * 100)
            : 0;
          const maxProgress = Math.max(checklist.length, 1);
          const checklistMarkup = `<section class="brand-sop-checklist">
            <header><span class="brand-checklist-percent">${progress}%</span>
              <div class="brand-checklist-progress" role="progressbar" aria-label="Checklist progress" aria-valuemin="0" aria-valuemax="${maxProgress}" aria-valuenow="${completedCount}"><span style="width:${progress}%"></span></div>
            </header>
            ${checklist.length ? `<ul>${checklist.map((item, index) => `<li class="brand-checklist-item${item.completed ? " is-complete" : ""}">
              <label><input type="checkbox" data-checklist-toggle="${esc(item.id)}" ${item.completed ? "checked" : ""} aria-label="Mark ${esc(item.title)} ${item.completed ? "incomplete" : "complete"}" /><span>${esc(item.title)}</span></label>
              ${item.completed ? `<small>Completed${item.completed_by_name ? ` by ${esc(item.completed_by_name)}` : ""}${item.completed_at ? ` · ${esc(formatTimestamp(item.completed_at))}` : ""}</small>` : ""}
              ${currentCanManage ? `<details class="brand-checklist-menu"><summary aria-label="More checklist actions">•••</summary><div><button type="button" data-move-checklist="${esc(item.id)}" data-direction="up" ${index === 0 ? "disabled" : ""}>Move up</button><button type="button" data-move-checklist="${esc(item.id)}" data-direction="down" ${index === checklist.length - 1 ? "disabled" : ""}>Move down</button><button type="button" data-edit-checklist="${esc(item.id)}">Edit</button><button type="button" data-delete-checklist="${esc(item.id)}">Remove</button></div></details>` : ""}
              ${currentCanManage ? `<form class="brand-checklist-edit hidden" data-checklist-edit-form="${esc(item.id)}" data-sop-id="${esc(sop.id)}"><input name="title" value="${esc(item.title)}" maxlength="240" required aria-label="Checklist item" /><button type="submit">Save</button><button type="button" class="ghost" data-cancel-checklist-edit>Cancel</button></form>` : ""}
            </li>`).join("")}</ul>` : `<p class="muted">No checklist steps yet.</p>`}
            ${currentCanManage ? `<form class="brand-checklist-add" data-checklist-add data-sop-id="${esc(sop.id)}"><input name="title" maxlength="240" required placeholder="Add a checklist step…" aria-label="New checklist step" /><button type="submit">Add step</button></form>` : ""}
          </section>`;
          return `<article class="brand-sop-card" data-sop-id="${esc(sop.id)}"><div class="brand-sop-head"><div class="brand-sop-title"><span class="brand-checklist-mark" aria-hidden="true">✓</span><strong>${esc(sop.title)}</strong></div>${actions}</div>${body}${link}${checklistMarkup}</article>`;
        })
        .join("")
    : `<p class="muted">${currentCanManage ? "No SOPs yet. Add the first one below." : "No SOPs available yet."}</p>`;
}

function bindBrandTabs() {
  $$(".brand-tab").forEach((tab) => tab.addEventListener("click", () => setBrandTab(tab.dataset.brandTab)));
  $("#brand-sop-cancel")?.addEventListener("click", resetSopForm);
  $("#brand-sop-create-open")?.addEventListener("click", () => {
    resetChecklistCreateForm();
    $("#brand-sop-form")?.classList.remove("hidden");
    $("#brand-sop-title").focus();
  });
  $("#brand-checklist-create-open")?.addEventListener("click", () => {
    resetSopForm();
    $("#brand-checklist-create-form")?.classList.remove("hidden");
    $("#brand-checklist-create-form")?.elements.title.focus();
  });
  $("#brand-checklist-create-cancel")?.addEventListener("click", resetChecklistCreateForm);
  $("#brand-checklist-create-form")?.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!activeBoard) return;
    const form = event.currentTarget;
    const title = form.elements.title.value.trim();
    const submit = form.querySelector('button[type="submit"]');
    const error = $("#brand-checklist-create-error");
    error.classList.add("hidden");
    if (!title) {
      error.textContent = "Enter a name for this checklist.";
      error.classList.remove("hidden");
      form.elements.title.focus();
      return;
    }
    submit.disabled = true;
    try {
      await api(`/api/businesses/${encodeURIComponent(activeBoard.id)}/sops`, json("POST", {
        title,
        content: "",
        url: "",
      }));
      resetChecklistCreateForm();
      await refreshBrandSops();
    } catch (requestError) {
      error.textContent = `Could not create checklist: ${requestError.message}`;
      error.classList.remove("hidden");
    } finally {
      submit.disabled = false;
    }
  });
  $("#brand-sop-form")?.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!activeBoard) return;
    const base = `/api/businesses/${encodeURIComponent(activeBoard.id)}/sops`;
    const body = JSON.stringify({
      title: $("#brand-sop-title").value,
      content: $("#brand-sop-content").value,
      url: $("#brand-sop-url").value,
    });
    try {
      if (editingSopId) await api(`${base}/${encodeURIComponent(editingSopId)}`, { method: "PATCH", body });
      else await api(base, { method: "POST", body });
      resetSopForm();
      await refreshBrandSops();
    } catch (error) {
      $("#board-status").textContent = `Could not save SOP: ${error.message}`;
    }
  });
  $("#brand-sops-list")?.addEventListener("click", async (event) => {
    if (!activeBoard) return;
    const edit = event.target.closest("[data-edit-sop]");
    const del = event.target.closest("[data-delete-sop]");
    const checklistMove = event.target.closest("[data-move-checklist]");
    const checklistEdit = event.target.closest("[data-edit-checklist]");
    const checklistCancel = event.target.closest("[data-cancel-checklist-edit]");
    const checklistDelete = event.target.closest("[data-delete-checklist]");
    if (checklistMove) {
      const card = checklistMove.closest(".brand-sop-card");
      const sop = brandSopsCache.find((entry) => entry.id === card?.dataset.sopId);
      const steps = sop?.checklist || [];
      const position = steps.findIndex(
        (item) => item.id === checklistMove.dataset.moveChecklist,
      );
      const targetPosition = position + (checklistMove.dataset.direction === "up" ? -1 : 1);
      if (!sop || position < 0 || targetPosition < 0 || targetPosition >= steps.length) return;
      checklistMove.disabled = true;
      try {
        await api(
          `/api/businesses/${encodeURIComponent(activeBoard.id)}/sops/${encodeURIComponent(sop.id)}/checklist/${encodeURIComponent(checklistMove.dataset.moveChecklist)}`,
          json("PATCH", { position: targetPosition }),
        );
        await refreshBrandSops();
      } catch (error) {
        checklistMove.disabled = false;
        $("#board-status").textContent = `Could not reorder checklist steps: ${error.message}`;
      }
    } else if (edit) {
      const sop = brandSopsCache.find((item) => item.id === edit.dataset.editSop);
      if (!sop) return;
      editingSopId = sop.id;
      resetChecklistCreateForm();
      $("#brand-sop-form").classList.remove("hidden");
      $("#brand-sop-title").value = sop.title;
      $("#brand-sop-content").value = sop.content || "";
      $("#brand-sop-url").value = sop.url || "";
      $("#brand-sop-submit").textContent = "Save SOP";
      $("#brand-sop-cancel").classList.remove("hidden");
      $("#brand-sop-title").focus();
    } else if (checklistEdit) {
      const item = checklistEdit.closest(".brand-checklist-item");
      item?.querySelector("label")?.classList.add("hidden");
      const menu = item?.querySelector(".brand-checklist-menu");
      if (menu) {
        menu.open = false;
        menu.classList.add("hidden");
      }
      const form = item?.querySelector("[data-checklist-edit-form]");
      form?.classList.remove("hidden");
      form?.elements.title.focus();
    } else if (checklistCancel) {
      const item = checklistCancel.closest(".brand-checklist-item");
      item?.querySelector("label")?.classList.remove("hidden");
      item?.querySelector(".brand-checklist-menu")?.classList.remove("hidden");
      item?.querySelector("[data-checklist-edit-form]")?.classList.add("hidden");
    } else if (checklistDelete) {
      const item = checklistDelete.closest(".brand-checklist-item");
      const sopId = item?.querySelector("[data-checklist-edit-form]")?.dataset.sopId
        || checklistDelete.closest(".brand-sop-card")?.dataset.sopId;
      const sop = brandSopsCache.find((entry) => entry.id === sopId);
      if (!sop || !confirm("Remove this checklist step?")) return;
      try {
        await api(`/api/businesses/${encodeURIComponent(activeBoard.id)}/sops/${encodeURIComponent(sop.id)}/checklist/${encodeURIComponent(checklistDelete.dataset.deleteChecklist)}`, { method: "DELETE" });
        await refreshBrandSops();
      } catch (error) {
        $("#board-status").textContent = `Could not remove checklist step: ${error.message}`;
      }
    } else if (del) {
      const sop = brandSopsCache.find((item) => item.id === del.dataset.deleteSop);
      if (!sop || !confirm(`Delete "${sop.title}" and all its checklist steps?`)) return;
      try {
        await api(`/api/businesses/${encodeURIComponent(activeBoard.id)}/sops/${encodeURIComponent(del.dataset.deleteSop)}`, { method: "DELETE" });
        if (editingSopId === del.dataset.deleteSop) resetSopForm();
        await refreshBrandSops();
      } catch (error) {
        $("#board-status").textContent = `Could not delete checklist: ${error.message}`;
      }
    }
  });
  $("#brand-sops-list")?.addEventListener("submit", async (event) => {
    const form = event.target.closest("[data-checklist-add], [data-checklist-edit-form]");
    if (!form || !activeBoard) return;
    event.preventDefault();
    const sopId = form.dataset.sopId;
    const isEdit = form.hasAttribute("data-checklist-edit-form");
    const itemId = form.dataset.checklistEditForm;
    const path = `/api/businesses/${encodeURIComponent(activeBoard.id)}/sops/${encodeURIComponent(sopId)}/checklist`;
    const button = form.querySelector('button[type="submit"], button:not([type])');
    if (button) button.disabled = true;
    try {
      if (isEdit) {
        await api(`${path}/${encodeURIComponent(itemId)}`, json("PATCH", { title: form.elements.title.value.trim() }));
      } else {
        await api(path, json("POST", { title: form.elements.title.value.trim() }));
      }
      await refreshBrandSops();
    } catch (error) {
      $("#board-status").textContent = `Could not save checklist step: ${error.message}`;
      if (button) button.disabled = false;
    }
  });
  $("#brand-sops-list")?.addEventListener("change", async (event) => {
    const checkbox = event.target.closest("[data-checklist-toggle]");
    if (!checkbox || !activeBoard) return;
    const sop = brandSopsCache.find((entry) =>
      (entry.checklist || []).some((item) => item.id === checkbox.dataset.checklistToggle)
    );
    if (!sop) return;
    checkbox.disabled = true;
    try {
      await api(
        `/api/businesses/${encodeURIComponent(activeBoard.id)}/sops/${encodeURIComponent(sop.id)}/checklist/${encodeURIComponent(checkbox.dataset.checklistToggle)}`,
        json("PATCH", { completed: checkbox.checked }),
      );
      await refreshBrandSops();
    } catch (error) {
      checkbox.checked = !checkbox.checked;
      checkbox.disabled = false;
      $("#board-status").textContent = `Could not update checklist progress: ${error.message}`;
    }
  });
}

function runGlobalSearch() {
  const box = $("#global-search-results");
  const query = ($("#global-search")?.value || "").trim().toLowerCase();
  if (!box) return;
  if (!query) {
    box.classList.add("hidden");
    return;
  }
  const brands = businessesCache.filter((b) => b.name.toLowerCase().includes(query)).slice(0, 6);
  const tasks = boardTasks.filter((t) => t.title.toLowerCase().includes(query)).slice(0, 8);
  const events = upcomingEventsCache.filter((ev) => String(ev.title || "").toLowerCase().includes(query)).slice(0, 4);
  const group = (label, rows) => (rows.length ? `<div class="gs-group"><span>${label}</span>${rows.join("")}</div>` : "");
  const html =
    group("Brands", brands.map((b) => `<button type="button" data-go="brand/${esc(b.id)}">${esc(b.name)}</button>`))
    + group("Tasks", tasks.map((t) => `<button type="button" data-go="brand/${esc(t.business_id)}">${esc(t.title)} <small>${esc(t.business_name || "")}</small></button>`))
    + group("Events", events.map((ev) => `<button type="button" data-go="calendar">${esc(ev.title)}</button>`));
  box.innerHTML = html || `<p class="muted">No results for “${esc(query)}”.</p>`;
  box.classList.remove("hidden");
}

function bindGlobalSearch() {
  const input = $("#global-search");
  input?.addEventListener("input", runGlobalSearch);
  input?.addEventListener("focus", runGlobalSearch);
  $("#global-search-results")?.addEventListener("click", (event) => {
    const button = event.target.closest("[data-go]");
    if (!button) return;
    setRoute(button.dataset.go);
    input.value = "";
    $("#global-search-results").classList.add("hidden");
  });
  document.addEventListener("click", (event) => {
    if (!event.target.closest(".global-search")) $("#global-search-results")?.classList.add("hidden");
  });
}

async function uploadBrandLogo(businessId, file) {
  if (!file) return null;
  if (!/^image\/(png|jpeg|webp|svg\+xml)$/i.test(file.type)) {
    throw new Error("Upload a PNG, JPEG, WebP, or SVG image.");
  }
  if (file.size > MAX_LOGO_SIZE) {
    throw new Error("Logo files must be 4 MB or smaller.");
  }
  const form = new FormData();
  form.append("file", file);
  return api(`/api/businesses/${encodeURIComponent(businessId)}/logo`, {
    method: "POST",
    body: form,
  });
}

function setLogoPreview(input, target) {
  const file = input.files?.[0];
  if (!file) {
    target.innerHTML = `<span class="muted">No logo selected</span>`;
    return;
  }
  const src = URL.createObjectURL(file);
  target.innerHTML = `<img src="${esc(src)}" alt="Selected logo preview" class="logo-preview-img" />`;
}

function openAddBrandModal() {
  $("#biz-name").value = "";
  $("#biz-desc").value = "";
  $("#biz-ctx").value = "";
  $("#biz-logo-file").value = "";
  $("#biz-logo-preview").innerHTML = `<span class="muted">No logo selected</span>`;
  $("#modal").classList.remove("hidden");
  $("#biz-name").focus();
}

function populateBrandSelects() {
  const options = businessesCache
    .map((business) => `<option value="${esc(business.id)}">${esc(business.name)}</option>`)
    .join("");
  const eventBrands = $("#event-brands");
  const taskSelect = $("#quick-task-brand");
  if (eventBrands) {
    eventBrands.innerHTML = businessesCache.length
      ? businessesCache.map((business) => `
        <label class="event-brand-option">
          <input type="checkbox" value="${esc(business.id)}" />
          <span>${esc(business.name)}</span>
        </label>
      `).join("")
      : '<p class="event-brand-empty">No active brands are available.</p>';
  }
  if (taskSelect) taskSelect.innerHTML = options;
}

function openEventModal(defaultBusinessId = "", eventData = null) {
  populateBrandSelects();
  const selectedIds = new Set(
    eventData?.business_ids?.length
      ? eventData.business_ids
      : eventData?.business_id
        ? [eventData.business_id]
        : defaultBusinessId
          ? [defaultBusinessId]
          : [],
  );
  const eventBrands = $("#event-brands");
  if (eventBrands) {
    eventBrands.querySelectorAll('input[type="checkbox"]').forEach((checkbox) => {
      checkbox.checked = selectedIds.has(checkbox.value);
    });
  }
  const localDate = (value) => {
    if (!value) return "";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return "";
    return new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
  };
  $("#event-form").dataset.eventId = eventData?.id || "";
  $("#event-modal-title").textContent = eventData ? "Edit event" : "Schedule an event";
  $("#event-form-error").textContent = "";
  $("#event-title").value = eventData?.title || "";
  $("#event-type").value = eventData?.event_type || "event";
  $("#event-notes").value = eventData?.notes || "";
  $("#event-start").value = localDate(eventData?.starts_at) || dateTimeLocalNowPlus(1);
  $("#event-end").value = localDate(eventData?.ends_at);
  $("#event-save").textContent = eventData ? "Save changes" : "Schedule event";
  $("#event-modal").classList.remove("hidden");
}

async function openTaskModal(defaultBusinessId = "") {
  populateBrandSelects();
  if (defaultBusinessId) $("#quick-task-brand").value = defaultBusinessId;
  const departmentLabel = $("#quick-task-department-label");
  const departmentSelect = $("#quick-task-department");
  const creativesLabel = $("#quick-task-creatives-label");
  const creativesInput = $("#quick-task-creatives-required");
  if (departmentLabel) departmentLabel.classList.toggle("hidden", !currentCanManageTasks);
  let available = [];
  if (currentCanManageTasks) {
    const departments = await api("/api/departments");
    available = currentCanManage
      ? departments
      : departments.filter((department) => currentDepartmentIds.includes(department.id));
    if (departmentSelect) {
      departmentSelect.innerHTML = [
        ...(currentCanManage ? [`<option value="">No department</option>`] : [`<option value="">Choose a department</option>`]),
        ...available.map((department) => `<option value="${esc(department.id)}">${esc(department.name)}</option>`),
      ].join("");
      departmentSelect.required = !currentCanManage;
    }
  }
  const updateCreativeTargetVisibility = () => {
    const selected = available.find((department) => department.id === departmentSelect?.value);
    const isGraphics = String(selected?.name || "").toLocaleLowerCase().includes("graphic");
    creativesLabel?.classList.toggle("hidden", !currentCanManageTasks || !isGraphics);
    if (!isGraphics && creativesInput) creativesInput.value = "0";
  };
  if (departmentSelect) departmentSelect.onchange = updateCreativeTargetVisibility;
  updateCreativeTargetVisibility();
  $("#quick-task-name").value = "";
  $("#quick-task-due").value = "";
  taskChecklistDrafts.quick = [];
  renderChecklistDraft("quick");
  $("#quick-task-checklist-input").value = "";
  if (creativesInput) creativesInput.value = "0";
  $("#quick-task-error").textContent = "";
  $("#quick-task-modal").classList.remove("hidden");
}

async function refreshApprovals() {
  const rows = await api("/api/approvals");
  const container = $("#approvals");
  if (!container) return;
  if (!rows.length) {
    container.innerHTML = `<p class="muted">None pending</p>`;
    return;
  }
  container.innerHTML = rows
    .map(
      (a) => `<div class="item" data-id="${esc(a.id)}">
        <div>${esc(a.summary)}</div>
        <div class="muted">${esc(a.action_type)}${a.approver_name ? ` · External approver: ${esc(a.approver_name)}` : ""}${a.approver_display_name ? ` · Assigned to: ${esc(a.approver_display_name)}` : ""}</div>
        <div class="actions">
          <button data-ok="1">Approve</button>
          <button data-action="request_changes" class="ghost">Request changes</button>
          <button data-action="reject" class="ghost">Reject</button>
        </div>
      </div>`
    )
    .join("");
  container.querySelectorAll("button").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const id = btn.closest(".item").dataset.id;
      const action = btn.dataset.action || (btn.dataset.ok === "1" ? "approve" : "reject");
      const reason = action === "approve" ? "" : window.prompt("Add a reason or feedback") || "";
      if (action !== "approve" && !reason.trim()) return;
      await api(`/api/approvals/${id}/decide`, {
        method: "POST",
        body: JSON.stringify({ action, reason }),
      });
      await refreshAll();
    });
  });
}

function setPullStatus(el, ts, count) {
  if (!el) return;
  if (!ts) {
    el.textContent = "Not pulled yet";
    el.className = "pull-never";
    return;
  }
  const d = new Date(ts.endsWith("Z") ? ts : `${ts}Z`);
  const when = Number.isNaN(d.getTime())
    ? ts
    : d.toLocaleString(undefined, {
        month: "short",
        day: "numeric",
        hour: "2-digit",
        minute: "2-digit",
      });
  el.textContent = `OK · ${when} · ${count ?? 0}`;
  el.className = "pull-ok";
}

async function refreshGoogle() {
  const st = await api("/api/google/status");
  const el = $("#google-status");
  const link = $("#google-link");
  const disc = $("#btn-google-disconnect");
  const badge = $("#google-conn-badge");
  const emailEl = $("#google-email");
  const card = $("#google-account-card");
  const driveStatus = $("#drive-access-status");
  if (!el || !link || !badge || !emailEl || !card || !driveStatus) return;

  setPullStatus($("#pull-email-status"), st.last_email_pull_at, st.last_email_count);
  setPullStatus($("#pull-cal-status"), st.last_calendar_pull_at, st.last_calendar_count);
  setPullStatus(driveStatus, st.last_drive_pull_at, st.last_drive_count);
  const driveVerified = st.drive_status === "verified";
  const reconnectRequired = st.requires_reconnect
    || ["reconnect_required", "permission_missing"].includes(st.drive_status);

  if (st.connected) {
    card.classList.add("is-connected");
    badge.textContent = driveVerified ? "Google + Drive verified" : "Google connected";
    badge.className = driveVerified ? "g-badge on" : "g-badge off";
    emailEl.textContent = st.email || "Connected (email unavailable)";
    emailEl.classList.toggle("muted", !st.email);
    el.textContent = st.drive_error || (st.email ? `Google account: ${st.email}` : "Google account connected");
    link.textContent = "Reconnect Google account";
    link.classList.add("btn-connect-secondary");
    disc?.classList.remove("hidden");
    if (!driveVerified && st.drive_status) {
      driveStatus.textContent = st.drive_error || "Drive access has not been verified";
      driveStatus.className = "pull-never";
    } else if (driveVerified && !st.last_drive_pull_at) {
      driveStatus.textContent = "Connected and verified · not synced yet";
      driveStatus.className = "pull-ok";
    }
  } else if (st.oauth_configured) {
    card.classList.remove("is-connected");
    badge.textContent = reconnectRequired ? "Reconnect required" : "Not connected";
    badge.className = "g-badge off";
    emailEl.textContent = "No Google account linked";
    emailEl.classList.add("muted");
    el.textContent = st.connection_error
      || st.drive_error
      || (st.requires_reconnect
        ? "Google authorization expired or was revoked. Reconnect to restore access."
        : "Connect Google, then allow Gmail, Calendar, and Drive read-only access.");
    link.textContent = st.requires_reconnect ? "Reconnect Google account" : "Connect Google account";
    link.classList.remove("btn-connect-secondary");
    disc?.classList.toggle("hidden", !st.token_present);
  } else {
    card.classList.remove("is-connected");
    badge.textContent = "Not configured";
    badge.className = "g-badge off";
    emailEl.textContent = "OAuth client missing on server";
    emailEl.classList.add("muted");
    el.textContent = "Add Google client id/secret on the server";
    link.classList.add("btn-connect-secondary");
    disc?.classList.add("hidden");
  }
  if (st.redirect_uri) {
    el.textContent += `\nOAuth callback: ${st.redirect_uri}`;
  }
}

async function loadGoogleSheetSettings() {
  const status = $("#google-sheet-status");
  try {
    const settings = await api("/api/google/sheets/settings");
    const input = $("#google-sheet-url");
    if (input) input.value = settings.spreadsheet_url || "";
    if (status) {
      status.textContent = settings.last_synced_at
        ? `Saved. Last synced: ${settings.last_synced_at}`
        : "Save a public Google Sheet URL to begin.";
      status.className = "muted google-status";
    }
  } catch (error) {
    if (status) {
      status.textContent = `Could not load Sheet settings: ${error.message}`;
      status.className = "pull-never google-status";
    }
    console.warn("Could not load Google Sheet settings:", error);
  }
}

function setGoogleSheetButtonsDisabled(disabled) {
  ["#btn-google-sheet-save", "#btn-google-sheet-import"].forEach((selector) => {
    const button = $(selector);
    if (button) button.disabled = disabled;
  });
}

function formatGoogleSheetImportResult(result) {
  const parts = [
    `Tasks: ${result.created_tasks} created, ${result.unchanged_tasks} unchanged, ${result.conflicting_tasks} conflicts`,
    `events: ${result.created_events} created, ${result.unchanged_events} unchanged, ${result.conflicting_events} conflicts`,
  ];
  parts.push(result.posting_plan_available
    ? `posting plans: ${result.posting_plans_created} created, ${result.posting_plans_updated} updated`
    : "posting-plan tab not found; existing posting plans were left unchanged");
  if (result.unmatched_brands.length) {
    parts.push(`unmatched brands: ${result.unmatched_brands.join(", ")}`);
  }
  if (result.missing_departments.length) {
    parts.push(`missing departments: ${result.missing_departments.join(", ")}`);
  }
  if (result.skipped_event_notes) {
    const examples = result.event_note_samples?.length
      ? ` Examples: ${result.event_note_samples.join("; ")}`
      : "";
    parts.push(`${result.skipped_event_notes} event note(s) skipped because they lack a valid timezone-qualified date.${examples}`);
  }
  return parts.join(". ");
}

let notificationAudioContext = null;

function unlockNotificationAudio() {
  if (!window.AudioContext) return;
  if (!notificationAudioContext) notificationAudioContext = new AudioContext();
  if (notificationAudioContext.state === "suspended") notificationAudioContext.resume();
  notificationAudioReady = true;
}

function playNotificationSound() {
  if (!notificationAudioReady || !notificationSoundEnabled || !notificationAudioContext) return;
  try {
    const context = notificationAudioContext;
    if (context.state === "suspended") context.resume();
    [740, 988].forEach((freq, i) => {
      const start = context.currentTime + i * 0.18;
      const oscillator = context.createOscillator();
      const gain = context.createGain();
      oscillator.type = "sine";
      oscillator.frequency.value = freq;
      gain.gain.setValueAtTime(0.0001, start);
      gain.gain.exponentialRampToValueAtTime(0.2, start + 0.02);
      gain.gain.exponentialRampToValueAtTime(0.0001, start + 0.16);
      oscillator.connect(gain);
      gain.connect(context.destination);
      oscillator.start(start);
      oscillator.stop(start + 0.17);
    });
  } catch (error) {
    console.warn("Could not play notification sound:", error);
  }
}

async function refreshNotifications() {
  if (notificationRefreshPromise) return notificationRefreshPromise;
  notificationRefreshPromise = refreshNotificationCenter();
  try {
    return await notificationRefreshPromise;
  } finally {
    notificationRefreshPromise = null;
  }
}

async function refreshNotificationCenter() {
  const data = await api("/api/notifications?limit=200");
  const items = data.items || [];
  const unreadItemIds = new Set(items.filter((item) => !item.read_at).map((item) => item.id));
  for (let index = notificationToastQueue.length - 1; index >= 0; index -= 1) {
    if (!unreadItemIds.has(notificationToastQueue[index].id)) notificationToastQueue.splice(index, 1);
  }
  const toastRoot = $("#notification-toasts");
  Array.from(toastRoot?.querySelectorAll(".reminder-toast") || []).forEach((toast) => {
    if (!unreadItemIds.has(toast.dataset.notificationId)) {
      toast.querySelector("[data-dismiss-reminder]")?.click();
    }
  });
  notificationSoundEnabled = !!data.sound_enabled;
  setNotificationSyncStatus("success", `Live · checked ${new Date().toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })}`);
  const soundToggle = $("#notification-sound");
  if (soundToggle) soundToggle.checked = notificationSoundEnabled;
  const badge = $("#notification-badge");
  const unreadCount = Number(data.unread_count || 0);
  document.title = unreadCount
    ? `(${unreadCount}) The Social Links · Workspace`
    : "The Social Links · Workspace";
  if (badge) {
    badge.textContent = String(unreadCount);
    badge.classList.toggle("hidden", !unreadCount);
  }
  const navBadge = $("#count-notifications");
  if (navBadge) {
    navBadge.textContent = String(unreadCount);
    navBadge.classList.toggle("hidden", !unreadCount);
  }
  const eventUnread = Number(data.unread_by_type?.event || 0) + Number(data.unread_by_type?.event_update || 0);
  const eventBadge = $("#count-events");
  if (eventBadge) {
    eventBadge.textContent = String(eventUnread);
    eventBadge.classList.toggle("hidden", !eventUnread);
  }
  const list = $("#notification-list");
  if (!list) return data;
  const unreadItems = items.filter((item) => !item.read_at).slice(0, 5);
  const readItems = items.filter((item) => item.read_at).slice(0, 5);
  const renderNotificationItems = (group) => group.map((item) => `<article class="notification-item ${item.read_at ? "" : "unread"}" data-id="${esc(item.id)}" data-url="${esc(item.target_url || "")}">
        <button type="button">
          <p>${esc(item.title)}</p>
          ${item.body ? `<p class="muted">${esc(item.body)}</p>` : ""}
          <time>${esc(formatTimestamp(item.created_at))}</time>
        </button>
      </article>`).join("");
  list.innerHTML = unreadItems.length || readItems.length
    ? `${unreadItems.length ? `<h3 class="notification-group-heading">Unread</h3>${renderNotificationItems(unreadItems)}` : ""}
      ${readItems.length ? `<h3 class="notification-group-heading">Recently read</h3>${renderNotificationItems(readItems)}` : ""}`
    : `<p class="muted">No notifications.</p>`;
  $("#notification-view-all")?.classList.toggle("hidden", items.length === 0);
  list.querySelectorAll(".notification-item button").forEach((button) => {
    button.addEventListener("click", async () => {
      const item = button.closest(".notification-item");
      try {
        await api(`/api/notifications/${encodeURIComponent(item.dataset.id)}/read`, {
          method: "POST",
          body: "{}",
        });
        await openNotificationTarget(item.dataset.url);
      } catch (error) {
        setStatus(`Could not open notification: ${error.message}`);
      } finally {
        await refreshNotifications();
      }
    });
  });
  const newItems = notificationSeen
    ? items.filter((item) => !item.read_at && notificationSeen.get(item.id) !== item.created_at)
    : items.filter((item) => !item.read_at);
  if (newItems.length) {
    if (queueInAppReminders(newItems)) playNotificationSound();
  }
  notificationSeen = new Map(items.map((item) => [item.id, item.created_at]));
  return data;
}

function setNotificationSyncStatus(state, message) {
  const status = $("#notification-sync-status");
  if (!status) return;
  status.textContent = message;
  status.dataset.state = state;
}

function queueInAppReminders(items) {
  let queued = false;
  for (const item of items) {
    if (
      activeNotificationToastIds.has(item.id)
      || notificationToastQueue.some((queued) => queued.id === item.id)
    ) continue;
    notificationToastQueue.push(item);
    queued = true;
  }
  return drainInAppReminders() || queued;
}

function drainInAppReminders() {
  let shown = false;
  while (activeNotificationToastIds.size < 3 && notificationToastQueue.length) {
    const item = notificationToastQueue.shift();
    if (showInAppReminder(item)) shown = true;
  }
  return shown;
}

function showInAppReminder(item) {
  const toastRoot = $("#notification-toasts");
  if (!toastRoot) return false;
  const now = Date.now();
  const claimId = `${item.id}:${item.created_at || ""}`;
  let claims = {};
  try {
    claims = JSON.parse(localStorage.getItem("tsl.notification-toast-claims") || "{}");
    claims = Object.fromEntries(Object.entries(claims).filter(([, expiresAt]) => expiresAt > now));
    if (claims[claimId]) return false;
    claims[claimId] = now + 24 * 60 * 60 * 1000;
    localStorage.setItem("tsl.notification-toast-claims", JSON.stringify(claims));
  } catch {
    // Continue with a per-tab toast if browser storage is unavailable.
  }
  const toast = document.createElement("article");
  toast.className = "reminder-toast";
  toast.dataset.notificationId = item.id;
  toast.dataset.priority = item.title.startsWith("Task overdue") ? "high" : "normal";
  toast.innerHTML = `
    <div class="reminder-toast-copy">
      <strong>${esc(item.title)}</strong>
      <p>${esc(item.body || "You have a new workspace notification.")}</p>
      ${item.actor_name || item.task_title ? `<small>${item.actor_name ? `From ${esc(item.actor_name)}` : ""}${item.actor_name && item.task_title ? " · " : ""}${item.task_title ? `Task: ${esc(item.task_title)}` : ""}</small>` : ""}
      <time>${esc(formatTimestamp(item.created_at))}</time>
    </div>
    <div class="reminder-toast-actions">
      <button type="button" data-open-reminder>Open</button>
      <button type="button" data-dismiss-reminder aria-label="Dismiss notification banner">Dismiss</button>
    </div>`;
  toastRoot.append(toast);
  activeNotificationToastIds.add(item.id);
  let removed = false;
  const removeToast = () => {
    if (removed) return;
    removed = true;
    window.clearTimeout(timeout);
    toast.remove();
    activeNotificationToastIds.delete(item.id);
    drainInAppReminders();
  };
  const timeout = window.setTimeout(removeToast, 12_000);
  toast.querySelector("[data-dismiss-reminder]").addEventListener("click", () => {
    removeToast();
  });
  toast.querySelector("[data-open-reminder]").addEventListener("click", async () => {
    try {
      await api(`/api/notifications/${encodeURIComponent(item.id)}/read`, { method: "POST", body: "{}" });
      await openNotificationTarget(item.target_url);
      await refreshNotifications();
    } catch (error) {
      setStatus(`Could not open notification: ${error.message}`);
    } finally {
      removeToast();
    }
  });
  return true;
}

function startNotificationPolling() {
  if (notificationPollTimer) return;
  notificationPollHandler = () => {
    refreshNotifications().catch((error) => {
      setNotificationSyncStatus("error", "Connection interrupted · retrying automatically");
      console.warn("Notification refresh failed:", error.message);
    });
    refreshAnnouncementsBadge().catch((error) => {
      console.warn("Announcement badge refresh failed:", error.message);
    });
  };
  notificationVisibilityHandler = () => {
    if (document.visibilityState === "visible") notificationPollHandler?.();
  };
  notificationPollTimer = window.setInterval(notificationPollHandler, NOTIFICATION_POLL_INTERVAL_MS);
  window.addEventListener("focus", notificationPollHandler);
  window.addEventListener("online", notificationPollHandler);
  document.addEventListener("visibilitychange", notificationVisibilityHandler);
  notificationPollHandler();
}

function stopNotificationPolling() {
  if (notificationPollTimer) window.clearInterval(notificationPollTimer);
  notificationPollTimer = null;
  if (notificationPollHandler) {
    window.removeEventListener("focus", notificationPollHandler);
    window.removeEventListener("online", notificationPollHandler);
  }
  if (notificationVisibilityHandler) {
    document.removeEventListener("visibilitychange", notificationVisibilityHandler);
  }
  notificationPollHandler = null;
  notificationVisibilityHandler = null;
  $("#notification-toasts")?.replaceChildren();
}

function updateAnnouncementsBadge(announcements) {
  const unreadCount = currentUserRole === "super_admin"
    ? 0
    : announcements.filter((item) => !item.read_at && !item.acknowledged_at).length;
  const badge = $("#count-announcements");
  if (!badge) return;
  badge.textContent = String(unreadCount);
  badge.classList.toggle("hidden", unreadCount === 0);
  badge.setAttribute("aria-label", `${unreadCount} unread announcements`);
}

async function refreshAnnouncementsBadge() {
  updateAnnouncementsBadge(await api("/api/announcements"));
}

async function refreshAll() {
  const jobs = [
    refreshBrief(),
    refreshBusinesses(),
    refreshTasks(),
    refreshEvents(),
    refreshActivity(),
    refreshNotifications(),
    refreshAnnouncementsBadge(),
  ];
  if (currentCanManageTasks) jobs.push(refreshApprovals());
  await Promise.all(jobs);
}

async function sendMessage(text) {
  if (!text.trim()) return;
  addBubble("user", text);
  history.push({ role: "user", content: text });
  setStatus("Thinking with Gemini…");
  $("#send").disabled = true;
  try {
    const res = await api("/api/chat", {
      method: "POST",
      body: JSON.stringify({ message: text, history }),
    });
    addBubble("assistant", res.reply || "(empty reply)", res.tools_used);
    history.push({ role: "assistant", content: res.reply || "" });
    await refreshAll();
  } catch (error) {
    addBubble("assistant", "Error: " + error.message);
  } finally {
    setStatus("");
    $("#send").disabled = false;
  }
}

async function refreshSession() {
  try {
    const me = await api("/api/auth/me");
    window.TSLCurrentUser = me.user || null;
    currentUserId = me.user?.id || "";
    currentCanManage = Boolean(me.user?.can_manage_users);
    currentCanManageTasks = Boolean(me.user?.can_manage_tasks);
    currentUserRole = me.user?.role || "operator";
    currentDepartmentIds = me.user?.department_ids || [];
    currentLedDepartmentIds = me.user?.led_department_ids || [];
    $$(".sa-only").forEach((el) => el.classList.toggle("hidden", !currentCanManage));
    $$(".admin-only").forEach((el) => el.classList.toggle("hidden", !currentCanManageTasks));
    document.body.classList.toggle("is-operator", currentUserRole === "operator");
    document.body.classList.toggle("not-sa", !currentCanManage);
    document.body.classList.toggle("not-admin", !currentCanManageTasks);
    const user = me.user || {};
    const label = user.preferred_name || user.display_name || user.username || "";
    const roleName = { super_admin: "Super Admin", admin: "Admin", operator: "Operator" }[currentUserRole];
    const role = roleName ? ` · ${roleName}` : "";
    const el = $("#session-user");
    if (el) el.textContent = label + role;
    const initials = (label.split(/\s+/).filter(Boolean).slice(0, 2).map((part) => part[0]).join("") || "?").toUpperCase();
    const avatar = $("#profile-avatar");
    const avatarImage = $("#profile-avatar-image");
    const profileImageUrl = user.profile_photo_url || "";
    if (avatar) {
      avatar.textContent = initials;
      avatar.classList.toggle("hidden", Boolean(profileImageUrl));
    }
    if (avatarImage) {
      if (profileImageUrl) avatarImage.src = profileImageUrl;
      else avatarImage.removeAttribute("src");
      avatarImage.classList.toggle("hidden", !profileImageUrl);
    }
    const profileName = $("#profile-name");
    if (profileName) profileName.textContent = label;
    const profileDesignation = $("#profile-designation");
    if (profileDesignation) profileDesignation.textContent = user.designation || "";
    $("#profile-toggle")?.setAttribute("aria-label", `Account menu for ${label}`);
    const nameInput = $("#profile-display-name-input");
    if (nameInput) nameInput.value = user.display_name || user.username || "";
    const preferredNameInput = $("#profile-preferred-name-input");
    if (preferredNameInput) preferredNameInput.value = user.preferred_name || "";
    const designationInput = $("#profile-designation-input");
    if (designationInput) designationInput.value = user.designation || "";
    const timezoneInput = $("#profile-timezone-input");
    if (timezoneInput) timezoneInput.value = user.timezone || "UTC";
    const profilePreview = $("#profile-photo-preview");
    const profileInitials = $("#profile-photo-initials");
    if (profilePreview) {
      profilePreview.onerror = () => {
        profilePreview.classList.add("hidden");
        profileInitials?.classList.remove("hidden");
        const status = $("#profile-photo-status");
        if (status) {
          status.textContent = "Saved profile photo could not be loaded.";
          status.dataset.state = "error";
        }
      };
      if (profileImageUrl) profilePreview.src = profileImageUrl;
      else profilePreview.removeAttribute("src");
      profilePreview.classList.toggle("hidden", !profileImageUrl);
    }
    if (avatarImage) {
      avatarImage.onerror = () => {
        avatarImage.classList.add("hidden");
        avatar?.classList.remove("hidden");
      };
    }
    profileInitials?.classList.toggle("hidden", Boolean(profileImageUrl));
    $("#profile-photo-remove")?.classList.toggle("hidden", !profileImageUrl);
    if (profileInitials) profileInitials.textContent = initials;
    const welcome = $("#home-welcome");
    if (welcome) welcome.textContent = label ? `Welcome back, ${label}. Here’s your portfolio at a glance.` : "Your portfolio at a glance";
    window.TSLWorkspace?.onSession(me.user);
    renderBrandSurface();
  } catch {
    // redirect handled in api()
  }
}

async function showPendingTasksOnLogin() {
  if (!currentUserId) return;
  const promptKey = pendingTasksPromptKey();
  try {
    if (sessionStorage.getItem(promptKey) === "1") return;
  } catch {
    // Continue without a cross-page prompt marker when storage is unavailable.
  }

  let tasks;
  try {
    tasks = await api("/api/tasks?view=mine&limit=1000");
  } catch (error) {
    setStatus(`Could not load your pending tasks: ${error.message}`);
    return;
  }

  try {
    sessionStorage.setItem(promptKey, "1");
  } catch {
    // The in-memory modal still works without persistent session storage.
  }

  const pending = tasks.filter((task) => !["done", "cancelled", "archived"].includes(task.status));
  if (!pending.length) return;
  const list = $("#pending-tasks-list");
  const modal = $("#pending-tasks-modal");
  if (!list || !modal) return;

  $("#pending-tasks-title").textContent = `Your pending tasks (${pending.length})`;
  list.innerHTML = pending.map((task) => `
    <button type="button" class="pending-task-item" data-pending-task="${esc(task.id)}">
      <strong>${esc(task.title)}</strong>
      <span>${esc(task.business_name || "Workspace task")} · ${esc(task.status.replace(/_/g, " "))}${task.deadline ? ` · Due ${esc(String(task.deadline).slice(0, 10))}` : ""}</span>
    </button>`).join("");
  modal.classList.remove("hidden");
  modal.querySelector("[data-pending-close]")?.focus();
}

function attachGlobalHandlers() {
  const pendingTasksModal = $("#pending-tasks-modal");
  pendingTasksModal?.addEventListener("click", async (event) => {
    const taskButton = event.target.closest("[data-pending-task]");
    if (taskButton) {
      pendingTasksModal.classList.add("hidden");
      try {
        await window.TSLWorkspace.openTask(taskButton.dataset.pendingTask);
      } catch (error) {
        setStatus(`Could not open task: ${error.message}`);
      }
      return;
    }
    if (event.target === pendingTasksModal || event.target.closest("[data-pending-close]")) {
      pendingTasksModal.classList.add("hidden");
    } else if (event.target.closest("[data-pending-view-all]")) {
      pendingTasksModal.classList.add("hidden");
      setRoute("tasks/mine");
    }
  });
  $("#push-toggle")?.addEventListener("click", togglePushNotifications);
  $("#pwa-install")?.addEventListener("click", async () => {
    if (/iphone|ipad|ipod/i.test(navigator.userAgent) && !deferredInstallPrompt) {
      setPushStatus("In Safari, tap Share, then choose Add to Home Screen.");
      return;
    }
    if (!deferredInstallPrompt) {
      setPushStatus("Use your browser’s Install app option to add this workspace.");
      return;
    }
    deferredInstallPrompt.prompt();
    await deferredInstallPrompt.userChoice;
    deferredInstallPrompt = null;
    $("#pwa-install")?.classList.add("hidden");
  });
  const profileToggle = $("#profile-toggle");
  const profileMenu = $("#profile-menu");
  const setProfileMenu = (open) => {
    profileMenu?.classList.toggle("hidden", !open);
    profileToggle?.setAttribute("aria-expanded", String(open));
  };
  profileToggle?.addEventListener("click", (event) => {
    event.stopPropagation();
    setProfileMenu(profileMenu?.classList.contains("hidden"));
  });
  $("#profile-settings-open")?.addEventListener("click", () => {
    setProfileMenu(false);
    setRoute("profile");
  });
  document.addEventListener("click", (event) => {
    if (!event.target.closest?.(".profile-wrap")) setProfileMenu(false);
    if (!event.target.closest?.(".notification-wrap")) closeNotificationPanel();
  });
  window.addEventListener("storage", (event) => {
    if (event.key !== "tsl.session.logged-out" || !event.newValue) return;
    clearPendingTasksPrompt();
    stopNotificationPolling();
    window.location.href = "/login";
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") {
      setProfileMenu(false);
      closeNotificationPanel();
      $("#event-details-modal")?.classList.add("hidden");
      $("#pending-tasks-modal")?.classList.add("hidden");
    }
  });
  $("#brand-search")?.addEventListener("input", renderBrandSurface);

  $("#profile-form")?.addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const submit = form.querySelector('button[type="submit"]');
    const status = $("#profile-save-status");
    submit.disabled = true;
    status.textContent = "";
    try {
      await api("/api/auth/profile", {
        method: "PATCH",
        body: JSON.stringify({
          display_name: $("#profile-display-name-input").value,
          preferred_name: $("#profile-preferred-name-input").value,
          designation: $("#profile-designation-input").value,
          timezone: $("#profile-timezone-input").value,
        }),
      });
      await refreshSession();
      status.textContent = "Profile updated.";
    } catch (error) {
      status.textContent = `Could not save your profile: ${error.message}`;
    } finally {
      submit.disabled = false;
    }
  });
  $("#profile-photo-choose")?.addEventListener("click", () => $("#profile-photo-file")?.click());
  $("#profile-photo-file")?.addEventListener("change", async (event) => {
    const input = event.currentTarget;
    const file = input.files?.[0];
    if (!file) return;
    const status = $("#profile-photo-status");
    if (!["image/png", "image/jpeg", "image/webp"].includes(file.type)) {
      status.textContent = "Choose a PNG, JPEG, or WebP image.";
      status.dataset.state = "error";
      input.value = "";
      return;
    }
    if (file.size > MAX_LOGO_SIZE) {
      status.textContent = "Profile photos must be 4 MB or smaller.";
      status.dataset.state = "error";
      input.value = "";
      return;
    }
    const button = $("#profile-photo-choose");
    button.disabled = true;
    status.textContent = "Uploading photo…";
    status.dataset.state = "";
    try {
      const body = new FormData();
      body.append("file", file);
      await api("/api/auth/profile/photo", { method: "POST", body });
      await refreshSession();
      status.textContent = "Profile photo updated.";
      status.dataset.state = "";
    } catch (error) {
      status.textContent = `Could not upload photo: ${error.message}`;
      status.dataset.state = "error";
    } finally {
      input.value = "";
      button.disabled = false;
    }
  });
  $("#profile-photo-remove")?.addEventListener("click", async (event) => {
    const button = event.currentTarget;
    const status = $("#profile-photo-status");
    button.disabled = true;
    status.dataset.state = "";
    try {
      await api("/api/auth/profile/photo", { method: "DELETE" });
      await refreshSession();
      status.textContent = "Profile photo removed.";
      status.dataset.state = "";
    } catch (error) {
      status.textContent = `Could not remove photo: ${error.message}`;
      status.dataset.state = "error";
    } finally {
      button.disabled = false;
    }
  });

  $("#composer")?.addEventListener("submit", (event) => {
    event.preventDefault();
    const input = $("#input");
    const text = input.value;
    input.value = "";
    sendMessage(text);
  });
  $$(".quick button").forEach((button) => {
    button.addEventListener("click", () => sendMessage(button.dataset.q || ""));
  });

  $("#btn-add-biz")?.addEventListener("click", openAddBrandModal);
  $("#quick-add-brand")?.addEventListener("click", openAddBrandModal);
  $("#btn-create-board")?.addEventListener("click", openAddBrandModal);
  $("#modal-cancel")?.addEventListener("click", () => $("#modal").classList.add("hidden"));
  $("#biz-logo-file")?.addEventListener("change", (event) => setLogoPreview(event.currentTarget, $("#biz-logo-preview")));

  $("#modal-save")?.addEventListener("click", async () => {
    const name = $("#biz-name").value.trim();
    if (!name) {
      $("#biz-name").focus();
      return;
    }
    const saveButton = $("#modal-save");
    saveButton.disabled = true;
    try {
      const created = await api("/api/businesses", {
        method: "POST",
        body: JSON.stringify({
          name,
          description: $("#biz-desc").value,
          context_md: $("#biz-ctx").value,
        }),
      });
      const logo = $("#biz-logo-file").files?.[0];
      if (logo) await uploadBrandLogo(created.id, logo);
      $("#modal").classList.add("hidden");
      await refreshAll();
      setRoute(`brand/${created.id}`);
    } catch (error) {
      setStatus(`Could not add brand: ${error.message}`);
    } finally {
      saveButton.disabled = false;
    }
  });

  $("#board-close")?.addEventListener("click", () => {
    activeBoard = null;
    setRoute("brands");
  });

  $("#edit-board-details")?.addEventListener("click", () => {
    $("#board-edit-name").value = activeBoard?.name || "";
    $("#board-edit-description").value = activeBoard?.description || "";
    $("#board-logo-file").value = "";
    $("#board-edit-form").classList.toggle("hidden");
  });

  $("#delete-brand")?.addEventListener("click", async (event) => {
    if (!activeBoard) return;
    const business = activeBoard;
    if (!window.confirm(`Permanently delete "${business.name}", all its tasks and related comments, approvals, events, links, notes, and planning data? This cannot be undone.`)) return;
    const button = event.currentTarget;
    button.disabled = true;
    try {
      await api(`/api/businesses/${encodeURIComponent(business.id)}`, { method: "DELETE" });
      activeBoard = null;
      setRoute("brands");
      await refreshAll();
      setStatus(`Brand "${business.name}" and its related records were permanently deleted.`);
    } catch (error) {
      setStatus(`Could not delete brand: ${error.message}`);
    } finally {
      button.disabled = false;
    }
  });

  $("#board-edit-form")?.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!activeBoard) return;
    const submit = event.currentTarget.querySelector("button[type=submit]");
    submit.disabled = true;
    try {
      await api(`/api/businesses/${encodeURIComponent(activeBoard.id)}`, {
        method: "PATCH",
        body: JSON.stringify({
          name: $("#board-edit-name").value,
          description: $("#board-edit-description").value,
        }),
      });
      const file = $("#board-logo-file").files?.[0];
      if (file) await uploadBrandLogo(activeBoard.id, file);
      $("#board-edit-form").classList.add("hidden");
      await refreshAll();
      await openBoard(activeBoard.id);
    } catch (error) {
      $("#board-status").textContent = `Could not update brand: ${error.message}`;
    } finally {
      submit.disabled = false;
    }
  });

  $("#remove-brand-logo")?.addEventListener("click", async () => {
    if (!activeBoard) return;
    try {
      await api(`/api/businesses/${encodeURIComponent(activeBoard.id)}/logo`, {
        method: "DELETE",
      });
      await refreshAll();
      await openBoard(activeBoard.id);
    } catch (error) {
      $("#board-status").textContent = `Could not remove logo: ${error.message}`;
    }
  });

  $("#board-task-form")?.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!activeBoard) return;
    const form = event.currentTarget;
    const submit = form.querySelector("button[type=submit]");
    submit.disabled = true;
    $("#board-status").textContent = "Adding card…";
    try {
      if (!taskChecklistDrafts.board.length) {
        throw new Error("Add at least one checklist item before creating this task.");
      }
      await api("/api/tasks", {
        method: "POST",
        body: JSON.stringify({
          business_id: activeBoard.id,
          title: $("#board-task-title").value.trim(),
          owner: $("#board-task-owner").value,
          deadline: $("#board-task-due").value || null,
          checklist: taskChecklistDrafts.board.map((text) => ({ text, done: false })),
          category: "other",
          status: "open",
          source: "board",
          approver_name: $("#board-task-approver").value.trim(),
          requires_approval: $("#board-task-requires-approval").checked,
          approver_user_id: $("#board-task-approver-user").value || null,
        }),
      });
      $("#board-task-title").value = "";
      $("#board-task-due").value = "";
      taskChecklistDrafts.board = [];
      renderChecklistDraft("board");
      $("#board-task-checklist-input").value = "";
      $("#board-task-approver").value = "";
      $("#board-task-requires-approval").checked = false;
      $("#board-task-approver-user").value = "";
      $("#board-task-approver-user").disabled = true;
      $("#board-status").textContent = "";
      await Promise.all([refreshTasks(), refreshBrief(), refreshActivity()]);
      await openBoard(activeBoard.id);
    } catch (error) {
      $("#board-status").textContent = `Could not add card: ${error.message}`;
    } finally {
      submit.disabled = false;
    }
  });

  $("#schedule-event")?.addEventListener("click", () => openEventModal());
  $("#quick-schedule-event")?.addEventListener("click", () => openEventModal());
  $("#brand-schedule-event")?.addEventListener("click", () => openEventModal(activeBoard?.id || ""));
  $("#event-cancel")?.addEventListener("click", () => $("#event-modal").classList.add("hidden"));
  $("#event-details-close")?.addEventListener("click", () => $("#event-details-modal").classList.add("hidden"));

  $("#event-form")?.addEventListener("submit", async (event) => {
    event.preventDefault();
    const save = $("#event-save");
    save.disabled = true;
    const eventId = $("#event-form").dataset.eventId;
    save.textContent = eventId ? "Saving…" : "Scheduling…";
    $("#event-form-error").textContent = "";
    try {
      const businessIds = [...$("#event-brands").querySelectorAll('input[type="checkbox"]:checked')]
        .map((checkbox) => checkbox.value);
      if (!businessIds.length) {
        throw new Error("Choose at least one participating brand.");
      }
      await api(eventId ? `/api/events/${encodeURIComponent(eventId)}` : "/api/events", {
        method: eventId ? "PATCH" : "POST",
        body: JSON.stringify({
          business_id: businessIds[0],
          business_ids: businessIds,
          title: $("#event-title").value.trim(),
          event_type: $("#event-type").value,
          starts_at: new Date($("#event-start").value).toISOString(),
          ends_at: $("#event-end").value ? new Date($("#event-end").value).toISOString() : null,
          notes: $("#event-notes").value.trim(),
        }),
      });
      setStatus(eventId ? "Event updated" : "Event scheduled");
      $("#event-modal").classList.add("hidden");
      $("#event-form").dataset.eventId = "";
      await refreshEvents();
      refreshNotifications().catch((error) => console.warn("Could not refresh event notifications:", error.message));
    } catch (error) {
      $("#event-form-error").textContent = error.message;
      setStatus(`Could not ${eventId ? "update" : "schedule"} event: ${error.message}`);
    } finally {
      save.disabled = false;
      save.textContent = eventId ? "Save changes" : "Schedule event";
    }
  });

  $("#quick-add-task")?.addEventListener("click", () => openTaskModal().catch((error) => setStatus(`Could not open task form: ${error.message}`)));
  $("#work-add-task")?.addEventListener("click", () => openTaskModal().catch((error) => setStatus(`Could not open task form: ${error.message}`)));
  $("#quick-task-cancel")?.addEventListener("click", () => $("#quick-task-modal").classList.add("hidden"));
  $("#quick-task-form")?.addEventListener("submit", async (event) => {
    event.preventDefault();
    const save = $("#quick-task-save");
    save.disabled = true;
    $("#quick-task-error").textContent = "";
    try {
      if (!taskChecklistDrafts.quick.length) {
        throw new Error("Add at least one checklist item before creating this task.");
      }
      await api("/api/tasks", {
        method: "POST",
        body: JSON.stringify({
          business_id: $("#quick-task-brand").value,
          title: $("#quick-task-name").value.trim(),
          deadline: $("#quick-task-due").value || null,
          checklist: taskChecklistDrafts.quick.map((text) => ({ text, done: false })),
          department_id: $("#quick-task-department")?.value || null,
          status: "open",
          category: "other",
          owner: "me",
          source: "manual",
          approver_name: $("#quick-task-approver").value.trim(),
          requires_approval: $("#quick-task-requires-approval").checked,
          approver_user_id: $("#quick-task-approver-user").value || null,
          creatives_required: Number($("#quick-task-creatives-required")?.value || 0),
        }),
      });

      $("#quick-task-modal").classList.add("hidden");
      await Promise.all([refreshTasks(), refreshBrief(), refreshActivity()]);
      $("#quick-task-approver").value = "";
      $("#quick-task-requires-approval").checked = false;
      $("#quick-task-approver-user").value = "";
      $("#quick-task-approver-user").disabled = true;
      $("#quick-task-creatives-required").value = "0";
    } catch (error) {
      $("#quick-task-error").textContent = error.message;
    } finally {
      save.disabled = false;
    }
  });
  for (const kind of ["quick", "board"]) {
    $(`#${kind}-task-checklist-add`)?.addEventListener("click", () => {
      if (!addChecklistDraftItem(kind)) {
        setStatus("Checklist items cannot be blank.");
      }
    });
    $(`#${kind}-task-checklist-input`)?.addEventListener("keydown", (event) => {
      if (event.key === "Enter") {
        event.preventDefault();
        addChecklistDraftItem(kind);
      }
    });
  }

  $("#calendar-open")?.addEventListener("click", () => {
    refreshEvents().catch((error) => setStatus(`Could not refresh events: ${error.message}`));
  });

  $("#notification-toggle")?.addEventListener("click", async () => {
    const panel = $("#notification-panel");
    const isOpen = panel.classList.contains("hidden");
    panel.classList.toggle("hidden", !isOpen);
    $("#notification-toggle").setAttribute("aria-expanded", String(isOpen));
    if (isOpen) {
      try {
        await refreshNotifications();
      } catch (error) {
        $("#notification-list").textContent = `Could not load notifications: ${error.message}`;
      }
    }
  });

  $("#notification-sound")?.addEventListener("change", async (event) => {
    const enabled = event.currentTarget.checked;
    try {
      const result = await api("/api/notifications/sound", {
        method: "PUT",
        body: JSON.stringify({ enabled }),
      });
      notificationSoundEnabled = result.sound_enabled;
      unlockNotificationAudio();
    } catch (error) {
      event.currentTarget.checked = !enabled;
      setStatus(`Could not save sound preference: ${error.message}`);
    }
  });

  $("#btn-import-biz")?.addEventListener("click", () => $("#import-modal").classList.remove("hidden"));
  $("#import-cancel")?.addEventListener("click", () => $("#import-modal").classList.add("hidden"));
  $("#import-save")?.addEventListener("click", async () => {
    const markdown = $("#import-md").value;
    if (!markdown.trim()) {
      setStatus("Paste brand brief markdown first.");
      return;
    }
    setStatus("Importing brands…");
    try {
      const res = await api("/api/businesses/import", {
        method: "POST",
        body: JSON.stringify({ markdown, skip_existing_names: true }),
      });
      $("#import-modal").classList.add("hidden");
      $("#import-md").value = "";
      addBubble(
        "assistant",
        `Imported ${res.created_count} brand(s)` +
          (res.skipped?.length ? ` (skipped existing: ${res.skipped.join(", ")})` : "") +
          "."
      );
      await refreshAll();
    } catch (error) {
      addBubble("assistant", "Import error: " + error.message);
    } finally {
      setStatus("");
    }
  });

  $("#btn-emails")?.addEventListener("click", async () => {
    setStatus("Fetching Gmail signals…");
    try {
      const data = await api("/api/google/emails");
      const n = data.proposed_actions?.length || 0;
      await refreshGoogle();
      setPullMessage(`Email pull OK — ${data.emails?.length || 0} messages. ${n} look actionable.`);
    } catch (error) {
      await refreshGoogle().catch(() => {});
      setPullMessage("Gmail: " + error.message);
    } finally {
      setStatus("");
    }
  });

  $("#btn-cal")?.addEventListener("click", async () => {
    setStatus("Fetching calendar…");
    try {
      const data = await api("/api/google/calendar");
      await refreshGoogle();
      setPullMessage(`Calendar pull OK — ${(data.events || []).length} upcoming events.`);
    } catch (error) {
      await refreshGoogle().catch(() => {});
      setPullMessage("Calendar: " + error.message);
    } finally {
      setStatus("");
    }
  });

  $("#btn-drive")?.addEventListener("click", async () => {
    const button = $("#btn-drive");
    setStatus("Fetching Google Drive files…");
    button.disabled = true;
    try {
      const data = await api("/api/google/drive?max_results=10");
      await refreshGoogle();
      addBubble("assistant", `Google Drive pull OK — ${data.count || 0} recent file(s) fetched.`);
    } catch (error) {
      addBubble("assistant", "Google Drive: " + error.message);
      await refreshGoogle();
    } finally {
      button.disabled = false;
      setStatus("");
    }
  });

  $("#btn-drive-import")?.addEventListener("click", async () => {
    const button = $("#btn-drive-import");
    setStatus("Matching brand folders and loading source links…");
    button.disabled = true;
    try {
      const data = await api("/api/google/drive/import", { method: "POST" });
      await Promise.all([refreshBusinesses(), refreshGoogle()]);
      addBubble("assistant", `Drive import finished — ${data.updated_count || 0} brand context(s) updated.`);
    } catch (error) {
      addBubble("assistant", "Google Drive import: " + error.message);
      await refreshGoogle();
    } finally {
      button.disabled = false;
      setStatus("");
    }
  });

  $("#btn-google-sheet-save")?.addEventListener("click", async () => {
    const status = $("#google-sheet-status");
    const spreadsheetUrl = $("#google-sheet-url")?.value.trim();
    if (!spreadsheetUrl) {
      if (status) {
        status.textContent = "Enter a public Google Sheet URL first.";
        status.className = "pull-never google-status";
      }
      return;
    }
    setGoogleSheetButtonsDisabled(true);
    if (status) {
      status.textContent = "Saving Sheet URL…";
      status.className = "muted google-status";
    }
    try {
      const settings = await api("/api/google/sheets/settings", {
        method: "PUT",
        body: JSON.stringify({ spreadsheet_url: spreadsheetUrl }),
      });
      const input = $("#google-sheet-url");
      if (input) input.value = settings.spreadsheet_url;
      if (status) {
        status.textContent = "Sheet URL saved.";
        status.className = "pull-ok google-status";
      }
    } catch (error) {
      if (status) {
        status.textContent = `Could not save Sheet URL: ${error.message}`;
        status.className = "pull-never google-status";
      }
    } finally {
      setGoogleSheetButtonsDisabled(false);
    }
  });

  $("#btn-google-sheet-import")?.addEventListener("click", async () => {
    const status = $("#google-sheet-status");
    const spreadsheetUrl = $("#google-sheet-url")?.value.trim();
    if (!spreadsheetUrl) {
      if (status) {
        status.textContent = "Enter a public Google Sheet URL before syncing.";
        status.className = "pull-never google-status";
      }
      return;
    }
    setGoogleSheetButtonsDisabled(true);
    if (status) {
      status.textContent = "Saving URL and syncing milestones and posting plans…";
      status.className = "muted google-status";
    }
    try {
      await api("/api/google/sheets/settings", {
        method: "PUT",
        body: JSON.stringify({ spreadsheet_url: spreadsheetUrl }),
      });
      const result = await api("/api/google/sheets/import", { method: "POST" });
      if (status) {
        status.textContent = formatGoogleSheetImportResult(result);
        status.className = "pull-ok google-status";
      }
      await Promise.all([refreshTasks(), refreshEvents(), refreshBrief(), refreshActivity()]);
    } catch (error) {
      if (status) {
        status.textContent = `Sheet import failed: ${error.message}`;
        status.className = "pull-never google-status";
      }
    } finally {
      setGoogleSheetButtonsDisabled(false);
    }
  });

  $("#btn-logout")?.addEventListener("click", async () => {
    stopNotificationPolling();
    clearPendingTasksPrompt();
    try {
      await removePushSubscriptionForLogout();
    } catch (error) {
      console.warn("Could not remove push subscription during logout:", error.message);
    }
    try {
      localStorage.setItem("tsl.session.logged-out", String(Date.now()));
    } catch { /* the server logout still invalidates the session */ }
    try {
      await api("/api/auth/logout", { method: "POST", body: "{}" });
    } catch {
      // ignore
    }
    window.location.href = "/login";
  });

  $("#btn-google-disconnect")?.addEventListener("click", async () => {
    try {
      await api("/api/google/disconnect", { method: "POST", body: "{}" });
      await refreshGoogle();
      addBubble("assistant", "Google disconnected for your account.");
    } catch (error) {
      addBubble("assistant", "Disconnect failed: " + error.message);
    }
  });
}

let slackState = { threadTs: "", channel: "", conversations: [], timer: null, connected: false, unread: {}, teamName: "", unreadSeen: null, pollTimer: null };

function stopSlackPolling() {
  clearInterval(slackState.timer);
  slackState.timer = null;
}

function slackInitials(name) {
  const parts = String(name || "?").replace(/^[#@]/, "").trim().split(/\s+/);
  return ((parts[0]?.[0] || "?") + (parts.length > 1 ? parts[parts.length - 1][0] : "")).toUpperCase();
}

function slackColor(name) {
  let hash = 0;
  for (const ch of String(name)) hash = (hash * 31 + ch.charCodeAt(0)) >>> 0;
  return `hsl(${hash % 360} 45% 42%)`;
}

function slackEmoji(name) {
  return (window.SLACK_EMOJI_FLAT || {})[String(name).split("::")[0]] || "";
}

function formatSlackText(text) {
  return esc(text)
    .replace(/:([a-z0-9_+\-]+(?:::skin-tone-\d)?):/g, (match, name) => slackEmoji(name) || match)
    .replace(/&lt;(https?:\/\/[^|&]+?)\|([^&]*?)&gt;/g, '<a href="$1" target="_blank" rel="noopener noreferrer">$2</a>')
    .replace(/&lt;(https?:\/\/[^&]+?)&gt;/g, '<a href="$1" target="_blank" rel="noopener noreferrer">$1</a>')
    .replace(/&lt;#[A-Z0-9]+\|([^&]*?)&gt;/g, "#$1")
    .replace(/&lt;!(here|channel|everyone)[^&]*?&gt;/g, "@$1")
    .replace(/```([\s\S]+?)```/g, "<pre>$1</pre>")
    .replace(/`([^`\n]+)`/g, "<code>$1</code>")
    .replace(/(^|\s)\*([^*\n]+)\*(?=\s|$|[.,!?])/g, "$1<strong>$2</strong>")
    .replace(/(^|\s)_([^_\n]+)_(?=\s|$|[.,!?])/g, "$1<em>$2</em>");
}

function slackKindTag(kind) {
  return { channel: "#", private: "🔒", group: "◈", dm: "" }[kind] || "";
}

function renderSlackConversations() {
  const filter = ($("#slack-filter")?.value || "").toLowerCase();
  const items = slackState.conversations.filter((c) => c.name.toLowerCase().includes(filter));
  const target = $("#slack-conversations");
  if (!items.length) {
    target.innerHTML = `<p class="muted">No conversations found.</p>`;
    return;
  }
  target.innerHTML = items.map((c) => {
    const count = slackState.unread[c.id]?.count || 0;
    const tag = slackKindTag(c.kind);
    const prefix = c.kind === "dm" ? `<span class="slack-dot"></span>` : tag ? `<span class="slack-kind">${tag}</span> ` : "";
    const label = c.kind === "channel" ? esc(c.name) : `${prefix}${esc(c.name)}`;
    return `<button type="button" class="slack-conv${c.id === slackState.channel ? " active" : ""}${count ? " unread" : ""}" data-conv="${esc(c.id)}" data-name="${esc(c.name)}"><span class="slack-conv-name">${label}</span>${count ? `<span class="slack-badge">${count > 9 ? "9+" : count}</span>` : ""}</button>`;
  }).join("");
}

function bumpSlackConversation(channelId, ts) {
  const index = slackState.conversations.findIndex((c) => c.id === channelId);
  if (index < 0) return;
  const [conv] = slackState.conversations.splice(index, 1);
  if (ts && Number(ts) > Number(conv.last_ts || 0)) conv.last_ts = String(ts);
  const convTs = Number(conv.last_ts || 0);
  let insertAt = slackState.conversations.length;
  for (let i = 0; i < slackState.conversations.length; i += 1) {
    if (convTs > Number(slackState.conversations[i].last_ts || 0)) {
      insertAt = i;
      break;
    }
  }
  slackState.conversations.splice(insertAt, 0, conv);
  if (currentRoute().view === "chat" && !$("#slack-app")?.classList.contains("hidden")) {
    renderSlackConversations();
  }
}

function renderSlackFiles(files) {
  if (!files?.length) return "";
  const proxy = (u, dl) => `/api/slack/file?url=${encodeURIComponent(u)}${dl ? "&download=true" : ""}`;
  return `<div class="slack-files">${files.map((f) => {
    const type = f.mimetype || "";
    if (type.startsWith("image/") && !type.includes("svg")) {
      return `<a href="${esc(proxy(f.url))}" target="_blank" rel="noopener"><img class="slack-img" loading="lazy" alt="${esc(f.name)}" src="${esc(proxy(f.thumb || f.url))}" /></a>`;
    }
    if (type.startsWith("video/")) return `<video class="slack-img" controls preload="metadata" src="${esc(proxy(f.url))}"></video>`;
    if (type.startsWith("audio/")) return `<audio controls src="${esc(proxy(f.url))}"></audio>`;
    const kb = f.size ? ` · ${f.size > 1048576 ? (f.size / 1048576).toFixed(1) + " MB" : Math.max(1, Math.round(f.size / 1024)) + " KB"}` : "";
    return `<a class="slack-file" href="${esc(proxy(f.url, true))}">📎 <span>${esc(f.name)}</span><small>${esc(kb)}</small></a>`;
  }).join("")}</div>`;
}

function slackAvatar(m) {
  if (m.avatar) return `<img class="slack-avatar" alt="" src="${esc(m.avatar)}" />`;
  return `<span class="slack-avatar" style="background:${slackColor(m.user)}">${esc(slackInitials(m.user))}</span>`;
}

function slackThreadLink(m, inThread) {
  if (inThread || !m.reply_count) return "";
  return `<button type="button" class="slack-replies" data-thread="${esc(m.ts)}">💬 ${m.reply_count} ${m.reply_count === 1 ? "reply" : "replies"}</button>`;
}

function slackReactions(m) {
  if (!m.reactions?.length) return "";
  return `<div class="slack-reactions">${m.reactions.map((r) => `<button type="button" class="slack-reaction${r.me ? " me" : ""}" data-react="${esc(r.name)}" data-ts="${esc(m.ts)}" data-me="${r.me ? 1 : 0}">${esc(slackEmoji(r.name) || `:${r.name}:`)} <span>${r.count}</span></button>`).join("")}</div>`;
}

function slackActions(m, inThread) {
  const reply = inThread ? "" : `<button type="button" data-thread="${esc(m.ts)}" title="Reply in thread">↪ Reply</button>`;
  return `<div class="slack-reply-btn"><button type="button" data-add-react="${esc(m.ts)}" title="Add reaction">😊</button>${reply}</div>`;
}

function renderSlackMessages(messages, inThread = false) {
  let html = "";
  let lastDay = "";
  let lastUser = "";
  let lastTime = 0;
  messages.forEach((m) => {
    const date = new Date(Number(m.ts) * 1000);
    const day = date.toDateString();
    if (day !== lastDay) {
      const label = day === new Date().toDateString() ? "Today" : date.toLocaleDateString(undefined, { weekday: "long", month: "long", day: "numeric" });
      html += `<div class="slack-day"><span>${esc(label)}</span></div>`;
      lastDay = day;
      lastUser = "";
    }
    const time = date.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
    const grouped = m.user === lastUser && Number(m.ts) - lastTime < 300;
    if (grouped) {
      html += `<div class="slack-msg grouped"><span class="slack-hover-time">${esc(time)}</span><div class="slack-body"><p>${formatSlackText(m.text)}</p>${renderSlackFiles(m.files)}${slackReactions(m)}${slackThreadLink(m, inThread)}</div>${slackActions(m, inThread)}</div>`;
    } else {
      html += `<div class="slack-msg">${slackAvatar(m)}<div class="slack-body"><div class="slack-head"><strong>${esc(m.user)}</strong><span class="slack-time">${esc(time)}</span></div><p>${formatSlackText(m.text)}</p>${renderSlackFiles(m.files)}${slackReactions(m)}${slackThreadLink(m, inThread)}</div>${slackActions(m, inThread)}</div>`;
    }
    lastUser = m.user;
    lastTime = Number(m.ts);
  });
  return html;
}

async function loadSlackMessages({ scroll = false } = {}) {
  if (!slackState.channel) return;
  const channel = slackState.channel;
  const box = $("#slack-messages");
  try {
    const messages = await api(`/api/slack/messages?channel=${encodeURIComponent(channel)}`);
    if (channel !== slackState.channel) return;
    const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 80;
    box.innerHTML = messages.length ? renderSlackMessages(messages) : `<p class="muted slack-empty">No messages yet. Say hello!</p>`;
    if (scroll || atBottom) box.scrollTop = box.scrollHeight;
    if (slackState.unread[channel]) {
      delete slackState.unread[channel];
      renderSlackConversations();
      updateSlackNavBadge();
    }
  } catch (error) {
    box.innerHTML = `<p class="form-error">Could not load messages: ${esc(error.message)}</p>`;
  }
}

let emojiPickerHandler = null;

function closeEmojiPicker() {
  $("#emoji-picker").classList.add("hidden");
  emojiPickerHandler = null;
}

function openEmojiPicker(anchor, handler) {
  const picker = $("#emoji-picker");
  emojiPickerHandler = handler;
  const groups = window.SLACK_EMOJI || {};
  picker.innerHTML = `<input type="search" class="emoji-search" placeholder="Search emoji" aria-label="Search emoji" /><div class="emoji-grid">${Object.entries(groups).map(([group, items]) => `<h5>${esc(group)}</h5><div>${Object.entries(items).map(([name, char]) => `<button type="button" data-emoji-name="${esc(name)}" data-char="${esc(char)}" title=":${esc(name)}:">${char}</button>`).join("")}</div>`).join("")}</div>`;
  picker.classList.remove("hidden");
  const rect = anchor.getBoundingClientRect();
  const width = picker.offsetWidth;
  const height = picker.offsetHeight;
  picker.style.left = `${Math.max(8, Math.min(rect.left, window.innerWidth - width - 8))}px`;
  picker.style.top = `${rect.top - height - 8 > 8 ? rect.top - height - 8 : Math.min(rect.bottom + 8, window.innerHeight - height - 8)}px`;
  picker.querySelector(".emoji-search").focus();
}

function filterEmojiPicker(term) {
  const q = term.trim().toLowerCase();
  $("#emoji-picker").querySelectorAll(".emoji-grid button").forEach((b) => {
    b.classList.toggle("hidden", !!q && !b.dataset.emojiName.includes(q));
  });
  $("#emoji-picker").querySelectorAll(".emoji-grid h5").forEach((h) => h.classList.toggle("hidden", !!q));
}

function insertAtCursor(input, text) {
  const start = input.selectionStart ?? input.value.length;
  const end = input.selectionEnd ?? input.value.length;
  input.value = input.value.slice(0, start) + text + input.value.slice(end);
  input.focus();
  input.setSelectionRange(start + text.length, start + text.length);
}

async function toggleSlackReaction(ts, name, remove) {
  try {
    await api("/api/slack/reactions", {
      method: "POST",
      body: JSON.stringify({ channel: slackState.channel, ts, name, remove }),
    });
    await loadSlackMessages();
    await loadSlackThread();
  } catch (error) {
    setStatus(`Could not update reaction: ${error.message}`);
  }
}

async function uploadSlackFile(file, target) {
  if (!file || !slackState.channel) {
    if (file) setStatus("Select a conversation first.");
    return;
  }
  const inThread = target === "thread" && slackState.threadTs;
  const input = $(inThread ? "#slack-thread-input" : "#slack-input");
  const form = new FormData();
  form.append("channel", slackState.channel);
  form.append("comment", input.value.trim());
  if (inThread) form.append("thread_ts", slackState.threadTs);
  form.append("file", file);
  setStatus(`Uploading ${file.name}…`);
  try {
    await api("/api/slack/upload", { method: "POST", body: form });
    bumpSlackConversation(slackState.channel, Date.now() / 1000);
    input.value = "";
    setStatus(`Sent ${file.name}.`);
    await loadSlackMessages({ scroll: true });
    if (inThread) await loadSlackThread({ scroll: true });
  } catch (error) {
    setStatus(`Could not upload file: ${error.message}`);
  }
}

async function openSlackThread(ts) {
  slackState.threadTs = ts;
  const panel = $("#slack-thread-panel");
  panel.classList.remove("hidden");
  $("#slack-app").classList.add("with-thread");
  await loadSlackThread({ scroll: true });
  $("#slack-thread-input").focus();
}

function closeSlackThread() {
  slackState.threadTs = "";
  $("#slack-thread-panel").classList.add("hidden");
  $("#slack-app").classList.remove("with-thread");
}

async function loadSlackThread({ scroll = false } = {}) {
  if (!slackState.threadTs) return;
  const box = $("#slack-thread-messages");
  try {
    const messages = await api(`/api/slack/replies?channel=${encodeURIComponent(slackState.channel)}&ts=${encodeURIComponent(slackState.threadTs)}`);
    const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 80;
    box.innerHTML = renderSlackMessages(messages, true);
    if (scroll || atBottom) box.scrollTop = box.scrollHeight;
  } catch (error) {
    box.innerHTML = `<p class="form-error">Could not load thread: ${esc(error.message)}</p>`;
  }
}

function selectSlackConversation(id, name) {
  closeSlackThread();
  slackState.channel = id;
  const conv = slackState.conversations.find((c) => c.id === id);
  $("#slack-thread-title").textContent = name;
  $("#slack-input").disabled = false;
  $("#slack-input").placeholder = `Message ${conv?.kind === "channel" ? "#" + name.replace(/^#/, "") : name}`;
  $("#slack-form button[type=submit]").disabled = false;
  $("#slack-messages").innerHTML = `<p class="muted slack-empty">Loading…</p>`;
  renderSlackConversations();
  loadSlackMessages({ scroll: true });
  $("#slack-input").focus();
}

function updateSlackNavBadge() {
  const total = Object.values(slackState.unread).reduce((sum, u) => sum + u.count, 0);
  document.querySelectorAll('[href="#chat"]').forEach((link) => {
    let badge = link.querySelector(".slack-nav-badge");
    if (!total) {
      badge?.remove();
      return;
    }
    if (!badge) {
      badge = document.createElement("span");
      badge.className = "slack-nav-badge";
      link.appendChild(badge);
    }
    badge.textContent = total > 99 ? "99+" : String(total);
  });
}

async function showSlackDesktopNotification(info) {
  if (!("Notification" in window) || Notification.permission !== "granted") return;
  const where = info.kind === "dm" ? "" : ` in ${info.kind === "channel" ? "#" : ""}${info.name}`;
  try {
    if (await pwaRegistration?.pushManager.getSubscription()) return;
    const n = new Notification(`Slack: ${info.user}${where}`, { body: info.text, tag: `slack-${info.ts}` });
    n.onclick = () => {
      window.focus();
      setRoute("chat");
      n.close();
    };
  } catch (error) {
    console.warn("Desktop notification failed:", error);
  }
}

async function pollSlackUnread() {
  if (!slackState.connected || slackUnreadPollInFlight) return;
  slackUnreadPollInFlight = true;
  try {
    const data = await api("/api/slack/unread");
    const next = data.items || {};
    const seen = slackState.unreadSeen;
    let fresh = false;
    for (const [cid, info] of Object.entries(next)) {
      if (seen && seen[cid] !== info.ts && cid !== slackState.channel) {
        fresh = true;
        showSlackDesktopNotification(info);
      }
    }
    slackState.unreadSeen = Object.fromEntries(Object.entries(next).map(([cid, info]) => [cid, info.ts]));
    slackState.unread = next;
    Object.entries(next).forEach(([cid, info]) => bumpSlackConversation(cid, info.ts));
    updateSlackNavBadge();
    if (currentRoute().view === "chat" && !$("#slack-app").classList.contains("hidden")) renderSlackConversations();
    if (fresh) {
      await refreshNotifications();
      playNotificationSound();
    }
  } catch (error) {
    console.warn("Slack unread check failed:", error.message);
  } finally {
    slackUnreadPollInFlight = false;
  }
}

async function initSlackView() {
  const connect = $("#slack-connect");
  const app = $("#slack-app");
  const disconnect = $("#slack-disconnect");
  stopSlackPolling();
  let st;
  try {
    st = await api("/api/slack/status");
  } catch (error) {
    connect.classList.remove("hidden");
    app.classList.add("hidden");
    connect.innerHTML = `<p class="form-error">Could not load Slack status: ${esc(error.message)}</p>`;
    return;
  }
  slackState.connected = st.connected;
  slackState.teamName = st.team_name || "";
  disconnect.classList.toggle("hidden", !st.connected);
  if (!st.connected) {
    app.classList.add("hidden");
    connect.classList.remove("hidden");
    connect.innerHTML = st.configured
      ? `${st.connection_error ? `<p class="form-error">${esc(st.connection_error)}</p>` : ""}<h3>${st.connection_error ? "Reconnect your Slack" : "Connect your Slack"}</h3><p class="muted">Sign in with Slack once to read and send messages here. Your connection is private to you.</p><a class="btn-connect" href="/api/slack/auth">${st.connection_error ? "Reconnect Slack" : "Connect Slack"}</a>`
      : `<h3>Slack isn't set up yet</h3><p class="muted">An admin needs to add <code>SLACK_CLIENT_ID</code> and <code>SLACK_CLIENT_SECRET</code> to the server <code>.env</code> (see README), then restart.</p>`;
    return;
  }
  connect.classList.add("hidden");
  app.classList.remove("hidden");
  $("#slack-team").textContent = slackState.teamName || "Slack";
  if ("Notification" in window && Notification.permission === "default") {
    Notification.requestPermission().catch(() => {});
  }
  $("#slack-conversations").innerHTML = `<p class="muted">Loading…</p>`;
  try {
    slackState.conversations = await api("/api/slack/conversations");
    renderSlackConversations();
  } catch (error) {
    $("#slack-conversations").innerHTML = `<p class="form-error">${esc(error.message)}</p>`;
    return;
  }
  pollSlackUnread();
  slackState.timer = setInterval(() => {
    if (currentRoute().view === "chat" && !document.hidden) {
      loadSlackMessages();
      loadSlackThread();
    }
  }, 5000);
}

async function startSlackBackgroundPolling() {
  try {
    const st = await api("/api/slack/status");
    slackState.connected = st.connected;
  } catch (error) {
    return;
  }
  pollSlackUnread();
  slackState.pollTimer = setInterval(pollSlackUnread, 15000);
}

function bindSlackHandlers() {
  $("#slack-filter")?.addEventListener("input", renderSlackConversations);
  $("#slack-conversations")?.addEventListener("click", (event) => {
    const btn = event.target.closest("[data-conv]");
    if (btn) selectSlackConversation(btn.dataset.conv, btn.dataset.name);
  });
  const messageClicks = (event) => {
    const thread = event.target.closest("[data-thread]");
    if (thread) return openSlackThread(thread.dataset.thread);
    const chip = event.target.closest("[data-react]");
    if (chip) return toggleSlackReaction(chip.dataset.ts, chip.dataset.react, chip.dataset.me === "1");
    const add = event.target.closest("[data-add-react]");
    if (add) {
      event.stopPropagation();
      openEmojiPicker(add, (name) => toggleSlackReaction(add.dataset.addReact, name, false));
    }
  };
  $("#slack-messages")?.addEventListener("click", messageClicks);
  $("#slack-thread-messages")?.addEventListener("click", messageClicks);
  document.querySelectorAll("[data-emoji]").forEach((btn) => {
    btn.addEventListener("click", (event) => {
      event.stopPropagation();
      const input = $(btn.dataset.emoji === "thread" ? "#slack-thread-input" : "#slack-input");
      if (input.disabled) return;
      openEmojiPicker(btn, (name, char) => insertAtCursor(input, char));
    });
  });
  const picker = $("#emoji-picker");
  picker?.addEventListener("click", (event) => {
    event.stopPropagation();
    const btn = event.target.closest("[data-emoji-name]");
    if (!btn) return;
    const handler = emojiPickerHandler;
    closeEmojiPicker();
    handler?.(btn.dataset.emojiName, btn.dataset.char);
  });
  picker?.addEventListener("input", (event) => {
    if (event.target.classList.contains("emoji-search")) filterEmojiPicker(event.target.value);
  });
  document.addEventListener("click", closeEmojiPicker);
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") closeEmojiPicker();
  });
  let attachTarget = "main";
  document.querySelectorAll("[data-attach]").forEach((btn) => {
    btn.addEventListener("click", () => {
      if (!slackState.channel) return setStatus("Select a conversation first.");
      attachTarget = btn.dataset.attach;
      $("#slack-file-input").click();
    });
  });
  $("#slack-file-input")?.addEventListener("change", (event) => {
    const file = event.target.files[0];
    event.target.value = "";
    uploadSlackFile(file, attachTarget);
  });
  [["#slack-input", "main"], ["#slack-thread-input", "thread"]].forEach(([selector, target]) => {
    $(selector)?.addEventListener("paste", (event) => {
      const file = Array.from(event.clipboardData?.files || [])[0];
      if (file) {
        event.preventDefault();
        uploadSlackFile(file, target);
      }
    });
  });
  $("#slack-app")?.addEventListener("dragover", (event) => event.preventDefault());
  $("#slack-app")?.addEventListener("drop", (event) => {
    const file = event.dataTransfer?.files?.[0];
    if (!file) return;
    event.preventDefault();
    uploadSlackFile(file, event.target.closest("#slack-thread-panel") ? "thread" : "main");
  });
  $("#slack-thread-close")?.addEventListener("click", closeSlackThread);
  $("#slack-thread-form")?.addEventListener("submit", async (event) => {
    event.preventDefault();
    const input = $("#slack-thread-input");
    const text = input.value.trim();
    if (!text || !slackState.threadTs) return;
    input.disabled = true;
    try {
      const sent = await api("/api/slack/messages", {
        method: "POST",
        body: JSON.stringify({ channel: slackState.channel, text, thread_ts: slackState.threadTs }),
      });
      bumpSlackConversation(slackState.channel, sent?.ts || Date.now() / 1000);
      input.value = "";
      await loadSlackThread({ scroll: true });
      await loadSlackMessages();
    } catch (error) {
      setStatus(`Could not send reply: ${error.message}`);
    } finally {
      input.disabled = false;
      input.focus();
    }
  });
  $("#slack-form")?.addEventListener("submit", async (event) => {
    event.preventDefault();
    const input = $("#slack-input");
    const text = input.value.trim();
    if (!text || !slackState.channel) return;
    input.disabled = true;
    try {
      const sent = await api("/api/slack/messages", {
        method: "POST",
        body: JSON.stringify({ channel: slackState.channel, text }),
      });
      bumpSlackConversation(slackState.channel, sent?.ts || Date.now() / 1000);
      input.value = "";
      await loadSlackMessages({ scroll: true });
    } catch (error) {
      setStatus(`Could not send message: ${error.message}`);
    } finally {
      input.disabled = false;
      input.focus();
    }
  });
  $("#slack-disconnect")?.addEventListener("click", async () => {
    if (!confirm("Disconnect your Slack account from this workspace?")) return;
    try {
      await api("/api/slack/disconnect", { method: "POST" });
      slackState.channel = "";
      slackState.unread = {};
      slackState.unreadSeen = null;
      updateSlackNavBadge();
      await initSlackView();
    } catch (error) {
      setStatus(`Could not disconnect: ${error.message}`);
    }
  });
}

function localDateValue(date = new Date()) {
  const pad = (n) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
}

function formatClock(value) {
  const date = parseUtc(value);
  return Number.isNaN(date.getTime()) ? "" : date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

async function refreshTimeLog() {
  const errorEl = $("#timelog-error");
  if (errorEl) {
    errorEl.hidden = true;
    errorEl.textContent = "";
  }
  try {
    await loadTimeLog();
  } catch (error) {
    if (errorEl) {
      errorEl.textContent = `Could not load time log: ${error.message}`;
      errorEl.hidden = false;
    }
    $("#timelog-summary").innerHTML = "";
    $("#timelog-tasks").innerHTML = `<p class="empty-state">Time log data is unavailable.</p>`;
    $("#timelog-entries").innerHTML = "";
    setStatus(error.message);
  }
}

async function loadTimeLog() {
  const dateInput = $("#timelog-date");
  const departmentSelect = $("#timelog-department");
  const userSelect = $("#timelog-user");
  if (!dateInput || !userSelect) return;
  if (!dateInput.value) dateInput.value = localDateValue();
  const canSeeTeam = currentUserRole === "super_admin"
    || currentLedDepartmentIds.length > 0
    || (currentUserRole === "admin" && currentDepartmentIds.length > 0);
  const departmentLabel = $("#timelog-department-label");
  if (departmentLabel) departmentLabel.classList.toggle("hidden", !canSeeTeam);

  if (canSeeTeam && !timeLogDepartments.length) {
    const departments = await api("/api/departments");
    const allowed = currentUserRole === "super_admin"
      ? departments
      : departments.filter((department) => (currentLedDepartmentIds.length
        ? currentLedDepartmentIds
        : currentDepartmentIds).includes(department.id));
    timeLogDepartments = allowed;
    if (departmentSelect) {
      const current = departmentSelect.value;
      departmentSelect.innerHTML = currentUserRole === "super_admin"
        ? `<option value="all">All departments</option>${allowed.map((department) => `<option value="${esc(department.id)}">${esc(department.name)}</option>`).join("")}`
        : allowed.map((department) => `<option value="${esc(department.id)}">${esc(department.name)}</option>`).join("");
      departmentSelect.value = allowed.some((department) => department.id === current)
        ? current
        : (currentUserRole === "super_admin" ? "all" : allowed[0]?.id || "");
    }
  }
  const departmentId = departmentSelect?.value || "";
  const selectedDepartment = timeLogDepartments.find((department) => department.id === departmentId);
  if (canSeeTeam && departmentId && departmentId !== "all") {
    const members = await api(`/api/departments/${encodeURIComponent(departmentId)}/members`);
    timeLogMembers = members.filter((member) => member.status === "active");
  } else if (currentUserRole === "super_admin") {
    if (!teamMembers.length) teamMembers = await api("/api/team/members");
    timeLogMembers = teamMembers;
  } else {
    timeLogMembers = [];
  }
  const previousUser = userSelect.value;
  if (canSeeTeam) {
    const audience = currentUserRole === "super_admin" && departmentId === "all"
      ? "Everyone"
      : `Everyone in ${selectedDepartment?.name || "department"}`;
    userSelect.innerHTML = `<option value="all">${esc(audience)}</option>${timeLogMembers
      .map((member) => `<option value="${esc(member.id)}">${esc(member.display_name)}${member.id === currentUserId ? " (me)" : ""}</option>`)
      .join("")}`;
    userSelect.disabled = false;
    userSelect.value = Array.from(userSelect.options).some((option) => option.value === previousUser)
      ? previousUser
      : "all";
  } else {
    if (!teamMembers.length) teamMembers = await api("/api/team/members");
    userSelect.innerHTML = teamMembers.filter((member) => member.id === currentUserId)
      .map((member) => `<option value="${esc(member.id)}">${esc(member.display_name)} (me)</option>`)
      .join("");
    userSelect.value = currentUserId;
    userSelect.disabled = true;
  }
  const [y, m, d] = dateInput.value.split("-").map(Number);
  const dayStart = new Date(y, m - 1, d);
  const dayEnd = new Date(y, m - 1, d + 1);
  const params = new URLSearchParams({
    start: dayStart.toISOString(),
    end: dayEnd.toISOString(),
    user_id: userSelect.value || currentUserId,
  });
  if (departmentId && departmentId !== "all") params.set("department_id", departmentId);
  const report = await api(
    `/api/time/report?${params}`
  );
  renderTimeLog(report);
}

function renderTimeLog(report) {
  const userName = $("#timelog-user")?.selectedOptions[0]?.textContent.replace(" (me)", "") || "me";
  const anyRunning = report.entries.some((e) => e.running);
  $("#timelog-summary").innerHTML = `
    <div class="summary-item"><strong>${esc(formatDuration(report.worked_seconds))}</strong><span>Time worked${anyRunning ? " · timer running" : ""}</span></div>
    <div class="summary-item"><strong>${report.tasks.length}</strong><span>Tasks worked on</span></div>
    <div class="summary-item"><strong>${esc(formatDuration(report.total_seconds))}</strong><span>Total task time</span></div>`;
  $("#timelog-tasks").innerHTML = report.tasks.length
    ? `<div class="table-wrap timelog-table-wrap"><table class="timelog-table"><thead><tr><th>Task</th><th>Brand</th><th>Who</th><th>Status</th><th>Time</th><th>Sessions</th></tr></thead><tbody>${report.tasks
        .map(
          (t) => `<tr><td>${esc(t.task_title)}${t.running ? ` <span class="task-timer running">running</span>` : ""}</td><td>${esc(t.business_name)}</td><td>${esc((t.people || []).join(", "))}</td><td>${esc(({ open: "To Do", in_progress: "In Progress", waiting_on: "Review", blocked: "Review", delegated: "In Progress", done: "Completed", cancelled: "Completed" })[t.task_status] || t.task_status)}</td><td><strong>${esc(formatDuration(t.seconds))}</strong></td><td>${t.sessions}</td></tr>`
        )
        .join("")}</tbody></table></div>`
    : `<p class="empty-state">No time tracked on this day. Move a card to In Progress to start a timer.</p>`;
  $("#timelog-entries").innerHTML = report.entries.length
    ? report.entries
        .map(
          (e) => `<div class="timelog-entry"><span class="timelog-range">${esc(formatClock(e.started_at))} – ${e.running ? "now" : esc(formatClock(e.ended_at))}</span><span>${esc(e.task_title)} <span class="muted">· ${esc(e.business_name)} · ${esc(e.user_name)}</span></span><strong>${esc(formatDuration(e.seconds))}</strong></div>`
        )
        .join("")
    : `<p class="empty-state">No work sessions for this person and date.</p>`;
  const date = $("#timelog-date").value;
  timelogSummaryText = [
    `Work update for ${userName} on ${date}`,
    `Time worked: ${formatDuration(report.worked_seconds)}`,
    ...report.tasks.map((t) => `- ${t.task_title} (${t.business_name}${t.people?.length ? `, ${t.people.join(", ")}` : ""}): ${formatDuration(t.seconds)}`),
  ].join("\n");
}

async function applyRoute() {
  let route = currentRoute();
  if (!routeAllowedForRole(route)) {
    route = { view: "home" };
    setRoute("home", { replace: true });
  }
  applyRouteView(route);
  if (route.view === "timelog") refreshTimeLog();
  if (route.view === "attendance") window.TSLAttendance?.onRoute();
  if (route.view === "work") {
    Promise.all([refreshTasks(), refreshBrief()]).catch((error) => {
      setStatus(`Could not load open work: ${error.message}`);
    });
  }
  if (route.view === "brands") {
    Promise.all([refreshBusinesses(), refreshBrief()]).catch((error) => {
      setStatus(`Could not load brands: ${error.message}`);
    });
  }
  if (route.view === "calendar") {
    refreshEvents().catch((error) => setStatus(`Could not load events: ${error.message}`));
  }
  if (route.view === "home") {
    if (window.TSLDashboard?.onRoute) {
      window.TSLDashboard.onRoute();
    } else {
      const dashboard = $("#dashboard-root");
      if (dashboard) {
        dashboard.innerHTML = `<div class="dash-error" role="alert"><span>Dashboard assets did not load. Refresh the page to retry.</span><button type="button" class="ghost">Refresh</button></div>`;
        dashboard.querySelector("button")?.addEventListener("click", () => location.reload());
      }
    }
  }
  if (route.view === "chat") initSlackView();
  else stopSlackPolling();
  if (route.view === "integrations" && currentCanManage) {
    await loadGoogleSheetSettings();
    refreshGoogle().catch((error) => {
      const status = $("#google-status");
      if (status) status.textContent = `Google status unavailable: ${error.message}`;
    });
  }
  window.TSLWorkspace?.onRoute(route);
  if (route.view === "brand" && route.businessId) {
    await openBoard(route.businessId);
    applyRouteView(route);
  }
}

async function initialize() {
  initSidebarState();
  attachGlobalHandlers();
  bindSlackHandlers();
  bindBrandLinks();
  bindBrandTabs();
  bindGlobalSearch();
  $("#timelog-date")?.addEventListener("change", refreshTimeLog);
  $("#timelog-user")?.addEventListener("change", refreshTimeLog);
  $("#timelog-department")?.addEventListener("change", refreshTimeLog);
  $("#timelog-copy")?.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(timelogSummaryText);
      setStatus("Summary copied.");
    } catch {
      setStatus("Could not copy summary.");
    }
  });
  window.addEventListener("hashchange", () => {
    applyRoute().catch((error) => setStatus(error.message));
  });
  window.addEventListener("pointerdown", unlockNotificationAudio);
  window.addEventListener("keydown", unlockNotificationAudio);
  document.addEventListener("keydown", (event) => {
    if (event.key === "/" && document.activeElement?.tagName !== "INPUT" && document.activeElement?.tagName !== "TEXTAREA") {
      event.preventDefault();
      $("#global-search")?.focus();
    }
  });

  await refreshSession();
  applyRoute().catch((error) => setStatus(`Could not load this page: ${error.message}`));
  startNotificationPolling();
  window.TSLAttendance?.start();
  initializePwa().catch((error) => {
    setPushStatus(`App setup failed: ${error.message}`, true);
  });

  if (new URLSearchParams(location.search).get("google") === "connected") {
    setStatus("Google connected.");
    window.history.replaceState({}, "", location.hash || "#home");
  }
  const slackParams = new URLSearchParams(location.search);
  const slackResult = slackParams.get("slack");
  if (slackResult) {
    const reason = slackParams.get("reason");
    setStatus(slackResult === "connected" ? "Slack connected." : `Slack connection failed${reason ? `: ${reason}` : ""}. Please try again.`);
    window.history.replaceState({}, "", location.pathname + (location.hash || "#chat"));
  }
  const linkedTaskId = new URLSearchParams(location.search).get("task");
  if (linkedTaskId) {
    try {
      window.history.replaceState({}, "", location.pathname + (location.hash || "#home"));
      await window.TSLWorkspace.openTask(linkedTaskId);
    } catch (error) {
      setStatus(`Could not open linked task: ${error.message}`);
    }
  } else {
    await showPendingTasksOnLogin();
  }

  startSlackBackgroundPolling();
}

initialize().catch((error) => {
  setStatus(error.message);
});
