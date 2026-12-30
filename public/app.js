/* ==========================================================================
   Synapse PKM — Main Frontend Application Controller
   ========================================================================== */

(function () {
  "use strict";

  const { render: renderMd, extractOutline, stats: mdStats, escapeHtml: esc } = window.PKMMarkdown;

  // ------------------------------------------------------------------------
  // State
  // ------------------------------------------------------------------------
  const state = {
    view: "dashboard",
    folders: [],
    tags: [],
    templates: [],
    allNoteTitles: [],
    allTitleSet: new Set(),
    settings: {
      theme: "light",
      editor_mode: "split",
      font_size: "15",
      vault_name: "Synapse PKM",
      auto_snapshot: "true",
      show_right_panel: "true",
    },
    notesFilter: {
      q: "",
      folder_id: "",
      tag: "",
      note_type: "",
      status: "",
      favorite: false,
      archived: false,
      trashed: false,
      sort_by: "updated_at",
      sort_dir: "desc",
      layout: localStorage.getItem("pkm_notes_layout") || "grid",
    },
    notesList: [],
    activeNote: null,
    saveTimer: null,
    dirty: false,
    inspectorOpen: true,
    graphInstance: null,
    localGraphInstance: null,
    graphOpts: { folder_id: "", orphans: true, unresolved: true, q: "" },
    calendar: { year: new Date().getFullYear(), month: new Date().getMonth() + 1, data: null },
    tasksMode: localStorage.getItem("pkm_tasks_mode") || "list",
    tasksFilter: { source: "", priority: "", q: "" },
    tasks: [],
    flashcards: [],
    decks: [],
    selectedDeck: "",
    studyQueue: [],
    studyRevealed: false,
    bookmarksFilter: { status: "", q: "" },
    bookmarks: [],
    acState: null,
  };

  // ------------------------------------------------------------------------
  // Helpers
  // ------------------------------------------------------------------------
  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  async function api(url, opts = {}) {
    const res = await fetch(url, {
      headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
      ...opts,
    });
    const ct = res.headers.get("content-type") || "";
    const payload = ct.includes("application/json") ? await res.json() : await res.text();
    if (!res.ok) {
      throw new Error((payload && payload.error) || `Request failed (${res.status})`);
    }
    return payload;
  }

  function toast(message, type = "info", duration = 2600) {
    const el = document.createElement("div");
    el.className = `toast ${type}`;
    el.textContent = message;
    $("#toastContainer").appendChild(el);
    setTimeout(() => {
      el.style.opacity = "0";
      el.style.transition = "opacity 0.2s";
      setTimeout(() => el.remove(), 220);
    }, duration);
  }

  function formatDate(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return String(iso).slice(0, 10);
    const diff = (Date.now() - d.getTime()) / 1000;
    if (diff < 60) return "just now";
    if (diff < 3600) return `${Math.floor(diff / 60)}m ago`;
    if (diff < 86400) return `${Math.floor(diff / 3600)}h ago`;
    if (diff < 604800) return `${Math.floor(diff / 86400)}d ago`;
    return d.toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" });
  }

  function todayISO() {
    const d = new Date();
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
  }

  function debounce(fn, ms) {
    let t;
    return (...args) => {
      clearTimeout(t);
      t = setTimeout(() => fn(...args), ms);
    };
  }

  function safeExternalUrl(url) {
    return /^https?:\/\//i.test(String(url || "").trim()) ? url : "#";
  }

  // ------------------------------------------------------------------------
  // Theme & Settings
  // ------------------------------------------------------------------------
  function applySettings() {
    const theme = state.settings.theme || localStorage.getItem("pkm_theme") || "light";
    document.documentElement.setAttribute("data-theme", theme);
    localStorage.setItem("pkm_theme", theme);
    const sun = $("#themeIconSun");
    const moon = $("#themeIconMoon");
    if (sun && moon) {
      sun.style.display = theme === "dark" ? "none" : "";
      moon.style.display = theme === "dark" ? "" : "none";
    }
    const fs = Math.max(12, Math.min(22, Number(state.settings.font_size) || 15));
    document.documentElement.style.setProperty("--editor-font-size", `${fs}px`);
    if ($("#vaultNameLabel")) {
      $("#vaultNameLabel").textContent = state.settings.vault_name || "Synapse PKM";
    }
    state.inspectorOpen = state.settings.show_right_panel !== "false";
    if (state.graphInstance) state.graphInstance.draw();
    if (state.localGraphInstance) state.localGraphInstance.draw();
  }

  async function toggleTheme() {
    const next = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
    state.settings.theme = next;
    applySettings();
    try {
      await api("/api/settings", { method: "PUT", body: JSON.stringify({ theme: next }) });
    } catch (_) {}
  }

  // ------------------------------------------------------------------------
  // Data Sync (Sidebar / Global Metadata)
  // ------------------------------------------------------------------------
  async function refreshSidebarData() {
    try {
      const [foldersRes, tagsRes, titlesRes, dashRes, tplRes] = await Promise.all([
        api("/api/folders"),
        api("/api/tags"),
        api("/api/notes?limit=500"),
        api("/api/dashboard"),
        api("/api/templates"),
      ]);
      state.folders = foldersRes.items || [];
      state.tags = tagsRes.items || [];
      state.templates = tplRes.items || [];
      state.allNoteTitles = (titlesRes.items || []).map((n) => ({ id: n.id, title: n.title, note_type: n.note_type }));
      state.allTitleSet = new Set(state.allNoteTitles.map((n) => n.title.toLowerCase()));

      const st = dashRes.stats || {};
      $("#badgeNotes").textContent = st.total_notes ?? 0;
      $("#badgeTasks").textContent = st.pending_tasks ?? 0;
      $("#badgeCards").textContent = st.due_cards ?? 0;
      $("#badgeBookmarks").textContent = st.inbox_bookmarks ?? 0;
      $("#badgeTrash").textContent = st.trashed_notes ?? 0;
      renderSidebarFolders();
      renderSidebarTags();
      return dashRes;
    } catch (err) {
      toast(err.message, "error");
      return null;
    }
  }

  function renderSidebarFolders() {
    const box = $("#folderTree");
    if (!state.folders.length) {
      box.innerHTML = `<div style="padding:4px 10px;font-size:12px;color:var(--text-muted)">No folders yet</div>`;
      return;
    }
    box.innerHTML = state.folders
      .map((f) => {
        const active = state.view === "notes" && String(state.notesFilter.folder_id) === String(f.id) && !state.notesFilter.trashed && !state.notesFilter.archived;
        return `
          <div class="folder-row${active ? " active" : ""}" data-folder-id="${f.id}">
            <span class="folder-dot" style="background:${esc(f.color || "#6366f1")}"></span>
            <span class="folder-name">${esc(f.name)}</span>
            <span class="folder-count">${f.note_count || 0}</span>
            <span class="folder-actions">
              <button class="icon-btn xs" data-edit-folder="${f.id}" title="Rename folder">✎</button>
              <button class="icon-btn xs danger" data-del-folder="${f.id}" title="Delete folder">×</button>
            </span>
          </div>`;
      })
      .join("");

    $$(".folder-row", box).forEach((row) => {
      row.addEventListener("click", (e) => {
        if (e.target.closest("[data-edit-folder]") || e.target.closest("[data-del-folder]")) return;
        const fid = row.dataset.folderId;
        state.notesFilter = { ...state.notesFilter, q: "", folder_id: fid, tag: "", status: "", favorite: false, archived: false, trashed: false };
        switchView("notes");
        closeMobileSidebar();
      });
    });
    $$("[data-edit-folder]", box).forEach((btn) => {
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        const folder = state.folders.find((f) => String(f.id) === btn.dataset.editFolder);
        if (folder) openFolderModal(folder);
      });
    });
    $$("[data-del-folder]", box).forEach((btn) => {
      btn.addEventListener("click", async (e) => {
        e.stopPropagation();
        const fid = Number(btn.dataset.delFolder);
        const ok = await confirmDialog("Delete Folder?", "Notes inside will be kept and moved to Inbox (unfiled).");
        if (!ok) return;
        await api(`/api/folders/${fid}`, { method: "DELETE" });
        if (String(state.notesFilter.folder_id) === String(fid)) state.notesFilter.folder_id = "";
        toast("Folder deleted", "info");
        await refreshSidebarData();
        if (state.view === "notes") loadNotesView();
      });
    });
  }

  function renderSidebarTags() {
    const box = $("#tagList");
    if (!state.tags.length) {
      box.innerHTML = `<div style="font-size:12px;color:var(--text-muted)">No tags yet</div>`;
      return;
    }
    box.innerHTML = state.tags
      .slice(0, 24)
      .map((t) => {
        const active = state.view === "notes" && state.notesFilter.tag.toLowerCase() === t.name.toLowerCase();
        return `<button class="tag-chip-sm${active ? " active" : ""}" data-tag="${esc(t.name)}">#${esc(t.name)} <span style="opacity:.6">${t.note_count}</span></button>`;
      })
      .join("");
    $$("[data-tag]", box).forEach((btn) => {
      btn.addEventListener("click", () => {
        state.notesFilter = { ...state.notesFilter, q: "", folder_id: "", tag: btn.dataset.tag, status: "", favorite: false, archived: false, trashed: false };
        switchView("notes");
        closeMobileSidebar();
      });
    });
  }

  // ------------------------------------------------------------------------
  // View Routing
  // ------------------------------------------------------------------------
  function setActiveNav(viewName) {
    $$(".nav-item[data-view]").forEach((el) => {
      el.classList.toggle("active", el.dataset.view === viewName);
    });
    $$(".nav-item[data-filter]").forEach((el) => el.classList.remove("active"));
    if (viewName === "notes") {
      if (state.notesFilter.favorite) $(`.nav-item[data-filter="favorite"]`)?.classList.add("active");
      else if (state.notesFilter.status === "evergreen") $(`.nav-item[data-filter="evergreen"]`)?.classList.add("active");
      else if (state.notesFilter.archived) $(`.nav-item[data-filter="archived"]`)?.classList.add("active");
      else if (state.notesFilter.trashed) $(`.nav-item[data-filter="trashed"]`)?.classList.add("active");
    }
    renderSidebarFolders();
    renderSidebarTags();
  }

  async function switchView(viewName, opts = {}) {
    if (state.view === "editor" && state.dirty && viewName !== "editor") {
      await flushSave();
    }
    hideAutocomplete();
    state.view = viewName;
    $$(".view").forEach((v) => v.classList.remove("active"));
    $(`#view-${viewName}`)?.classList.add("active");
    setActiveNav(viewName);

    const inspBtn = $("#toggleInspectorBtn");
    if (inspBtn) inspBtn.style.display = viewName === "editor" ? "" : "none";

    const titles = {
      dashboard: "Dashboard",
      notes: getNotesHeading(),
      editor: state.activeNote ? state.activeNote.title : "Editor",
      graph: "Knowledge Graph",
      calendar: "Calendar",
      tasks: "Tasks & Board",
      flashcards: "Flashcards (SM-2)",
      bookmarks: "Reading Inbox",
      templates: "Templates",
      settings: "Settings & Database",
    };
    $("#topbarBreadcrumb").textContent = titles[viewName] || "Synapse PKM";

    if (viewName === "dashboard") await loadDashboard();
    else if (viewName === "notes") await loadNotesView();
    else if (viewName === "graph") await loadGraphView(opts.centerId);
    else if (viewName === "calendar") await loadCalendarView();
    else if (viewName === "tasks") await loadTasksView();
    else if (viewName === "flashcards") await loadFlashcardsView();
    else if (viewName === "bookmarks") await loadBookmarksView();
    else if (viewName === "templates") await loadTemplatesView();
    else if (viewName === "settings") await loadSettingsView();
  }

  function getNotesHeading() {
    const f = state.notesFilter;
    if (f.trashed) return "Trash";
    if (f.archived) return "Archive";
    if (f.favorite) return "Favorites";
    if (f.status === "evergreen") return "Evergreen Notes";
    if (f.tag) return `#${f.tag}`;
    if (f.folder_id) {
      const fd = state.folders.find((x) => String(x.id) === String(f.folder_id));
      return fd ? fd.name : "Folder";
    }
    return "All Notes";
  }

  function closeMobileSidebar() {
    $("#app").classList.remove("sidebar-mobile-open");
  }

  // ------------------------------------------------------------------------
  // Dashboard View
  // ------------------------------------------------------------------------
  async function loadDashboard() {
    const el = $("#view-dashboard");
    const data = await api("/api/dashboard");
    const st = data.stats || {};
    const hr = new Date().getHours();
    const greeting = hr < 12 ? "Good morning" : hr < 18 ? "Good afternoon" : "Good evening";
    const maxAct = Math.max(1, ...(data.activity_28d || []).map((a) => a.count));

    el.innerHTML = `
      <div class="page-wrap">
        <div class="page-header">
          <div>
            <h1>${greeting}</h1>
            <p class="page-subtitle">${new Date().toLocaleDateString(undefined, { weekday: "long", month: "long", day: "numeric", year: "numeric" })} · ${st.total_words.toLocaleString()} words across ${st.total_notes} notes</p>
          </div>
          <div class="page-actions">
            <button class="btn" id="dashDailyBtn">Today's Note</button>
            <button class="btn" id="dashGraphBtn">Open Graph</button>
            <button class="btn btn-primary" id="dashNewNoteBtn">+ New Note</button>
          </div>
        </div>

        <form class="capture-bar" id="dashCaptureForm">
          <input type="text" id="dashCaptureInput" placeholder="Quick capture a fleeting thought, idea, or task… (prefix with /task to add a task)" autocomplete="off" />
          <button type="submit" class="btn btn-primary btn-sm">Capture</button>
        </form>

        <div class="kpi-grid">
          <div class="kpi-card" data-go="notes">
            <div class="kpi-label">Total Notes</div>
            <div class="kpi-value">${st.total_notes}</div>
            <div class="kpi-meta">${st.evergreen_notes} evergreen · ${st.archived_notes} archived</div>
          </div>
          <div class="kpi-card" data-go="graph">
            <div class="kpi-label">Connections</div>
            <div class="kpi-value">${st.total_links}</div>
            <div class="kpi-meta">bi-directional wikilinks</div>
          </div>
          <div class="kpi-card" data-go="tasks">
            <div class="kpi-label">Open Tasks</div>
            <div class="kpi-value">${st.pending_tasks}</div>
            <div class="kpi-meta">${st.overdue_tasks > 0 ? `<span style="color:var(--red)">${st.overdue_tasks} overdue</span>` : "All caught up"}</div>
          </div>
          <div class="kpi-card" data-go="flashcards">
            <div class="kpi-label">Cards Due</div>
            <div class="kpi-value">${st.due_cards}</div>
            <div class="kpi-meta">of ${st.total_cards} total cards</div>
          </div>
          <div class="kpi-card" data-go="bookmarks">
            <div class="kpi-label">Reading Inbox</div>
            <div class="kpi-value">${st.inbox_bookmarks}</div>
            <div class="kpi-meta">unread bookmarks</div>
          </div>
          <div class="kpi-card" data-go="calendar">
            <div class="kpi-label">Writing Streak</div>
            <div class="kpi-value">${st.streak_days}d</div>
            <div class="kpi-meta">consecutive active days</div>
          </div>
        </div>

        <div class="dash-grid">
          <div class="dash-col">
            <div class="card">
              <div class="card-header">
                <h3 class="card-title">28-Day Activity</h3>
                <span style="font-size:12px;color:var(--text-muted)">${(data.activity_28d || []).reduce((s, a) => s + a.count, 0)} events</span>
              </div>
              <div class="activity-bars">
                ${(data.activity_28d || [])
                  .map((a) => {
                    const pct = Math.max(8, Math.round((a.count / maxAct) * 100));
                    const lvl = a.count === 0 ? 0 : a.count <= 2 ? 1 : a.count <= 5 ? 2 : 3;
                    return `<div class="activity-bar lvl-${lvl}" style="height:${a.count ? pct : 10}%" title="${a.date}: ${a.count} event(s)"></div>`;
                  })
                  .join("")}
              </div>
            </div>

            ${
              data.pinned_notes && data.pinned_notes.length
                ? `<div class="card">
                    <div class="card-header">
                      <h3 class="card-title">Pinned & Favorites</h3>
                      <button class="btn btn-ghost btn-sm" id="dashViewFavs">View all</button>
                    </div>
                    <div class="mini-note-list">
                      ${data.pinned_notes
                        .map(
                          (n) => `
                        <div class="mini-note-row" data-open-note="${n.id}">
                          <div class="mini-note-main">
                            <div class="mini-note-title">${n.is_pinned ? "📌 " : "★ "}${esc(n.title)}</div>
                            <div class="mini-note-sub">${esc(n.summary || "Empty note")}</div>
                          </div>
                          <span class="badge ${esc(n.note_type)}">${esc(n.note_type)}</span>
                        </div>`
                        )
                        .join("")}
                    </div>
                  </div>`
                : ""
            }

            <div class="card">
              <div class="card-header">
                <h3 class="card-title">Recently Updated</h3>
                <button class="btn btn-ghost btn-sm" data-go="notes">All notes →</button>
              </div>
              <div class="mini-note-list">
                ${(data.recent_notes || [])
                  .map(
                    (n) => `
                  <div class="mini-note-row" data-open-note="${n.id}">
                    <div class="mini-note-main">
                      <div class="mini-note-title">${esc(n.title)}</div>
                      <div class="mini-note-sub">${esc(n.folder_name || "Inbox")} · ${n.word_count} words · ${formatDate(n.updated_at)}</div>
                    </div>
                    <span class="badge ${esc(n.status)}">${esc(n.status)}</span>
                  </div>`
                  )
                  .join("") || `<div style="color:var(--text-muted);font-size:13px">No notes yet. Create your first note above!</div>`}
              </div>
            </div>
          </div>

          <div class="dash-col">
            ${
              data.random_note
                ? `<div class="card" style="border-left:3px solid var(--accent)">
                    <div class="card-header">
                      <h3 class="card-title">Rediscover a Note</h3>
                      <button class="btn btn-ghost btn-sm" id="dashShuffleBtn">Shuffle</button>
                    </div>
                    <div style="cursor:pointer" data-open-note="${data.random_note.id}">
                      <div style="font-weight:700;font-size:15px;margin-bottom:4px">${esc(data.random_note.title)}</div>
                      <div style="font-size:12.5px;color:var(--text-secondary);line-height:1.5">${esc(data.random_note.summary)}</div>
                    </div>
                  </div>`
                : ""
            }

            <div class="card">
              <div class="card-header">
                <h3 class="card-title">Upcoming Tasks</h3>
                <button class="btn btn-ghost btn-sm" data-go="tasks">Open board →</button>
              </div>
              <div class="task-list">
                ${(data.upcoming_tasks || [])
                  .map(
                    (t) => `
                  <div class="task-item" data-dash-task="${t.id}">
                    <input type="checkbox" ${t.status === "done" ? "checked" : ""} data-toggle-task-id="${t.id}" />
                    <div class="task-body">
                      <div class="task-title">${esc(t.title)}</div>
                      <div class="task-meta">
                        <span class="badge ${esc(t.priority)}">${esc(t.priority)}</span>
                        ${t.due_date ? `<span>📅 ${esc(t.due_date)}</span>` : ""}
                        ${t.note_title ? `<span>↗ ${esc(t.note_title)}</span>` : ""}
                      </div>
                    </div>
                  </div>`
                  )
                  .join("") || `<div style="font-size:12.5px;color:var(--text-muted)">No pending tasks 🎉</div>`}
              </div>
            </div>

            <div class="card">
              <div class="card-header">
                <h3 class="card-title">Knowledge Health</h3>
              </div>
              ${
                (data.unresolved_links || []).length
                  ? `<div style="font-size:11.5px;font-weight:600;color:var(--text-muted);margin-bottom:6px">Unresolved [[Links]] (${data.unresolved_links.length})</div>
                     <div class="health-list" style="margin-bottom:12px">
                       ${data.unresolved_links
                         .slice(0, 6)
                         .map(
                           (u) => `
                         <div class="health-row">
                           <span>[[${esc(u.target_title)}]] <small style="color:var(--text-muted)">(${u.ref_count}×)</small></span>
                           <button class="btn btn-sm" data-create-missing="${esc(u.target_title)}">Create</button>
                         </div>`
                         )
                         .join("")}
                     </div>`
                  : ""
              }
              <div style="font-size:11.5px;font-weight:600;color:var(--text-muted);margin-bottom:6px">Orphan Notes (${(data.orphans || []).length})</div>
              <div class="health-list">
                ${(data.orphans || [])
                  .slice(0, 5)
                  .map(
                    (o) => `
                  <div class="health-row" style="cursor:pointer" data-open-note="${o.id}">
                    <span>${esc(o.title)}</span>
                    <span class="badge">Unlinked</span>
                  </div>`
                  )
                  .join("") || `<div style="font-size:12.5px;color:var(--green)">Every note is connected!</div>`}
              </div>
            </div>

            <div class="card">
              <div class="card-header">
                <h3 class="card-title">Top Tags</h3>
              </div>
              <div style="display:flex;flex-wrap:wrap;gap:6px">
                ${(data.top_tags || [])
                  .map((t) => `<button class="tag-chip-sm" data-dash-tag="${esc(t.name)}">#${esc(t.name)} (${t.count})</button>`)
                  .join("") || `<span style="font-size:12.5px;color:var(--text-muted)">Add #tags to organize notes</span>`}
              </div>
            </div>
          </div>
        </div>
      </div>`;

    $("#dashNewNoteBtn").addEventListener("click", () => createAndOpenNote());
    $("#dashDailyBtn").addEventListener("click", openTodayNote);
    $("#dashGraphBtn").addEventListener("click", () => switchView("graph"));
    $("#dashShuffleBtn")?.addEventListener("click", loadDashboard);
    $("#dashViewFavs")?.addEventListener("click", () => {
      state.notesFilter = { ...state.notesFilter, q: "", folder_id: "", tag: "", status: "", favorite: true, archived: false, trashed: false };
      switchView("notes");
    });

    $("#dashCaptureForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const input = $("#dashCaptureInput");
      const val = input.value.trim();
      if (!val) return;
      input.value = "";
      if (val.toLowerCase().startsWith("/task ")) {
        await api("/api/tasks", { method: "POST", body: JSON.stringify({ title: val.slice(6).trim(), priority: "medium" }) });
        toast("Task captured", "success");
        await refreshSidebarData();
        loadDashboard();
      } else {
        const title = val.length > 64 ? val.slice(0, 64).trim() + "…" : val;
        await api("/api/notes", {
          method: "POST",
          body: JSON.stringify({
            title,
            content: `# ${title}\n\n${val}\n\n#fleeting\n`,
            note_type: "fleeting",
            status: "seedling",
          }),
        });
        toast("Fleeting note captured!", "success");
        await refreshSidebarData();
        loadDashboard();
      }
    });

    $$("[data-go]", el).forEach((c) => c.addEventListener("click", () => switchView(c.dataset.go)));
    $$("[data-open-note]", el).forEach((c) => c.addEventListener("click", () => openNote(Number(c.dataset.openNote))));
    $$("[data-create-missing]", el).forEach((b) => b.addEventListener("click", () => createAndOpenNote({ title: b.dataset.createMissing })));
    $$("[data-dash-tag]", el).forEach((b) =>
      b.addEventListener("click", () => {
        state.notesFilter = { ...state.notesFilter, q: "", folder_id: "", tag: b.dataset.dashTag, status: "", favorite: false, archived: false, trashed: false };
        switchView("notes");
      })
    );
    $$("[data-toggle-task-id]", el).forEach((cb) =>
      cb.addEventListener("change", async () => {
        await api(`/api/tasks/${cb.dataset.toggleTaskId}`, { method: "PUT", body: JSON.stringify({ status: cb.checked ? "done" : "todo" }) });
        toast(cb.checked ? "Task completed!" : "Task reopened", "success");
        await refreshSidebarData();
        loadDashboard();
      })
    );
  }

  // ------------------------------------------------------------------------
  // All Notes List View
  // ------------------------------------------------------------------------
  async function loadNotesView() {
    const f = state.notesFilter;
    const params = new URLSearchParams();
    if (f.q) params.set("q", f.q);
    if (f.folder_id) params.set("folder_id", f.folder_id);
    if (f.tag) params.set("tag", f.tag);
    if (f.note_type) params.set("note_type", f.note_type);
    if (f.status) params.set("status", f.status);
    if (f.favorite) params.set("favorite", "true");
    if (f.archived) params.set("archived", "true");
    if (f.trashed) params.set("trashed", "true");
    params.set("sort_by", f.sort_by);
    params.set("sort_dir", f.sort_dir);

    const data = await api(`/api/notes?${params.toString()}`);
    state.notesList = data.items || [];
    const heading = getNotesHeading();
    $("#topbarBreadcrumb").textContent = heading;

    const el = $("#view-notes");
    el.innerHTML = `
      <div class="page-wrap">
        <div class="page-header">
          <div>
            <h1>${esc(heading)}</h1>
            <p class="page-subtitle">${data.total || 0} note${data.total === 1 ? "" : "s"}${f.q ? ` matching "${esc(f.q)}"` : ""}</p>
          </div>
          <div class="page-actions">
            ${f.trashed && data.total > 0 ? `<button class="btn btn-danger btn-sm" id="emptyTrashBtn">Empty Trash</button>` : ""}
            ${!f.trashed ? `<button class="btn btn-sm" id="importMdBtn">Import .md</button><button class="btn btn-primary" id="listNewNoteBtn">+ New Note</button>` : ""}
          </div>
        </div>

        <div class="toolbar">
          <div class="search-box">
            <svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2"><circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/></svg>
            <input class="input" id="notesSearchInput" value="${esc(f.q)}" placeholder="Full-text search (SQLite FTS5)…" />
          </div>
          <select class="select" id="notesTypeFilter" style="width:auto">
            <option value="">All types</option>
            ${["note", "evergreen", "fleeting", "literature", "journal", "meeting", "project"].map((t) => `<option value="${t}" ${f.note_type === t ? "selected" : ""}>${t}</option>`).join("")}
          </select>
          <select class="select" id="notesStatusFilter" style="width:auto">
            <option value="">All statuses</option>
            ${["seedling", "growing", "evergreen", "archived"].map((s) => `<option value="${s}" ${f.status === s ? "selected" : ""}>${s}</option>`).join("")}
          </select>
          <select class="select" id="notesSortSelect" style="width:auto">
            <option value="updated_at:desc" ${f.sort_by === "updated_at" ? "selected" : ""}>Recently updated</option>
            <option value="created_at:desc" ${f.sort_by === "created_at" ? "selected" : ""}>Newest created</option>
            <option value="title:asc" ${f.sort_by === "title" ? "selected" : ""}>Title (A–Z)</option>
            <option value="word_count:desc" ${f.sort_by === "word_count" ? "selected" : ""}>Longest first</option>
          </select>
          <div class="segmented">
            <button data-layout="grid" class="${f.layout === "grid" ? "active" : ""}">Grid</button>
            <button data-layout="table" class="${f.layout === "table" ? "active" : ""}">List</button>
          </div>
          ${f.folder_id || f.tag || f.note_type || f.status || f.q ? `<button class="btn btn-ghost btn-sm" id="clearFiltersBtn">Clear</button>` : ""}
        </div>

        <div id="notesListContainer"></div>
      </div>`;

    renderNotesContainer();

    const searchInput = $("#notesSearchInput");
    searchInput.addEventListener("input", debounce(() => {
      state.notesFilter.q = searchInput.value.trim();
      loadNotesView();
    }, 220));
    $("#notesTypeFilter").addEventListener("change", (e) => { state.notesFilter.note_type = e.target.value; loadNotesView(); });
    $("#notesStatusFilter").addEventListener("change", (e) => { state.notesFilter.status = e.target.value; loadNotesView(); });
    $("#notesSortSelect").addEventListener("change", (e) => {
      const [sb, sd] = e.target.value.split(":");
      state.notesFilter.sort_by = sb;
      state.notesFilter.sort_dir = sd;
      loadNotesView();
    });
    $$("[data-layout]", el).forEach((b) =>
      b.addEventListener("click", () => {
        state.notesFilter.layout = b.dataset.layout;
        localStorage.setItem("pkm_notes_layout", b.dataset.layout);
        renderNotesContainer();
        $$("[data-layout]", el).forEach((x) => x.classList.toggle("active", x.dataset.layout === b.dataset.layout));
      })
    );
    $("#clearFiltersBtn")?.addEventListener("click", () => {
      state.notesFilter = { ...state.notesFilter, q: "", folder_id: "", tag: "", note_type: "", status: "", favorite: false, archived: false, trashed: false };
      setActiveNav("notes");
      loadNotesView();
    });
    $("#listNewNoteBtn")?.addEventListener("click", () => createAndOpenNote({ folder_id: f.folder_id || null }));
    $("#importMdBtn")?.addEventListener("click", triggerMarkdownImport);
    $("#emptyTrashBtn")?.addEventListener("click", async () => {
      const ok = await confirmDialog("Empty Trash?", "Permanently delete all trashed notes? This cannot be undone.");
      if (!ok) return;
      const res = await api("/api/notes/empty-trash", { method: "POST" });
      toast(`Deleted ${res.removed} note(s)`, "success");
      await refreshSidebarData();
      loadNotesView();
    });
  }

  function renderNotesContainer() {
    const box = $("#notesListContainer");
    if (!box) return;
    if (!state.notesList.length) {
      box.innerHTML = `<div class="empty-state"><h3>No notes found</h3><p>Try adjusting your search/filters or create a new note.</p>${state.notesFilter.trashed ? "" : `<button class="btn btn-primary" id="emptyNewNoteBtn">+ Create Note</button>`}</div>`;
      $("#emptyNewNoteBtn")?.addEventListener("click", () => createAndOpenNote());
      return;
    }
    if (state.notesFilter.layout === "table") {
      box.innerHTML = `
        <table class="notes-table">
          <thead><tr><th>Title</th><th>Folder</th><th>Type</th><th>Links</th><th>Words</th><th>Updated</th></tr></thead>
          <tbody>
            ${state.notesList
              .map(
                (n) => `
              <tr data-open-note="${n.id}">
                <td><strong>${n.is_pinned ? "📌 " : ""}${n.is_favorite ? "★ " : ""}${esc(n.title)}</strong></td>
                <td>${esc(n.folder_name || "Inbox")}</td>
                <td><span class="badge ${esc(n.note_type)}">${esc(n.note_type)}</span></td>
                <td>${n.backlink_count + n.outlink_count}</td>
                <td>${n.word_count}</td>
                <td style="color:var(--text-muted)">${formatDate(n.updated_at)}</td>
              </tr>`
              )
              .join("")}
          </tbody>
        </table>`;
    } else {
      box.innerHTML = `<div class="notes-grid">
        ${state.notesList
          .map((n) => {
            const snippet = n.snippet ? n.snippet : esc(n.summary || "No content yet…");
            return `
              <article class="note-card" data-open-note="${n.id}">
                <div class="note-card-top">
                  <h3 class="note-card-title">${n.is_pinned ? "📌 " : ""}${n.is_favorite ? "★ " : ""}${esc(n.title)}</h3>
                  <span class="badge ${esc(n.note_type)}">${esc(n.note_type)}</span>
                </div>
                <div class="note-card-summary">${snippet}</div>
                <div class="note-card-tags">
                  ${(n.tags || []).slice(0, 4).map((t) => `<span class="tag-chip-sm">#${esc(t)}</span>`).join("")}
                </div>
                <div class="note-card-foot">
                  <span>${esc(n.folder_name || "Inbox")}</span>
                  <span>${n.backlink_count ? `↙ ${n.backlink_count} · ` : ""}${n.word_count}w · ${formatDate(n.updated_at)}</span>
                </div>
              </article>`;
          })
          .join("")}
      </div>`;
    }
    $$("[data-open-note]", box).forEach((el) => el.addEventListener("click", () => openNote(Number(el.dataset.openNote))));
  }

  // ------------------------------------------------------------------------
  // Editor View & Right Context Inspector
  // ------------------------------------------------------------------------
  async function createAndOpenNote(overrides = {}) {
    const payload = {
      title: overrides.title || "Untitled Note",
      content: overrides.content ?? `# ${overrides.title || "Untitled Note"}\n\n`,
      folder_id: overrides.folder_id ?? null,
      note_type: overrides.note_type || state.settings.default_note_type || "note",
      status: overrides.status || "seedling",
      tags: overrides.tags || [],
    };
    const note = await api("/api/notes", { method: "POST", body: JSON.stringify(payload) });
    await refreshSidebarData();
    await openNote(note.id, { focusTitle: !overrides.title });
    return note;
  }

  async function openTodayNote() {
    const note = await api("/api/daily", { method: "POST", body: JSON.stringify({ date: todayISO() }) });
    await refreshSidebarData();
    await openNote(note.id);
  }

  async function openNoteByTitleOrCreate(title) {
    const clean = String(title || "").trim();
    if (!clean) return;
    try {
      const existing = await api(`/api/notes/by-title?title=${encodeURIComponent(clean)}`);
      await openNote(existing.id);
    } catch (_) {
      await createAndOpenNote({ title: clean, content: `# ${clean}\n\n` });
      toast(`Created note "${clean}"`, "success");
    }
  }

  async function openNote(noteId, opts = {}) {
    if (state.dirty) await flushSave();
    const note = await api(`/api/notes/${noteId}`);
    state.activeNote = note;
    state.dirty = false;
    await switchView("editor");
    renderEditorView(opts);
  }

  function renderEditorView(opts = {}) {
    const note = state.activeNote;
    if (!note) return;
    $("#topbarBreadcrumb").textContent = `${note.folder_name ? note.folder_name + " / " : ""}${note.title}`;
    const mode = state.settings.editor_mode || "split";
    const s = mdStats(note.content);

    const el = $("#view-editor");
    el.innerHTML = `
      <div class="editor-shell">
        <div class="editor-main">
          <div class="editor-toolbar">
            <div class="editor-tb-group">
              <button class="icon-btn" id="edBackBtn" title="Back to notes">←</button>
              <div class="tb-divider"></div>
              <button class="icon-btn" data-fmt="h2" title="Heading"><b>H</b></button>
              <button class="icon-btn" data-fmt="bold" title="Bold (Ctrl+B)"><b>B</b></button>
              <button class="icon-btn" data-fmt="italic" title="Italic (Ctrl+I)"><i>I</i></button>
              <button class="icon-btn" data-fmt="mark" title="Highlight">≡</button>
              <button class="icon-btn" data-fmt="code" title="Inline code">&lt;/&gt;</button>
              <button class="icon-btn" data-fmt="todo" title="Task checkbox">☑</button>
              <button class="icon-btn" data-fmt="quote" title="Quote">❝</button>
              <button class="icon-btn" data-fmt="callout" title="Callout">!</button>
              <button class="icon-btn" data-fmt="table" title="Insert table">⊞</button>
              <button class="icon-btn" data-fmt="link" title="Insert [[Wikilink]]">[[]]</button>
              <button class="icon-btn" data-fmt="date" title="Insert today's date">📅</button>
            </div>
            <div class="editor-tb-group">
              <span class="save-status" id="saveStatus"><span class="save-dot"></span>Saved</span>
              <div class="segmented" id="edModeSwitch">
                <button data-mode="write" class="${mode === "write" ? "active" : ""}">Write</button>
                <button data-mode="split" class="${mode === "split" ? "active" : ""}">Split</button>
                <button data-mode="preview" class="${mode === "preview" ? "active" : ""}">Read</button>
              </div>
              <button class="icon-btn ${note.is_pinned ? "active" : ""}" id="edPinBtn" title="Pin note">📌</button>
              <button class="icon-btn ${note.is_favorite ? "active" : ""}" id="edFavBtn" title="Favorite">★</button>
              <button class="icon-btn" id="edHistoryBtn" title="Version history (${note.version_count || 0})">↺</button>
              <button class="icon-btn" id="edMoreBtn" title="More actions">⋯</button>
            </div>
          </div>

          ${
            note.is_trashed
              ? `<div style="background:var(--red-soft);color:var(--red);padding:8px 20px;font-size:12.5px;display:flex;justify-content:space-between;align-items:center">
                  <span>This note is in Trash.</span>
                  <div style="display:flex;gap:8px">
                    <button class="btn btn-sm" id="restoreTrashNoteBtn">Restore</button>
                    <button class="btn btn-danger btn-sm" id="permDeleteNoteBtn">Delete Forever</button>
                  </div>
                </div>`
              : ""
          }

          <div class="editor-header-fields">
            <input type="text" id="edTitleInput" class="editor-title-input" value="${esc(note.title)}" placeholder="Note title…" />
            <div class="editor-meta-strip">
              <select id="edFolderSelect" class="meta-select" title="Folder">
                <option value="">Inbox (No folder)</option>
                ${state.folders.map((f) => `<option value="${f.id}" ${String(note.folder_id) === String(f.id) ? "selected" : ""}>${esc(f.name)}</option>`).join("")}
              </select>
              <select id="edTypeSelect" class="meta-select" title="Note type">
                ${["note", "evergreen", "fleeting", "literature", "journal", "meeting", "project"].map((t) => `<option value="${t}" ${note.note_type === t ? "selected" : ""}>${t}</option>`).join("")}
              </select>
              <select id="edStatusSelect" class="meta-select" title="Maturity status">
                ${["seedling", "growing", "evergreen", "archived"].map((st) => `<option value="${st}" ${note.status === st ? "selected" : ""}>${st}</option>`).join("")}
              </select>
              <div class="tag-editor" id="edTagEditor"></div>
            </div>
          </div>

          <div class="editor-panes mode-${mode}" id="edPanes">
            <div class="editor-pane-write">
              <textarea id="edTextarea" class="editor-textarea" placeholder="Write Markdown… Type [[ to link notes, # for tags, / for slash commands.">${esc(note.content)}</textarea>
            </div>
            <div class="editor-pane-preview">
              <div id="edPreview" class="markdown-body"></div>
            </div>
          </div>

          <div class="editor-statusbar">
            <span id="edWordStats">${s.words} words · ${s.chars} chars · ${s.minutes} min read</span>
            <span>Tip: type <code>[[</code> to link notes · <code>/</code> for blocks · <code>Ctrl+S</code> save snapshot</span>
          </div>
        </div>

        <aside class="inspector ${state.inspectorOpen ? "" : "hidden"}" id="edInspector"></aside>
      </div>`;

    renderTagEditor();
    updatePreview();
    renderInspector();
    bindEditorEvents();

    if (opts.focusTitle) {
      const ti = $("#edTitleInput");
      ti.focus();
      ti.select();
    }
  }

  function renderTagEditor() {
    const box = $("#edTagEditor");
    if (!box || !state.activeNote) return;
    const details = state.activeNote.tag_details || [];
    const pills = details
      .map((t) => `<span class="tag-pill" title="${t.is_inline ? "Inline #tag in body" : "Assigned tag"}">#${esc(t.name)}${t.is_inline ? "" : `<button type="button" data-remove-tag="${esc(t.name)}">×</button>`}</span>`)
      .join("");
    box.innerHTML = `${pills}<input type="text" class="tag-input-inline" id="edAddTagInput" placeholder="+ tag…" />`;
    $$("[data-remove-tag]", box).forEach((btn) => {
      btn.addEventListener("click", async () => {
        const rem = btn.dataset.removeTag;
        const explicit = (state.activeNote.tag_details || []).filter((t) => !t.is_inline && t.name !== rem).map((t) => t.name);
        const updated = await api(`/api/notes/${state.activeNote.id}`, { method: "PUT", body: JSON.stringify({ tags: explicit }) });
        state.activeNote = updated;
        renderTagEditor();
        refreshSidebarData();
      });
    });
    const addInput = $("#edAddTagInput");
    addInput.addEventListener("keydown", async (e) => {
      if (e.key === "Enter" || e.key === ",") {
        e.preventDefault();
        const tag = addInput.value.trim().replace(/^#/, "").replace(/,/g, "").toLowerCase();
        if (!tag) return;
        const explicit = (state.activeNote.tag_details || []).filter((t) => !t.is_inline).map((t) => t.name);
        if (!explicit.includes(tag)) explicit.push(tag);
        const updated = await api(`/api/notes/${state.activeNote.id}`, { method: "PUT", body: JSON.stringify({ tags: explicit }) });
        state.activeNote = updated;
        renderTagEditor();
        refreshSidebarData();
      }
    });
  }

  function updatePreview() {
    const prev = $("#edPreview");
    const ta = $("#edTextarea");
    if (!prev || !ta) return;
    const text = ta.value;
    prev.innerHTML = renderMd(text, { knownTitles: state.allTitleSet });
    const s = mdStats(text);
    const ws = $("#edWordStats");
    if (ws) ws.textContent = `${s.words} words · ${s.chars} chars · ${s.minutes} min read`;

    // Interactive checkboxes -> update markdown & save directly to SQLite
    $$('input[type="checkbox"][data-line-index]', prev).forEach((cb) => {
      cb.addEventListener("change", async () => {
        const lineIdx = Number(cb.dataset.lineIndex);
        const lines = ta.value.split(/\r?\n/);
        if (lines[lineIdx]) {
          lines[lineIdx] = lines[lineIdx].replace(/^(\s*[-*+]\s+)\[[ xX]\]/, `$1[${cb.checked ? "x" : " "}]`);
          ta.value = lines.join("\n");
          state.activeNote.content = ta.value;
          updatePreview();
          scheduleSave(true);
        }
      });
    });

    // Clickable [[wikilinks]]
    $$("[data-wikilink]", prev).forEach((a) => {
      a.addEventListener("click", (e) => {
        e.preventDefault();
        openNoteByTitleOrCreate(a.dataset.wikilink);
      });
    });

    // Clickable #tags
    $$("[data-tag]", prev).forEach((a) => {
      a.addEventListener("click", (e) => {
        e.preventDefault();
        state.notesFilter = { ...state.notesFilter, q: "", folder_id: "", tag: a.dataset.tag, status: "", favorite: false, archived: false, trashed: false };
        switchView("notes");
      });
    });

    // Copy code block buttons
    $$("[data-copy-code]", prev).forEach((btn) => {
      btn.addEventListener("click", () => {
        const code = btn.closest(".code-block-wrap")?.querySelector("code")?.textContent || "";
        navigator.clipboard?.writeText(code);
        btn.textContent = "Copied!";
        setTimeout(() => (btn.textContent = "Copy"), 1300);
      });
    });
  }

  async function renderInspector() {
    const box = $("#edInspector");
    if (!box || !state.activeNote) return;
    const note = state.activeNote;
    const conns = note.connections || { outgoing: [], backlinks: [], unlinked_mentions: [] };
    const outline = extractOutline($("#edTextarea")?.value || note.content);

    box.innerHTML = `
      <div class="inspector-section">
        <h4>Local Graph <button class="btn btn-ghost btn-sm" id="inspOpenFullGraph" style="padding:1px 5px;font-size:11px">Expand</button></h4>
        <div class="local-graph-box"><canvas id="localGraphCanvas"></canvas></div>
      </div>

      <div class="inspector-section">
        <h4>Outline (${outline.length})</h4>
        <div id="inspOutline">
          ${outline.length
            ? outline.map((h) => `<div class="outline-item" style="padding-left:${(h.level - 1) * 12 + 6}px" data-heading-id="${esc(h.id)}">${esc(h.text)}</div>`).join("")
            : `<div style="font-size:12px;color:var(--text-muted)">Add # headings for a table of contents</div>`}
        </div>
      </div>

      <div class="inspector-section">
        <h4>Backlinks (${conns.backlinks.length})</h4>
        <div class="inspector-list">
          ${conns.backlinks.length
            ? conns.backlinks.map((b) => `<div class="inspector-item" data-open-note="${b.source_note_id}"><strong>${esc(b.title)}</strong>${b.context ? `<div class="ctx">${esc(b.context)}</div>` : ""}</div>`).join("")
            : `<div style="font-size:12px;color:var(--text-muted)">No notes link here yet</div>`}
        </div>
      </div>

      <div class="inspector-section">
        <h4>Outgoing Links (${conns.outgoing.length})</h4>
        <div class="inspector-list">
          ${conns.outgoing.length
            ? conns.outgoing
                .map((o) =>
                  o.exists
                    ? `<div class="inspector-item" data-open-note="${o.target_note_id}">${esc(o.target_title)}</div>`
                    : `<div class="inspector-item unresolved" data-create-link="${esc(o.link_text)}">[[${esc(o.link_text)}]] <small style="color:var(--amber)">· create</small></div>`
                )
                .join("")
            : `<div style="font-size:12px;color:var(--text-muted)">Type <code>[[</code> to link notes</div>`}
        </div>
      </div>

      ${
        conns.unlinked_mentions.length
          ? `<div class="inspector-section">
              <h4>Unlinked Mentions (${conns.unlinked_mentions.length})</h4>
              <div class="inspector-list">
                ${conns.unlinked_mentions
                  .map(
                    (u) => `<div class="inspector-item">
                      <div style="display:flex;justify-content:space-between;align-items:center;gap:6px">
                        <strong data-open-note="${u.source_note_id}" style="cursor:pointer">${esc(u.title)}</strong>
                        <button class="btn btn-sm" data-link-mention="${u.source_note_id}" style="padding:2px 7px;font-size:11px">Link</button>
                      </div>
                      <div class="ctx">${esc(u.context)}</div>
                    </div>`
                  )
                  .join("")}
              </div>
            </div>`
          : ""
      }

      <div class="inspector-section">
        <h4>Study & Actions</h4>
        <div style="display:flex;flex-direction:column;gap:6px">
          <button class="btn btn-sm" id="inspAddCardBtn">+ Create Flashcard from Note</button>
          <button class="btn btn-sm" id="inspAddTaskBtn">+ Add Task Linked to Note</button>
        </div>
      </div>`;

    // Mini local graph
    const canvas = $("#localGraphCanvas", box);
    if (canvas) {
      if (state.localGraphInstance) state.localGraphInstance.destroy();
      try {
        const gdata = await api(`/api/graph?center_id=${note.id}&depth=1&unresolved=true`);
        state.localGraphInstance = new window.PKMGraph.KnowledgeGraph(canvas, {
          compact: true,
          centerId: note.id,
          onOpen: (n) => {
            if (n.resolved === false) openNoteByTitleOrCreate(n.label);
            else if (String(n.id) !== String(note.id)) openNote(Number(n.id));
          },
        });
        state.localGraphInstance.setData(gdata);
      } catch (_) {}
    }

    $("#inspOpenFullGraph", box)?.addEventListener("click", () => switchView("graph", { centerId: note.id }));
    $$("[data-open-note]", box).forEach((el) => el.addEventListener("click", () => openNote(Number(el.dataset.openNote))));
    $$("[data-create-link]", box).forEach((el) => el.addEventListener("click", () => openNoteByTitleOrCreate(el.dataset.createLink)));
    $$("[data-link-mention]", box).forEach((btn) =>
      btn.addEventListener("click", async () => {
        await api(`/api/notes/${note.id}/link-mention`, { method: "POST", body: JSON.stringify({ source_note_id: Number(btn.dataset.linkMention) }) });
        toast("Mention converted to [[wikilink]]!", "success");
        const refreshed = await api(`/api/notes/${note.id}`);
        state.activeNote = refreshed;
        renderInspector();
      })
    );
    $$("[data-heading-id]", box).forEach((h) =>
      h.addEventListener("click", () => {
        const target = document.getElementById(h.dataset.headingId);
        if (target) target.scrollIntoView({ behavior: "smooth", block: "start" });
      })
    );
    $("#inspAddCardBtn", box)?.addEventListener("click", () => openFlashcardModal(null, note.id));
    $("#inspAddTaskBtn", box)?.addEventListener("click", () => openTaskModal(null, note.id));
  }

  function scheduleSave(immediate = false) {
    state.dirty = true;
    const status = $("#saveStatus");
    if (status) status.innerHTML = `<span class="save-dot saving"></span>Saving…`;
    clearTimeout(state.saveTimer);
    state.saveTimer = setTimeout(flushSave, immediate ? 120 : 650);
  }

  async function flushSave() {
    clearTimeout(state.saveTimer);
    if (!state.activeNote || !state.dirty) return;
    const titleEl = $("#edTitleInput");
    const ta = $("#edTextarea");
    if (!titleEl || !ta) return;
    const title = titleEl.value.trim() || "Untitled Note";
    const content = ta.value;
    state.dirty = false;
    try {
      const updated = await api(`/api/notes/${state.activeNote.id}`, {
        method: "PUT",
        body: JSON.stringify({ title, content }),
      });
      state.activeNote = updated;
      $("#topbarBreadcrumb").textContent = `${updated.folder_name ? updated.folder_name + " / " : ""}${updated.title}`;
      const status = $("#saveStatus");
      if (status) status.innerHTML = `<span class="save-dot"></span>Saved`;
      const histBtn = $("#edHistoryBtn");
      if (histBtn) histBtn.title = `Version history (${updated.version_count || 0})`;
      renderTagEditor();
      renderInspector();
      refreshSidebarData();
    } catch (err) {
      state.dirty = true;
      toast("Save failed: " + err.message, "error");
    }
  }

  function insertTextAtCursor(ta, before, after = "", placeholder = "") {
    const start = ta.selectionStart;
    const end = ta.selectionEnd;
    const sel = ta.value.slice(start, end) || placeholder;
    const insert = before + sel + after;
    ta.setRangeText(insert, start, end, "end");
    if (!ta.value.slice(start, end) && placeholder) {
      ta.setSelectionRange(start + before.length, start + before.length + placeholder.length);
    }
    ta.focus();
    updatePreview();
    scheduleSave();
  }

  function bindEditorEvents() {
    const ta = $("#edTextarea");
    const titleEl = $("#edTitleInput");
    const note = state.activeNote;

    $("#edBackBtn").addEventListener("click", () => switchView("notes"));
    titleEl.addEventListener("input", () => scheduleSave());
    titleEl.addEventListener("keydown", (e) => {
      if (e.key === "Enter") { e.preventDefault(); ta.focus(); }
    });

    ta.addEventListener("input", () => {
      updatePreview();
      scheduleSave();
      checkEditorAutocomplete(ta);
    });
    ta.addEventListener("keydown", (e) => {
      if (handleAutocompleteKey(e)) return;
      if (e.key === "Tab") {
        e.preventDefault();
        insertTextAtCursor(ta, "  ", "");
      } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "b") {
        e.preventDefault();
        insertTextAtCursor(ta, "**", "**", "bold");
      } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "i") {
        e.preventDefault();
        insertTextAtCursor(ta, "*", "*", "italic");
      }
    });
    ta.addEventListener("blur", () => setTimeout(hideAutocomplete, 180));

    // Toolbar formatting buttons
    $$("[data-fmt]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const f = btn.dataset.fmt;
        if (f === "h2") insertTextAtCursor(ta, "\n## ", "", "Heading");
        else if (f === "bold") insertTextAtCursor(ta, "**", "**", "bold");
        else if (f === "italic") insertTextAtCursor(ta, "*", "*", "italic");
        else if (f === "mark") insertTextAtCursor(ta, "==", "==", "highlight");
        else if (f === "code") insertTextAtCursor(ta, "`", "`", "code");
        else if (f === "todo") insertTextAtCursor(ta, "\n- [ ] ", "", "Task item");
        else if (f === "quote") insertTextAtCursor(ta, "\n> ", "", "Quote");
        else if (f === "callout") insertTextAtCursor(ta, "\n> [!NOTE] Title\n> ", "", "Key insight");
        else if (f === "table") insertTextAtCursor(ta, "\n| Column 1 | Column 2 |\n| --- | --- |\n| Value 1 | Value 2 |\n", "");
        else if (f === "link") insertTextAtCursor(ta, "[[", "]]", "Note Title");
        else if (f === "date") insertTextAtCursor(ta, todayISO(), "");
      });
    });

    // Mode switch
    $$("#edModeSwitch button").forEach((b) => {
      b.addEventListener("click", async () => {
        const mode = b.dataset.mode;
        state.settings.editor_mode = mode;
        $("#edPanes").className = `editor-panes mode-${mode}`;
        $$("#edModeSwitch button").forEach((x) => x.classList.toggle("active", x.dataset.mode === mode));
        if (mode !== "write") updatePreview();
        await api("/api/settings", { method: "PUT", body: JSON.stringify({ editor_mode: mode }) });
      });
    });

    // Metadata dropdowns
    const updateMeta = async (patch) => {
      const updated = await api(`/api/notes/${note.id}`, { method: "PUT", body: JSON.stringify(patch) });
      state.activeNote = updated;
      refreshSidebarData();
      return updated;
    };
    $("#edFolderSelect").addEventListener("change", (e) => updateMeta({ folder_id: e.target.value || null }));
    $("#edTypeSelect").addEventListener("change", (e) => updateMeta({ note_type: e.target.value }));
    $("#edStatusSelect").addEventListener("change", (e) => updateMeta({ status: e.target.value }));
    $("#edPinBtn").addEventListener("click", async (e) => {
      const u = await updateMeta({ is_pinned: !state.activeNote.is_pinned });
      e.currentTarget.classList.toggle("active", u.is_pinned);
      toast(u.is_pinned ? "Pinned to Dashboard" : "Unpinned", "info");
    });
    $("#edFavBtn").addEventListener("click", async (e) => {
      const u = await updateMeta({ is_favorite: !state.activeNote.is_favorite });
      e.currentTarget.classList.toggle("active", u.is_favorite);
      toast(u.is_favorite ? "Added to Favorites" : "Removed from Favorites", "info");
    });
    $("#edHistoryBtn").addEventListener("click", () => openVersionHistoryModal(note.id));
    $("#edMoreBtn").addEventListener("click", () => openNoteActionsModal(state.activeNote));

    $("#restoreTrashNoteBtn")?.addEventListener("click", async () => {
      await updateMeta({ is_trashed: false });
      toast("Note restored!", "success");
      openNote(note.id);
    });
    $("#permDeleteNoteBtn")?.addEventListener("click", async () => {
      const ok = await confirmDialog("Delete Forever?", "This note will be permanently removed from SQLite.");
      if (!ok) return;
      await api(`/api/notes/${note.id}?permanent=true`, { method: "DELETE" });
      state.activeNote = null;
      await refreshSidebarData();
      switchView("notes");
      toast("Note permanently deleted", "info");
    });
  }

  // ------------------------------------------------------------------------
  // Editor Autocomplete: [[Wikilinks]], #tags, /slash commands
  // ------------------------------------------------------------------------
  const SLASH_COMMANDS = [
    { label: "Heading 2", insert: "## ", desc: "Section heading" },
    { label: "Task Item", insert: "- [ ] ", desc: "Interactive checkbox" },
    { label: "Note Callout", insert: "> [!NOTE] Note\n> ", desc: "Highlighted callout box" },
    { label: "Tip Callout", insert: "> [!TIP] Tip\n> ", desc: "Green tip box" },
    { label: "Warning Callout", insert: "> [!WARNING] Warning\n> ", desc: "Amber warning box" },
    { label: "Code Block", insert: "```python\n\n```", desc: "Fenced code snippet" },
    { label: "Table", insert: "| Col A | Col B |\n| --- | --- |\n|  |  |", desc: "Markdown table" },
    { label: "Divider", insert: "\n---\n", desc: "Horizontal rule" },
    { label: "Today's Date", insert: todayISO(), desc: "Insert YYYY-MM-DD" },
  ];

  function checkEditorAutocomplete(ta) {
    const pos = ta.selectionStart;
    const before = ta.value.slice(0, pos);

    // [[wikilink
    const wikiM = before.match(/\[\[([^\[\]\n]{0,40})$/);
    if (wikiM) {
      const q = wikiM[1].toLowerCase();
      const items = state.allNoteTitles
        .filter((n) => n.title.toLowerCase().includes(q))
        .slice(0, 8)
        .map((n) => ({ label: n.title, desc: n.note_type, replaceLen: wikiM[0].length, value: `[[${n.title}]]` }));
      if (!items.length && q.length > 0) {
        items.push({ label: `Create "${wikiM[1]}"`, desc: "new note", replaceLen: wikiM[0].length, value: `[[${wikiM[1]}]]` });
      }
      return showAutocomplete(ta, items);
    }

    // #tag
    const tagM = before.match(/(?:^|[\s(])#([A-Za-z0-9_-]{0,30})$/);
    if (tagM) {
      const q = tagM[1].toLowerCase();
      const items = state.tags
        .filter((t) => t.name.toLowerCase().includes(q))
        .slice(0, 8)
        .map((t) => ({ label: `#${t.name}`, desc: `${t.note_count} notes`, replaceLen: tagM[1].length + 1, value: `#${t.name} ` }));
      return showAutocomplete(ta, items);
    }

    // /slash at start of line
    const slashM = before.match(/(?:^|\n)\/([a-zA-Z0-9 ]{0,20})$/);
    if (slashM) {
      const q = slashM[1].toLowerCase();
      const items = SLASH_COMMANDS
        .filter((c) => c.label.toLowerCase().includes(q))
        .map((c) => ({ label: c.label, desc: c.desc, replaceLen: slashM[1].length + 1, value: c.insert }));
      return showAutocomplete(ta, items);
    }

    hideAutocomplete();
  }

  function showAutocomplete(ta, items) {
    const popup = $("#autocompletePopup");
    if (!items.length) return hideAutocomplete();
    state.acState = { ta, items, index: 0 };
    const rect = ta.getBoundingClientRect();
    popup.style.left = `${Math.min(window.innerWidth - 280, rect.left + 44)}px`;
    popup.style.top = `${Math.min(window.innerHeight - 280, rect.top + 84)}px`;
    popup.innerHTML = items
      .map((it, idx) => `<div class="ac-item${idx === 0 ? " selected" : ""}" data-ac-idx="${idx}"><span>${esc(it.label)}</span><small>${esc(it.desc || "")}</small></div>`)
      .join("");
    popup.classList.remove("hidden");
    $$(".ac-item", popup).forEach((el) => {
      el.addEventListener("mousedown", (e) => {
        e.preventDefault();
        applyAutocomplete(Number(el.dataset.acIdx));
      });
    });
  }

  function hideAutocomplete() {
    state.acState = null;
    $("#autocompletePopup")?.classList.add("hidden");
  }

  function handleAutocompleteKey(e) {
    if (!state.acState) return false;
    const { items } = state.acState;
    if (e.key === "ArrowDown") {
      e.preventDefault();
      state.acState.index = (state.acState.index + 1) % items.length;
      $$("#autocompletePopup .ac-item").forEach((el, i) => el.classList.toggle("selected", i === state.acState.index));
      return true;
    }
    if (e.key === "ArrowUp") {
      e.preventDefault();
      state.acState.index = (state.acState.index - 1 + items.length) % items.length;
      $$("#autocompletePopup .ac-item").forEach((el, i) => el.classList.toggle("selected", i === state.acState.index));
      return true;
    }
    if (e.key === "Enter" || e.key === "Tab") {
      e.preventDefault();
      applyAutocomplete(state.acState.index);
      return true;
    }
    if (e.key === "Escape") {
      hideAutocomplete();
      return true;
    }
    return false;
  }

  function applyAutocomplete(idx) {
    if (!state.acState) return;
    const { ta, items } = state.acState;
    const item = items[idx];
    if (!item) return;
    const end = ta.selectionStart;
    const start = Math.max(0, end - item.replaceLen);
    ta.setRangeText(item.value, start, end, "end");
    ta.focus();
    hideAutocomplete();
    updatePreview();
    scheduleSave();
  }

  // ------------------------------------------------------------------------
  // Knowledge Graph View
  // ------------------------------------------------------------------------
  async function loadGraphView(centerId = null) {
    const el = $("#view-graph");
    el.innerHTML = `
      <div class="graph-wrapper">
        <canvas id="globalGraphCanvas"></canvas>
        <div class="graph-hud">
          <input type="text" class="input" id="graphSearchInput" value="${esc(state.graphOpts.q)}" placeholder="Highlight node…" style="width:170px;padding:4px 8px;font-size:12px" />
          <select class="select" id="graphFolderFilter" style="width:auto;padding:4px 8px;font-size:12px">
            <option value="">All folders</option>
            ${state.folders.map((f) => `<option value="${f.id}" ${String(state.graphOpts.folder_id) === String(f.id) ? "selected" : ""}>${esc(f.name)}</option>`).join("")}
          </select>
          <label><input type="checkbox" id="graphOrphansChk" ${state.graphOpts.orphans ? "checked" : ""} /> Orphans</label>
          <label><input type="checkbox" id="graphUnresolvedChk" ${state.graphOpts.unresolved ? "checked" : ""} /> Unresolved</label>
          <button class="btn btn-sm" id="graphReheatBtn">Re-layout</button>
        </div>
        <div class="graph-zoom-controls">
          <button class="icon-btn xs" id="graphZoomOut" title="Zoom out">−</button>
          <button class="icon-btn xs" id="graphReset" title="Reset view">⌖</button>
          <button class="icon-btn xs" id="graphZoomIn" title="Zoom in">+</button>
        </div>
        <div class="graph-info-card" id="graphInfoCard">
          <div style="font-weight:600;margin-bottom:4px">Knowledge Graph</div>
          <div style="color:var(--text-muted)">Click a node to inspect. Double-click to open or create. Drag to rearrange, scroll to zoom.</div>
        </div>
      </div>`;

    const canvas = $("#globalGraphCanvas");
    if (state.graphInstance) state.graphInstance.destroy();
    state.graphInstance = new window.PKMGraph.KnowledgeGraph(canvas, {
      centerId: centerId || null,
      highlightQuery: state.graphOpts.q,
      onSelect: (n) => {
        const card = $("#graphInfoCard");
        if (!card) return;
        card.innerHTML = `
          <div style="font-weight:700;font-size:14px;margin-bottom:3px">${esc(n.label)}</div>
          <div style="color:var(--text-muted);margin-bottom:8px">${esc(n.folder_name || "Inbox")} · ${n.degree || 0} connection(s)</div>
          <button class="btn btn-primary btn-sm" id="graphOpenSelectedBtn">${n.resolved === false ? "Create Note" : "Open Note"}</button>`;
        $("#graphOpenSelectedBtn")?.addEventListener("click", () => {
          if (n.resolved === false) openNoteByTitleOrCreate(n.label);
          else openNote(Number(n.id));
        });
      },
      onOpen: (n) => {
        if (n.resolved === false) openNoteByTitleOrCreate(n.label);
        else openNote(Number(n.id));
      },
    });

    const reloadData = async () => {
      const qs = new URLSearchParams();
      if (state.graphOpts.folder_id) qs.set("folder_id", state.graphOpts.folder_id);
      qs.set("orphans", String(state.graphOpts.orphans));
      qs.set("unresolved", String(state.graphOpts.unresolved));
      const gdata = await api(`/api/graph?${qs.toString()}`);
      state.graphInstance.setData(gdata);
    };
    await reloadData();

    $("#graphSearchInput").addEventListener("input", (e) => {
      state.graphOpts.q = e.target.value;
      state.graphInstance.setHighlightQuery(e.target.value);
    });
    $("#graphFolderFilter").addEventListener("change", (e) => { state.graphOpts.folder_id = e.target.value; reloadData(); });
    $("#graphOrphansChk").addEventListener("change", (e) => { state.graphOpts.orphans = e.target.checked; reloadData(); });
    $("#graphUnresolvedChk").addEventListener("change", (e) => { state.graphOpts.unresolved = e.target.checked; reloadData(); });
    $("#graphReheatBtn").addEventListener("click", () => state.graphInstance.reheat());
    $("#graphZoomIn").addEventListener("click", () => state.graphInstance.zoomBy(1.2));
    $("#graphZoomOut").addEventListener("click", () => state.graphInstance.zoomBy(0.82));
    $("#graphReset").addEventListener("click", () => state.graphInstance.resetView());
  }

  // ------------------------------------------------------------------------
  // Calendar View
  // ------------------------------------------------------------------------
  async function loadCalendarView() {
    const { year, month } = state.calendar;
    const data = await api(`/api/calendar?year=${year}&month=${month}`);
    state.calendar.data = data;

    const firstDay = new Date(year, month - 1, 1);
    const startWeekday = firstDay.getDay();
    const daysInMonth = new Date(year, month, 0).getDate();
    const monthLabel = firstDay.toLocaleDateString(undefined, { month: "long", year: "numeric" });
    const today = todayISO();

    let cells = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"].map((w) => `<div class="cal-weekday">${w}</div>`).join("");
    for (let i = 0; i < startWeekday; i++) cells += `<div class="cal-day empty"></div>`;
    for (let d = 1; d <= daysInMonth; d++) {
      const iso = `${year}-${String(month).padStart(2, "0")}-${String(d).padStart(2, "0")}`;
      const info = (data.days && data.days[iso]) || {};
      cells += `
        <div class="cal-day${iso === today ? " today" : ""}" data-cal-date="${iso}">
          <div class="cal-day-num">${d}</div>
          <div class="cal-dots">
            ${info.has_daily ? `<span class="cal-pill">Daily · ${info.word_count}w</span>` : ""}
            ${info.notes_created ? `<span class="cal-pill created">${info.notes_created} note(s)</span>` : ""}
            ${info.tasks_due ? `<span class="cal-pill task">${info.tasks_done}/${info.tasks_due} tasks</span>` : ""}
          </div>
        </div>`;
    }

    const el = $("#view-calendar");
    el.innerHTML = `
      <div class="page-wrap">
        <div class="page-header">
          <div>
            <h1>${esc(monthLabel)}</h1>
            <p class="page-subtitle">Click any date to open or create its Daily Note.</p>
          </div>
          <div class="page-actions">
            <button class="btn btn-sm" id="calPrevBtn">← Prev</button>
            <button class="btn btn-sm" id="calTodayBtn">Today</button>
            <button class="btn btn-sm" id="calNextBtn">Next →</button>
          </div>
        </div>
        <div class="calendar-grid">${cells}</div>
      </div>`;

    $("#calPrevBtn").addEventListener("click", () => {
      state.calendar.month--;
      if (state.calendar.month < 1) { state.calendar.month = 12; state.calendar.year--; }
      loadCalendarView();
    });
    $("#calNextBtn").addEventListener("click", () => {
      state.calendar.month++;
      if (state.calendar.month > 12) { state.calendar.month = 1; state.calendar.year++; }
      loadCalendarView();
    });
    $("#calTodayBtn").addEventListener("click", () => {
      const now = new Date();
      state.calendar.year = now.getFullYear();
      state.calendar.month = now.getMonth() + 1;
      loadCalendarView();
    });
    $$("[data-cal-date]", el).forEach((cell) =>
      cell.addEventListener("click", async () => {
        const note = await api("/api/daily", { method: "POST", body: JSON.stringify({ date: cell.dataset.calDate }) });
        await refreshSidebarData();
        openNote(note.id);
      })
    );
  }

  // ------------------------------------------------------------------------
  // Tasks & Kanban Board View
  // ------------------------------------------------------------------------
  async function loadTasksView() {
    const tf = state.tasksFilter;
    const qs = new URLSearchParams();
    if (tf.source) qs.set("source", tf.source);
    if (tf.priority) qs.set("priority", tf.priority);
    if (tf.q) qs.set("q", tf.q);
    const data = await api(`/api/tasks?${qs.toString()}`);
    state.tasks = data.items || [];

    const el = $("#view-tasks");
    el.innerHTML = `
      <div class="page-wrap">
        <div class="page-header">
          <div>
            <h1>Tasks & Action Items</h1>
            <p class="page-subtitle">Unified standalone tasks & live-synced <code>- [ ]</code> checkboxes from all notes.</p>
          </div>
          <div class="page-actions">
            <div class="segmented">
              <button data-tmode="list" class="${state.tasksMode === "list" ? "active" : ""}">List</button>
              <button data-tmode="kanban" class="${state.tasksMode === "kanban" ? "active" : ""}">Kanban</button>
            </div>
            <button class="btn btn-primary" id="addTaskBtn">+ New Task</button>
          </div>
        </div>

        <form class="capture-bar" id="quickTaskForm">
          <input type="text" id="quickTaskTitle" placeholder="Add a new task…" required />
          <select class="select" id="quickTaskPriority" style="width:110px">
            <option value="low">Low</option>
            <option value="medium" selected>Medium</option>
            <option value="high">High</option>
          </select>
          <input type="date" class="input" id="quickTaskDue" style="width:150px" />
          <button class="btn btn-primary btn-sm" type="submit">Add</button>
        </form>

        <div class="toolbar">
          <select class="select" id="tasksSourceFilter" style="width:auto">
            <option value="">All sources</option>
            <option value="note" ${tf.source === "note" ? "selected" : ""}>Synced from notes</option>
            <option value="standalone" ${tf.source === "standalone" ? "selected" : ""}>Standalone</option>
          </select>
          <select class="select" id="tasksPriorityFilter" style="width:auto">
            <option value="">All priorities</option>
            <option value="high" ${tf.priority === "high" ? "selected" : ""}>High</option>
            <option value="medium" ${tf.priority === "medium" ? "selected" : ""}>Medium</option>
            <option value="low" ${tf.priority === "low" ? "selected" : ""}>Low</option>
          </select>
        </div>

        <div id="tasksContainer"></div>
      </div>`;

    renderTasksContainer();

    $$("[data-tmode]", el).forEach((b) =>
      b.addEventListener("click", () => {
        state.tasksMode = b.dataset.tmode;
        localStorage.setItem("pkm_tasks_mode", state.tasksMode);
        loadTasksView();
      })
    );
    $("#addTaskBtn").addEventListener("click", () => openTaskModal());
    $("#tasksSourceFilter").addEventListener("change", (e) => { state.tasksFilter.source = e.target.value; loadTasksView(); });
    $("#tasksPriorityFilter").addEventListener("change", (e) => { state.tasksFilter.priority = e.target.value; loadTasksView(); });
    $("#quickTaskForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const title = $("#quickTaskTitle").value.trim();
      if (!title) return;
      await api("/api/tasks", {
        method: "POST",
        body: JSON.stringify({ title, priority: $("#quickTaskPriority").value, due_date: $("#quickTaskDue").value || null }),
      });
      toast("Task added", "success");
      await refreshSidebarData();
      loadTasksView();
    });
  }

  function renderTaskItemHTML(t) {
    const overdue = t.status !== "done" && t.due_date && t.due_date < todayISO();
    return `
      <div class="task-item${t.status === "done" ? " done" : ""}" data-task-id="${t.id}">
        <input type="checkbox" ${t.status === "done" ? "checked" : ""} data-tk-toggle="${t.id}" />
        <div class="task-body">
          <div class="task-title">${esc(t.title)}</div>
          <div class="task-meta">
            <span class="badge ${esc(t.priority)}">${esc(t.priority)}</span>
            ${t.due_date ? `<span style="${overdue ? "color:var(--red);font-weight:600" : ""}">📅 ${esc(t.due_date)}${overdue ? " (overdue)" : ""}</span>` : ""}
            ${t.note_title ? `<a href="#" data-open-note="${t.note_id}" style="font-size:11px">↗ ${esc(t.note_title)}</a>` : `<span style="opacity:.6">standalone</span>`}
          </div>
        </div>
        <div style="display:flex;gap:2px">
          ${state.tasksMode === "kanban" && t.source === "standalone" ? `<button class="icon-btn xs" data-tk-cycle="${t.id}" title="Move status">→</button>` : ""}
          ${t.source === "standalone" ? `<button class="icon-btn xs danger" data-tk-del="${t.id}" title="Delete task">×</button>` : ""}
        </div>
      </div>`;
  }

  function renderTasksContainer() {
    const box = $("#tasksContainer");
    if (!box) return;
    if (state.tasksMode === "kanban") {
      const groups = {
        todo: state.tasks.filter((t) => t.status === "todo"),
        in_progress: state.tasks.filter((t) => t.status === "in_progress"),
        done: state.tasks.filter((t) => t.status === "done"),
      };
      box.innerHTML = `
        <div class="kanban-board">
          ${[
            ["todo", "To Do"],
            ["in_progress", "In Progress"],
            ["done", "Done"],
          ]
            .map(
              ([key, label]) => `
            <div class="kanban-col">
              <div class="kanban-col-head"><span>${label}</span><span>${groups[key].length}</span></div>
              <div class="task-list">${groups[key].map(renderTaskItemHTML).join("") || `<div style="font-size:12px;color:var(--text-muted);text-align:center;padding:18px 0">Empty</div>`}</div>
            </div>`
            )
            .join("")}
        </div>`;
    } else {
      box.innerHTML = `<div class="task-list">${state.tasks.map(renderTaskItemHTML).join("") || `<div class="empty-state"><h3>No tasks yet</h3><p>Add a task above or write <code>- [ ]</code> inside any note.</p></div>`}</div>`;
    }

    $$("[data-tk-toggle]", box).forEach((cb) =>
      cb.addEventListener("change", async () => {
        await api(`/api/tasks/${cb.dataset.tkToggle}`, { method: "PUT", body: JSON.stringify({ status: cb.checked ? "done" : "todo" }) });
        await refreshSidebarData();
        loadTasksView();
      })
    );
    $$("[data-tk-cycle]", box).forEach((btn) =>
      btn.addEventListener("click", async () => {
        const t = state.tasks.find((x) => String(x.id) === btn.dataset.tkCycle);
        if (!t) return;
        const next = t.status === "todo" ? "in_progress" : t.status === "in_progress" ? "done" : "todo";
        await api(`/api/tasks/${t.id}`, { method: "PUT", body: JSON.stringify({ status: next }) });
        await refreshSidebarData();
        loadTasksView();
      })
    );
    $$("[data-tk-del]", box).forEach((btn) =>
      btn.addEventListener("click", async () => {
        await api(`/api/tasks/${btn.dataset.tkDel}`, { method: "DELETE" });
        toast("Task deleted", "info");
        await refreshSidebarData();
        loadTasksView();
      })
    );
    $$("[data-open-note]", box).forEach((a) =>
      a.addEventListener("click", (e) => {
        e.preventDefault();
        openNote(Number(a.dataset.openNote));
      })
    );
  }

  // ------------------------------------------------------------------------
  // Flashcards View (SM-2 Spaced Repetition)
  // ------------------------------------------------------------------------
  async function loadFlashcardsView() {
    const [decksRes, cardsRes] = await Promise.all([
      api("/api/flashcards/decks"),
      api(`/api/flashcards${state.selectedDeck ? `?deck=${encodeURIComponent(state.selectedDeck)}` : ""}`),
    ]);
    state.decks = decksRes.items || [];
    state.flashcards = cardsRes.items || [];
    const today = todayISO();
    const dueCards = state.flashcards.filter((c) => c.due_date <= today);

    const el = $("#view-flashcards");
    el.innerHTML = `
      <div class="page-wrap">
        <div class="page-header">
          <div>
            <h1>Flashcards & Spaced Repetition</h1>
            <p class="page-subtitle">Powered by the SM-2 algorithm stored in SQLite.</p>
          </div>
          <div class="page-actions">
            ${dueCards.length ? `<button class="btn btn-primary" id="startStudyBtn">Study Due (${dueCards.length})</button>` : ""}
            <button class="btn" id="newCardBtn">+ New Card</button>
          </div>
        </div>

        <div class="decks-grid">
          <div class="deck-card${state.selectedDeck === "" ? " active" : ""}" data-deck="">
            <h3>All Decks</h3>
            <div class="deck-stats">
              <span><strong>${state.decks.reduce((s, d) => s + (d.due_count || 0), 0)}</strong> due</span>
              <span>${state.decks.reduce((s, d) => s + (d.total || 0), 0)} total</span>
            </div>
          </div>
          ${state.decks
            .map(
              (d) => `
            <div class="deck-card${state.selectedDeck === d.deck ? " active" : ""}" data-deck="${esc(d.deck)}">
              <h3>${esc(d.deck)}</h3>
              <div class="deck-stats">
                <span style="color:${d.due_count ? "var(--accent-text)" : "var(--green)"}"><strong>${d.due_count || 0}</strong> due</span>
                <span>${d.mastered_count || 0} mastered</span>
                <span>${d.total} total</span>
              </div>
            </div>`
            )
            .join("")}
        </div>

        <div id="studyStageContainer"></div>

        <div class="card">
          <div class="card-header">
            <h3 class="card-title">${state.selectedDeck ? esc(state.selectedDeck) : "All"} Cards (${state.flashcards.length})</h3>
          </div>
          <div class="task-list">
            ${state.flashcards
              .map(
                (c) => `
              <div class="task-item">
                <div class="task-body">
                  <div class="task-title">${esc(c.front)}</div>
                  <div style="font-size:12.5px;color:var(--text-secondary);margin-top:3px">${esc(c.back)}</div>
                  <div class="task-meta">
                    <span class="badge">${esc(c.deck)}</span>
                    <span>Due: ${esc(c.due_date)}</span>
                    <span>Interval: ${c.interval_days}d · EF ${Number(c.ease_factor).toFixed(2)}</span>
                    ${c.note_title ? `<a href="#" data-open-note="${c.note_id}">↗ ${esc(c.note_title)}</a>` : ""}
                  </div>
                </div>
                <div style="display:flex;gap:2px">
                  <button class="icon-btn xs" data-edit-card="${c.id}" title="Edit">✎</button>
                  <button class="icon-btn xs danger" data-del-card="${c.id}" title="Delete">×</button>
                </div>
              </div>`
              )
              .join("") || `<div class="empty-state"><h3>No flashcards yet</h3><p>Create flashcards to retain concepts with spaced repetition.</p></div>`}
          </div>
        </div>
      </div>`;

    $$("[data-deck]", el).forEach((d) =>
      d.addEventListener("click", () => {
        state.selectedDeck = d.dataset.deck;
        state.studyQueue = [];
        loadFlashcardsView();
      })
    );
    $("#newCardBtn").addEventListener("click", () => openFlashcardModal());
    $("#startStudyBtn")?.addEventListener("click", () => {
      state.studyQueue = [...dueCards];
      state.studyRevealed = false;
      renderStudyStage();
    });
    $$("[data-edit-card]", el).forEach((b) =>
      b.addEventListener("click", () => {
        const card = state.flashcards.find((x) => String(x.id) === b.dataset.editCard);
        if (card) openFlashcardModal(card);
      })
    );
    $$("[data-del-card]", el).forEach((b) =>
      b.addEventListener("click", async () => {
        await api(`/api/flashcards/${b.dataset.delCard}`, { method: "DELETE" });
        toast("Card deleted", "info");
        await refreshSidebarData();
        loadFlashcardsView();
      })
    );
    $$("[data-open-note]", el).forEach((a) =>
      a.addEventListener("click", (e) => {
        e.preventDefault();
        openNote(Number(a.dataset.openNote));
      })
    );
    if (state.studyQueue.length) renderStudyStage();
  }

  function renderStudyStage() {
    const box = $("#studyStageContainer");
    if (!box) return;
    if (!state.studyQueue.length) {
      box.innerHTML = "";
      return;
    }
    const card = state.studyQueue[0];
    box.innerHTML = `
      <div class="study-stage">
        <div style="display:flex;justify-content:space-between;align-items:center;font-size:12.5px;color:var(--text-muted)">
          <span>Deck: <strong>${esc(card.deck)}</strong></span>
          <span>${state.studyQueue.length} remaining</span>
          <button class="btn btn-ghost btn-sm" id="exitStudyBtn">Close</button>
        </div>
        <div class="flashcard-box" id="flipCardBox">
          <div class="flashcard-label">${state.studyRevealed ? "Answer" : "Question (click to reveal)"}</div>
          <div class="flashcard-text">${esc(card.front)}</div>
          ${state.studyRevealed ? `<div class="flashcard-back">${esc(card.back)}</div>` : ""}
        </div>
        ${
          state.studyRevealed
            ? `<div class="review-buttons">
                <button class="review-btn again" data-rate="1">Again<small>1d</small></button>
                <button class="review-btn hard" data-rate="2">Hard<small>×1.2</small></button>
                <button class="review-btn good" data-rate="3">Good<small>SM-2</small></button>
                <button class="review-btn easy" data-rate="4">Easy<small>×1.3</small></button>
              </div>`
            : `<button class="btn btn-primary" id="revealAnswerBtn">Show Answer</button>`
        }
      </div>`;

    $("#exitStudyBtn").addEventListener("click", () => { state.studyQueue = []; renderStudyStage(); });
    $("#flipCardBox").addEventListener("click", () => { state.studyRevealed = !state.studyRevealed; renderStudyStage(); });
    $("#revealAnswerBtn")?.addEventListener("click", () => { state.studyRevealed = true; renderStudyStage(); });
    $$("[data-rate]", box).forEach((btn) =>
      btn.addEventListener("click", async () => {
        const rating = Number(btn.dataset.rate);
        await api(`/api/flashcards/${card.id}/review`, { method: "POST", body: JSON.stringify({ rating }) });
        state.studyQueue.shift();
        state.studyRevealed = false;
        await refreshSidebarData();
        if (!state.studyQueue.length) {
          toast("Review session complete! 🎉", "success");
          loadFlashcardsView();
        } else {
          renderStudyStage();
        }
      })
    );
  }

  // ------------------------------------------------------------------------
  // Reading Inbox / Bookmarks View
  // ------------------------------------------------------------------------
  async function loadBookmarksView() {
    const bf = state.bookmarksFilter;
    const qs = new URLSearchParams();
    if (bf.status) qs.set("status", bf.status);
    if (bf.q) qs.set("q", bf.q);
    const data = await api(`/api/bookmarks?${qs.toString()}`);
    state.bookmarks = data.items || [];

    const el = $("#view-bookmarks");
    el.innerHTML = `
      <div class="page-wrap">
        <div class="page-header">
          <div>
            <h1>Reading Inbox</h1>
            <p class="page-subtitle">Save web clips, articles, and highlights — convert any item into a Literature Note in one click.</p>
          </div>
          <div class="page-actions">
            <button class="btn btn-primary" id="newBookmarkBtn">+ Save Bookmark</button>
          </div>
        </div>

        <div class="toolbar">
          <div class="segmented">
            ${[
              ["", "All"],
              ["inbox", "Inbox"],
              ["reading", "Reading"],
              ["read", "Read"],
              ["favorite", "Favorites"],
            ]
              .map(([k, lbl]) => `<button data-bm-status="${k}" class="${bf.status === k ? "active" : ""}">${lbl}</button>`)
              .join("")}
          </div>
          <div class="search-box">
            <svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2"><circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/></svg>
            <input class="input" id="bmSearchInput" value="${esc(bf.q)}" placeholder="Filter bookmarks…" />
          </div>
        </div>

        <div class="bookmarks-grid">
          ${state.bookmarks
            .map(
              (b) => `
            <article class="bookmark-card">
              <div style="display:flex;justify-content:space-between;gap:8px;align-items:flex-start">
                <a href="${esc(safeExternalUrl(b.url))}" target="_blank" rel="noopener noreferrer" style="font-weight:700;font-size:14.5px;color:var(--text)">${esc(b.title)}</a>
                <button class="icon-btn xs ${b.is_favorite ? "active" : ""}" data-bm-fav="${b.id}" title="Favorite">★</button>
              </div>
              <div class="bookmark-url">${esc(b.url)}</div>
              ${b.excerpt ? `<div class="bookmark-excerpt">${esc(b.excerpt)}</div>` : ""}
              ${b.comment ? `<div style="font-size:12.5px;color:var(--text-secondary)">${esc(b.comment)}</div>` : ""}
              <div style="display:flex;gap:5px;flex-wrap:wrap;margin-top:auto;align-items:center">
                <span class="badge ${esc(b.status)}">${esc(b.status)}</span>
                ${b.author ? `<span style="font-size:11.5px;color:var(--text-muted)">${esc(b.author)}</span>` : ""}
              </div>
              <div style="display:flex;gap:6px;flex-wrap:wrap;border-top:1px solid var(--border);padding-top:9px">
                ${
                  b.note_id
                    ? `<button class="btn btn-sm" data-open-note="${b.note_id}">Open Note</button>`
                    : `<button class="btn btn-primary btn-sm" data-bm-note="${b.id}">→ Literature Note</button>`
                }
                <select class="meta-select" data-bm-state="${b.id}">
                  <option value="inbox" ${b.status === "inbox" ? "selected" : ""}>Inbox</option>
                  <option value="reading" ${b.status === "reading" ? "selected" : ""}>Reading</option>
                  <option value="read" ${b.status === "read" ? "selected" : ""}>Read</option>
                </select>
                <button class="icon-btn xs" data-bm-edit="${b.id}" title="Edit">✎</button>
                <button class="icon-btn xs danger" data-bm-del="${b.id}" title="Delete">×</button>
              </div>
            </article>`
            )
            .join("") || `<div class="empty-state" style="grid-column:1/-1"><h3>No bookmarks</h3><p>Save articles, papers, or docs to read and distill later.</p></div>`}
        </div>
      </div>`;

    $("#newBookmarkBtn").addEventListener("click", () => openBookmarkModal());
    $$("[data-bm-status]", el).forEach((b) => b.addEventListener("click", () => { state.bookmarksFilter.status = b.dataset.bmStatus; loadBookmarksView(); }));
    $("#bmSearchInput").addEventListener("input", debounce((e) => { state.bookmarksFilter.q = e.target.value; loadBookmarksView(); }, 220));
    $$("[data-bm-fav]", el).forEach((b) =>
      b.addEventListener("click", async () => {
        const bm = state.bookmarks.find((x) => String(x.id) === b.dataset.bmFav);
        if (!bm) return;
        await api(`/api/bookmarks/${bm.id}`, { method: "PUT", body: JSON.stringify({ is_favorite: !bm.is_favorite }) });
        loadBookmarksView();
      })
    );
    $$("[data-bm-state]", el).forEach((s) =>
      s.addEventListener("change", async () => {
        await api(`/api/bookmarks/${s.dataset.bmState}`, { method: "PUT", body: JSON.stringify({ status: s.value }) });
        await refreshSidebarData();
        loadBookmarksView();
      })
    );
    $$("[data-bm-note]", el).forEach((b) =>
      b.addEventListener("click", async () => {
        const note = await api(`/api/bookmarks/${b.dataset.bmNote}/to-note`, { method: "POST" });
        toast("Converted to Literature Note!", "success");
        await refreshSidebarData();
        openNote(note.id);
      })
    );
    $$("[data-open-note]", el).forEach((b) => b.addEventListener("click", () => openNote(Number(b.dataset.openNote))));
    $$("[data-bm-edit]", el).forEach((b) =>
      b.addEventListener("click", () => {
        const bm = state.bookmarks.find((x) => String(x.id) === b.dataset.bmEdit);
        if (bm) openBookmarkModal(bm);
      })
    );
    $$("[data-bm-del]", el).forEach((b) =>
      b.addEventListener("click", async () => {
        await api(`/api/bookmarks/${b.dataset.bmDel}`, { method: "DELETE" });
        toast("Bookmark deleted", "info");
        await refreshSidebarData();
        loadBookmarksView();
      })
    );
  }

  // ------------------------------------------------------------------------
  // Templates View
  // ------------------------------------------------------------------------
  async function loadTemplatesView() {
    const data = await api("/api/templates");
    state.templates = data.items || [];
    const el = $("#view-templates");
    el.innerHTML = `
      <div class="page-wrap">
        <div class="page-header">
          <div>
            <h1>Note Templates</h1>
            <p class="page-subtitle">Use <code>{{title}}</code> and <code>{{date}}</code> placeholders to create structured notes in one click.</p>
          </div>
          <button class="btn btn-primary" id="newTemplateBtn">+ New Template</button>
        </div>
        <div class="notes-grid">
          ${state.templates
            .map(
              (t) => `
            <article class="card" style="display:flex;flex-direction:column;gap:8px">
              <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:8px">
                <h3 style="margin:0;font-size:15px">${esc(t.name)}</h3>
                <span class="badge ${esc(t.note_type)}">${esc(t.note_type)}</span>
              </div>
              <p style="margin:0;font-size:12.5px;color:var(--text-secondary)">${esc(t.description || "Custom template")}</p>
              <div style="display:flex;gap:6px;margin-top:auto;padding-top:8px">
                <button class="btn btn-primary btn-sm" data-use-tpl="${t.id}">Use Template</button>
                <button class="btn btn-sm" data-edit-tpl="${t.id}">Edit</button>
                ${!t.is_builtin ? `<button class="icon-btn xs danger" data-del-tpl="${t.id}" title="Delete">×</button>` : ""}
              </div>
            </article>`
            )
            .join("")}
        </div>
      </div>`;

    $("#newTemplateBtn").addEventListener("click", () => openTemplateModal());
    $$("[data-use-tpl]", el).forEach((b) =>
      b.addEventListener("click", () => {
        const tpl = state.templates.find((x) => String(x.id) === b.dataset.useTpl);
        if (!tpl) return;
        const today = todayISO();
        const title = `${tpl.name} — ${today}`;
        const content = tpl.content.replaceAll("{{date}}", today).replaceAll("{{title}}", title);
        createAndOpenNote({ title, content, note_type: tpl.note_type });
      })
    );
    $$("[data-edit-tpl]", el).forEach((b) =>
      b.addEventListener("click", () => {
        const tpl = state.templates.find((x) => String(x.id) === b.dataset.editTpl);
        if (tpl) openTemplateModal(tpl);
      })
    );
    $$("[data-del-tpl]", el).forEach((b) =>
      b.addEventListener("click", async () => {
        await api(`/api/templates/${b.dataset.delTpl}`, { method: "DELETE" });
        toast("Template deleted", "info");
        loadTemplatesView();
      })
    );
  }

  // ------------------------------------------------------------------------
  // Settings & SQLite Maintenance View
  // ------------------------------------------------------------------------
  async function loadSettingsView() {
    const [settings, info] = await Promise.all([api("/api/settings"), api("/api/db/info")]);
    state.settings = { ...state.settings, ...settings };
    const sizeKB = (info.size_bytes / 1024).toFixed(1);

    const el = $("#view-settings");
    el.innerHTML = `
      <div class="page-wrap">
        <div class="page-header">
          <div>
            <h1>Settings & Database</h1>
            <p class="page-subtitle">Manage preferences, backups, imports, and SQLite maintenance.</p>
          </div>
        </div>

        <div class="settings-grid">
          <div class="card">
            <div class="card-header"><h3 class="card-title">Preferences</h3></div>
            <div class="field">
              <label>Vault Name</label>
              <input class="input" id="setVaultName" value="${esc(state.settings.vault_name || "")}" />
            </div>
            <div class="field">
              <label>Theme</label>
              <select class="select" id="setTheme">
                <option value="light" ${state.settings.theme === "light" ? "selected" : ""}>Light</option>
                <option value="dark" ${state.settings.theme === "dark" ? "selected" : ""}>Dark</option>
              </select>
            </div>
            <div class="field">
              <label>Default Editor Mode</label>
              <select class="select" id="setEdMode">
                <option value="split" ${state.settings.editor_mode === "split" ? "selected" : ""}>Split (Write + Preview)</option>
                <option value="write" ${state.settings.editor_mode === "write" ? "selected" : ""}>Write only</option>
                <option value="preview" ${state.settings.editor_mode === "preview" ? "selected" : ""}>Read / Preview</option>
              </select>
            </div>
            <div class="field">
              <label>Editor Font Size (px)</label>
              <input class="input" type="number" min="12" max="22" id="setFontSize" value="${esc(state.settings.font_size || "15")}" />
            </div>
            <div class="field">
              <label><input type="checkbox" id="setAutoSnap" ${state.settings.auto_snapshot !== "false" ? "checked" : ""} /> Automatically save note history snapshots</label>
            </div>
            <button class="btn btn-primary" id="saveSettingsBtn">Save Preferences</button>
          </div>

          <div class="card">
            <div class="card-header"><h3 class="card-title">Export, Backup & Import</h3></div>
            <div style="display:flex;flex-direction:column;gap:9px">
              <a class="btn" href="/api/export/markdown.zip" download>⬇ Export All Notes as Markdown (.zip)</a>
              <a class="btn" href="/api/export/json" download>⬇ Export Full Backup (.json)</a>
              <button class="btn" id="setImportMdBtn">⬆ Import Markdown (.md) Files</button>
              <button class="btn" id="setImportJsonBtn">⬆ Restore / Merge JSON Backup</button>
              <button class="btn" id="setRebuildBtn">↻ Rebuild FTS5 Search & VACUUM DB</button>
              <button class="btn" id="setSeedBtn">✦ Load Sample Starter Notes</button>
            </div>
          </div>

          <div class="card">
            <div class="card-header"><h3 class="card-title">SQLite Database Status</h3></div>
            <div class="stat-kv"><span>SQLite Version</span><strong>${esc(info.sqlite_version)}</strong></div>
            <div class="stat-kv"><span>Database Size</span><strong>${sizeKB} KB</strong></div>
            <div class="stat-kv" style="gap:10px"><span>File Path</span><small style="word-break:break-all;text-align:right;color:var(--text-muted)">${esc(info.db_path)}</small></div>
            <div style="margin-top:12px">
              ${Object.entries(info.tables || {})
                .map(([k, v]) => `<div class="stat-kv"><span>${esc(k)}</span><strong>${v}</strong></div>`)
                .join("")}
            </div>
          </div>
        </div>
      </div>`;

    $("#saveSettingsBtn").addEventListener("click", async () => {
      const patch = {
        vault_name: $("#setVaultName").value.trim() || "Synapse PKM",
        theme: $("#setTheme").value,
        editor_mode: $("#setEdMode").value,
        font_size: $("#setFontSize").value,
        auto_snapshot: $("#setAutoSnap").checked ? "true" : "false",
      };
      state.settings = await api("/api/settings", { method: "PUT", body: JSON.stringify(patch) });
      applySettings();
      toast("Preferences saved!", "success");
    });
    $("#setImportMdBtn").addEventListener("click", triggerMarkdownImport);
    $("#setImportJsonBtn").addEventListener("click", triggerJsonImport);
    $("#setRebuildBtn").addEventListener("click", async () => {
      const res = await api("/api/db/rebuild", { method: "POST" });
      toast(`Rebuilt FTS5 index (${res.indexed_notes} notes) & vacuumed DB`, "success");
      loadSettingsView();
    });
    $("#setSeedBtn").addEventListener("click", async () => {
      const res = await api("/api/seed", { method: "POST", body: JSON.stringify({ force: true }) });
      toast(`Added ${res.notes_created} starter notes!`, "success");
      await refreshSidebarData();
      loadSettingsView();
    });
  }

  // ------------------------------------------------------------------------
  // Import File Pickers
  // ------------------------------------------------------------------------
  function triggerMarkdownImport() {
    const inp = document.createElement("input");
    inp.type = "file";
    inp.accept = ".md,.markdown,.txt";
    inp.multiple = true;
    inp.onchange = async () => {
      const files = [];
      for (const f of inp.files) {
        files.push({ name: f.name, content: await f.text() });
      }
      if (!files.length) return;
      const res = await api("/api/import/markdown", { method: "POST", body: JSON.stringify({ files }) });
      toast(`Imported ${res.imported} Markdown note(s)!`, "success");
      await refreshSidebarData();
      if (state.view === "notes") loadNotesView();
    };
    inp.click();
  }

  function triggerJsonImport() {
    const inp = document.createElement("input");
    inp.type = "file";
    inp.accept = ".json";
    inp.onchange = async () => {
      const file = inp.files[0];
      if (!file) return;
      try {
        const parsed = JSON.parse(await file.text());
        const stats = await api("/api/import/json", { method: "POST", body: JSON.stringify(parsed) });
        toast(`Restored ${stats.notes} notes, ${stats.tasks} tasks, ${stats.flashcards} cards`, "success");
        await refreshSidebarData();
        loadSettingsView();
      } catch (err) {
        toast("Import failed: " + err.message, "error");
      }
    };
    inp.click();
  }

  // ------------------------------------------------------------------------
  // Modals & Command Palette (Ctrl+K)
  // ------------------------------------------------------------------------
  function openModal(html, opts = {}) {
    const overlay = $("#modalOverlay");
    const content = $("#modalContent");
    content.className = `modal-card${opts.wide ? " wide" : ""}`;
    content.innerHTML = html;
    overlay.classList.remove("hidden");
    content.querySelector("[data-close-modal]")?.addEventListener("click", closeModal);
  }

  function closeModal() {
    $("#modalOverlay").classList.add("hidden");
    $("#modalContent").innerHTML = "";
  }

  function confirmDialog(title, message) {
    return new Promise((resolve) => {
      openModal(`
        <div class="modal-header"><h3>${esc(title)}</h3><button class="icon-btn xs" data-close-modal>×</button></div>
        <div class="modal-body"><p style="margin:0;color:var(--text-secondary)">${esc(message)}</p></div>
        <div class="modal-footer">
          <button class="btn" id="cfmCancel">Cancel</button>
          <button class="btn btn-danger" id="cfmOk">Confirm</button>
        </div>`);
      $("#cfmCancel").addEventListener("click", () => { closeModal(); resolve(false); });
      $("#cfmOk").addEventListener("click", () => { closeModal(); resolve(true); });
    });
  }

  function openFolderModal(existing = null) {
    const palette = ["#6366f1", "#10b981", "#f59e0b", "#ec4899", "#0ea5e9", "#8b5cf6", "#ef4444", "#64748b"];
    openModal(`
      <div class="modal-header"><h3>${existing ? "Edit Folder" : "New Folder"}</h3><button class="icon-btn xs" data-close-modal>×</button></div>
      <form id="folderForm">
        <div class="modal-body">
          <div class="field"><label>Folder Name</label><input class="input" id="fName" value="${esc(existing?.name || "")}" required autofocus /></div>
          <div class="field">
            <label>Color</label>
            <div style="display:flex;gap:8px;flex-wrap:wrap">
              ${palette.map((c) => `<label style="cursor:pointer;display:flex;align-items:center;gap:3px"><input type="radio" name="fColor" value="${c}" ${(existing?.color || "#6366f1") === c ? "checked" : ""} /><span style="width:18px;height:18px;border-radius:50%;background:${c};display:inline-block"></span></label>`).join("")}
            </div>
          </div>
        </div>
        <div class="modal-footer">
          <button type="button" class="btn" data-close-modal>Cancel</button>
          <button type="submit" class="btn btn-primary">${existing ? "Save" : "Create Folder"}</button>
        </div>
      </form>`);
    $("#folderForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const name = $("#fName").value.trim();
      const color = $('input[name="fColor"]:checked')?.value || "#6366f1";
      if (existing) await api(`/api/folders/${existing.id}`, { method: "PUT", body: JSON.stringify({ name, color }) });
      else await api("/api/folders", { method: "POST", body: JSON.stringify({ name, color }) });
      closeModal();
      toast(existing ? "Folder updated" : "Folder created", "success");
      await refreshSidebarData();
    });
  }

  function openTaskModal(existing = null, defaultNoteId = null) {
    openModal(`
      <div class="modal-header"><h3>${existing ? "Edit Task" : "New Task"}</h3><button class="icon-btn xs" data-close-modal>×</button></div>
      <form id="taskForm">
        <div class="modal-body">
          <div class="field"><label>Task</label><input class="input" id="tTitle" value="${esc(existing?.title || "")}" required autofocus /></div>
          <div style="display:grid;grid-template-columns:1fr 1fr;gap:12px">
            <div class="field"><label>Priority</label><select class="select" id="tPri"><option value="low">Low</option><option value="medium" selected>Medium</option><option value="high">High</option></select></div>
            <div class="field"><label>Due Date</label><input class="input" type="date" id="tDue" value="${esc(existing?.due_date || "")}" /></div>
          </div>
        </div>
        <div class="modal-footer">
          <button type="button" class="btn" data-close-modal>Cancel</button>
          <button type="submit" class="btn btn-primary">Save Task</button>
        </div>
      </form>`);
    $("#taskForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      await api("/api/tasks", {
        method: "POST",
        body: JSON.stringify({ title: $("#tTitle").value.trim(), priority: $("#tPri").value, due_date: $("#tDue").value || null, note_id: defaultNoteId }),
      });
      closeModal();
      toast("Task added!", "success");
      await refreshSidebarData();
      if (state.view === "tasks") loadTasksView();
    });
  }

  function openFlashcardModal(existing = null, defaultNoteId = null) {
    openModal(`
      <div class="modal-header"><h3>${existing ? "Edit Flashcard" : "New Flashcard"}</h3><button class="icon-btn xs" data-close-modal>×</button></div>
      <form id="fcForm">
        <div class="modal-body">
          <div class="field"><label>Deck</label><input class="input" id="fcDeck" value="${esc(existing?.deck || state.selectedDeck || "General")}" /></div>
          <div class="field"><label>Front (Question)</label><textarea class="textarea" id="fcFront" rows="3" required>${esc(existing?.front || "")}</textarea></div>
          <div class="field"><label>Back (Answer)</label><textarea class="textarea" id="fcBack" rows="3" required>${esc(existing?.back || "")}</textarea></div>
        </div>
        <div class="modal-footer">
          <button type="button" class="btn" data-close-modal>Cancel</button>
          <button type="submit" class="btn btn-primary">${existing ? "Save Changes" : "Create Card"}</button>
        </div>
      </form>`);
    $("#fcForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const body = { deck: $("#fcDeck").value.trim() || "General", front: $("#fcFront").value.trim(), back: $("#fcBack").value.trim(), note_id: existing ? existing.note_id : defaultNoteId };
      if (existing) await api(`/api/flashcards/${existing.id}`, { method: "PUT", body: JSON.stringify(body) });
      else await api("/api/flashcards", { method: "POST", body: JSON.stringify(body) });
      closeModal();
      toast(existing ? "Card updated" : "Flashcard created!", "success");
      await refreshSidebarData();
      if (state.view === "flashcards") loadFlashcardsView();
    });
  }

  function openBookmarkModal(existing = null) {
    openModal(`
      <div class="modal-header"><h3>${existing ? "Edit Bookmark" : "Save Bookmark"}</h3><button class="icon-btn xs" data-close-modal>×</button></div>
      <form id="bmForm">
        <div class="modal-body">
          <div class="field"><label>Title</label><input class="input" id="bmTitle" value="${esc(existing?.title || "")}" required /></div>
          <div class="field"><label>URL</label><input class="input" id="bmUrl" type="url" value="${esc(existing?.url || "")}" placeholder="https://…" required /></div>
          <div style="display:grid;grid-template-columns:1fr 1fr;gap:12px">
            <div class="field"><label>Author / Site</label><input class="input" id="bmAuthor" value="${esc(existing?.author || "")}" /></div>
            <div class="field"><label>Status</label><select class="select" id="bmStatus"><option value="inbox">Inbox</option><option value="reading">Reading</option><option value="read">Read</option></select></div>
          </div>
          <div class="field"><label>Highlight / Excerpt</label><textarea class="textarea" id="bmExcerpt" rows="2">${esc(existing?.excerpt || "")}</textarea></div>
          <div class="field"><label>Tags (comma-separated)</label><input class="input" id="bmTags" value="${esc(existing?.tags || "")}" placeholder="research, pkm, article" /></div>
        </div>
        <div class="modal-footer">
          <button type="button" class="btn" data-close-modal>Cancel</button>
          <button type="submit" class="btn btn-primary">Save</button>
        </div>
      </form>`);
    if (existing) $("#bmStatus").value = existing.status;
    $("#bmForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const body = {
        title: $("#bmTitle").value.trim(),
        url: $("#bmUrl").value.trim(),
        author: $("#bmAuthor").value.trim(),
        status: $("#bmStatus").value,
        excerpt: $("#bmExcerpt").value.trim(),
        tags: $("#bmTags").value.trim(),
      };
      if (existing) await api(`/api/bookmarks/${existing.id}`, { method: "PUT", body: JSON.stringify(body) });
      else await api("/api/bookmarks", { method: "POST", body: JSON.stringify(body) });
      closeModal();
      toast(existing ? "Bookmark updated" : "Bookmark saved!", "success");
      await refreshSidebarData();
      if (state.view === "bookmarks") loadBookmarksView();
    });
  }

  function openTemplateModal(existing = null) {
    openModal(`
      <div class="modal-header"><h3>${existing ? "Edit Template" : "New Template"}</h3><button class="icon-btn xs" data-close-modal>×</button></div>
      <form id="tplForm">
        <div class="modal-body">
          <div style="display:grid;grid-template-columns:1.5fr 1fr;gap:12px">
            <div class="field"><label>Name</label><input class="input" id="tplName" value="${esc(existing?.name || "")}" required /></div>
            <div class="field"><label>Note Type</label><select class="select" id="tplType">${["note", "evergreen", "fleeting", "literature", "journal", "meeting", "project"].map((t) => `<option value="${t}" ${existing?.note_type === t ? "selected" : ""}>${t}</option>`).join("")}</select></div>
          </div>
          <div class="field"><label>Description</label><input class="input" id="tplDesc" value="${esc(existing?.description || "")}" /></div>
          <div class="field"><label>Markdown Content ({{title}}, {{date}})</label><textarea class="textarea" id="tplContent" rows="9" style="font-family:var(--font-mono)">${esc(existing?.content || "# {{title}}\n\n")}</textarea></div>
        </div>
        <div class="modal-footer">
          <button type="button" class="btn" data-close-modal>Cancel</button>
          <button type="submit" class="btn btn-primary">Save Template</button>
        </div>
      </form>`, { wide: true });
    $("#tplForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const body = { name: $("#tplName").value.trim(), note_type: $("#tplType").value, description: $("#tplDesc").value.trim(), content: $("#tplContent").value };
      if (existing) await api(`/api/templates/${existing.id}`, { method: "PUT", body: JSON.stringify(body) });
      else await api("/api/templates", { method: "POST", body: JSON.stringify(body) });
      closeModal();
      toast("Template saved!", "success");
      loadTemplatesView();
    });
  }

  async function openVersionHistoryModal(noteId) {
    const res = await api(`/api/notes/${noteId}/versions`);
    const items = res.items || [];
    openModal(`
      <div class="modal-header"><h3>Version History</h3><button class="icon-btn xs" data-close-modal>×</button></div>
      <div class="modal-body">
        <div style="display:flex;justify-content:flex-end;margin-bottom:10px">
          <button class="btn btn-primary btn-sm" id="takeSnapNowBtn">+ Save Snapshot Now</button>
        </div>
        ${
          items.length
            ? `<div class="task-list">
                ${items
                  .map(
                    (v) => `
                  <div class="task-item">
                    <div class="task-body">
                      <div class="task-title">${esc(v.title)}</div>
                      <div class="task-meta"><span class="badge">${esc(v.reason)}</span><span>${v.word_count} words</span><span>${formatDate(v.created_at)}</span></div>
                    </div>
                    <button class="btn btn-sm" data-restore-ver="${v.id}">Restore</button>
                  </div>`
                  )
                  .join("")}
              </div>`
            : `<div class="empty-state" style="padding:28px 10px"><h3>No snapshots yet</h3><p>Snapshots are saved automatically as you edit, or click above to save one now.</p></div>`
        }
      </div>`, { wide: true });
    $("#takeSnapNowBtn").addEventListener("click", async () => {
      await flushSave();
      await api(`/api/notes/${noteId}/versions`, { method: "POST" });
      toast("Snapshot saved!", "success");
      openVersionHistoryModal(noteId);
    });
    $$("[data-restore-ver]").forEach((btn) =>
      btn.addEventListener("click", async () => {
        const ok = await confirmDialog("Restore Snapshot?", "Your current content will be saved as a backup snapshot first.");
        if (!ok) return;
        const note = await api(`/api/notes/${noteId}/versions/${btn.dataset.restoreVer}/restore`, { method: "POST" });
        state.activeNote = note;
        closeModal();
        renderEditorView();
        toast("Version restored!", "success");
      })
    );
  }

  function openNoteActionsModal(note) {
    openModal(`
      <div class="modal-header"><h3>Note Actions</h3><button class="icon-btn xs" data-close-modal>×</button></div>
      <div class="modal-body" style="display:flex;flex-direction:column;gap:8px">
        <button class="btn" id="actSaveSnap">Save History Snapshot (Ctrl+S)</button>
        <button class="btn" id="actDuplicate">Duplicate Note</button>
        <button class="btn" id="actArchive">${note.is_archived ? "Unarchive Note" : "Archive Note"}</button>
        <a class="btn" href="/api/notes/${note.id}/export.md" download>Export as Markdown (.md)</a>
        <button class="btn" id="actPrint">Print / Save PDF</button>
        <button class="btn btn-danger" id="actTrash">${note.is_trashed ? "Delete Permanently" : "Move to Trash"}</button>
      </div>`);
    $("#actSaveSnap").addEventListener("click", async () => {
      await flushSave();
      await api(`/api/notes/${note.id}/versions`, { method: "POST" });
      closeModal();
      toast("Snapshot saved!", "success");
    });
    $("#actDuplicate").addEventListener("click", async () => {
      closeModal();
      await createAndOpenNote({ title: `${note.title} (Copy)`, content: note.content, folder_id: note.folder_id, note_type: note.note_type, tags: note.tags });
      toast("Note duplicated", "success");
    });
    $("#actArchive").addEventListener("click", async () => {
      await api(`/api/notes/${note.id}`, { method: "PUT", body: JSON.stringify({ is_archived: !note.is_archived }) });
      closeModal();
      toast(note.is_archived ? "Restored from Archive" : "Moved to Archive", "info");
      await refreshSidebarData();
      openNote(note.id);
    });
    $("#actPrint").addEventListener("click", () => { closeModal(); setTimeout(() => window.print(), 120); });
    $("#actTrash").addEventListener("click", async () => {
      await api(`/api/notes/${note.id}${note.is_trashed ? "?permanent=true" : ""}`, { method: "DELETE" });
      state.activeNote = null;
      closeModal();
      await refreshSidebarData();
      switchView("notes");
      toast(note.is_trashed ? "Permanently deleted" : "Moved to Trash", "info");
    });
  }

  function openQuickCaptureModal() {
    openModal(`
      <div class="modal-header"><h3>Quick Capture</h3><button class="icon-btn xs" data-close-modal>×</button></div>
      <form id="qcForm">
        <div class="modal-body">
          <div class="field"><label>Title</label><input class="input" id="qcTitle" placeholder="Fleeting thought…" autofocus /></div>
          <div class="field"><label>Content</label><textarea class="textarea" id="qcBody" rows="4" placeholder="Capture the idea fast… Use [[links]] or #tags."></textarea></div>
          <div class="field">
            <label>Folder</label>
            <select class="select" id="qcFolder">
              <option value="">Inbox</option>
              ${state.folders.map((f) => `<option value="${f.id}">${esc(f.name)}</option>`).join("")}
            </select>
          </div>
        </div>
        <div class="modal-footer">
          <button type="button" class="btn" data-close-modal>Cancel</button>
          <button type="submit" class="btn btn-primary">Capture & Save</button>
        </div>
      </form>`);
    $("#qcForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const title = $("#qcTitle").value.trim() || `Idea ${todayISO()}`;
      const body = $("#qcBody").value.trim();
      const created = await api("/api/notes", {
        method: "POST",
        body: JSON.stringify({
          title,
          content: `# ${title}\n\n${body}\n\n#fleeting\n`,
          folder_id: $("#qcFolder").value || null,
          note_type: "fleeting",
          status: "seedling",
        }),
      });
      closeModal();
      toast("Captured to vault!", "success");
      await refreshSidebarData();
      openNote(created.id);
    });
  }

  function openCommandPalette() {
    const actions = [
      { label: "New Note", hint: "Ctrl+N", run: () => createAndOpenNote() },
      { label: "Today's Daily Note", hint: "Alt+D", run: openTodayNote },
      { label: "Quick Capture", hint: "Ctrl+Shift+N", run: openQuickCaptureModal },
      { label: "Open Knowledge Graph", hint: "View", run: () => switchView("graph") },
      { label: "Open Tasks & Kanban", hint: "View", run: () => switchView("tasks") },
      { label: "Study Flashcards", hint: "SM-2", run: () => switchView("flashcards") },
      { label: "Open Reading Inbox", hint: "View", run: () => switchView("bookmarks") },
      { label: "Open Calendar", hint: "View", run: () => switchView("calendar") },
      { label: "Toggle Light / Dark Theme", hint: "Theme", run: toggleTheme },
      { label: "Settings & Backups", hint: "System", run: () => switchView("settings") },
    ];

    openModal(`
      <div class="palette-input-wrap">
        <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" style="color:var(--text-muted)"><circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/></svg>
        <input id="paletteInput" placeholder="Search notes, tasks, bookmarks, tags, or type a command…" autocomplete="off" />
        <kbd>Esc</kbd>
      </div>
      <div class="palette-results" id="paletteResults"></div>`);

    let currentItems = [];
    let selected = 0;

    const renderItems = (groups) => {
      const box = $("#paletteResults");
      if (!box) return;
      currentItems = [];
      let html = "";
      for (const g of groups) {
        if (!g.items.length) continue;
        html += `<div class="palette-group-label">${esc(g.label)}</div>`;
        for (const it of g.items) {
          const idx = currentItems.length;
          currentItems.push(it);
          html += `<div class="palette-item${idx === selected ? " selected" : ""}" data-pi="${idx}"><div class="palette-item-main"><span>${esc(it.label)}</span></div><small style="color:var(--text-muted)">${esc(it.hint || "")}</small></div>`;
        }
      }
      box.innerHTML = html || `<div style="padding:18px;text-align:center;color:var(--text-muted);font-size:13px">No results</div>`;
      $$("[data-pi]", box).forEach((el) =>
        el.addEventListener("click", () => {
          const it = currentItems[Number(el.dataset.pi)];
          closeModal();
          if (it) it.run();
        })
      );
    };

    const showDefault = () => {
      selected = 0;
      renderItems([
        { label: "Actions", items: actions },
        {
          label: "Notes",
          items: state.allNoteTitles.slice(0, 8).map((n) => ({ label: n.title, hint: n.note_type, run: () => openNote(n.id) })),
        },
      ]);
    };
    showDefault();

    const inp = $("#paletteInput");
    inp.focus();

    const doSearch = debounce(async () => {
      const q = inp.value.trim();
      if (!q) return showDefault();
      const res = await api(`/api/search?q=${encodeURIComponent(q)}&limit=10`);
      selected = 0;
      renderItems([
        { label: "Quick Create", items: [{ label: `Create note "${q}"`, hint: "New Note", run: () => createAndOpenNote({ title: q }) }] },
        { label: "Notes", items: (res.notes || []).map((n) => ({ label: n.title, hint: n.folder_name || n.note_type, run: () => openNote(n.id) })) },
        { label: "Tasks", items: (res.tasks || []).map((t) => ({ label: t.title, hint: t.status, run: () => switchView("tasks") })) },
        { label: "Bookmarks", items: (res.bookmarks || []).map((b) => ({ label: b.title, hint: b.status, run: () => switchView("bookmarks") })) },
        { label: "Tags", items: (res.tags || []).map((t) => ({ label: `#${t.name}`, hint: `${t.note_count} notes`, run: () => { state.notesFilter = { ...state.notesFilter, q: "", folder_id: "", tag: t.name, status: "", favorite: false, archived: false, trashed: false }; switchView("notes"); } })) },
        { label: "Commands", items: actions.filter((a) => a.label.toLowerCase().includes(q.toLowerCase())) },
      ]);
    }, 140);

    inp.addEventListener("input", doSearch);
    inp.addEventListener("keydown", (e) => {
      if (!currentItems.length) return;
      if (e.key === "ArrowDown") {
        e.preventDefault();
        selected = (selected + 1) % currentItems.length;
        $$("#paletteResults .palette-item").forEach((el, i) => el.classList.toggle("selected", i === selected));
      } else if (e.key === "ArrowUp") {
        e.preventDefault();
        selected = (selected - 1 + currentItems.length) % currentItems.length;
        $$("#paletteResults .palette-item").forEach((el, i) => el.classList.toggle("selected", i === selected));
      } else if (e.key === "Enter") {
        e.preventDefault();
        const it = currentItems[selected];
        closeModal();
        if (it) it.run();
      }
    });
  }

  function openShortcutsModal() {
    openModal(`
      <div class="modal-header"><h3>Keyboard Shortcuts</h3><button class="icon-btn xs" data-close-modal>×</button></div>
      <div class="modal-body">
        ${[
          ["Ctrl + K", "Open Command Palette & global search"],
          ["Ctrl + N", "Create new note"],
          ["Ctrl + Shift + N", "Quick Capture modal"],
          ["Alt + D", "Open Today's Daily Note"],
          ["Ctrl + S", "Save note & create history snapshot"],
          ["Ctrl + B / Ctrl + I", "Bold / Italic inside editor"],
          ["Ctrl + \\", "Toggle sidebar"],
          ["[[ / # / /", "Wikilink, tag, and slash-command autocomplete"],
          ["Esc", "Close active modal or popup"],
        ]
          .map(([k, d]) => `<div class="stat-kv"><span>${esc(d)}</span><kbd>${esc(k)}</kbd></div>`)
          .join("")}
      </div>`);
  }

  // ------------------------------------------------------------------------
  // Bootstrap & Global Listeners
  // ------------------------------------------------------------------------
  async function init() {
    // Nav clicks
    $$(".nav-item[data-view]").forEach((btn) =>
      btn.addEventListener("click", () => {
        if (btn.dataset.view === "notes") {
          state.notesFilter = { ...state.notesFilter, q: "", folder_id: "", tag: "", status: "", favorite: false, archived: false, trashed: false };
        }
        switchView(btn.dataset.view);
        closeMobileSidebar();
      })
    );
    $$(".nav-item[data-filter]").forEach((btn) =>
      btn.addEventListener("click", () => {
        const flt = btn.dataset.filter;
        state.notesFilter = {
          ...state.notesFilter,
          q: "",
          folder_id: "",
          tag: "",
          note_type: "",
          status: flt === "evergreen" ? "evergreen" : "",
          favorite: flt === "favorite",
          archived: flt === "archived",
          trashed: flt === "trashed",
        };
        switchView("notes");
        closeMobileSidebar();
      })
    );

    $("#brandHomeBtn").addEventListener("click", () => switchView("dashboard"));
    $("#newNoteBtn").addEventListener("click", () => createAndOpenNote());
    $("#quickCaptureBtn").addEventListener("click", openQuickCaptureModal);
    $("#dailyNoteBtn").addEventListener("click", () => { openTodayNote(); closeMobileSidebar(); });
    $("#addFolderBtn").addEventListener("click", () => openFolderModal());
    $("#commandPaletteBtn").addEventListener("click", openCommandPalette);
    $("#themeToggleBtn").addEventListener("click", toggleTheme);
    $("#shortcutsBtn").addEventListener("click", openShortcutsModal);
    $("#randomNoteBtn").addEventListener("click", async () => {
      const dash = await api("/api/dashboard");
      if (dash.random_note) openNote(dash.random_note.id);
      else toast("Create a few notes first!", "info");
    });

    $("#toggleSidebarBtn").addEventListener("click", () => {
      if (window.innerWidth <= 780) $("#app").classList.toggle("sidebar-mobile-open");
      else $("#app").classList.toggle("sidebar-collapsed");
    });
    $("#closeSidebarBtn").addEventListener("click", closeMobileSidebar);
    $("#sidebarBackdrop").addEventListener("click", closeMobileSidebar);

    $("#toggleInspectorBtn").addEventListener("click", async () => {
      const insp = $("#edInspector");
      if (!insp) return;
      if (window.innerWidth <= 1060) {
        insp.classList.toggle("mobile-open");
        return;
      }
      state.inspectorOpen = !state.inspectorOpen;
      insp.classList.toggle("hidden", !state.inspectorOpen);
      state.settings.show_right_panel = state.inspectorOpen ? "true" : "false";
      await api("/api/settings", { method: "PUT", body: JSON.stringify({ show_right_panel: state.settings.show_right_panel }) });
    });

    $("#modalOverlay").addEventListener("click", (e) => {
      if (e.target === $("#modalOverlay")) closeModal();
    });

    // Global keyboard shortcuts
    window.addEventListener("keydown", async (e) => {
      const mod = e.ctrlKey || e.metaKey;
      const inInput = ["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName);
      if (e.key === "Escape") {
        if (!$("#modalOverlay").classList.contains("hidden")) closeModal();
        hideAutocomplete();
        return;
      }
      if (mod && e.key.toLowerCase() === "k") {
        e.preventDefault();
        openCommandPalette();
      } else if (mod && e.shiftKey && e.key.toLowerCase() === "n") {
        e.preventDefault();
        openQuickCaptureModal();
      } else if (mod && e.key.toLowerCase() === "n") {
        e.preventDefault();
        createAndOpenNote();
      } else if (mod && e.key === "\\") {
        e.preventDefault();
        $("#app").classList.toggle("sidebar-collapsed");
      } else if (e.altKey && e.key.toLowerCase() === "d") {
        e.preventDefault();
        openTodayNote();
      } else if (mod && e.key.toLowerCase() === "s") {
        e.preventDefault();
        if (state.view === "editor" && state.activeNote) {
          await flushSave();
          await api(`/api/notes/${state.activeNote.id}/versions`, { method: "POST" });
          toast("Saved & snapshot recorded", "success");
        }
      } else if (!mod && !e.altKey && e.key === "?" && !inInput) {
        openShortcutsModal();
      }
    });

    // Load settings & initial vault state
    try {
      state.settings = { ...state.settings, ...(await api("/api/settings")) };
    } catch (_) {}
    applySettings();
    await refreshSidebarData();
    await switchView("dashboard");
  }

  init();
})();
