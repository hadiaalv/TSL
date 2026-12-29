/* Department workspace: sidebar departments, Kanban boards, task drawer,
   notifications page, reports and department management.
   Relies on globals from app.js ($, $$, api, esc, formatTimestamp, formatDuration, setStatus). */
(function () {
  const STATUS_LABEL = {
    open: "To Do", in_progress: "In Progress", paused: "Paused", delegated: "Delegated", waiting_on: "Review",
    pending_approval: "Pending approval", changes_requested: "Changes requested", approved: "Approved",
    blocked: "Blocked", done: "Completed", cancelled: "Cancelled",
  };
  const COLUMNS = [
    { key: "todo", label: "To Do", drop: "open", statuses: ["open"] },
    { key: "progress", label: "In Progress", drop: "in_progress", statuses: ["in_progress", "delegated"] },
    { key: "review", label: "Review", drop: "waiting_on", statuses: ["waiting_on", "blocked", "pending_approval", "changes_requested", "approved"] },
    { key: "done", label: "Completed", drop: "done", statuses: ["done", "cancelled"] },
  ];
  const SCOPES = {
    mine: "My Tasks", all: "All Tasks", unassigned: "Unassigned Tasks",
    completed: "Completed Tasks", overdue: "Overdue Tasks",
  };
  const EVENT_LABEL = {
    assignment: "Assigned", review: "Review requested", comment_edited: "Comment edited", unassignment: "Removed", reassignment: "Reassigned",
    mention: "Mentioned", comment: "New comment", approval: "Approval", admin: "Admin update",
    event: "Event", event_update: "Event updated", task_request: "Task request", task_reminder: "Task reminder",
    task_update: "Task updated", deadline: "Deadline changed", priority: "Priority changed",
    acknowledgement: "Acknowledged", announcement: "Announcement", slack: "Slack",
  };

  const state = {
    me: null,
    isSA: false,
    isDepartmentLead: false,
    canManageTasks: false,
    departmentIds: [],
    ledDepartmentIds: [],
    departments: [],
    members: [],
    businesses: [],
    route: null,
    calendarTab: "events",
    filters: { department: "", assignee: "", business: "", event: "", text: "", priority: "", status: "", due: "", overdue: false },
    tasks: [],
    events: [],
    notifFilter: "unread",
    drawerTaskId: null,
  };

  const deptById = (id) => state.departments.find((d) => d.id === id);
  const canManageDepartment = (id) => state.isSA || Boolean(id && state.departmentIds.includes(id));
  const canManageTask = (task) => state.isSA || (state.canManageTasks && canManageDepartment(task.department_id));
  const initials = (name) => String(name || "?").trim().split(/\s+/).map((p) => p[0]).slice(0, 2).join("").toUpperCase();
  const today = () => new Date().toISOString().slice(0, 10);
  const fmtDate = (value) => (value ? String(value).slice(0, 10) : "");
  const karachiDate = () => new Intl.DateTimeFormat("en-CA", {
    timeZone: "Asia/Karachi",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).format(new Date());
  const json = (method, body) => ({ method, body: JSON.stringify(body || {}) });

  function deptChip(id, name, color) {
    const d = deptById(id);
    const label = name || d?.name || "No department";
    const c = color || d?.color || "#94a3b8";
    return `<span class="dept-chip" style="--dept:${esc(c)}">${esc(label)}</span>`;
  }

  function toast(message, kind) {
    if (window.setStatus) window.setStatus(message, kind);
  }

  // ── Sidebar ───────────────────────────────────────────────
  async function loadDepartments() {
    try {
      state.departments = await api("/api/departments");
    } catch (error) {
      state.departments = [];
      toast(error.message);
    }
    renderSidebar();
  }

  function renderSidebar() {
    const box = $("#sidebar-departments");
    if (!box) return;
    box.innerHTML = state.departments.length
      ? state.departments.map((d) => `
        <a href="#dept/${esc(d.id)}" data-route="dept/${esc(d.id)}" class="sidebar-nav-link dept-link">
          <span class="dept-dot" style="background:${esc(d.color)}" aria-hidden="true">${esc(d.icon || initials(d.name)[0])}</span>
          <span>${esc(d.name)}</span>
          ${d.open_count ? `<em class="count-badge">${d.open_count}</em>` : ""}
        </a>`).join("")
      : `<p class="muted nav-empty">No departments yet.</p>`;
    const route = currentRoute();
    $$("[data-route]").forEach((l) => l.classList.toggle("active", l.dataset.route === (route.nav || route.view)));
  }

  async function refreshCounts() {
    try {
      const mine = await api("/api/tasks?view=mine&limit=500");
      const badge = $("#count-mine");
      if (badge) {
        badge.textContent = String(mine.length);
        badge.classList.toggle("hidden", !mine.length);
      }
    } catch { /* non-critical */ }
  }

  async function onSession(user) {
    state.me = user;
    state.isSA = Boolean(user?.is_super_admin);
    state.isDepartmentLead = Boolean(user?.is_department_lead);
    state.canManageTasks = Boolean(user?.can_manage_tasks);
    state.departmentIds = user?.department_ids || [];
    state.ledDepartmentIds = user?.led_department_ids || [];
    $$(".sa-only").forEach((el) => el.classList.toggle("hidden", !state.isSA));
    $$(".admin-only").forEach((el) => el.classList.toggle("hidden", !state.canManageTasks));
    document.body.classList.toggle("not-sa", !state.isSA);
    const results = await Promise.allSettled([
      loadDepartments(),
      api("/api/team/members"),
      refreshBusinesses(),
      api("/api/events?include_past=true&limit=250"),
      refreshCounts(),
    ]);
    state.members = results[1].status === "fulfilled" ? results[1].value : [];
    state.businesses = results[2].status === "fulfilled" ? results[2].value : [];
    state.events = results[3].status === "fulfilled" ? results[3].value : [];
    if (results[2].status === "rejected") {
      toast(`Could not load brands: ${results[2].reason.message}`);
    }
    if (results[3].status === "rejected") {
      toast(`Could not load events for task filters: ${results[3].reason.message}`);
    }
    if (state.route) onRoute(state.route);
  }

  $("#departments-toggle")?.addEventListener("click", (event) => {
    const open = event.currentTarget.getAttribute("aria-expanded") !== "true";
    event.currentTarget.setAttribute("aria-expanded", String(open));
    $("#sidebar-departments")?.classList.toggle("hidden", !open);
  });

  // ── Routing ───────────────────────────────────────────────
  function onRoute(route) {
    state.route = route;
    if (!state.me) return;
    if (route.view === "workspace") renderWorkspace().catch((e) => toast(e.message));
    else if (route.view === "notifications") renderNotifications().catch((e) => toast(e.message));
    else if (route.view === "announcements") renderAnnouncements().catch((e) => toast(e.message));
    else if (route.view === "publishing-plan") {
      renderPublishingPlan().catch((error) => {
        console.error("Publishing Plan rendering failed:", error);
        const root = $("#publishing-plan-root");
        if (root) {
          root.innerHTML = `<section class="master-plan-load-error" role="alert">
            <h2>Publishing Plan could not load</h2>
            <p>${esc(error.message || "An unexpected error occurred.")}</p>
            <button type="button" class="primary-action" id="publishing-plan-retry">Try again</button>
          </section>`;
          $("#publishing-plan-retry")?.addEventListener("click", () => {
            renderPublishingPlan().catch((retryError) => {
              console.error("Publishing Plan retry failed:", retryError);
              root.querySelector(".master-plan-load-error p").textContent = retryError.message;
            });
          });
        }
        toast(`Publishing Plan failed to load: ${error.message}`);
      });
    }
    else if (route.view === "reports") renderReports().catch((e) => toast(e.message));
    else if (route.view === "brand-manual") renderBrandManual().catch((e) => toast(e.message));
    else if (route.view === "requests") renderRequests().catch((e) => toast(e.message));
    else if (route.view === "calendar" && route.tab === "international-days") {
      selectCalendarTab(route.tab, route.eventId);
    }
    else if (route.view === "calendar" && state.calendarTab === "international-days") {
      renderInternationalDays().catch((e) => toast(e.message));
    }
    else if (route.view === "deptmgmt") renderDeptMgmt().catch((e) => toast(e.message));
    if (route.view === "workspace") {
      const t = $("#page-title");
      if (t) t.textContent = route.scope === "dept" ? (deptById(route.departmentId)?.name || "Department") : (SCOPES[route.scope] || "Tasks");
    }
  }

  function selectCalendarTab(tab, eventId = "") {
    state.calendarTab = tab === "international-days" ? tab : "events";
    $$("[data-calendar-tab]").forEach((button) => {
      const active = button.dataset.calendarTab === state.calendarTab;
      button.classList.toggle("active", active);
      button.setAttribute("aria-selected", String(active));
    });
    $("#calendar-events-tab")?.classList.toggle("hidden", state.calendarTab !== "events");
    $("#international-days-tab")?.classList.toggle("hidden", state.calendarTab !== "international-days");
    if (state.calendarTab === "international-days" && state.route?.view === "calendar") {
      renderInternationalDays().then(() => {
        if (eventId) {
          document.getElementById(`international-day-${eventId}`)?.scrollIntoView({
            behavior: "smooth",
            block: "center",
          });
        }
      }).catch((error) => toast(error.message));
    }
  }
  $$("[data-calendar-tab]").forEach((button) => {
    button.addEventListener("click", () => selectCalendarTab(button.dataset.calendarTab));
  });

  // ── Workspace / Kanban ────────────────────────────────────
  function taskQuery(route) {
    const p = new URLSearchParams({ limit: "500" });
    const f = state.filters;
    if (route.scope === "dept") {
      p.set("department_id", route.departmentId);
      p.set("open_only", "false");
    } else if (route.scope === "all") {
      p.set("open_only", "false");
      if (f.department) p.set("department_id", f.department);
    } else if (SCOPES[route.scope]) {
      p.set("view", route.scope);
      if (route.scope === "completed") p.set("open_only", "false");
      if (f.department) p.set("department_id", f.department);
    }
    if (f.business) p.set("business_id", f.business);
    if (f.event) p.set("event_id", f.event);
    if (f.assignee && state.canManageTasks) p.set("assignee_id", f.assignee);
    if (f.priority) p.set("priority", f.priority);
    if (f.status) p.set("status", f.status);
    if (f.overdue) p.set("overdue", "true");
    if (f.due === "today") {
      p.set("due_from", today());
      p.set("due_to", today());
    }
    return p.toString();
  }

  async function renderWorkspace() {
    const root = $("#workspace-root");
    const route = state.route;
    if (!root) return;
    const isDept = route.scope === "dept";
    const dept = isDept ? deptById(route.departmentId) : null;
    const canRequestTask = !state.canManageTasks
      && state.departmentIds.length > 0
      && (!isDept || state.departmentIds.includes(route.departmentId));
    const canRecordVerbal = isDept
      && ["operator", "admin"].includes(state.me?.role)
      && state.departmentIds.includes(route.departmentId);
    const f = state.filters;
    const chips = Object.entries(SCOPES).map(([k, label]) =>
      `<a href="#tasks/${k}" class="ws-chip${route.scope === k ? " active" : ""}">${esc(label)}</a>`).join("");
    root.innerHTML = `
      <div class="ws-head">
        <div>
          ${dept ? `<span class="eyebrow">${deptChip(dept.id)}</span>` : `<span class="eyebrow">Workspace</span>`}
          <h2>${esc(isDept ? (dept?.name || "Department") : SCOPES[route.scope] || "Tasks")}</h2>
          ${dept?.description ? `<p class="muted">${esc(dept.description)}</p>` : ""}
        </div>
        <div class="widget-actions">
          ${state.canManageTasks && (!isDept || canManageDepartment(route.departmentId))
            ? `<button type="button" class="primary-action" id="ws-new-task">+ New task</button>`
            : canRequestTask ? `<button type="button" class="primary-action" id="ws-new-task">+ Request a task</button>` : ""}
          ${canRecordVerbal ? `<button type="button" class="ghost" id="dept-verbal-open">+ Record verbal task</button>` : ""}
        </div>
      </div>
      ${canRecordVerbal ? verbalAssignmentDialog(dept) : ""}
      <div class="ws-chips">${chips}</div>
      <div class="ws-filters">
        <input type="search" id="ws-text" placeholder="Filter by title…" value="${esc(f.text)}" aria-label="Filter by title" />
        <select id="ws-business" aria-label="Brand"><option value="">All brands</option>${state.businesses.map((b) => `<option value="${esc(b.id)}"${f.business === b.id ? " selected" : ""}>${esc(b.name)}</option>`).join("")}</select>
        <select id="ws-event" aria-label="Event"><option value="">All events</option>${state.events.map((event) => `<option value="${esc(event.id)}"${f.event === event.id ? " selected" : ""}>${esc(event.title)} · ${esc(fmtDate(event.starts_at))} · ${esc((event.business_names || []).join(", "))}</option>`).join("")}</select>
        ${isDept ? "" : `<select id="ws-dept" aria-label="Department"><option value="">All departments</option>${state.departments.map((d) => `<option value="${esc(d.id)}"${f.department === d.id ? " selected" : ""}>${esc(d.name)}</option>`).join("")}</select>`}
        ${state.canManageTasks ? `<select id="ws-assignee" aria-label="Assignee"><option value="">Anyone</option>${state.members.map((m) => `<option value="${esc(m.id)}"${f.assignee === m.id ? " selected" : ""}>${esc(m.display_name)}</option>`).join("")}</select>` : ""}
        <select id="ws-priority" aria-label="Priority"><option value="">Any priority</option>${[["P0","Critical"],["P1","High"],["P2","Medium"],["P3","Low"]].map(([v,l]) => `<option value="${v}"${f.priority===v?" selected":""}>${l}</option>`).join("")}</select>
        <select id="ws-status" aria-label="Status"><option value="">Any status</option>${Object.entries(STATUS_LABEL).map(([v,l]) => `<option value="${v}"${f.status===v?" selected":""}>${l}</option>`).join("")}</select>
        <select id="ws-due" aria-label="Due date"><option value="">Any due date</option><option value="today"${f.due==="today"?" selected":""}>Due today</option></select>
        <label class="ws-overdue"><input type="checkbox" id="ws-overdue"${f.overdue?" checked":""}/> Overdue only</label>
        <button type="button" class="ghost" id="ws-clear-filters">Clear filters</button>
      </div>
      <div id="ws-board" class="ws-board" aria-live="polite"><p class="muted">Loading tasks…</p></div>`;
    $("#ws-new-task")?.addEventListener("click", () => openTask(null, { department_id: isDept ? route.departmentId : "" }));
    if (canRecordVerbal) bindVerbalAssignmentDialog(root, route.departmentId);
    $("#ws-text").addEventListener("input", (e) => { state.filters.text = e.target.value; paintBoard(); });
    ["ws-business:business", "ws-event:event", "ws-dept:department", "ws-assignee:assignee"].forEach((pair) => {
      const [id, key] = pair.split(":");
      $(`#${id}`)?.addEventListener("change", (e) => { state.filters[key] = e.target.value; renderWorkspace(); });
    });
    ["ws-priority:priority", "ws-status:status", "ws-due:due"].forEach((pair) => {
      const [id, key] = pair.split(":");
      $(`#${id}`)?.addEventListener("change", (e) => { state.filters[key] = e.target.value; renderWorkspace(); });
    });
    $("#ws-overdue")?.addEventListener("change", (e) => { state.filters.overdue = e.target.checked; renderWorkspace(); });
    $("#ws-clear-filters")?.addEventListener("click", () => {
      state.filters = { department: "", assignee: "", business: "", event: "", text: "", priority: "", status: "", due: "", overdue: false };
      renderWorkspace();
    });
    try {
      state.tasks = await api(`/api/tasks?${taskQuery(route)}`);
      paintBoard();
    } catch (error) {
      $("#ws-board").innerHTML = `<p class="form-error">${esc(error.message)}</p>`;
    }

    function verbalAssignmentDialog(department) {
      return `<dialog id="dept-verbal-dialog" class="master-plan-editor">
        <form id="dept-verbal-form" class="master-plan-editor-form">
          <div class="master-plan-editor-heading">
            <div><span class="eyebrow">${esc(department?.name || "Department")}</span><h2>Verbal Task Assignment</h2></div>
            <button type="button" class="master-plan-editor-close" data-verbal-close aria-label="Close">×</button>
          </div>
          <p class="muted">Submit verbally assigned work for the department lead or designated manager to approve.</p>
          <label>Task title<input name="title" maxlength="300" required /></label>
          <label>Description<textarea name="description" rows="3" maxlength="5000" required></textarea></label>
          <label>Brand<select name="business_id" required><option value="">Choose brand</option>${state.businesses.map((item) => `<option value="${esc(item.id)}">${esc(item.name)}</option>`).join("")}</select></label>
          <input type="hidden" name="department_id" value="${esc(department?.id || "")}" />
          <label>Person who verbally assigned it<input name="verbally_assigned_by" maxlength="160" required /></label>
          <label>Intended assignee<select name="intended_assignee_id" required><option value="">Loading department members…</option></select></label>
          <label>Received date<input name="received_date" type="date" value="${today()}" required /></label>
          <label>Due date<input name="due_date" type="date" /></label>
          <label>Priority<select name="priority"><option value="P0">Critical</option><option value="P1">High</option><option value="P2" selected>Medium</option><option value="P3">Low</option></select></label>
          <label>Notes<textarea name="notes" rows="2" maxlength="2000"></textarea></label>
          <p class="form-error hidden" data-verbal-error role="alert"></p>
          <div class="master-plan-editor-actions"><button type="button" class="ghost" data-verbal-close>Cancel</button><button type="submit" class="primary">Submit for approval</button></div>
        </form>
      </dialog>`;
    }

    function bindVerbalAssignmentDialog(root, departmentId) {
      const dialog = root.querySelector("#dept-verbal-dialog");
      const form = root.querySelector("#dept-verbal-form");
      const assignee = form?.elements.intended_assignee_id;
      root.querySelector("#dept-verbal-open")?.addEventListener("click", () => dialog.showModal());
      root.querySelectorAll("[data-verbal-close]").forEach((button) => {
        button.addEventListener("click", () => dialog.close());
      });
      api(`/api/departments/${encodeURIComponent(departmentId)}/members`)
        .then((members) => {
          assignee.innerHTML = `<option value="">Choose intended assignee</option>${members.filter((member) => member.status === "active").map((member) => `<option value="${esc(member.id)}">${esc(member.display_name || member.username)}</option>`).join("")}`;
        })
        .catch((error) => {
          assignee.innerHTML = `<option value="">Could not load members</option>`;
          toast(`Could not load department members: ${error.message}`);
        });
      form?.addEventListener("submit", async (event) => {
        event.preventDefault();
        const error = form.querySelector("[data-verbal-error]");
        error.classList.add("hidden");
        const payload = Object.fromEntries(new FormData(form).entries());
        payload.due_date = payload.due_date || null;
        try {
          await api("/api/verbal-task-requests", json("POST", payload));
          dialog.close();
          form.reset();
          toast("Verbal task request submitted to its assigned approver.");
          window.refreshNotifications?.();
        } catch (err) {
          error.textContent = err.message;
          error.classList.remove("hidden");
        }
      });
    }
  }

  function cardMarkup(t) {
    const names = t.assignees || [];
    const businessName = t.business_name || state.businesses.find((business) => business.id === t.business_id)?.name || "General";
    const avatars = names.length
      ? `<span class="avatars">${names.slice(0, 3).map((a) => `<span class="avatar" title="${esc(a.display_name)}">${esc(initials(a.display_name))}</span>`).join("")}${names.length > 3 ? `<span class="avatar more">+${names.length - 3}</span>` : ""}</span>`
      : `<span class="muted unassigned-tag">Unassigned</span>`;
    const overdue = t.deadline && fmtDate(t.deadline) < today() && !["done", "cancelled"].includes(t.status);
    const canMove = t.triage_status !== "pending" && (state.canManageTasks
      ? canManageTask(t)
      : (t.assignee_ids || []).includes(state.me?.id));
    const canCheckChecklist = state.canManageTasks
      ? canManageTask(t)
      : (t.assignee_ids || []).includes(state.me?.id);
    return `<article class="ws-card" draggable="${canMove}" tabindex="0" data-id="${esc(t.id)}" data-status="${esc(t.status)}">
      <div class="ws-card-top">${deptChip(t.department_id, t.department_name, t.department_color)}
        <span class="brand-chip"><span class="brand-chip-label">Brand:</span> ${esc(businessName)}</span>
        ${t.priority ? `<span class="priority-pill priority-${esc(t.priority.toLowerCase())}" title="${esc({P0:"Critical",P1:"High",P2:"Medium",P3:"Low"}[t.priority] || t.priority)}">${esc(t.priority)}</span>` : ""}
      </div>
      <h4>${esc(t.title)}</h4>
      ${t.checklist?.length ? `<ul class="ws-card-checklist">${t.checklist.map((item, index) => `
        <li><label><input type="checkbox" data-ws-check="${index}" ${item.done || item.checked ? "checked" : ""} ${canCheckChecklist ? "" : "disabled"} />
          <span>${esc(item.text || item.label)}</span></label></li>`).join("")}</ul>` : ""}
      <div class="ws-card-meta">
        ${avatars}
        <span class="ws-status">${t.triage_status === "pending" ? "Needs lead review" : esc(STATUS_LABEL[t.status] || t.status)}</span>
        ${t.deadline ? `<span class="due${overdue ? " overdue" : ""}">📅 ${esc(fmtDate(t.deadline))}</span>` : ""}
        <span class="comments-count" title="Comments">💬 ${t.comment_count || 0}${t.unread_comments ? `<i class="unread-dot" title="Unread conversation"></i>` : ""}</span>
      </div>
    </article>`;
  }

  function paintBoard() {
    const board = $("#ws-board");
    if (!board) return;
    const text = state.filters.text.trim().toLowerCase();
    const list = state.tasks.filter((t) => !text || t.title.toLowerCase().includes(text));
    const canQuickAdd = state.canManageTasks
      && state.route?.scope === "dept"
      && canManageDepartment(state.route.departmentId);
    const quickAddDepartment = state.departments.find(
      (department) => department.id === state.route?.departmentId
    );
    const quickAddIsGraphics = String(quickAddDepartment?.name || "")
      .toLocaleLowerCase().includes("graphic");
    board.innerHTML = COLUMNS.map((col) => {
      const items = list.filter((t) => col.statuses.includes(t.status));
      return `<section class="ws-col" data-drop="${col.drop}" aria-label="${col.label}">
        <header><h3>${col.label}</h3><span class="count-badge">${items.length}</span></header>
        <div class="ws-col-body">${items.map(cardMarkup).join("") || `<p class="muted ws-empty">No tasks</p>`}</div>
        ${canQuickAdd ? `<form class="ws-quick-add" data-status="${col.drop}">
          <input name="title" maxlength="300" placeholder="＋ Add a task" aria-label="Add a task to ${col.label}" autocomplete="off" />
          <select name="business_id" aria-label="Brand" required>${state.businesses.map((business) => `<option value="${esc(business.id)}"${business.id === (state.filters.business || state.businesses.find((item) => item.slug === "general")?.id || state.businesses[0]?.id) ? " selected" : ""}>${esc(business.name)}</option>`).join("")}</select>
          <select name="priority" aria-label="Priority"><option value="P0">Critical</option><option value="P1">High</option><option value="P2" selected>Medium</option><option value="P3">Low</option></select>
          <input name="checklist_item" maxlength="300" placeholder="Required checklist item" aria-label="Required checklist item" required />
          ${quickAddIsGraphics ? `<input name="creatives_required" type="number" min="0" max="10000" value="0" placeholder="Creatives required" aria-label="Number of creatives required" />` : ""}
          <input name="approver_name" maxlength="160" placeholder="Approver (optional)" aria-label="External approver" />
        </form>` : ""}
      </section>`;
    }).join("");
    board.querySelectorAll(".ws-quick-add").forEach((form) => form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const title = form.title.value.trim();
      if (!title) return;
      const checklistItem = form.elements.checklist_item.value.trim();
      if (!checklistItem) {
        toast("Add a non-empty checklist item before creating this task.");
        form.elements.checklist_item.focus();
        return;
      }
      form.title.disabled = true;
      try {
        await api("/api/tasks", json("POST", {
          title,
          status: form.dataset.status,
          department_id: state.route.departmentId,
          business_id: form.elements.business_id.value,
          priority: form.elements.priority.value,
          checklist: [{ text: checklistItem, done: false }],
          creatives_required: Number(form.elements.creatives_required?.value || 0),
          approver_name: form.elements.approver_name.value.trim(),
        }));
        await renderWorkspace();
        loadDepartments();
        toast("Task added — open it to assign people");
      } catch (error) {
        form.title.disabled = false;
        toast(`Could not add task: ${error.message}`);
      }
    }));
    board.querySelectorAll(".ws-card").forEach((card) => {
      card.addEventListener("click", () => openTask(card.dataset.id));
      card.addEventListener("keydown", (e) => { if (e.key === "Enter") openTask(card.dataset.id); });
      card.addEventListener("dragstart", (e) => e.dataTransfer.setData("text/plain", card.dataset.id));
    });
    board.querySelectorAll(".ws-card-checklist").forEach((list) => {
      list.addEventListener("click", (event) => event.stopPropagation());
      list.addEventListener("keydown", (event) => event.stopPropagation());
      list.querySelectorAll("[data-ws-check]").forEach((checkbox) => {
        checkbox.addEventListener("change", async () => {
          const card = checkbox.closest(".ws-card");
          const task = state.tasks.find((item) => item.id === card?.dataset.id);
          if (!task) return;
          const checklist = (task.checklist || []).map((item, index) => ({
            text: item.text || item.label,
            done: index === Number(checkbox.dataset.wsCheck)
              ? checkbox.checked
              : Boolean(item.done || item.checked),
          }));
          checkbox.disabled = true;
          try {
            await api(`/api/tasks/${encodeURIComponent(task.id)}`, json("PATCH", { checklist }));
            await renderWorkspace();
          } catch (error) {
            checkbox.checked = !checkbox.checked;
            checkbox.disabled = false;
            toast(`Could not update checklist: ${error.message}`);
          }
        });
      });
    });
    board.querySelectorAll(".ws-col").forEach((col) => {
      col.addEventListener("dragover", (e) => { e.preventDefault(); col.classList.add("drag-over"); });
      col.addEventListener("dragleave", () => col.classList.remove("drag-over"));
      col.addEventListener("drop", async (e) => {
        e.preventDefault();
        col.classList.remove("drag-over");
        const id = e.dataTransfer.getData("text/plain");
        const task = state.tasks.find((t) => t.id === id);
        const column = COLUMNS.find((c) => c.drop === col.dataset.drop);
        const canUpdateStatus = task && (state.canManageTasks
          ? canManageTask(task)
          : (task.assignee_ids || []).includes(state.me?.id));
        if (!task || !column || !canUpdateStatus || column.statuses.includes(task.status)) return;
        try {
          await api(`/api/tasks/${encodeURIComponent(id)}`, json("PATCH", { status: col.dataset.drop }));
          await renderWorkspace();
          loadDepartments();
        } catch (error) {
          toast(`Could not move task: ${error.message}`);
        }
      });
    });
  }

  // ── Task drawer ───────────────────────────────────────────
  function closeDrawer() {
    $("#task-drawer")?.classList.add("hidden");
    document.body.classList.remove("drawer-open");
    state.drawerTaskId = null;
  }

  $("#task-drawer")?.addEventListener("click", (e) => { if (e.target.closest("[data-drawer-close]")) closeDrawer(); });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape" && state.drawerTaskId !== null) closeDrawer(); });

  async function openTask(taskId, defaults = {}) {
    if (!state.me) return;
    if (!state.businesses.length && state.canManageTasks) {
      try { state.businesses = await api("/api/businesses"); } catch { /* optional */ }
    }
    let task = null;
    let comments = [];
    let events = [];
    let deptMembers = [];
    if (taskId) {
      try {
        [task, comments, events] = await Promise.all([
          api(`/api/tasks/${encodeURIComponent(taskId)}`),
          api(`/api/tasks/${encodeURIComponent(taskId)}/comments`),
          api(`/api/tasks/${encodeURIComponent(taskId)}/events`),
        ]);
      } catch (error) {
        toast(`Could not open task: ${error.message}`);
        return;
      }
    }
    const defaultBusinessId = defaults.business_id || state.filters.business
      || state.businesses.find((business) => business.slug === "general")?.id || "";
    const view = task || {
      title: "",
      description: "",
      status: "open",
      deadline: "",
      assignees: [],
      assignee_ids: state.canManageTasks ? [] : [state.me.id],
      checklist: [],
      links: [],
      business_id: defaultBusinessId,
      department_id: defaults.department_id || (!state.canManageTasks ? state.departmentIds[0] : ""),
      comment_count: 0,
    };
    const isGraphicsTask = () => /graphic/i.test(
      String(view.department_name || deptById(view.department_id)?.name || ""),
    );
    state.drawerTaskId = taskId || "";
    const draft = { assignee_ids: [...(view.assignee_ids || [])], checklist: (view.checklist || []).map((c) => ({ ...c })), links: (view.links || []).map((l) => ({ ...l })) };
    const isAssignee = task && (task.assignee_ids || []).includes(state.me.id);
    const isEmployeeRequest = !task && state.me?.role === "operator";
    const canEdit = task ? canManageTask(task) : state.canManageTasks || isEmployeeRequest;
    const canStatus = task
      ? (task.triage_status !== "pending" && (state.canManageTasks ? canManageTask(task) : isAssignee))
      : state.canManageTasks;
    const canReviewRequest = Boolean(
      task && task.triage_status === "pending" && state.canManageTasks && canManageTask(task),
    );
    const loadDeptMembers = async (deptId) => {
      if (!deptId || !state.canManageTasks) { deptMembers = []; return; }
      try { deptMembers = await api(`/api/departments/${encodeURIComponent(deptId)}/members`); } catch { deptMembers = []; }
    };
    await loadDeptMembers(view.department_id);

    const panel = $("#task-drawer-panel");
    const nameOf = (id) => (view.assignees || []).find((a) => a.id === id)?.display_name || state.members.find((m) => m.id === id)?.display_name || deptMembers.find((m) => m.id === id)?.display_name || id;

    let assignOpen = false;
    const paint = () => {
      const activeMembers = deptMembers.filter((m) => m.status === "active");
      const assignBlock = canEdit && state.canManageTasks
        ? (view.department_id
          ? `<details class="assign-pop"${assignOpen ? " open" : ""}><summary>＋ Assign people</summary>
              <p class="assign-brand">For brand: <strong>${esc(view.business_name || (state.businesses.find((b) => b.id === view.business_id)?.name) || "General")}</strong></p>
              <div class="assign-list">${activeMembers.map((m) => `<label><input type="checkbox" data-assign="${esc(m.id)}" ${draft.assignee_ids.includes(m.id) ? "checked" : ""} /> <span class="avatar">${esc(initials(m.display_name))}</span> ${esc(m.display_name)}</label>`).join("") || `<p class="muted">No members in this department yet. Add people in Department Management.</p>`}</div>
            </details>`
          : `<p class="muted">Choose a department first.</p>`)
        : "";
      const side = `<aside class="td-side">
          ${isEmployeeRequest || task?.triage_status === "pending"
            ? `<div class="td-field"><span>Status</span><strong class="triage-pending">Waiting for lead triage</strong></div>`
            : `<div class="td-field"><span>Status</span><select name="status" form="drawer-form" ${canStatus ? "" : "disabled"}>
                ${Object.entries(STATUS_LABEL).map(([k, v]) => `<option value="${k}"${view.status === k ? " selected" : ""}>${v}</option>`).join("")}
              </select></div>`}
          <div class="td-field"><span>${isEmployeeRequest ? "Requested priority" : "Priority"}</span><select name="priority" form="drawer-form" ${canEdit ? "" : "disabled"}>
            ${[["P0", "Critical"], ["P1", "High"], ["P2", "Medium"], ["P3", "Low"]].map(([k, v]) => `<option value="${k}"${(view.priority || "P2") === k ? " selected" : ""}>${v}</option>`).join("")}
          </select></div>
          <div class="td-field"><span>Assignees</span>
            <div class="assignee-chips">${draft.assignee_ids.map((id) => `<span class="assignee-chip"><span class="avatar">${esc(initials(nameOf(id)))}</span>${esc(nameOf(id))}${canEdit ? `<button type="button" data-remove-assignee="${esc(id)}" aria-label="Remove">×</button>` : ""}</span>`).join("") || `<span class="muted">Unassigned</span>`}</div>
            ${assignBlock}
          </div>
          <div class="td-field"><span>Department</span><select name="department_id" form="drawer-form" ${canEdit ? "" : "disabled"} ${!task && (state.me?.role === "admin" || isEmployeeRequest) ? "required" : ""}>
            ${!task && (state.me?.role === "admin" || isEmployeeRequest)
              ? `<option value="" disabled${view.department_id ? "" : " selected"}>Choose a department</option>`
              : `<option value="">— None —</option>`}
            ${state.departments.filter((d) => !canEdit || canManageDepartment(d.id)).map((d) => `<option value="${esc(d.id)}"${view.department_id === d.id ? " selected" : ""}>${esc(d.name)}</option>`).join("")}
          </select></div>
          ${task ? `<div class="td-field"><span>Brand</span><strong class="td-brand-name">${esc(view.business_name || "General")}</strong></div>` : ""}
          <div class="td-field"><span>Due date</span><input type="date" name="deadline" form="drawer-form" value="${esc(fmtDate(view.deadline))}" ${canEdit ? "" : "disabled"} /></div>
          ${task && canEdit ? `<label class="td-field"><span>Reason for deadline changes</span><input name="deadline_change_reason" form="drawer-form" maxlength="1000" placeholder="Required when changing the deadline" /></label>` : ""}
          ${canEdit && state.canManageTasks && (!task || isGraphicsTask()) ? `<label class="td-field"><span>Number of Creatives Required</span><input type="number" name="creatives_required" form="drawer-form" min="0" max="10000" value="${Number(view.creatives_required || 0)}" /></label>` : ""}
          ${task && isGraphicsTask() ? `<label class="td-field"><span>Number of Creatives Created</span><input type="number" name="creatives_created" form="drawer-form" min="0" max="10000" value="${task.creatives_completed_at ? Number(task.creatives_created || 0) : ""}" ${canStatus || canEdit ? "" : "disabled"} /><small>Required when completing this Graphics task.</small></label>` : ""}
          ${canEdit && !task ? `<div class="td-field"><span>Brand</span><select name="business_id" form="drawer-form" required>${state.businesses.map((b) => `<option value="${esc(b.id)}"${view.business_id === b.id ? " selected" : ""}>${esc(b.name)}</option>`).join("")}</select></div>` : ""}
          ${state.canManageTasks && canEdit && !task ? `<label class="td-field"><span><input type="checkbox" name="requires_approval" form="drawer-form" /> Requires approval</span></label>
            <label class="td-field"><span>Assign approval to</span><select name="approver_user_id" form="drawer-form"><option value="">Select approver</option>${state.members.filter((m) => m.id !== state.me?.id).map((m) => `<option value="${esc(m.id)}">${esc(m.display_name)}</option>`).join("")}</select></label>
            <label class="td-field"><span>External approver (optional)</span><input name="approver_name" form="drawer-form" maxlength="160" placeholder="Client or outside reviewer" /></label>` : ""}
          ${canReviewRequest ? `<div class="td-field"><span>Lead decision</span><textarea id="triage-comment" rows="2" maxlength="2000" placeholder="Reason required when rejecting"></textarea>
            <div class="drawer-actions"><button type="button" class="primary-action" data-triage-action="approve">Approve request</button><button type="button" class="ghost" data-triage-action="reject">Reject request</button></div></div>` : ""}
          ${task ? `<p class="muted drawer-time">⏱ Tracked: ${esc(formatDuration(task.tracked_seconds || 0))}${(task.running_timers || []).length ? ` · running: ${(task.running_timers || []).map((r) => esc(nameOf(r.user_id))).join(", ")}` : ""}<br />Your time is logged while you are an assignee and the task is In Progress.</p>
            <div class="drawer-actions">
              ${isAssignee && task.triage_status !== "pending" && !task.acknowledged ? `<button type="button" class="primary-action" data-task-action="acknowledge">Acknowledge task</button>` : ""}
              ${isAssignee && task.triage_status !== "pending" && task.acknowledged && task.status === "open" ? `<button type="button" class="primary-action" data-task-action="start">Start working</button>` : ""}
              ${isAssignee && task.status === "in_progress" ? `<button type="button" class="ghost" data-task-action="pause">Pause work</button>` : ""}
              ${isAssignee && task.status === "paused" ? `<button type="button" class="primary-action" data-task-action="resume">Resume work</button>` : ""}
              ${state.isSA ? `<button type="button" class="destructive-action" data-delete-task>Delete task permanently</button>` : ""}
            </div>` : ""}
        </aside>`;
      panel.innerHTML = `
        <header class="drawer-head">
          <div>${deptChip(view.department_id, view.department_name, view.department_color)}
          ${task ? `<span class="muted"> Created by ${esc(task.created_by_name || "—")} · ${esc(formatTimestamp(task.created_at))}</span>` : `<span class="muted"> New task</span>`}</div>
          <button type="button" class="ghost" data-drawer-close aria-label="Close">✕</button>
        </header>
        <div class="td-layout">
        <div class="td-main">
        <form id="drawer-form" class="drawer-body">
          <input class="td-title" name="title" maxlength="300" required placeholder="Task title" value="${esc(view.title)}" ${canEdit ? "" : "disabled"} />
          <label>Description <textarea name="description" rows="4" placeholder="Add details…" ${canEdit ? "" : "disabled"}>${esc(view.description || "")}</textarea></label>

          <div class="drawer-section">
            <h4>Checklist</h4>
            <ul class="checklist">${draft.checklist.map((c, i) => `<li><label><input type="checkbox" data-check="${i}" ${c.done || c.checked ? "checked" : ""} ${canStatus ? "" : "disabled"} /> <span>${esc(c.text || c.label)}</span></label>${canEdit ? `<button type="button" class="ghost mini" data-del-check="${i}" aria-label="Remove item" ${draft.checklist.length < 2 ? "disabled" : ""}>×</button>` : ""}</li>`).join("") || `<li class="muted">No items</li>`}</ul>
            ${canEdit ? `<div class="inline-add"><input id="check-new" placeholder="Add checklist item" maxlength="300" /><button type="button" class="ghost" id="check-add">Add</button></div>` : ""}
          </div>

          <div class="drawer-section">
            <h4>Links &amp; attachments</h4>
            <ul class="link-list">${draft.links.map((l, i) => `<li><a href="${esc(l.url)}" target="_blank" rel="noopener noreferrer">${esc(l.label || l.url)}</a> <span class="muted">${esc(l.kind || "link")}</span>${canEdit ? `<button type="button" class="ghost mini" data-del-link="${i}" aria-label="Remove link">×</button>` : ""}</li>`).join("") || `<li class="muted">None</li>`}</ul>
            ${canEdit ? `<div class="inline-add"><input id="link-url" placeholder="https://…" /><input id="link-label" placeholder="Label" maxlength="200" /><select id="link-kind"><option value="link">Link</option><option value="attachment">Attachment URL</option></select><button type="button" class="ghost" id="link-add">Add</button></div>` : ""}
          </div>

          <p id="drawer-error" class="form-error" role="alert"></p>
          ${!task && canEdit ? `<div class="drawer-actions"><button type="submit" class="primary-action">${isEmployeeRequest ? "Send for lead review" : "Create task"}</button></div>` : ""}
        </form>
        ${task ? `<section class="drawer-comments">
          <section class="drawer-section"><h4>Activity timeline</h4><ol class="task-timeline">${events.map((event) => `<li><strong>${esc(event.event_type.replace(/_/g, " "))}</strong><time>${esc(formatTimestamp(event.created_at))}</time>${event.actor_name ? `<span>${esc(event.actor_name)}</span>` : ""}${event.event_type === "deadline_changed" ? `<span>${esc(event.previous_deadline || "No deadline")} → ${esc(event.new_deadline || "No deadline")}${event.comment ? ` · ${esc(event.comment)}` : ""}</span>` : event.comment ? `<span>${esc(event.comment)}</span>` : ""}</li>`).join("") || `<li class="muted">No activity yet.</li>`}</ol></section>
          <h4>Conversation <span class="muted">(${comments.length})</span></h4>
          <div class="comment-list" id="task-comment-list">${comments.map((c) => {
            const canEditComment = String(c.author_user_id) === String(state.me?.id) || canManageTask(task);
            return `<article class="comment" data-comment-id="${esc(c.id)}">
              <strong>${esc(c.author_display_name || c.author_username)}</strong>
              <time>${esc(formatTimestamp(c.created_at))}</time>
              ${c.edited_at ? `<span class="comment-edited">Edited ${esc(formatTimestamp(c.edited_at))}</span>` : ""}
              ${canEditComment ? `<button type="button" class="ghost mini comment-edit-toggle" data-comment-edit> Edit</button>` : ""}
              <p class="comment-content">${esc(c.content).replace(/(^|\s)@([\w.-]+)/g, '$1<span class="mention">@$2</span>')}</p>
              ${canEditComment ? `<form class="comment-edit-form hidden" data-comment-edit-form>
                <textarea name="content" rows="3" maxlength="2000" required>${esc(c.content)}</textarea>
                <div><button type="submit" class="primary-action">Save</button><button type="button" class="ghost mini" data-comment-edit-cancel>Cancel</button></div>
              </form>` : ""}
            </article>`;
          }).join("") || `<p class="muted">No comments yet.</p>`}</div>
          <form id="comment-form" class="comment-form">
            <div class="mention-wrap"><textarea name="content" rows="2" maxlength="2000" placeholder="Write a comment… use @ to mention" required></textarea><div id="mention-menu" class="mention-menu hidden"></div></div>
            <button type="submit" class="primary-action">Comment</button>
          </form>
        </section>` : ""}
        </div>
        ${side}
        </div>`;
      bind();
    };

    const bind = () => {
      const form = $("#drawer-form");
      const collect = () => {
        const fd = new FormData(form);
        const body = {};
        if (canEdit) {
          body.title = String(fd.get("title") || "").trim();
          body.description = String(fd.get("description") || "");
          body.deadline = fd.get("deadline") || null;
          body.department_id = fd.get("department_id") || null;
          body.assignee_ids = draft.assignee_ids;
          body.checklist = draft.checklist;
          body.links = draft.links;
          if (!task && state.canManageTasks) {
            body.creatives_required = Number(fd.get("creatives_required") || 0);
          }
        } else {
          body.checklist = draft.checklist;
        }
        body.status = fd.get("status") || "open";
        body.priority = fd.get("priority") || "P2";
        return body;
      };
      const syncView = () => {
        const fd = new FormData(form);
        Object.assign(view, { title: fd.get("title"), description: fd.get("description"), status: fd.get("status"), deadline: fd.get("deadline") });
      };
      let checklistSaveQueue = Promise.resolve();
      const persistChecklist = (reload = false) => {
        const checklist = draft.checklist.map((item) => ({ ...item }));
        checklistSaveQueue = checklistSaveQueue.then(
          () => persist({ checklist }, reload),
          () => persist({ checklist }, reload),
        );
        return checklistSaveQueue;
      };
      const persist = async (patch, reload = false) => {
        const errorEl = $("#drawer-error");
        if (errorEl) errorEl.textContent = "";
        try {
          await api(`/api/tasks/${encodeURIComponent(task.id)}`, json("PATCH", patch));
          toast("Saved");
          afterChange();
          if (reload) await openTask(task.id);
        } catch (error) {
          if (errorEl) errorEl.textContent = error.message;
          toast(error.message);
          if (reload) await openTask(task.id);
        }
      };
      panel.querySelector("[data-delete-task]")?.addEventListener("click", async (event) => {
        if (!window.confirm(`Permanently delete "${task.title}" and its comments, approvals, assignment history, and time logs? This cannot be undone.`)) return;
        const button = event.currentTarget;
        button.disabled = true;
        try {
          await api(`/api/tasks/${encodeURIComponent(task.id)}`, { method: "DELETE" });
          closeDrawer();
          toast("Task and its related records deleted.");
          afterChange();
        } catch (error) {
          button.disabled = false;
          toast(`Could not delete task: ${error.message}`);
        }
      });
      document.querySelectorAll("[data-task-action]").forEach((button) => button.addEventListener("click", async () => {
        try {
          await api(`/api/tasks/${encodeURIComponent(task.id)}/${button.dataset.taskAction}`, { method: "POST" });
          await openTask(task.id);
          afterChange();
        } catch (error) { toast(error.message); }
      }));
      document.querySelectorAll("[data-triage-action]").forEach((button) => button.addEventListener("click", async () => {
        const comment = $("#triage-comment")?.value.trim() || "";
        if (button.dataset.triageAction === "reject" && !comment) {
          $("#triage-comment")?.focus();
          $("#drawer-error").textContent = "Add a reason before rejecting this request.";
          return;
        }
        try {
          await api(`/api/tasks/${encodeURIComponent(task.id)}/triage`, json("POST", {
            action: button.dataset.triageAction,
            comment,
          }));
          await openTask(task.id);
          afterChange();
        } catch (error) {
          $("#drawer-error").textContent = error.message;
        }
      }));
      const autosave = (name, build) => {
        if (!task) return;
        document.querySelectorAll(`#task-drawer-panel [name=${name}]`).forEach((el) => {
          el.addEventListener("change", () => { syncView(); persist(build(el.value)); });
        });
      };
      document.querySelector("#task-drawer-panel [name=department_id]")?.addEventListener("change", async (e) => {
        syncView();
        view.department_id = e.target.value;
        view.department_name = deptById(view.department_id)?.name || "";
        view.department_color = deptById(view.department_id)?.color || "";
        draft.assignee_ids = [];
        if (task) {
          await persist({ department_id: view.department_id || null, assignee_ids: [] }, true);
          return;
        }
        await loadDeptMembers(view.department_id);
        paint();
      });
      document.querySelector("#task-drawer-panel [name=business_id]")?.addEventListener("change", (e) => {
        view.business_id = e.target.value;
        view.business_name = state.businesses.find((business) => business.id === view.business_id)?.name || "General";
        paint();
      });
      document.querySelector(".assign-pop")?.addEventListener("toggle", (e) => { assignOpen = e.target.open; });
      const changeAssignees = (ids) => {
        syncView();
        draft.assignee_ids = ids;
        if (task) persist({ assignee_ids: ids }, true); else paint();
      };
      document.querySelectorAll("#task-drawer-panel [data-assign]").forEach((box) => box.addEventListener("change", () => {
        const id = box.dataset.assign;
        changeAssignees(box.checked ? [...new Set([...draft.assignee_ids, id])] : draft.assignee_ids.filter((x) => x !== id));
      }));
      document.querySelectorAll("#task-drawer-panel [data-remove-assignee]").forEach((b) => b.addEventListener("click", () => {
        changeAssignees(draft.assignee_ids.filter((id) => id !== b.dataset.removeAssignee));
      }));
      autosave("title", (v) => ({ title: v.trim() }));
      autosave("description", (v) => ({ description: v }));
      const deadlineInput = document.querySelector("#task-drawer-panel [name=deadline]");
      deadlineInput?.addEventListener("change", () => {
        if (!task) return;
        const value = deadlineInput.value;
        const previousDeadline = fmtDate(task.deadline);
        const reasonInput = document.querySelector("#task-drawer-panel [name=deadline_change_reason]");
        const reason = reasonInput?.value.trim() || "";
        if (value !== previousDeadline && !reason) {
          $("#drawer-error").textContent = "Explain why the deadline is changing.";
          deadlineInput.value = previousDeadline;
          reasonInput?.focus();
          return;
        }
        syncView();
        persist({ deadline: value || null, deadline_change_reason: reason }, true);
      });
      const statusInput = document.querySelector("#task-drawer-panel [name=status]");
      statusInput?.addEventListener("change", () => {
        const status = statusInput.value;
        const patch = { status };
        if (status === "done" && isGraphicsTask() && task.status !== "done") {
          const countInput = document.querySelector("#task-drawer-panel [name=creatives_created]");
          const rawCount = countInput?.value;
          if (rawCount === "" || rawCount == null || !Number.isInteger(Number(rawCount)) || Number(rawCount) < 0) {
            $("#drawer-error").textContent = "Enter the number of creatives created before completing this task.";
            statusInput.value = task.status;
            countInput?.focus();
            return;
          }
          patch.creatives_created = Number(rawCount);
        }
        syncView();
        persist(patch, true);
      });
      const creativeCountInput = document.querySelector("#task-drawer-panel [name=creatives_created]");
      creativeCountInput?.addEventListener("change", () => {
        if (task?.status !== "done" || !creativeCountInput.value) return;
        const count = Number(creativeCountInput.value);
        if (!Number.isInteger(count) || count < 0 || count > 10000) return;
        persist({ creatives_created: count }, true);
      });
      const creativesRequiredInput = document.querySelector("#task-drawer-panel [name=creatives_required]");
      creativesRequiredInput?.addEventListener("change", () => {
        if (!task) return;
        const count = Number(creativesRequiredInput.value || 0);
        if (!Number.isInteger(count) || count < 0 || count > 10000) return;
        persist({ creatives_required: count });
      });
      autosave("priority", (v) => ({ priority: v }));
      form.querySelectorAll("[data-check]").forEach((box) => box.addEventListener("change", () => {
        draft.checklist[Number(box.dataset.check)].done = box.checked;
        if (task) persistChecklist();
      }));
      form.querySelectorAll("[data-del-check]").forEach((b) => b.addEventListener("click", () => {
        syncView(); draft.checklist.splice(Number(b.dataset.delCheck), 1);
        if (task) persistChecklist(true); else paint();
      }));
      form.querySelectorAll("[data-del-link]").forEach((b) => b.addEventListener("click", () => {
        syncView(); draft.links.splice(Number(b.dataset.delLink), 1);
        if (task) persist({ links: draft.links }, true); else paint();
      }));
      $("#check-add")?.addEventListener("click", () => {
        const text = $("#check-new").value.trim();
        if (!text) return;
        syncView(); draft.checklist.push({ text, done: false });
        if (task) persistChecklist(true); else paint();
      });
      $("#link-add")?.addEventListener("click", () => {
        const url = $("#link-url").value.trim();
        if (!url) return;
        syncView();
        draft.links.push({ url, label: $("#link-label").value.trim() || url, kind: $("#link-kind").value });
        if (task) persist({ links: draft.links }, true); else paint();
      });
      form.addEventListener("submit", async (e) => {
        e.preventDefault();
        if (task) return;
        const errorEl = $("#drawer-error");
        errorEl.textContent = "";
        if (!draft.checklist.length || draft.checklist.some((item) => !String(item.text || item.label || "").trim())) {
          errorEl.textContent = "Add at least one non-empty checklist item before creating this task.";
          return;
        }
        const body = collect();
        try {
          const fd = new FormData(form);
          await api("/api/tasks", json("POST", {
            ...body,
            business_id: fd.get("business_id") || null,
            approver_name: fd.get("approver_name") || "",
            requires_approval: fd.get("requires_approval") === "on",
            approver_user_id: fd.get("approver_user_id") || null,
          }));
          closeDrawer();
          afterChange();
          toast(isEmployeeRequest ? "Task request sent to your department lead." : "Task created.");
        } catch (error) {
          errorEl.textContent = error.message;
        }
      });
      bindComments();
    };

    const bindComments = () => {
      const commentList = $("#task-comment-list");
      commentList?.querySelectorAll("[data-comment-edit]").forEach((button) => {
        button.addEventListener("click", () => {
          const form = button.closest(".comment").querySelector("[data-comment-edit-form]");
          form?.classList.remove("hidden");
          form?.elements.content.focus();
        });
      });
      commentList?.querySelectorAll("[data-comment-edit-cancel]").forEach((button) => {
        button.addEventListener("click", () => button.closest("[data-comment-edit-form]").classList.add("hidden"));
      });
      commentList?.querySelectorAll("[data-comment-edit-form]").forEach((editForm) => {
        editForm.addEventListener("submit", async (event) => {
          event.preventDefault();
          const content = editForm.elements.content.value.trim();
          const commentId = editForm.closest(".comment").dataset.commentId;
          if (!content) return;
          try {
            await api(`/api/tasks/${encodeURIComponent(task.id)}/comments/${encodeURIComponent(commentId)}`, json("PUT", { content }));
            toast("Comment updated.");
            await openTask(task.id);
            afterChange();
          } catch (error) {
            toast(`Could not update comment: ${error.message}`);
          }
        });
      });
      const form = $("#comment-form");
      if (!form) return;
      const area = form.content;
      const menu = $("#mention-menu");
      const updateMenu = () => {
        const upto = area.value.slice(0, area.selectionStart);
        const m = upto.match(/(?:^|\s)@([\w.-]*)$/);
        if (!m) { menu.classList.add("hidden"); return; }
        const q = m[1].toLowerCase();
        const hits = state.members.filter((u) => u.username.toLowerCase().includes(q) || u.display_name.toLowerCase().includes(q)).slice(0, 6);
        menu.innerHTML = hits.map((u) => `<button type="button" data-user="${esc(u.username)}">${esc(u.display_name)} <span class="muted">@${esc(u.username)}</span></button>`).join("");
        menu.classList.toggle("hidden", !hits.length);
      };
      area.addEventListener("input", updateMenu);
      menu.addEventListener("click", (e) => {
        const b = e.target.closest("[data-user]");
        if (!b) return;
        const pos = area.selectionStart;
        const before = area.value.slice(0, pos).replace(/@[\w.-]*$/, `@${b.dataset.user} `);
        area.value = before + area.value.slice(pos);
        area.focus();
        menu.classList.add("hidden");
      });
      form.addEventListener("submit", async (e) => {
        e.preventDefault();
        const content = area.value.trim();
        if (!content) return;
        try {
          await api(`/api/tasks/${encodeURIComponent(task.id)}/comments`, json("POST", { content }));
          await openTask(task.id);
          afterChange();
        } catch (error) {
          toast(`Could not post comment: ${error.message}`);
        }
      });
    };

    paint();
    $("#task-drawer").classList.remove("hidden");
    document.body.classList.add("drawer-open");
    state.drawerTaskId = taskId || "";
  }

  function afterChange() {
    loadDepartments();
    refreshCounts();
    if (typeof refreshTasks === "function") refreshTasks().catch(() => {});
    if (typeof refreshBrief === "function") refreshBrief().catch(() => {});
    if (state.route?.view === "workspace") renderWorkspace().catch(() => {});
    if (typeof refreshNotifications === "function") refreshNotifications().catch(() => {});
  }

  // ── Notifications page ────────────────────────────────────
  async function renderNotifications() {
    const root = $("#notifications-root");
    if (!root) return;
    const data = await api(`/api/notifications?filter=${state.notifFilter}&limit=200`);
    const tabs = ["all", "unread", "read", "archived"].map((k) => `<button type="button" class="ws-chip${state.notifFilter === k ? " active" : ""}" data-nf="${k}">${k[0].toUpperCase() + k.slice(1)}</button>`).join("");
    root.innerHTML = `
      <div class="ws-head"><div><span class="eyebrow">Inbox</span><h2>Notifications <span class="count-badge">${data.unread_count} unread</span></h2></div>
        <button type="button" class="ghost" id="notif-read-all"${data.unread_count ? "" : " disabled"}>Mark all as read</button></div>
      <div class="ws-chips">${tabs}</div>
      <div class="notif-list">${data.items.map((n) => `
        <article class="notif-row${n.read_at ? "" : " unread"}" data-id="${esc(n.id)}">
          <button type="button" class="notif-main" data-open="${esc(n.task_id || "")}" data-url="${esc(n.target_url || "")}">
            <span class="notif-type">${esc(EVENT_LABEL[n.notification_type] || n.notification_type)}</span>
            <strong>${esc(n.title)}</strong>
            <span class="notif-meta">${n.department_name ? deptChip(n.department_id, n.department_name) : ""} <span class="muted">by ${esc(n.actor_name || "System")} · ${esc(formatTimestamp(n.created_at))}</span></span>
          </button>
          ${n.dismissed_at ? "" : `<button type="button" class="ghost mini" data-toggle="${n.read_at ? "unread" : "read"}">${n.read_at ? "Mark unread" : "Mark read"}</button>`}
          <button type="button" class="ghost mini" data-archive="${n.dismissed_at ? "restore" : "archive"}">${n.dismissed_at ? "Restore" : "Archive"}</button>
        </article>`).join("") || `<p class="muted">Nothing here.</p>`}</div>`;
    root.querySelectorAll("[data-nf]").forEach((b) => b.addEventListener("click", () => { state.notifFilter = b.dataset.nf; renderNotifications().catch((e) => toast(e.message)); }));
    $("#notif-read-all")?.addEventListener("click", async () => {
      await api("/api/notifications/read-all", json("POST"));
      await renderNotifications();
      refreshNotifications();
    });
    root.querySelectorAll(".notif-row").forEach((row) => {
      const readToggle = row.querySelector("[data-toggle]");
      readToggle?.addEventListener("click", async (e) => {
        await api(`/api/notifications/${encodeURIComponent(row.dataset.id)}/${e.currentTarget.dataset.toggle}`, json("POST"));
        await renderNotifications();
        refreshNotifications();
      });
      row.querySelector("[data-open]").addEventListener("click", async (e) => {
        await api(`/api/notifications/${encodeURIComponent(row.dataset.id)}/read`, json("POST"));
        refreshNotifications();
        const id = e.currentTarget.dataset.open;
        const url = e.currentTarget.dataset.url;
        if (url && window.openNotificationTarget) await window.openNotificationTarget(url);
        else if (id) await openTask(id);
        renderNotifications().catch(() => {});
      });
    });
    root.querySelectorAll("[data-archive]").forEach((button) => {
      button.addEventListener("click", async () => {
        const action = button.dataset.archive;
        try {
          await api(`/api/notifications/${encodeURIComponent(button.closest(".notif-row").dataset.id)}/${action}`, json("POST"));
          await renderNotifications();
          await refreshNotifications();
        } catch (error) {
          toast(`Could not ${action} notification: ${error.message}`);
        }
      });
    });
  }

  // ── Announcements ─────────────────────────────────────────
  async function renderAnnouncements() {
    const root = $("#announcements-root");
    if (!root) return;
    const items = await api("/api/announcements");
    updateAnnouncementsBadge(items);
    const canPublish = state.isSA || state.isDepartmentLead;
    const visibleItems = items.filter((item) => !item.dismissed_at || item.can_manage);
    root.innerHTML = `
      <div class="ws-head"><div><span class="eyebrow">Company news</span><h2>Announcements</h2></div>
        ${canPublish ? `<button type="button" class="primary-action" id="announcement-create">+ New announcement</button>` : ""}
      </div>
      ${visibleItems.length ? visibleItems.map((item) => `
        <article class="announcement-card${item.pinned ? " pinned" : ""}" data-announcement-id="${esc(item.id)}">
          ${item.pinned ? '<span class="priority-pill">Pinned</span>' : ""}
          <h3>${esc(item.title)}</h3>
          <p>${esc(item.content || "No description")}</p>
          <div class="announcement-meta">
            <span>By ${esc(item.author_name || "Unknown")} · ${esc(formatTimestamp(item.created_at))} · ${esc(item.importance)}${item.expires_at ? ` · Expires ${esc(formatTimestamp(item.expires_at))}` : ""}</span>
            ${item.attachment_url ? `<a href="${esc(item.attachment_url)}" target="_blank" rel="noopener noreferrer">Attachment</a>` : ""}
          </div>
          ${item.can_manage && item.recipient_stats ? `<div class="announcement-stats">Targeted ${item.recipient_stats.targeted} · Read ${item.recipient_stats.read} · Unread ${item.recipient_stats.unread}</div>` : ""}
          ${item.can_manage ? `<div class="drawer-actions"><button type="button" class="ghost" data-announcement-edit="${esc(item.id)}">Edit</button><button type="button" class="ghost" data-announcement-delete="${esc(item.id)}">Delete</button></div>` : ""}
          ${item.dismissed_at ? '<p class="muted">Dismissed for you</p>' : `<button type="button" class="ghost" data-announcement-dismiss="${esc(item.id)}">Dismiss</button>`}
          ${!item.can_manage ? `<button type="button" class="ghost" data-announcement-read="${esc(item.id)}"${item.acknowledged_at ? " disabled" : ""}>${item.acknowledged_at ? "Acknowledged" : "Mark as read"}</button>` : ""}
        </article>`).join("") : '<p class="muted">No announcements.</p>'}`;
    root.querySelectorAll("[data-announcement-read]").forEach((button) => button.addEventListener("click", async () => {
      await api(`/api/announcements/${encodeURIComponent(button.dataset.announcementRead)}/read`, json("POST"));
      await renderAnnouncements();
      refreshNotifications();
    }));
    $("#announcement-create")?.addEventListener("click", () => {
      openAnnouncementForm(root).catch((error) => toast(error.message));
    });
    root.querySelectorAll("[data-announcement-edit]").forEach((button) => button.addEventListener("click", async () => {
      try {
        const item = await api(`/api/announcements/${encodeURIComponent(button.dataset.announcementEdit)}`);
        await openAnnouncementForm(root, item);
      } catch (error) { toast(error.message); }
    }));
    root.querySelectorAll("[data-announcement-delete]").forEach((button) => button.addEventListener("click", async () => {
      const id = button.dataset.announcementDelete;
      if (!window.confirm("Delete this announcement? This cannot be undone.")) return;
      button.disabled = true;
      try {
        await api(`/api/announcements/${encodeURIComponent(id)}`, { method: "DELETE" });
        toast("Announcement deleted");
        await renderAnnouncements();
        refreshNotifications();
      } catch (error) {
        button.disabled = false;
        toast(error.message);
      }
    }));
    root.querySelectorAll("[data-announcement-dismiss]").forEach((button) => button.addEventListener("click", async () => {
      button.disabled = true;
      try {
        await api(`/api/announcements/${encodeURIComponent(button.dataset.announcementDismiss)}/dismiss`, { method: "POST" });
        await renderAnnouncements();
      } catch (error) {
        button.disabled = false;
        toast(`Could not dismiss announcement: ${error.message}`);
      }
    }));
  }

  async function openAnnouncement(announcementId) {
    if (typeof setRoute === "function") setRoute("announcements");
    await renderAnnouncements();
    const root = $("#announcements-root");
    const card = [...(root?.querySelectorAll("[data-announcement-id]") || [])]
      .find((item) => item.dataset.announcementId === announcementId);
    if (!card) throw new Error("This announcement is no longer available.");
    card.scrollIntoView({ behavior: "smooth", block: "center" });
    card.classList.add("notification-focus");
    window.setTimeout(() => card.classList.remove("notification-focus"), 2500);
  }

  async function openAnnouncementForm(root, item = null) {
    $("#announcement-form")?.remove();
    const departmentIds = new Set(item?.department_ids || []);
    const userIds = new Set(item?.user_ids || []);
    const options = await api("/api/announcements/options");
    const departmentOptions = options.departments.map((d) => `<label class="announcement-audience-option"><input type="checkbox" name="department_ids" value="${esc(d.id)}"${departmentIds.has(d.id) ? " checked" : ""}><span>${esc(d.name)}</span></label>`).join("");
    const userOptions = options.users.map((user) => `<label class="announcement-audience-option"><input type="checkbox" name="user_ids" value="${esc(user.id)}"${userIds.has(user.id) ? " checked" : ""}><span>${esc(user.display_name || user.username)}</span></label>`).join("");
    const dateInput = (value) => {
      if (!value) return "";
      const date = new Date(value);
      if (Number.isNaN(date.getTime())) return "";
      return new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
    };
    root.insertAdjacentHTML("afterbegin", `
      <form id="announcement-form" class="announcement-form">
        <h3>${item ? "Edit announcement" : "Publish announcement"}</h3>
        <label>Title<input name="title" required maxlength="160" value="${esc(item?.title || "")}"></label>
        <label>Description<textarea name="content" rows="5" maxlength="20000">${esc(item?.content || "")}</textarea></label>
        <label>Priority<select name="importance"><option value="normal"${item?.importance === "normal" || !item ? " selected" : ""}>Normal</option><option value="important"${item?.importance === "important" ? " selected" : ""}>Important</option><option value="critical"${item?.importance === "critical" ? " selected" : ""}>Critical</option></select></label>
        <label>Audience<select name="audience" id="announcement-audience">
          ${state.isSA ? `<option value="all"${item?.audience === "all" || !item ? " selected" : ""}>Employees</option>` : ""}
          <option value="leads"${item?.audience === "leads" ? " selected" : ""}>All Leads</option>
          <option value="departments"${item?.audience === "departments" ? " selected" : ""}>Specific Department</option>
          <option value="users"${item?.audience === "users" ? " selected" : ""}>Selected users</option>
        </select></label>
        <fieldset id="announcement-departments" class="announcement-audience-picker"><legend>Departments</legend><div class="announcement-audience-options">${departmentOptions || '<p class="muted">No departments available.</p>'}</div></fieldset>
        <fieldset id="announcement-users" class="announcement-audience-picker"><legend>Employees</legend><div class="announcement-audience-options">${userOptions || '<p class="muted">No active employees available.</p>'}</div></fieldset>
        <label>Publish date <input name="publish_at" type="datetime-local" value="${esc(dateInput(item?.publish_at))}"></label>
        <label>Expiry date <input name="expires_at" type="datetime-local" value="${esc(dateInput(item?.expires_at))}"></label>
        <label>Attachment URL<input name="attachment_url" type="url" maxlength="2000" value="${esc(item?.attachment_url || "")}"></label>
        <label><input type="checkbox" name="pinned"${item?.pinned ? " checked" : ""}> Pin announcement</label>
        <div class="drawer-actions"><button type="submit" class="primary-action">${item ? "Save changes" : "Publish"}</button><button type="button" class="ghost" id="announcement-cancel">Cancel</button></div>
      </form>`);
    const form = $("#announcement-form");
    $("#announcement-cancel")?.addEventListener("click", () => form.remove());
    const syncAudienceFields = () => {
      const audience = $("#announcement-audience").value;
      $("#announcement-departments").hidden = audience !== "departments";
      $("#announcement-users").hidden = audience !== "users";
    };
    $("#announcement-audience")?.addEventListener("change", syncAudienceFields);
    syncAudienceFields();
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      if (form.dataset.submitting === "true") return;
      form.dataset.submitting = "true";
      const submit = form.querySelector('[type="submit"]');
      submit.disabled = true;
      const initialLabel = submit.textContent;
      submit.textContent = item ? "Saving…" : "Publishing…";
      const fd = new FormData(form);
      const audience = fd.get("audience");
      const department_ids = audience === "departments"
        ? [...form.querySelectorAll('[name="department_ids"]:checked')].map((input) => input.value)
        : [];
      const user_ids = audience === "users"
        ? [...form.querySelectorAll('[name="user_ids"]:checked')].map((input) => input.value)
        : [];
      const localDateToIso = (value) => value ? new Date(value).toISOString() : null;
      try {
        await api(item ? `/api/announcements/${encodeURIComponent(item.id)}` : "/api/announcements", json(item ? "PUT" : "POST", {
          title: fd.get("title"),
          content: fd.get("content"),
          importance: fd.get("importance"),
          audience,
          department_ids,
          user_ids,
          attachment_url: fd.get("attachment_url"),
          publish_at: localDateToIso(fd.get("publish_at")),
          expires_at: localDateToIso(fd.get("expires_at")),
          pinned: fd.has("pinned"),
        }));
        toast(item ? "Announcement updated" : "Announcement published");
        await renderAnnouncements();
        refreshNotifications();
      } catch (error) {
        toast(error.message);
        form.dataset.submitting = "false";
        submit.disabled = false;
        submit.textContent = initialLabel;
      }
    });
  }

  // ── Brand Manual ───────────────────────────────────────────
  async function renderBrandManual() {
    const content = $("#brand-manual-content");
    const status = $("#brand-manual-sync-status");
    const sync = $("#brand-manual-sync");
    if (!content || !status) return;
    const renderBlocks = (blocks) => {
      let output = "";
      let activeList = "";
      let activeListKey = "";
      const closeList = () => {
        if (activeList) output += `</${activeList}>`;
        activeList = "";
        activeListKey = "";
      };
      for (const block of blocks) {
        const value = String(block.text || "");
        if (block.type === "list_item") {
          const nextList = block.ordered ? "ol" : "ul";
          const nextListKey = `${block.list_id || ""}:${nextList}`;
          if (activeListKey !== nextListKey) {
            closeList();
            activeList = nextList;
            activeListKey = nextListKey;
            output += `<${activeList}>`;
          }
          const level = Math.min(8, Math.max(0, Number(block.level) || 0));
          output += `<li style="margin-left:${level * 1.25}rem">${esc(value)}</li>`;
          continue;
        }
        closeList();
        if (block.type === "heading") {
          const level = Math.min(6, Math.max(1, Number(block.level) || 2));
          output += `<h${level}>${esc(value)}</h${level}>`;
        } else if (block.type === "table" && Array.isArray(block.rows)) {
          output += `<div class="brand-manual-table-wrap"><table><tbody>${block.rows.map((row) => `
            <tr>${(Array.isArray(row) ? row : []).map((cell) => `<td>${esc(cell || "")}</td>`).join("")}</tr>
          `).join("")}</tbody></table></div>`;
        } else {
          output += `<p>${esc(value)}</p>`;
        }
      }
      closeList();
      return output;
    };
    try {
      const manual = await api("/api/brand-manual");
      $("#brand-manual-title").textContent = manual.title || "Brand Manual";
      const blocks = Array.isArray(manual.blocks) ? manual.blocks : [];
      content.innerHTML = blocks.length
        ? renderBlocks(blocks)
        : `<p class="brand-manual-error" role="alert">${esc(manual.error || "The Brand Manual source contains no readable content.")}</p>`;
      status.textContent = manual.error
        ? `Could not verify the current source: ${manual.error}${manual.synced_at ? ` Showing the last synced copy from ${formatTimestamp(manual.synced_at)}.` : ""}`
        : manual.synced_at
          ? `Content synced ${formatTimestamp(manual.synced_at)} · source checked automatically every five minutes.`
          : "Source content checked automatically every five minutes.";
      sync?.addEventListener("click", async () => {
        sync.disabled = true;
        status.textContent = "Syncing the full Brand Manual from its source…";
        try {
          const result = await api("/api/brand-manual/sync", json("POST", {}));
          toast(`Brand Manual synced · ${result.blocks_synced} content blocks, ${result.tabs_synced} brand tabs.`);
          await renderBrandManual();
        } catch (error) {
          status.textContent = `Could not sync the Brand Manual: ${error.message}`;
          toast(`Could not sync the Brand Manual: ${error.message}`);
        } finally {
          sync.disabled = false;
        }
      }, { once: true });
    } catch (error) {
      content.innerHTML = `<p class="brand-manual-error" role="alert">Could not load the Brand Manual source: ${esc(error.message)}</p>`;
      status.textContent = `Could not load the Brand Manual source: ${error.message}`;
    }
  }

  // ── International Days ─────────────────────────────────────
  async function renderInternationalDays() {
    const root = $("#international-days-root");
    if (!root) return;
    root.innerHTML = `<p class="muted">Loading international days…</p>`;
    let days;
    let plan;
    let tasks;
    try {
      [days, plan, tasks] = await Promise.all([
        api("/api/international-days?limit=500"),
        api("/api/publishing-plan"),
        state.canManageTasks
          ? api("/api/tasks?open_only=false&limit=1000")
          : Promise.resolve([]),
      ]);
    } catch (error) {
      root.innerHTML = `<section class="master-plan-load-error" role="alert">
        <h2>International Days could not load</h2>
        <p>${esc(error.message || "An unexpected error occurred.")}</p>
        <button type="button" class="primary-action" id="international-days-retry">Try again</button>
      </section>`;
      $("#international-days-retry")?.addEventListener("click", () => {
        renderInternationalDays().catch((retryError) => toast(retryError.message));
      });
      return;
    }
    const canEdit = state.canManageTasks;
    const events = state.events || [];
    const businesses = state.businesses || [];
    const planBrands = plan.brand_rows || [];
    const newestSync = days
      .filter((day) => !day.is_manual && day.updated_at)
      .map((day) => day.updated_at)
      .sort()
      .pop();
    const groupedDays = new Map();
    const monthFormatter = new Intl.DateTimeFormat(undefined, { month: "long", year: "numeric" });
    days.forEach((day) => {
      const monthKey = day.event_date.slice(0, 7);
      if (!groupedDays.has(monthKey)) {
        groupedDays.set(monthKey, {
          title: monthFormatter.format(new Date(`${monthKey}-01T12:00:00`)),
          days: [],
        });
      }
      groupedDays.get(monthKey).days.push(day);
    });
    const monthSections = [...groupedDays.values()].map((month) => {
      const cards = month.days.map((day) => `
        <article class="international-day-card" id="international-day-${esc(day.id)}">
          <div class="international-day-date"><strong>${esc(fmtDate(day.event_date))}</strong><span>${day.days_remaining === 0 ? "Today" : `${day.days_remaining} days remaining`}</span></div>
          <div class="international-day-details">
            <div class="international-day-heading"><h3>${esc(day.title)}</h3><span class="master-plan-source-tag">${esc(day.category || "Observance")}</span>${day.is_manual ? `<span class="master-plan-source-tag">Manual</span>` : ""}</div>
            <p>${esc(day.description || "No description provided by the source.")}</p>
            <div class="international-day-links">
              ${(day.business_names || []).map((name) => `<span class="brand-chip">${esc(name)}</span>`).join("")}
              ${(day.plan_brand_names || []).map((name) => `<span class="master-plan-event-tag">${esc(name)}</span>`).join("")}
              ${(day.campaign_event_ids || []).map((id) => {
                const event = events.find((item) => item.id === id);
                return event ? `<span class="master-plan-event-tag">${esc(event.title)}</span>` : "";
              }).join("")}
              ${(day.task_ids || []).map((id) => `<button type="button" class="text-link mini" data-open-task="${esc(id)}">Linked task</button>`).join("")}
            </div>
            <div class="international-day-meta"><span>Source: ${esc(day.source_name || "Unknown")}</span><span>Reminder: 2 days before</span>
              ${day.source_url ? `<a href="${esc(day.source_url)}" target="_blank" rel="noopener noreferrer">Source details</a>` : ""}</div>
          </div>
          ${canEdit && day.is_manual ? `<div class="international-day-actions"><button type="button" class="ghost mini" data-day-edit="${esc(JSON.stringify(day))}">Edit</button><button type="button" class="ghost mini" data-day-delete="${esc(day.id)}">Delete</button></div>` : ""}
        </article>`).join("");
      return `<section class="international-month-group">
        <header class="international-month-heading"><h3>${esc(month.title)}</h3><span>${month.days.length} event${month.days.length === 1 ? "" : "s"}</span></header>
        <div class="international-days-list">${cards}</div>
      </section>`;
    }).join("");
    root.innerHTML = `
      <div class="ws-head">
        <div><span class="eyebrow">Popular observances &amp; national days</span><h2>International Days</h2>
          <p class="muted">${newestSync ? `Source last refreshed ${esc(formatTimestamp(newestSync))}.` : "Refresh the calendar source to load upcoming observances."} All upcoming events are grouped by month; reminders are sent two days before each date.</p></div>
        <div class="widget-actions">
          ${canEdit ? `<button type="button" class="ghost" id="international-days-sync">Refresh observances</button><button type="button" class="primary-action" id="international-day-add">+ Add event</button>` : ""}
        </div>
      </div>
      <div id="international-days-status" class="muted" role="status" aria-live="polite"></div>
      ${monthSections || `<p class="empty-state">No upcoming international days are stored. ${canEdit ? "Refresh the official list or add an event manually." : "Ask a task manager to refresh the official list."}</p>`}
      ${canEdit ? `<dialog id="international-day-editor" class="master-plan-editor">
        <form id="international-day-form" class="master-plan-editor-form">
          <div class="master-plan-editor-heading"><div><span class="eyebrow">Events</span><h2 id="international-day-editor-title">Add international day</h2></div><button type="button" class="master-plan-editor-close" id="international-day-close" aria-label="Close">×</button></div>
          <label>Event name<input name="title" maxlength="180" required /></label>
          <label>Date<input name="event_date" type="date" required /></label>
          <label>Category<input name="category" maxlength="80" required /></label>
          <label>Description<textarea name="description" rows="3" maxlength="5000"></textarea></label>
          <label>Source URL<input name="source_url" type="url" maxlength="1000" placeholder="https://…" /></label>
          <fieldset class="publishing-event-brands"><legend>Brands</legend><div class="publishing-event-checks">
            ${businesses.map((item) => `<label class="check"><input type="checkbox" name="business_ids" value="${esc(item.id)}" /> ${esc(item.name)}</label>`).join("") || `<span class="muted">No visible brands</span>`}
          </div></fieldset>
          <fieldset class="publishing-event-brands"><legend>Publishing Plan brands / campaigns</legend><div class="publishing-event-checks">
            ${planBrands.map((item) => `<label class="check"><input type="checkbox" name="plan_brand_names" value="${esc(item.brand_name)}" /> ${esc(item.brand_name)}</label>`).join("")}
            ${events.map((item) => `<label class="check"><input type="checkbox" name="campaign_event_ids" value="${esc(item.id)}" /> ${esc(item.title)}</label>`).join("")}
          </div></fieldset>
          <fieldset class="publishing-event-brands"><legend>Tasks</legend><div class="publishing-event-checks">
            ${tasks.map((item) => `<label class="check"><input type="checkbox" name="task_ids" value="${esc(item.id)}" /> ${esc(item.title)} · ${esc(item.business_name || "General")}</label>`).join("") || `<span class="muted">No visible tasks</span>`}
          </div></fieldset>
          <p id="international-day-error" class="form-error hidden" role="alert"></p>
          <div class="master-plan-editor-actions"><button type="button" class="ghost" id="international-day-cancel">Cancel</button><button type="submit" class="primary">Save event</button></div>
        </form></dialog>` : ""}`;

    root.querySelectorAll("[data-open-task]").forEach((button) => {
      button.addEventListener("click", () => openTask(button.dataset.openTask));
    });
    const status = $("#international-days-status");
    const syncButton = $("#international-days-sync");
    syncButton?.addEventListener("click", async () => {
      syncButton.disabled = true;
      status.textContent = "Fetching upcoming national and international observances…";
      try {
        const result = await api("/api/international-days/sync", json("POST", {}));
        toast(`Observances refreshed · ${result.total} events found.`);
        await renderInternationalDays();
      } catch (error) {
        status.textContent = `Could not refresh the official source: ${error.message}`;
        toast(`Could not refresh international days: ${error.message}`);
      } finally {
        syncButton.disabled = false;
      }
    });
    const dialog = $("#international-day-editor");
    const form = $("#international-day-form");
    let editingDayId = "";
    const openEditor = (day = null) => {
      editingDayId = day?.id || "";
      form.reset();
      form.elements.title.value = day?.title || "";
      form.elements.event_date.value = day?.event_date || karachiDate();
      form.elements.category.value = day?.category || "Observance";
      form.elements.description.value = day?.description || "";
      form.elements.source_url.value = day?.source_url || "";
      [
        ["business_ids", day?.business_ids || []],
        ["plan_brand_names", day?.plan_brand_names || []],
        ["campaign_event_ids", day?.campaign_event_ids || []],
        ["task_ids", day?.task_ids || []],
      ].forEach(([name, values]) => {
        const selected = new Set(values);
        form.querySelectorAll(`input[name="${name}"]`).forEach((input) => { input.checked = selected.has(input.value); });
      });
      $("#international-day-editor-title").textContent = editingDayId ? "Edit international day" : "Add international day";
      $("#international-day-error").classList.add("hidden");
      dialog.showModal();
    };
    $("#international-day-add")?.addEventListener("click", () => openEditor());
    root.querySelectorAll("[data-day-edit]").forEach((button) => {
      button.addEventListener("click", () => {
        try { openEditor(JSON.parse(button.dataset.dayEdit)); }
        catch (error) { toast(`Could not open event: ${error.message}`); }
      });
    });
    $("#international-day-close")?.addEventListener("click", () => dialog.close());
    $("#international-day-cancel")?.addEventListener("click", () => dialog.close());
    form?.addEventListener("submit", async (event) => {
      event.preventDefault();
      const error = $("#international-day-error");
      error.classList.add("hidden");
      const payload = Object.fromEntries(new FormData(form).entries());
      for (const name of ["business_ids", "plan_brand_names", "campaign_event_ids", "task_ids"]) {
        payload[name] = [...form.querySelectorAll(`input[name="${name}"]:checked`)].map((input) => input.value);
      }
      try {
        await api(editingDayId
          ? `/api/international-days/${encodeURIComponent(editingDayId)}`
          : "/api/international-days",
        json(editingDayId ? "PATCH" : "POST", payload));
        dialog.close();
        toast(editingDayId ? "International day updated." : "International day added.");
        await renderInternationalDays();
      } catch (err) {
        error.textContent = err.message;
        error.classList.remove("hidden");
      }
    });
    root.querySelectorAll("[data-day-delete]").forEach((button) => {
      button.addEventListener("click", async () => {
        if (!window.confirm("Delete this manually added event?")) return;
        try {
          await api(`/api/international-days/${encodeURIComponent(button.dataset.dayDelete)}`, { method: "DELETE" });
          await renderInternationalDays();
        } catch (error) { toast(`Could not delete event: ${error.message}`); }
      });
    });
  }

  // ── Verbal task and due-date request queue ─────────────────
  async function renderRequests() {
    const root = $("#requests-root");
    if (!root) return;
    root.innerHTML = `<p class="muted">Loading task requests…</p>`;
    const [verbalResult, dueResult] = await Promise.allSettled([
      api("/api/verbal-task-requests"),
      state.canManageTasks ? api("/api/publishing-plan/due-date-requests") : Promise.resolve([]),
    ]);
    const verbalRows = verbalResult.status === "fulfilled" ? verbalResult.value : [];
    const dueRows = dueResult.status === "fulfilled" ? dueResult.value : [];
    const canReviewVerbal = (row) => row.assigned_approver_user_id === state.me?.id;
    const statusLabel = (value) => value[0].toUpperCase() + value.slice(1);
    root.innerHTML = `
      <div class="ws-head"><div><span class="eyebrow">Requests and decisions</span><h2>Task Requests</h2></div></div>
      ${verbalResult.status === "rejected" ? `<p class="form-error">Could not load verbal task requests: ${esc(verbalResult.reason.message)}</p>` : ""}
      ${dueResult.status === "rejected" ? `<p class="form-error">Could not load due-date requests: ${esc(dueResult.reason.message)}</p>` : ""}
      <section class="request-section"><h3>Verbal task assignments</h3>
        <div class="request-list">${verbalRows.map((row) => `
          <article class="request-card">
            <header><div><h4>${esc(row.title)}</h4><span class="muted">${esc(row.business_name)} · ${esc(row.department_name)} · ${esc(formatTimestamp(row.requested_at))}</span></div><span class="request-status status-${esc(row.status)}">${esc(statusLabel(row.status))}</span></header>
            <p>${esc(row.description)}</p>
            <dl><div><dt>Verbally assigned by</dt><dd>${esc(row.verbally_assigned_by)}</dd></div><div><dt>Intended assignee</dt><dd>${esc(row.intended_assignee_name)}</dd></div><div><dt>Received</dt><dd>${esc(row.received_date)}</dd></div><div><dt>Due</dt><dd>${esc(row.due_date || "—")}</dd></div><div><dt>Priority</dt><dd>${esc(row.priority)}</dd></div><div><dt>Requested by</dt><dd>${esc(row.requester_name)}</dd></div></dl>
            ${row.notes ? `<p class="muted">${esc(row.notes)}</p>` : ""}
            ${row.decision_reason ? `<p class="request-decision-note">Decision: ${esc(row.decision_reason)} · ${esc(row.decided_by_name || "")}</p>` : ""}
            ${row.task_id ? `<button type="button" class="text-link" data-open-task="${esc(row.task_id)}">Open created task</button>` : ""}
            ${row.status === "pending" && canReviewVerbal(row) ? `<div class="request-decision"><label>Decision note<input type="text" maxlength="2000" data-verbal-reason="${esc(row.id)}" placeholder="Required if rejecting" /></label><button type="button" class="primary-action" data-verbal-decision="approve" data-id="${esc(row.id)}">Approve and create task</button><button type="button" class="ghost" data-verbal-decision="reject" data-id="${esc(row.id)}">Reject</button></div>` : ""}
          </article>`).join("") || `<p class="empty-state">No verbal task requests.</p>`}</div>
      </section>
      ${state.canManageTasks ? `<section class="request-section"><h3>Publishing due-date change requests</h3>
        <div class="request-list">${dueRows.map((row) => `
          <article class="request-card">
            <header><div><h4>${esc(row.brand_name)} · ${esc(row.field_name.replace(/_iso$/, "").replace(/_/g, " "))}</h4><span class="muted">${esc(row.requester_name)} · ${esc(formatTimestamp(row.requested_at))}</span></div><span class="request-status status-${esc(row.status)}">${esc(statusLabel(row.status))}</span></header>
            <p><strong>${esc(row.previous_date)} → ${esc(row.new_date)}</strong></p><p>${esc(row.reason)}</p>
            ${row.status !== "pending" ? `<p class="request-decision-note">${esc(row.status)} ${row.approver_name ? `by ${esc(row.approver_name)}` : ""} · ${esc(formatTimestamp(row.decided_at))}${row.decision_reason ? ` · ${esc(row.decision_reason)}` : ""}</p>` : ""}
            ${state.isSA && row.assigned_approver_user_id === state.me?.id && row.status === "pending" ? `<div class="request-decision"><label>Decision note<input type="text" maxlength="2000" data-due-reason="${esc(row.id)}" placeholder="Required if rejecting" /></label><button type="button" class="primary-action" data-due-decision="approve" data-id="${esc(row.id)}">Approve</button><button type="button" class="ghost" data-due-decision="reject" data-id="${esc(row.id)}">Reject</button></div>` : ""}
          </article>`).join("") || `<p class="empty-state">No due-date change requests.</p>`}</div>
      </section>` : ""}`;

    root.querySelectorAll("[data-open-task]").forEach((button) => button.addEventListener("click", () => openTask(button.dataset.openTask)));
    root.querySelectorAll("[data-verbal-decision]").forEach((button) => button.addEventListener("click", async () => {
      const id = button.dataset.id;
      const reason = root.querySelector(`[data-verbal-reason="${CSS.escape(id)}"]`)?.value.trim() || "";
      if (button.dataset.verbalDecision === "reject" && !reason) {
        toast("Add a reason before rejecting this request.", "error");
        return;
      }
      try {
        await api(`/api/verbal-task-requests/${encodeURIComponent(id)}/decision`, json("POST", { action: button.dataset.verbalDecision, reason }));
        toast(`Verbal task request ${button.dataset.verbalDecision === "approve" ? "approved" : "rejected"}.`);
        await renderRequests();
        afterChange();
      } catch (error) { toast(error.message, "error"); }
    }));
    root.querySelectorAll("[data-due-decision]").forEach((button) => button.addEventListener("click", async () => {
      const id = button.dataset.id;
      const reason = root.querySelector(`[data-due-reason="${CSS.escape(id)}"]`)?.value.trim() || "";
      if (button.dataset.dueDecision === "reject" && !reason) {
        toast("Add a reason before rejecting this request.", "error");
        return;
      }
      try {
        await api(`/api/publishing-plan/due-date-requests/${encodeURIComponent(id)}/decision`, json("POST", { action: button.dataset.dueDecision, reason }));
        toast(`Due-date request ${button.dataset.dueDecision === "approve" ? "approved" : "rejected"}.`);
        await renderRequests();
        refreshNotifications();
      } catch (error) { toast(error.message, "error"); }
    }));
  }

  // ── Publishing Plan dashboard ──────────────────────────────
  async function renderPublishingPlan() {
    const root = $("#publishing-plan-root");
    if (!root) return;
    root.innerHTML = `<p class="muted">Loading the publishing plan…</p>`;
    let data;
    try {
      data = await api("/api/publishing-plan");
    } catch (error) {
      root.innerHTML = `<section class="master-plan-load-error" role="alert">
        <h2>Publishing Plan could not load</h2>
        <p>${esc(error.message || "An unexpected error occurred.")}</p>
        <button type="button" class="primary-action" id="publishing-plan-retry">Try again</button>
      </section>`;
      $("#publishing-plan-retry")?.addEventListener("click", () => {
        renderPublishingPlan().catch((retryError) => {
          console.error("Publishing Plan retry failed:", retryError);
          root.querySelector(".master-plan-load-error p").textContent = retryError.message;
        });
      });
      return;
    }

    const brandRows = data.brand_rows || [];
    const metrics = data.metrics || {};
    const statusValues = [...new Set(brandRows.map((row) => row.status).filter(Boolean))]
      .sort((a, b) => a.localeCompare(b));
    const urgentBrands = new Set((data.urgent_rows || []).map((row) => row.brand_name));
    const displayValue = (value) => value ? esc(value) : "—";
    const formatPlanDate = (value, fallback) => {
      if (!value) return displayValue(fallback);
      const parsed = new Date(`${value}T00:00:00`);
      return Number.isNaN(parsed.getTime())
        ? displayValue(fallback)
        : esc(new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric", year: "numeric" }).format(parsed));
    };
    const canEditPlan = state.isSA;
    const canRequestDueDate = state.canManageTasks && !state.isSA;
    const sheetConflicts = data.sheet_conflicts || [];
    const conflictPanel = state.isSA && sheetConflicts.length
      ? `<section class="publishing-conflicts"><div><span class="eyebrow">Needs review</span><h2>Sheet sync conflicts</h2><p class="muted">Both values are preserved. Choose which value should become the source of truth.</p></div>
          <div class="publishing-conflict-list">${sheetConflicts.map((item) => `
            <article class="publishing-conflict-card">
              <div><strong>${esc(item.brand_name)} · ${esc(item.field_name.replace(/_iso$/, "").replace(/_/g, " "))}</strong>
                <dl><div><dt>Google Sheet</dt><dd>${esc(item.sheet_value || "—")}</dd></div><div><dt>Dashboard</dt><dd>${esc(item.dashboard_value || "—")}</dd></div></dl>
                <small class="muted">Detected ${esc(formatTimestamp(item.detected_at))}</small></div>
              <div class="publishing-conflict-actions"><button type="button" class="ghost" data-sheet-conflict="${esc(item.id)}" data-choice="sheet">Use Sheet</button><button type="button" class="primary-action" data-sheet-conflict="${esc(item.id)}" data-choice="dashboard">Use Dashboard</button></div>
            </article>`).join("")}</div></section>`
      : "";
    const planEvents = data.events || [];
    const normPlanName = (value) => String(value || "").trim().toLocaleLowerCase().replace(/\s+/g, " ");
    const eventIdsByBrandKey = {};
    planEvents.forEach((event) => {
      (event.plan_brand_names || []).forEach((name) => {
        const key = normPlanName(name);
        (eventIdsByBrandKey[key] = eventIdsByBrandKey[key] || []).push(event.id);
      });
    });
    const rowMeta = (row) => {
      const search = Object.values(row).filter((value) => typeof value === "string")
        .join(" ").toLocaleLowerCase();
      const requestText = [
        row.planning_date_request,
        row.planning_request_status,
        row.graphics_date_request,
        row.graphics_request_status,
        row.social_scheduling_issue,
      ].some((value) => String(value || "").trim());
      return {
        search,
        status: String(row.status || ""),
        urgent: urgentBrands.has(row.brand_name),
        sale: [row.sale_status, row.sale_new_collection, row.new_year_sale]
          .some((value) => String(value || "").trim()),
        request: requestText,
        writing: /writ|planning/i.test(row.status || ""),
        designing: /design|graphic/i.test(row.status || ""),
      };
    };
    const planningRequests = brandRows.filter((row) => rowMeta(row).request).length;
    const phaseCount = (pattern) => brandRows.filter((row) => pattern.test(row.status || "")).length;
    const planDateState = (iso) => {
      if (!/^\d{4}-\d{2}-\d{2}$/.test(String(iso || ""))) return "";
      const target = new Date(`${iso}T00:00:00`);
      if (Number.isNaN(target.getTime())) return "";
      const today = new Date();
      today.setHours(0, 0, 0, 0);
      const days = Math.round((target - today) / 86400000);
      if (days < 0) return `${Math.abs(days)} ${Math.abs(days) === 1 ? "day" : "days"} overdue`;
      if (days === 0) return "Due today";
      if (days === 1) return "Due tomorrow";
      return "On track";
    };
    const planDateCell = (iso, fallback) => {
      const stateLabel = planDateState(iso);
      const stateClass = stateLabel.toLocaleLowerCase().includes("overdue")
        ? "is-overdue"
        : stateLabel.startsWith("Due") ? "is-due" : "is-on-track";
      return `<span>${formatPlanDate(iso, fallback)}</span>${stateLabel ? `<small class="master-plan-date-state ${stateClass}">${esc(stateLabel)}</small>` : ""}`;
    };
    const valueCell = (value) => value
      ? `<span class="master-plan-cell-value">${esc(value)}</span>`
      : "—";
    const multiValueCell = (fields) => {
      const values = fields.filter(([, value]) => String(value || "").trim());
      return values.length
        ? `<div class="master-plan-cell-list">${values.map(([label, value]) => `<span><small>${esc(label)}</small>${esc(value)}</span>`).join("")}</div>`
        : "—";
    };
    const tableRows = brandRows.map((row) => {
      const meta = rowMeta(row);
      const planDates = [
        row.planning_due_date_iso,
        row.graphics_due_date_iso,
        row.social_scheduling_due_date_iso,
        row.social_media_scheduling_iso,
        row.planning_till_date_iso,
        row.graphics_till_date_iso,
      ].filter((value) => /^\d{4}-\d{2}-\d{2}$/.test(String(value || "")));
      const saleFields = [
        ["12.12 Sale Status", row.sale_status],
        ["Sale | New Collection", row.sale_new_collection],
        ["New Year Sale", row.new_year_sale],
        ["Pre-hype", row.pre_hype],
        ["Creatives included in sale and launch plan", row.creatives_included_in_sale_and_launch_plan],
      ];
      const storyFields = [
        ["Extra Stories Required", row.extra_stories_required],
        ["Sale Stories", row.sale_stories],
        ["Sale Grid", row.sale_grid],
        ["Sale Banner", row.sale_banner],
        ["25 dec Stories", row.dec_25_stories],
        ["New Year Stories", row.new_year_stories],
        ["Christmas Stories", row.christmas_stories],
      ];
      const departments = [
        row.planning_due_date_iso || row.planning_date_request || row.planning_request_status ? "planning" : "",
        row.graphics_due_date_iso || row.graphics_date_request || row.graphics_request_status ? "graphics" : "",
        row.social_scheduling_due_date_iso || row.social_media_scheduling_iso || row.social_scheduling_issue ? "social" : "",
      ].filter(Boolean);
      const dateSort = (value) => /^\d{4}-\d{2}-\d{2}$/.test(String(value || "")) ? value : "";
      return `
        <tr
          data-plan-search="${esc(meta.search)}"
          data-plan-dates="${esc(planDates.join("|"))}"
          data-plan-status="${esc(meta.status)}"
          data-plan-urgent="${meta.urgent ? "yes" : "no"}"
          data-plan-sale="${meta.sale ? "yes" : "no"}"
          data-plan-request="${meta.request ? "yes" : "no"}"
          data-plan-writing="${meta.writing ? "yes" : "no"}"
          data-plan-designing="${meta.designing ? "yes" : "no"}"
          data-plan-event-ids="${esc((eventIdsByBrandKey[normPlanName(row.brand_name)] || []).join("|"))}"
          data-plan-reviewer="${esc(row.graphics_checked_by || "")}"
          data-plan-department="${esc(departments.join("|"))}"
          data-sort-brand="${esc(row.brand_name || "")}"
          data-sort-checked="${esc(row.graphics_checked_by || "")}"
          data-sort-status="${esc(row.status || "")}"
          data-sort-planning-due="${esc(dateSort(row.planning_due_date_iso))}"
          data-sort-graphics-due="${esc(dateSort(row.graphics_due_date_iso))}"
          data-sort-graphics-progress="${esc(dateSort(row.graphics_till_date_iso))}"
          data-sort-smm-date="${esc(dateSort(row.social_media_scheduling_iso))}"
          data-sort-sale="${esc(row.sale_new_collection || row.new_year_sale || "")}"
          data-sort-upcoming="${esc(row.upcoming_events || "")}"
          data-sort-stories="${esc(row.extra_stories_required || "")}"
          data-sort-newsletters="${esc(row.newsletters || "")}"
          data-sort-pending="${esc(row.social_scheduling_issue || "")}"
          data-sort-updated="${esc(row.last_updated_at || "")}">
          <td><strong>${displayValue(row.brand_name)}</strong>${row.manual_entry ? '<small class="master-plan-source-tag">Dashboard entry</small>' : ""}</td>
          <td>${valueCell(row.graphics_checked_by)}</td>
          <td>${row.status ? `<span class="master-plan-status">${esc(row.status)}</span>` : "—"}${multiValueCell([
            ["Planning Date Request", row.planning_date_request],
            ["Planning Request Status", row.planning_request_status],
          ])}</td>
          <td><div class="master-plan-cell-list">
            ${planDateCell(row.planning_due_date_iso, row.planning_due_date)}
            <span><small>Planning till</small>${formatPlanDate(row.planning_till_date_iso, row.planning_till_date)}</span>
          </div></td>
          <td>${planDateCell(row.graphics_due_date_iso, row.graphics_due_date)}</td>
          <td>${multiValueCell([
            ["Till", row.graphics_till_date_iso || row.graphics_till_date],
            ["Graphics Date Request", row.graphics_date_request],
            ["Progress", row.graphics_request_status],
          ])}</td>
          <td>${multiValueCell([
            ["Scheduled", row.social_media_scheduling_iso || row.social_media_scheduling],
            ["Due", row.social_scheduling_due_date_iso || row.social_scheduling_due_date],
          ])}</td>
          <td>${multiValueCell(saleFields)}</td>
          <td>${valueCell(row.upcoming_events)}</td>
          <td>${multiValueCell(storyFields)}</td>
          <td>${valueCell(row.newsletters)}</td>
          <td>${valueCell(row.social_scheduling_issue)}</td>
          <td><time datetime="${esc(row.last_updated_at || "")}">${esc(row.last_updated_at ? formatTimestamp(row.last_updated_at) : "—")}</time></td>
          <td class="master-plan-actions-cell">
            ${canEditPlan ? `<button type="button" class="master-plan-edit" data-plan-edit="${esc(JSON.stringify(row))}">Edit</button>` : ""}
            <button type="button" class="ghost mini" data-plan-history="${esc(row.brand_name)}">History</button>
            <div class="master-plan-history hidden" data-plan-history-content="${esc(row.brand_name)}" aria-live="polite"></div>
          </td>
        </tr>`;
    }).join("");

    const editorFields = [
      ["graphics_checked_by", "Graphics checked by", "text"],
      ["sale_status", "12.12 sale status", "text"],
      ["graphics_till_date_iso", "Graphics till date", "date"],
      ["planning_till_date_iso", "Planning till date", "date"],
      ["status", "Status / phase", "text"],
      ["planning_due_date_iso", "Due date for planning", "date"],
      ["planning_date_request", "Planning date request", "text"],
      ["planning_request_status", "Planning request status", "text"],
      ["graphics_due_date_iso", "Due date for graphics", "date"],
      ["graphics_request_status", "Graphics request status", "text"],
      ["social_scheduling_due_date_iso", "Social scheduling due date", "date"],
      ["social_scheduling_issue", "Social scheduling notes", "text"],
    ];
    const editor = canEditPlan ? `
      <dialog id="master-plan-editor" class="master-plan-editor">
        <form class="master-plan-editor-form">
          <div class="master-plan-editor-heading">
            <div><span class="eyebrow">Super admin</span><h2 id="master-plan-editor-title">Add a brand</h2></div>
            <button type="button" id="master-plan-editor-close" class="master-plan-editor-close" aria-label="Close editor">×</button>
          </div>
          <label class="master-plan-editor-brand">Brand name
            <input name="brand_name" required maxlength="160" placeholder="Enter brand name" />
          </label>
          <section><h3>Progress and sale</h3>
            <div class="master-plan-editor-fields">${editorFields.slice(0, 5).map(([name, label, type]) => `
              <label>${esc(label)}${type === "date" ? '<small class="due-lock">🔒 Locked after first assignment</small>' : ""}<input name="${esc(name)}" type="${esc(type)}" ${type === "text" ? 'maxlength="500"' : ""} /></label>
            `).join("")}</div>
          </section>
          <label class="due-date-reason">Reason for changing a locked due date
            <input name="due_date_change_reason" maxlength="1000" placeholder="Required only when changing an assigned date" />
          </label>
          <section><h3>Deadlines and requests</h3>
            <div class="master-plan-editor-fields">${editorFields.slice(5).map(([name, label, type]) => `
              <label>${esc(label)}<input name="${esc(name)}" type="${esc(type)}" ${type === "text" ? 'maxlength="500"' : ""} /></label>
            `).join("")}</div>
          </section>
          <p id="master-plan-editor-error" class="form-error hidden" role="alert"></p>
          <div class="master-plan-editor-actions">
            <button type="button" id="master-plan-delete" class="danger hidden">Delete brand</button>
            <span></span>
            <button type="button" id="master-plan-editor-cancel" class="ghost">Cancel</button>
            <button type="submit" class="primary">Save brand</button>
          </div>
        </form>
      </dialog>` : "";

    const eventsDialog = canEditPlan ? `
      <dialog id="publishing-events-dialog" class="master-plan-editor">
        <div class="master-plan-editor-heading">
          <div><span class="eyebrow">Super admin</span><h2>Publishing events</h2></div>
          <button type="button" id="publishing-events-close" class="master-plan-editor-close" aria-label="Close">×</button>
        </div>
        <p class="muted">Create events like sales or launches, link them to Publishing Plan brands, and archive them when finished. Events also appear across the dashboard calendar and reports.</p>
        <div id="publishing-events-list" class="publishing-events-list"></div>
        <form id="publishing-event-form" class="publishing-event-form hidden">
          <input type="hidden" name="event_id" />
          <div class="master-plan-editor-fields">
            <label>Event name<input name="title" required maxlength="180" placeholder="e.g. New Year Sale" /></label>
            <label>Type
              <select name="event_type">
                <option value="event">Event</option>
                <option value="sale">Sale</option>
                <option value="launch">Launch</option>
                <option value="campaign">Campaign</option>
              </select>
            </label>
            <label>Start date & time<input name="starts_at" type="datetime-local" required /></label>
            <label>End date & time<input name="ends_at" type="datetime-local" /></label>
          </div>
          <label>Description<textarea name="notes" rows="2" maxlength="2000" placeholder="Optional details shown across the dashboard"></textarea></label>
          <fieldset class="publishing-event-brands"><legend>Participating brands (tasks &amp; calendar)</legend>
            <div class="publishing-event-checks">${(state.businesses || []).map((b) => `<label class="check"><input type="checkbox" name="business_id" value="${esc(b.id)}" /> ${esc(b.name)}</label>`).join("")}</div>
          </fieldset>
          <fieldset class="publishing-event-brands"><legend>Publishing Plan brands</legend>
            <div class="publishing-event-checks">${brandRows.map((row) => `<label class="check"><input type="checkbox" name="plan_brand" value="${esc(row.brand_name)}" /> ${esc(row.brand_name)}</label>`).join("") || `<span class="muted">Add brands to the plan first.</span>`}</div>
          </fieldset>
          <p id="publishing-event-error" class="form-error hidden" role="alert"></p>
          <div class="master-plan-editor-actions">
            <button type="button" id="publishing-event-cancel" class="ghost">Cancel</button>
            <button type="submit" class="primary">Save event</button>
          </div>
        </form>
        <div class="master-plan-editor-actions">
          <button type="button" id="publishing-event-new" class="primary">New event</button>
        </div>
      </dialog>` : "";

    root.innerHTML = `
      <header class="master-plan-page-heading">
        <div><span class="eyebrow">Planning dashboard</span><h1>Publishing Plan</h1>
          <p>Manage every brand, deadline, and request in one place.</p>
          ${data.last_sheet_sync_at
            ? `<p class="muted">Two-way sync is enabled: sheet updates are pulled here, and dashboard edits are sent to Google Sheets. Conflicting edits are preserved for review.</p><p class="master-plan-sync-time">Last sheet sync · ${esc(formatTimestamp(data.last_sheet_sync_at))}</p>`
            : `<p class="muted">Dashboard entries are saved locally. Sync the connected sheet to start two-way updates.</p>`}</div>
        ${canEditPlan ? `<div class="master-plan-heading-actions">
          ${data.source_spreadsheet_id ? `<button type="button" id="publishing-plan-sync-sheet" class="ghost">Sync sheet changes</button>` : ""}
          <button type="button" id="publishing-events-manage" class="ghost">Manage events</button>
          <button type="button" id="master-plan-add" class="primary">Add brand</button>
        </div>` : ""}
      </header>
      ${conflictPanel}
      ${canRequestDueDate ? `<section class="request-form-card publishing-due-request-form"><h2>Request a locked due-date change</h2>
        <p class="muted">A super admin must approve any change. Your reason is included in the audit history.</p>
        <form id="publishing-due-request-form" class="request-form">
          <label>Brand<select name="brand_name" required><option value="">Choose brand</option>${brandRows.map((row) => `<option value="${esc(row.brand_name)}">${esc(row.brand_name)}</option>`).join("")}</select></label>
          <label>Locked date<select name="field_name" required><option value="">Choose a brand first</option></select></label>
          <label>New date<input name="new_date" type="date" required /></label>
          <label>Reason<textarea name="reason" rows="2" maxlength="1000" required></textarea></label>
          <p id="publishing-due-request-error" class="form-error hidden" role="alert"></p>
          <button type="submit" class="primary-action">Submit request</button>
        </form></section>` : ""}
      <section class="master-plan-dashboard" aria-label="Publishing Plan dashboard">
        <div class="master-plan-metrics">
          <button type="button" class="master-plan-metric active" data-plan-filter="all" aria-pressed="true"><span>Total brands</span><strong>${brandRows.length}</strong></button>
          <button type="button" class="master-plan-metric" data-plan-filter="urgent" aria-pressed="false"><span>Urgent deadlines</span><strong>${Number(metrics.urgent_count || 0)}</strong></button>
          <button type="button" class="master-plan-metric" data-plan-filter="writing" aria-pressed="false"><span>Writing / planning</span><strong>${phaseCount(/writ|planning/i)}</strong></button>
          <button type="button" class="master-plan-metric" data-plan-filter="designing" aria-pressed="false"><span>Designing</span><strong>${phaseCount(/design|graphic/i)}</strong></button>
          <button type="button" class="master-plan-metric" data-plan-filter="sale" aria-pressed="false"><span>Sale status set</span><strong>${Number(metrics.sale_status_count || 0)}</strong></button>
          <button type="button" class="master-plan-metric" data-plan-filter="request" aria-pressed="false"><span>Planning requests</span><strong>${planningRequests}</strong></button>
        </div>
        ${(data.urgent_rows || []).length ? `
          <aside class="master-plan-alert" role="status">
            <div><strong>Deadlines needing attention</strong><span>Overdue or due tomorrow · select a brand to find it</span></div>
            <ul>${data.urgent_rows.slice(0, 6).map((item) => `
              <li><button type="button" data-plan-alert="${esc(item.brand_name)}">
                <strong>${esc(item.brand_name)}</strong>
                <span>${item.deadlines.map((deadline) => `${esc(deadline.phase)} · ${formatPlanDate(deadline.date, deadline.date)}`).join(" / ")}</span>
              </button></li>
            `).join("")}</ul>
            ${data.urgent_rows.length > 6 ? `<small>+ ${data.urgent_rows.length - 6} more brands</small>` : ""}
          </aside>` : ""}
        <div class="master-plan-controls">
          <div class="master-plan-tabs" role="group" aria-label="Filter brands">
            <button type="button" class="active" data-plan-filter="all" aria-pressed="true">All brands</button>
            <button type="button" data-plan-filter="urgent" aria-pressed="false">Urgent</button>
            <button type="button" data-plan-filter="writing" aria-pressed="false">Writing / planning</button>
            <button type="button" data-plan-filter="designing" aria-pressed="false">Designing</button>
            <button type="button" data-plan-filter="sale" aria-pressed="false">Sale status</button>
            <button type="button" data-plan-filter="request" aria-pressed="false">Requests</button>
          </div>
          <form id="master-plan-filters" class="master-plan-filters">
            <label>Event
              <select name="event_id">
                <option value="">All events</option>
                ${planEvents.map((event) => `<option value="${esc(event.id)}">${esc(event.title)}${event.plan_brand_names?.length ? ` · ${event.plan_brand_names.length} brands` : ""}</option>`).join("")}
              </select>
            </label>
            <label>Status
              <select name="status"><option value="">All statuses</option><option value="__empty">No status</option>${statusValues.map((value) => `<option value="${esc(value)}">${esc(value)}</option>`).join("")}</select>
            </label>
            <label>Department
              <select name="department"><option value="">All departments</option><option value="planning">Planning</option><option value="graphics">Graphics</option><option value="social">Social Media</option></select>
            </label>
            <label>Checked by
              <select name="reviewer"><option value="">All reviewers</option>${[...new Set(brandRows.map((row) => row.graphics_checked_by).filter(Boolean))].sort((a, b) => a.localeCompare(b)).map((value) => `<option value="${esc(value)}">${esc(value)}</option>`).join("")}</select>
            </label>
            <label>Deadline from <input type="date" name="due_from" /></label>
            <label>Deadline to <input type="date" name="due_to" /></label>
            <label>Search brands and requests
              <input type="search" name="query" placeholder="Brand, reviewer, request, or status…" />
            </label>
          </form>
          <div class="master-plan-results"><strong id="master-plan-result-count">${brandRows.length} brands</strong><span>Click a column heading to sort. Dates and statuses follow the source sheet.</span></div>
        </div>
        ${brandRows.length
          ? `<div id="master-plan-table-wrap" class="master-plan-table-wrap">
               <table class="master-plan-table">
                 <thead><tr>
                   <th scope="col"><button type="button" class="master-plan-sort" data-plan-sort="brand">Brand Name</button></th>
                   <th scope="col"><button type="button" class="master-plan-sort" data-plan-sort="checked">Checked By</button></th>
                   <th scope="col"><button type="button" class="master-plan-sort" data-plan-sort="status">Plan Status</button></th>
                   <th scope="col"><button type="button" class="master-plan-sort" data-plan-sort="planning-due">Planning Due Date</button></th>
                   <th scope="col"><button type="button" class="master-plan-sort" data-plan-sort="graphics-due">Graphics Due Date</button></th>
                   <th scope="col"><button type="button" class="master-plan-sort" data-plan-sort="graphics-progress">Graphics Progress</button></th>
                   <th scope="col"><button type="button" class="master-plan-sort" data-plan-sort="smm-date">SMM Scheduling Date</button></th>
                   <th scope="col"><button type="button" class="master-plan-sort" data-plan-sort="sale">Sale &amp; Launch Status</button></th>
                   <th scope="col"><button type="button" class="master-plan-sort" data-plan-sort="upcoming">Upcoming Events</button></th>
                   <th scope="col"><button type="button" class="master-plan-sort" data-plan-sort="stories">Stories</button></th>
                   <th scope="col"><button type="button" class="master-plan-sort" data-plan-sort="newsletters">Newsletter Tracking</button></th>
                   <th scope="col"><button type="button" class="master-plan-sort" data-plan-sort="pending">Pending Actions</button></th>
                   <th scope="col"><button type="button" class="master-plan-sort" data-plan-sort="updated">Last Updated</button></th>
                   <th scope="col">Actions</th>
                 </tr></thead>
                 <tbody id="master-plan-table-body">${tableRows}</tbody>
               </table>
             </div>
             <p id="master-plan-empty" class="master-plan-no-results hidden">No brands match these filters.</p>`
          : `<section class="master-plan-empty">
               <div class="master-plan-empty-icon" aria-hidden="true">＋</div>
               <h2>Your dashboard is ready</h2>
               <p>${canEditPlan ? "Add your first brand below. Add and update planning data here—no spreadsheet required." : "A super admin has not added any brands yet."}</p>
               ${canEditPlan ? `<button type="button" class="primary" data-open-plan-editor>Add your first brand</button>` : ""}
             </section>`}
      </section>
      ${editor}${eventsDialog}`;

    let activeFilter = "all";
    const filterButtons = [...root.querySelectorAll("[data-plan-filter]")];
    const planRows = [...root.querySelectorAll("#master-plan-table-body tr")];
    const planTableBody = $("#master-plan-table-body");
    const filterForm = $("#master-plan-filters");
    const sortKeys = {
      brand: "sortBrand",
      checked: "sortChecked",
      status: "sortStatus",
      "planning-due": "sortPlanningDue",
      "graphics-due": "sortGraphicsDue",
      "graphics-progress": "sortGraphicsProgress",
      "smm-date": "sortSmmDate",
      sale: "sortSale",
      upcoming: "sortUpcoming",
      stories: "sortStories",
      newsletters: "sortNewsletters",
      pending: "sortPending",
      updated: "sortUpdated",
    };
    let activeSort = "brand";
    let sortDirection = 1;
    const sortPlanRows = () => {
      const property = sortKeys[activeSort];
      if (!planTableBody || !property) return;
      planRows.sort((left, right) => {
        const a = left.dataset[property] || "";
        const b = right.dataset[property] || "";
        if (!a && b) return 1;
        if (a && !b) return -1;
        return a.localeCompare(b, undefined, { numeric: true, sensitivity: "base" }) * sortDirection;
      });
      planTableBody.replaceChildren(...planRows);
      root.querySelectorAll("[data-plan-sort]").forEach((button) => {
        const active = button.dataset.planSort === activeSort;
        button.parentElement.setAttribute(
          "aria-sort",
          active ? (sortDirection === 1 ? "ascending" : "descending") : "none",
        );
        button.setAttribute("aria-label", `${button.textContent.trim()}, sort ${active && sortDirection === 1 ? "descending" : "ascending"}`);
      });
    };
    const applyFilters = () => {
      const status = filterForm?.elements.status.value || "";
      const department = filterForm?.elements.department.value || "";
      const reviewer = filterForm?.elements.reviewer.value || "";
      const dueFrom = filterForm?.elements.due_from.value || "";
      const dueTo = filterForm?.elements.due_to.value || "";
      const query = (filterForm?.elements.query.value || "").trim().toLocaleLowerCase();
      const selectedEvent = filterForm?.elements.event_id?.value || "";
      let visible = 0;
      planRows.forEach((row) => {
        const matchesEvent = !selectedEvent
          || (row.dataset.planEventIds || "").split("|").includes(selectedEvent);
        const matchesFilter = activeFilter === "all"
          || (activeFilter === "urgent" && row.dataset.planUrgent === "yes")
          || (activeFilter === "sale" && row.dataset.planSale === "yes")
          || (activeFilter === "request" && row.dataset.planRequest === "yes")
          || (activeFilter === "writing" && row.dataset.planWriting === "yes")
          || (activeFilter === "designing" && row.dataset.planDesigning === "yes");
        const matchesStatus = !status
          || (status === "__empty" && !row.dataset.planStatus)
          || row.dataset.planStatus === status;
        const dates = row.dataset.planDates.split("|").filter(Boolean);
        const matchesDate = (!dueFrom && !dueTo)
          || dates.some((value) => (!dueFrom || value >= dueFrom) && (!dueTo || value <= dueTo));
        const matchesDepartment = !department
          || (row.dataset.planDepartment || "").split("|").includes(department);
        const matchesReviewer = !reviewer || row.dataset.planReviewer === reviewer;
        const matches = matchesFilter && matchesStatus && matchesEvent
          && matchesDate && matchesDepartment && matchesReviewer
          && (!query || row.dataset.planSearch.includes(query));
        row.classList.toggle("hidden", !matches);
        if (matches) visible += 1;
      });
      sortPlanRows();
      $("#master-plan-empty")?.classList.toggle("hidden", visible > 0);
      const resultCount = $("#master-plan-result-count");
      if (resultCount) resultCount.textContent = `${visible} ${visible === 1 ? "brand" : "brands"}`;
    };
    const setActiveFilter = (filter) => {
      activeFilter = filter;
      filterButtons.forEach((button) => {
        const active = button.dataset.planFilter === filter;
        button.classList.toggle("active", active);
        button.setAttribute("aria-pressed", String(active));
      });
      applyFilters();
    };
    filterButtons.forEach((button) => {
      button.addEventListener("click", () => setActiveFilter(button.dataset.planFilter));
    });
    filterForm?.addEventListener("submit", (event) => event.preventDefault());
    filterForm?.elements.status.addEventListener("change", applyFilters);
    filterForm?.elements.department.addEventListener("change", applyFilters);
    filterForm?.elements.reviewer.addEventListener("change", applyFilters);
    filterForm?.elements.event_id?.addEventListener("change", applyFilters);
    filterForm?.elements.due_from.addEventListener("change", applyFilters);
    filterForm?.elements.due_to.addEventListener("change", applyFilters);
    filterForm?.elements.query.addEventListener("input", applyFilters);
    root.querySelectorAll("[data-plan-sort]").forEach((button) => {
      button.addEventListener("click", () => {
        const sort = button.dataset.planSort;
        if (activeSort === sort) sortDirection *= -1;
        else {
          activeSort = sort;
          sortDirection = 1;
        }
        sortPlanRows();
      });
    });
    applyFilters();
    root.querySelectorAll("[data-plan-alert]").forEach((button) => {
      button.addEventListener("click", () => {
        if (filterForm) filterForm.elements.query.value = button.dataset.planAlert;
        setActiveFilter("urgent");
        root.querySelector("#master-plan-table-wrap")?.scrollIntoView({ behavior: "smooth", block: "nearest" });
      });
    });
    root.querySelectorAll("[data-plan-history]").forEach((button) => {
      button.addEventListener("click", async () => {
        const brandName = button.dataset.planHistory;
        const target = root.querySelector(`[data-plan-history-content="${CSS.escape(brandName)}"]`);
        if (!target) return;
        target.classList.remove("hidden");
        target.innerHTML = `<span class="muted">Loading history…</span>`;
        try {
          const history = await api(`/api/publishing-plan/brands/${encodeURIComponent(brandName)}/due-date-history`);
          target.innerHTML = history.length ? history.map((entry) => `
            <p><strong>${esc(entry.field_name.replace(/_iso$/, "").replace(/_/g, " "))}</strong>
              ${esc(entry.previous_date)} → ${esc(entry.new_date)} · ${esc(entry.actor_name)} · ${esc(formatTimestamp(entry.changed_at))}
              <span>${esc(entry.reason)}</span></p>`).join("") : `<span class="muted">No due-date changes recorded.</span>`;
        } catch (error) {
          target.textContent = `Could not load due-date history: ${error.message}`;
        }
      });
    });

    const editorDialog = $("#master-plan-editor");
    const editorForm = editorDialog?.querySelector("form");
    let editingBrand = "";
    let editingRow = {};
    const openEditor = (row = {}) => {
      if (!editorDialog || !editorForm) return;
      editingRow = row;
      editingBrand = row.brand_name || "";
      $("#master-plan-editor-title").textContent = editingBrand ? `Edit ${editingBrand}` : "Add a brand";
      editorForm.elements.brand_name.value = row.brand_name || "";
      editorForm.elements.brand_name.readOnly = Boolean(editingBrand);
      [
        "graphics_checked_by",
        "sale_status",
        "graphics_till_date_iso",
        "planning_till_date_iso",
        "status",
        "planning_due_date_iso",
        "planning_date_request",
        "planning_request_status",
        "graphics_due_date_iso",
        "graphics_request_status",
        "social_scheduling_due_date_iso",
        "social_scheduling_issue",
      ].forEach((name) => {
        editorForm.elements[name].value = row[name] || "";
      });
      editorForm.elements.due_date_change_reason.value = "";
      $("#master-plan-editor-error").classList.add("hidden");
      $("#master-plan-delete")?.classList.toggle("hidden", !editingBrand);
      editorDialog.showModal();
      editorForm.elements.brand_name.focus();
    };
    const closeEditor = () => editorDialog?.close();
    $("#master-plan-add")?.addEventListener("click", () => openEditor());
    root.querySelectorAll("[data-open-plan-editor]").forEach((button) => {
      button.addEventListener("click", () => openEditor());
    });
    $("#master-plan-editor-close")?.addEventListener("click", closeEditor);
    $("#master-plan-editor-cancel")?.addEventListener("click", closeEditor);
    root.querySelectorAll("[data-plan-edit]").forEach((button) => {
      button.addEventListener("click", () => {
        try {
          openEditor(JSON.parse(button.dataset.planEdit));
        } catch (error) {
          toast(`Could not open this brand for editing: ${error.message}`);
        }
      });
    });
    editorForm?.addEventListener("submit", async (event) => {
      event.preventDefault();
      const payload = Object.fromEntries(new FormData(editorForm).entries());
      const errorBox = $("#master-plan-editor-error");
      const dueDateFields = ["planning_due_date_iso", "graphics_due_date_iso", "social_scheduling_due_date_iso", "planning_till_date_iso", "graphics_till_date_iso"];
      const changedLockedDates = dueDateFields.filter((name) => editingRow[name] && editingRow[name] !== payload[name]);
      if (changedLockedDates.length && !window.confirm(`Change ${changedLockedDates.length} locked due date${changedLockedDates.length === 1 ? "" : "s"} for ${editingBrand}? This will be recorded in the audit history.`)) return;
      if (changedLockedDates.length && !String(payload.due_date_change_reason || "").trim()) {
        errorBox.textContent = "Add a reason before changing a locked due date.";
        errorBox.classList.remove("hidden");
        editorForm.elements.due_date_change_reason.focus();
        return;
      }
      try {
        const result = await api("/api/publishing-plan/brands", json("POST", payload));
        closeEditor();
        toast(result.sheet_conflicts?.length
          ? "Brand saved locally; the conflicting values are preserved for review."
          : data.source_spreadsheet_id
            ? "Brand saved and synchronized with Google Sheets."
            : "Brand saved.");
        await renderPublishingPlan();
      } catch (error) {
        errorBox.textContent = error.message;
        errorBox.classList.remove("hidden");
      }
    });
    $("#master-plan-delete")?.addEventListener("click", async () => {
      if (!editingBrand || !window.confirm(`Remove ${editingBrand} from the Publishing Plan?`)) return;
      const errorBox = $("#master-plan-editor-error");
      try {
        await api("/api/publishing-plan/brands", json("DELETE", { brand_name: editingBrand }));
        closeEditor();
        toast("Brand removed from the dashboard.");
        await renderPublishingPlan();
      } catch (error) {
        errorBox.textContent = error.message;
        errorBox.classList.remove("hidden");
      }
    });
    const dueRequestForm = $("#publishing-due-request-form");
    const dueRequestBrand = dueRequestForm?.elements.brand_name;
    const dueRequestField = dueRequestForm?.elements.field_name;
    const dueDateOptions = [
      ["planning_till_date_iso", "Planning till date"],
      ["graphics_till_date_iso", "Graphics till date"],
      ["planning_due_date_iso", "Planning due date"],
      ["graphics_due_date_iso", "Graphics due date"],
      ["social_scheduling_due_date_iso", "Social scheduling due date"],
    ];
    dueRequestBrand?.addEventListener("change", () => {
      const selectedRow = brandRows.find(
        (row) => normPlanName(row.brand_name) === normPlanName(dueRequestBrand.value)
      );
      const availableOptions = dueDateOptions.filter(([field]) => selectedRow?.[field]);
      dueRequestField.innerHTML = `<option value="">${availableOptions.length ? "Choose locked date" : "No assigned dates for this brand"}</option>${availableOptions.map(([field, label]) => `<option value="${field}">${esc(label)} · ${esc(selectedRow[field])}</option>`).join("")}`;
    });
    dueRequestForm?.addEventListener("submit", async (event) => {
      event.preventDefault();
      const form = event.currentTarget;
      const errorBox = $("#publishing-due-request-error");
      errorBox.classList.add("hidden");
      const payload = Object.fromEntries(new FormData(form).entries());
      try {
        await api("/api/publishing-plan/due-date-requests", json("POST", payload));
        form.reset();
        dueRequestBrand.dispatchEvent(new Event("change"));
        toast("Due-date change request sent to a super admin.");
        await renderPublishingPlan();
        refreshNotifications();
      } catch (error) {
        errorBox.textContent = error.message;
        errorBox.classList.remove("hidden");
      }
    });
    $("#publishing-plan-sync-sheet")?.addEventListener("click", async (event) => {
      const button = event.currentTarget;
      button.disabled = true;
      button.textContent = "Syncing…";
      try {
        const result = await api("/api/google/sheets/import", json("POST", {}));
        toast(`Sheet sync complete · ${result.master_plan_rows_synced} brands · ${result.plan_conflicts || 0} conflicts.`);
        await renderPublishingPlan();
      } catch (error) {
        toast(`Could not sync sheet changes: ${error.message}`, "error");
      } finally {
        button.disabled = false;
        button.textContent = "Sync sheet changes";
      }
    });
    root.querySelectorAll("[data-sheet-conflict]").forEach((button) => {
      button.addEventListener("click", async () => {
        button.disabled = true;
        try {
          await api(
            `/api/publishing-plan/sync-conflicts/${encodeURIComponent(button.dataset.sheetConflict)}/resolve`,
            json("POST", { choice: button.dataset.choice }),
          );
          toast(`Conflict resolved using the ${button.dataset.choice === "sheet" ? "sheet" : "dashboard"} value.`);
          await renderPublishingPlan();
        } catch (error) {
          toast(`Could not resolve sync conflict: ${error.message}`, "error");
          button.disabled = false;
        }
      });
    });

    // ── Publishing events ──
    const peDialog = $("#publishing-events-dialog");
    const eventForm = $("#publishing-event-form");
    const eventList = $("#publishing-events-list");
    if (peDialog && eventForm && eventList) {
      const toLocalInput = (iso) => {
        if (!iso) return "";
        const d = new Date(iso);
        if (Number.isNaN(d.getTime())) return "";
        const pad = (n) => String(n).padStart(2, "0");
        return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
      };
      const renderEventList = (events) => {
        eventList.innerHTML = events.length ? events.map((event) => `
          <article class="publishing-event-row${event.status === "archived" ? " is-archived" : ""}">
            <div>
              <strong>${esc(event.title)}</strong>
              <span class="muted">${esc(fmtDate(event.starts_at))}${event.ends_at ? ` – ${esc(fmtDate(event.ends_at))}` : ""} · ${(event.plan_brand_names || []).length} plan brands</span>
              ${event.status === "archived" ? `<span class="master-plan-source-tag">Archived</span>` : ""}
            </div>
            <div class="publishing-event-actions">
              <button type="button" class="ghost mini" data-pe-edit="${esc(event.id)}">Edit</button>
              ${event.status === "archived"
                ? `<button type="button" class="ghost mini" data-pe-restore="${esc(event.id)}">Restore</button>`
                : `<button type="button" class="ghost mini" data-pe-archive="${esc(event.id)}">Archive</button>`}
            </div>
          </article>`).join("") : `<p class="muted">No events yet. Create one to group brands under a sale or launch.</p>`;
        eventList.querySelectorAll("[data-pe-edit]").forEach((button) => {
          button.addEventListener("click", async () => {
            try {
              const event = await api(`/api/events/${encodeURIComponent(button.dataset.peEdit)}`);
              openEventForm(event);
            } catch (error) {
              toast(`Could not load event: ${error.message}`);
            }
          });
        });
        eventList.querySelectorAll("[data-pe-archive]").forEach((button) => {
          button.addEventListener("click", async () => {
            if (!window.confirm("Archive this event? It will be hidden from the plan and calendar but can be restored.")) return;
            try {
              await api(`/api/events/${encodeURIComponent(button.dataset.peArchive)}/archive`, { method: "POST" });
              toast("Event archived.");
              await renderPublishingPlan();
              $("#publishing-events-manage")?.click();
            } catch (error) {
              toast(`Could not archive event: ${error.message}`);
            }
          });
        });
        eventList.querySelectorAll("[data-pe-restore]").forEach((button) => {
          button.addEventListener("click", async () => {
            try {
              await api(`/api/events/${encodeURIComponent(button.dataset.peRestore)}/restore`, { method: "POST" });
              toast("Event restored.");
              await renderPublishingPlan();
              $("#publishing-events-manage")?.click();
            } catch (error) {
              toast(`Could not restore event: ${error.message}`);
            }
          });
        });
      };
      const openEventForm = (event = null) => {
        eventForm.reset();
        eventForm.elements.event_id.value = event?.id || "";
        eventForm.elements.title.value = event?.title || "";
        eventForm.elements.event_type.value = event?.event_type || "event";
        eventForm.elements.starts_at.value = toLocalInput(event?.starts_at);
        eventForm.elements.ends_at.value = toLocalInput(event?.ends_at);
        eventForm.elements.notes.value = event?.notes || "";
        const businessIds = new Set(event?.business_ids || []);
        const planNames = new Set((event?.plan_brand_names || []).map(normPlanName));
        eventForm.querySelectorAll('input[name="business_id"]').forEach((box) => {
          box.checked = businessIds.has(box.value);
        });
        eventForm.querySelectorAll('input[name="plan_brand"]').forEach((box) => {
          box.checked = planNames.has(normPlanName(box.value));
        });
        $("#publishing-event-error").classList.add("hidden");
        eventForm.classList.remove("hidden");
        eventForm.elements.title.focus();
      };
      $("#publishing-events-manage")?.addEventListener("click", async () => {
        peDialog.showModal();
        eventForm.classList.add("hidden");
        eventList.innerHTML = `<p class="muted">Loading events…</p>`;
        try {
          const events = await api("/api/events?include_past=true&include_archived=true&limit=250");
          renderEventList(events);
        } catch (error) {
          eventList.innerHTML = `<p class="form-error">${esc(error.message)}</p>`;
        }
      });
      $("#publishing-events-close")?.addEventListener("click", () => peDialog.close());
      $("#publishing-event-new")?.addEventListener("click", () => openEventForm());
      $("#publishing-event-cancel")?.addEventListener("click", () => {
        eventForm.classList.add("hidden");
        eventForm.reset();
      });
      eventForm.addEventListener("submit", async (event) => {
        event.preventDefault();
        const errorBox = $("#publishing-event-error");
        const fd = new FormData(eventForm);
        const businessIds = fd.getAll("business_id");
        const planBrandNames = fd.getAll("plan_brand");
        const startsAt = eventForm.elements.starts_at.value;
        const endsAt = eventForm.elements.ends_at.value;
        if (!businessIds.length) {
          errorBox.textContent = "Choose at least one participating brand.";
          errorBox.classList.remove("hidden");
          return;
        }
        if (!startsAt) {
          errorBox.textContent = "Start date is required.";
          errorBox.classList.remove("hidden");
          return;
        }
        if (endsAt && endsAt < startsAt) {
          errorBox.textContent = "End must be on or after the start.";
          errorBox.classList.remove("hidden");
          return;
        }
        const payload = {
          business_id: businessIds[0],
          business_ids: businessIds,
          plan_brand_names: planBrandNames,
          title: String(fd.get("title") || "").trim(),
          event_type: String(fd.get("event_type") || "event"),
          starts_at: new Date(startsAt).toISOString(),
          ends_at: endsAt ? new Date(endsAt).toISOString() : null,
          notes: String(fd.get("notes") || "").trim(),
        };
        const eventId = eventForm.elements.event_id.value;
        try {
          await api(eventId ? `/api/events/${encodeURIComponent(eventId)}` : "/api/events", {
            method: eventId ? "PATCH" : "POST",
            body: JSON.stringify(payload),
          });
          toast(eventId ? "Event updated." : "Event created.");
          peDialog.close();
          await renderPublishingPlan();
        } catch (error) {
          errorBox.textContent = error.message;
          errorBox.classList.remove("hidden");
        }
      });
    }
  }

  // ── Reports ───────────────────────────────────────────────
  async function renderReports() {
    const root = $("#reports-root");
    if (!root) return;
    if (!state.isSA) {
      root.innerHTML = `<p class="form-error">Super admin access required.</p>`;
      return;
    }
    let events = [];
    let eventLoadError = "";
    try {
      events = await api("/api/events?include_past=true&limit=250");
    } catch (error) {
      eventLoadError = error.message;
    }
    const end = new Date();
    const start = new Date(Date.now() - 6 * 86400000);
    const iso = (d) => d.toISOString().slice(0, 10);
    root.innerHTML = `
      <div class="ws-head"><div><span class="eyebrow">All departments</span><h2>Reports</h2></div>
        <button type="button" class="ghost" id="report-compact-database">Reclaim database space</button></div>
      <form id="report-form" class="ws-filters report-filter-panel">
        <label>From <input type="date" name="start" value="${iso(start)}" required /></label>
        <label>To <input type="date" name="end" value="${iso(end)}" required /></label>
        <select name="event_id" aria-label="Event"><option value="">All events</option>${events.map((event) => `<option value="${esc(event.id)}">${esc(event.title)} · ${esc(fmtDate(event.starts_at))} · ${esc((event.business_names || []).join(", "))}</option>`).join("")}</select>
        <select name="business_id" aria-label="Brand"><option value="">All brands</option>${state.businesses.map((business) => `<option value="${esc(business.id)}">${esc(business.name)}</option>`).join("")}</select>
        <select name="department_id" aria-label="Department"><option value="">All departments</option>${state.departments.map((d) => `<option value="${esc(d.id)}">${esc(d.name)}</option>`).join("")}</select>
        ${state.canManageTasks ? `<select name="user_id" aria-label="Employee"><option value="">All employees</option>${state.members.map((m) => `<option value="${esc(m.id)}">${esc(m.display_name)}</option>`).join("")}</select>` : ""}
        <select name="task_state" aria-label="Task status">
          <option value="">All tasks (completed + pending)</option>
          <option value="pending">Pending</option>
          <option value="completed">Completed</option>
          <optgroup label="Specific status">${Object.entries(STATUS_LABEL).map(([k, v]) => `<option value="status:${esc(k)}">${esc(v)}</option>`).join("")}</optgroup>
        </select>
        <select name="priority" aria-label="Priority"><option value="">Any priority</option><option value="P0">Critical</option><option value="P1">High</option><option value="P2">Medium</option><option value="P3">Low</option></select>
        <button type="submit" class="primary-action report-run">Run report</button>
      </form>
      ${eventLoadError ? `<p class="form-error">Event filter unavailable: ${esc(eventLoadError)}</p>` : ""}
      <div id="report-out" class="report-out"><p class="muted">Loading…</p></div>`;
    const run = async () => {
      const fd = new FormData($("#report-form"));
      const p = new URLSearchParams();
      for (const [k, v] of fd.entries()) {
        if (!v || k === "start" || k === "end" || k === "task_state") continue;
        p.set(k, v);
      }
      const taskState = String(fd.get("task_state") || "");
      if (taskState === "pending" || taskState === "completed") {
        p.set("completion", taskState);
      } else if (taskState.startsWith("status:")) {
        p.set("status", taskState.slice("status:".length));
      }
      p.set("start", new Date(`${fd.get("start")}T00:00:00`).toISOString());
      p.set("end", new Date(new Date(`${fd.get("end")}T00:00:00`).getTime() + 86400000).toISOString());
      const out = $("#report-out");
      try {
        const r = await api(`/api/reports/overview?${p}`);
        const t = r.totals;
        const cards = [["Tasks in period", t.tasks], ["Completed", t.completed], ["Pending", t.pending], ["Overdue", t.overdue], ["Normal", t.normal_tasks], ["Verbal", t.verbal_tasks], ["Creatives required", t.creatives_required], ["Creatives produced", t.creatives_created], ["Creatives remaining", t.creatives_remaining], ["Creative completion", `${t.creative_completion_percentage}%`], ["Completion rate", `${t.completion_rate}%`], ["Time logged", formatDuration(t.seconds)]]
          .map(([l, v]) => `<div class="summary-item"><strong>${esc(v)}</strong><span>${l}</span></div>`).join("");
        const taskRows = (rows) => rows.map((x) => `<li><a href="#" data-open-task="${esc(x.id)}">${esc(x.title)}</a> ${deptChip(x.department_id, x.department_name)} <span class="muted">${esc(fmtDate(x.deadline))}</span></li>`).join("") || `<li class="muted">None</li>`;
        const employeeTaskRows = (tasks) => tasks.length
          ? `<ul class="employee-report-task-list">${tasks.map((task) => `
              <li>
                <a href="#" data-open-task="${esc(task.id)}">${esc(task.title)}</a>
                <span class="employee-report-task-status">${esc(STATUS_LABEL[task.status] || task.status || "Status unavailable")}</span>
                <span class="muted">${esc(task.business_name || "General")}${task.department_name ? ` · ${esc(task.department_name)}` : ""}${task.deadline ? ` · Due ${esc(fmtDate(task.deadline))}` : ""}</span>
                <span class="muted">${task.assigned ? "Assigned" : "Time logged"} · ${esc(formatDuration(task.seconds || 0))}</span>
              </li>`).join("")}</ul>`
          : `<p class="muted">No assigned tasks or logged work in this date range.</p>`;
        out.innerHTML = `
          <section class="report-section report-summary-section"><div class="report-section-heading"><div><h3>Period overview</h3><p>Tasks due and time recorded in the selected window</p></div></div><div class="report-kpis">${cards}</div></section>
          <section class="report-section"><div class="report-section-heading"><div><h3>By department</h3><p>Task progress and time by operating team</p></div></div>
          <div class="table-wrap"><table class="ws-table"><thead><tr><th>Department</th><th>Tasks</th><th>Done</th><th>Pending</th><th>Overdue</th><th>Unassigned</th><th>Required creatives</th><th>Produced</th><th>Remaining</th><th>Creative completion</th><th>Rate</th><th>Time</th></tr></thead><tbody>
            ${r.by_department.map((d) => `<tr><td>${deptChip(d.department_id, d.department_name)}</td><td>${d.total}</td><td>${d.completed}</td><td>${d.pending}</td><td>${d.overdue}</td><td>${d.unassigned}</td><td>${d.creatives_required || 0}</td><td>${d.creatives_created || 0}</td><td>${d.creatives_remaining || 0}</td><td>${d.creative_completion_percentage || 0}%</td><td>${d.completion_rate}%</td><td>${esc(formatDuration(d.seconds))}</td></tr>`).join("") || `<tr><td colspan="12" class="muted">No data</td></tr>`}
          </tbody></table></div></section>
          <section class="report-section"><div class="report-section-heading"><div><h3>By employee</h3><p>Assigned workload and recorded effort within the selected period</p></div></div>
          <div class="table-wrap"><table class="ws-table employee-report-table"><thead><tr><th>Employee</th><th>Assigned</th><th>Pending</th><th>Completed</th><th>Overdue</th><th>Creatives required</th><th>Produced</th><th>Remaining</th><th>Completion</th><th>Time logged</th></tr></thead><tbody>
            ${r.by_employee.map((e) => `<tr><td><details class="employee-report-details"><summary><strong>${esc(e.user_name)}</strong><span>View ${e.tasks?.length || 0} tasks</span></summary>${employeeTaskRows(e.tasks || [])}</details></td><td>${e.assigned_tasks}</td><td>${e.open_tasks}</td><td>${e.completed_tasks}</td><td>${e.overdue_tasks || 0}</td><td>${e.creatives_required || 0}</td><td>${e.creatives_created || 0}</td><td>${e.creatives_remaining || 0}</td><td>${e.creative_completion_percentage || 0}%</td><td><strong>${esc(formatDuration(e.seconds))}</strong></td></tr>`).join("") || `<tr><td colspan="10" class="muted">No assigned tasks or time entries in this period</td></tr>`}
          </tbody></table></div></section>
          <section class="report-section"><div class="report-section-heading"><div><h3>Creative production by brand</h3><p>Each task contributes its required and actual creative counts once.</p></div></div>
          <div class="table-wrap"><table class="ws-table"><thead><tr><th>Brand</th><th>Required</th><th>Produced</th><th>Remaining</th><th>Completion</th></tr></thead><tbody>
            ${r.creative_by_brand.map((b) => `<tr><td>${esc(b.business_name)}</td><td>${b.required}</td><td>${b.produced}</td><td>${b.remaining}</td><td>${b.completion_percentage}%</td></tr>`).join("") || `<tr><td colspan="5" class="muted">No creative targets in this period</td></tr>`}
          </tbody></table></div></section>
          <section class="report-section"><div class="report-section-heading"><div><h3>Creative production by date</h3><p>Targets are grouped by due date; actual production is grouped by completion date.</p></div></div>
          <div class="table-wrap"><table class="ws-table"><thead><tr><th>Date</th><th>Required</th><th>Produced</th><th>Remaining</th><th>Completion</th></tr></thead><tbody>
            ${r.creative_by_date.map((b) => `<tr><td>${esc(b.date)}</td><td>${b.required}</td><td>${b.produced}</td><td>${b.remaining}</td><td>${b.completion_percentage}%</td></tr>`).join("") || `<tr><td colspan="5" class="muted">No date-based creative production data</td></tr>`}
          </tbody></table></div></section>
          <section class="report-section"><div class="report-section-heading"><div><h3>Publishing due-date requests</h3><p>Request, decision, and audit details for the selected date range.</p></div></div>
          <div class="request-list">${r.due_date_requests.map((request) => `<article class="request-card"><header><div><h4>${esc(request.brand_name)} · ${esc(request.field_name.replace(/_iso$/, "").replace(/_/g, " "))}</h4><span class="muted">${esc(request.requester_name)} · ${esc(formatTimestamp(request.requested_at))}</span></div><span class="request-status status-${esc(request.status)}">${esc(request.status)}</span></header><p>${esc(request.previous_date)} → ${esc(request.new_date)}</p><p>${esc(request.reason)}</p><p class="request-decision-note">${request.approver_name ? `Decision by ${esc(request.approver_name)} · ` : ""}${esc(request.decided_at ? formatTimestamp(request.decided_at) : "Pending")}${request.decision_reason ? ` · ${esc(request.decision_reason)}` : ""}</p></article>`).join("") || `<p class="empty-state">No due-date requests in this period.</p>`}</div></section>
          <div class="report-lists"><section class="report-section"><div class="report-section-heading"><div><h3>Overdue</h3><p>Open tasks past deadline</p></div></div><ul>${taskRows(r.overdue)}</ul></section><section class="report-section"><div class="report-section-heading"><div><h3>Unassigned</h3><p>Open tasks without an owner</p></div></div><ul>${taskRows(r.unassigned)}</ul></section></div>`;
        out.querySelectorAll("[data-open-task]").forEach((a) => a.addEventListener("click", (e) => { e.preventDefault(); openTask(a.dataset.openTask); }));
      } catch (error) {
        out.innerHTML = `<p class="form-error">${esc(error.message)}</p>`;
      }
    };
    const formatBytes = (value) => {
      if (value < 1024) return `${value} B`;
      const units = ["KB", "MB", "GB"];
      let size = value / 1024;
      let unit = units[0];
      for (let index = 1; size >= 1024 && index < units.length; index += 1) {
        size /= 1024;
        unit = units[index];
      }
      return `${size.toFixed(1)} ${unit}`;
    };
    $("#report-compact-database")?.addEventListener("click", async (event) => {
      const button = event.currentTarget;
      if (!window.confirm("Rebuild the database to reclaim unused file space? The workspace may pause briefly during this operation.")) return;
      button.disabled = true;
      try {
        const result = await api("/api/admin/database/compact", json("POST", {}));
        const reclaimed = Math.max(0, result.before_bytes - result.after_bytes);
        toast(reclaimed
          ? `Database optimized · ${formatBytes(reclaimed)} reclaimed.`
          : "Database optimized · no unused space to reclaim.");
      } catch (error) {
        toast(`Could not optimize database: ${error.message}`);
      } finally {
        button.disabled = false;
      }
    });
    $("#report-form").addEventListener("submit", (e) => { e.preventDefault(); run(); });
    run();
  }

  // ── Department management (super admin) ───────────────────
  async function renderDeptMgmt() {
    const root = $("#deptmgmt-root");
    if (!root) return;
    if (!state.isSA) { root.innerHTML = `<p class="form-error">Super admin access required.</p>`; return; }
    const [depts, users] = await Promise.all([api("/api/departments?include_inactive=true"), api("/api/admin/users")]);
    const people = users.users.filter((u) => u.status === "active");
    root.innerHTML = `
      <div class="ws-head"><div><span class="eyebrow">Super admin</span><h2>Department Management</h2><p class="muted">Add, rename, recolor, deactivate departments and manage who belongs to them.</p></div></div>
      <form id="dept-create" class="dept-card dept-new">
        <input name="name" placeholder="New department name" maxlength="80" required />
        <input name="icon" placeholder="Icon" maxlength="8" class="icon-input" />
        <input type="color" name="color" value="#6366f1" aria-label="Color" />
        <input name="description" placeholder="Description" />
        <button type="submit" class="primary-action">Add department</button>
      </form>
      <p id="dept-error" class="form-error" role="alert"></p>
      <div class="dept-list">${depts.map((d) => `
        <section class="dept-card${d.status === "inactive" ? " inactive" : ""}" data-id="${esc(d.id)}">
          <div class="dept-row">
            <input type="color" data-f="color" value="${esc(d.color)}" aria-label="Color" />
            <input data-f="icon" value="${esc(d.icon || "")}" maxlength="8" class="icon-input" aria-label="Icon" />
            <input data-f="name" value="${esc(d.name)}" maxlength="80" aria-label="Name" />
            <input data-f="description" value="${esc(d.description || "")}" aria-label="Description" />
            <button type="button" class="ghost" data-save>Save</button>
            <button type="button" class="ghost" data-toggle-status="${d.status === "active" ? "inactive" : "active"}">${d.status === "active" ? "Deactivate" : "Activate"}</button>
          </div>
          <div class="dept-row dept-lead-row">
            <label>Department lead <select data-lead aria-label="Department lead"><option value="">No lead</option></select></label>
            <span class="muted" data-lead-name>${d.lead_name ? `Current lead: ${esc(d.lead_name)}` : "No lead assigned"}</span>
          </div>
          <details><summary>Members (${d.member_count || 0})</summary>
            <div class="member-grid" data-members="${esc(d.id)}">Loading…</div>
          </details>
        </section>`).join("")}</div>`;
    const err = $("#dept-error");
    const guard = (fn) => async (...a) => { err.textContent = ""; try { await fn(...a); } catch (e) { err.textContent = e.message; } };
    $("#dept-create").addEventListener("submit", guard(async (e) => {
      e.preventDefault();
      const fd = new FormData(e.target);
      await api("/api/departments", json("POST", Object.fromEntries(fd.entries())));
      await loadDepartments();
      await renderDeptMgmt();
    }));
    root.querySelectorAll(".dept-card[data-id]").forEach((card) => {
      const id = card.dataset.id;
      card.querySelector("[data-save]").addEventListener("click", guard(async () => {
        const body = {};
        card.querySelectorAll("[data-f]").forEach((i) => { body[i.dataset.f] = i.value; });
        await api(`/api/departments/${encodeURIComponent(id)}`, json("PATCH", body));
        await loadDepartments();
        toast("Department saved.");
      }));
      card.querySelector("[data-toggle-status]").addEventListener("click", guard(async (e) => {
        await api(`/api/departments/${encodeURIComponent(id)}`, json("PATCH", { status: e.currentTarget.dataset.toggleStatus }));
        await loadDepartments();
        await renderDeptMgmt();
      }));
      const leadSelect = card.querySelector("[data-lead]");
      const leadName = card.querySelector("[data-lead-name]");
      const paintLeadOptions = async () => {
        const members = (await api(`/api/departments/${encodeURIComponent(id)}/members`)).filter((m) => m.status === "active");
        const current = (depts.find((x) => x.id === id) || {}).lead_user_id || "";
        leadSelect.innerHTML = `<option value="">No lead</option>` + members.map((m) => `<option value="${esc(m.id)}"${m.id === current ? " selected" : ""}>${esc(m.display_name)}</option>`).join("");
      };
      guard(paintLeadOptions)();
      leadSelect.addEventListener("change", guard(async () => {
        const updated = await api(`/api/departments/${encodeURIComponent(id)}/lead`, json("PUT", { user_id: leadSelect.value || null }));
        const d0 = depts.find((x) => x.id === id);
        if (d0) d0.lead_user_id = updated.lead_user_id;
        leadName.textContent = leadSelect.value ? `Current lead: ${leadSelect.selectedOptions[0].textContent}` : "No lead assigned";
        toast("Department lead updated.");
      }));
      const details = card.querySelector("details");
      const grid = card.querySelector("[data-members]");
      const paintMembers = async () => {
        const members = await api(`/api/departments/${encodeURIComponent(id)}/members`);
        const ids = new Set(members.map((m) => m.id));
        grid.innerHTML = people.map((u) => `<label><input type="checkbox" data-user="${esc(u.id)}" ${ids.has(u.id) ? "checked" : ""} /> ${esc(u.display_name || u.username)}</label>`).join("");
        grid.querySelectorAll("input").forEach((box) => box.addEventListener("change", guard(async () => {
          if (box.checked) await api(`/api/departments/${encodeURIComponent(id)}/members`, json("POST", { user_id: box.dataset.user }));
          else await api(`/api/departments/${encodeURIComponent(id)}/members/${encodeURIComponent(box.dataset.user)}`, { method: "DELETE" });
          await loadDepartments();
          await paintLeadOptions();
        })));
      };
      details.addEventListener("toggle", () => { if (details.open) guard(paintMembers)(); }, { once: true });
    });
  }

  window.TSLWorkspace = { onRoute, onSession, openTask, openAnnouncement };
})();
