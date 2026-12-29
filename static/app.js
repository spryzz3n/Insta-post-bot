(() => {
  "use strict";

  const state = {
    authEnabled: false,
    authenticated: false,
    status: null,
    posts: [],
    allPosts: [],
    statusFilter: "all",
    typeFilter: "all",
    activeTab: "queue",
    selectedFile: null,
    previewUrl: null,
    calYear: new Date().getFullYear(),
    calMonth: new Date().getMonth(),
    selectedCalDay: null,
    pollTimer: null,
  };

  const IMAGE_EXTS = [".jpg", ".jpeg", ".png", ".webp"];
  const VIDEO_EXTS = [".mp4", ".mov"];

  const $ = (id) => document.getElementById(id);

  function escapeHtml(value) {
    return String(value ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function showToast(message, type = "info") {
    const container = $("toast-container");
    const el = document.createElement("div");
    el.className = `toast ${type}`;
    el.textContent = message;
    container.appendChild(el);
    setTimeout(() => el.remove(), 4200);
  }

  async function apiFetch(url, options = {}) {
    const opts = { credentials: "same-origin", ...options };
    if (opts.body && !(opts.body instanceof FormData) && typeof opts.body === "object") {
      opts.headers = { "Content-Type": "application/json", ...(opts.headers || {}) };
      opts.body = JSON.stringify(opts.body);
    }
    const res = await fetch(url, opts);
    if (res.status === 401 && !url.includes("/api/auth/login")) {
      showLogin();
      throw new Error("Authentication required");
    }
    let data = {};
    try {
      data = await res.json();
    } catch {
      data = {};
    }
    if (!res.ok) {
      throw new Error(data.detail || data.error || `Request failed (${res.status})`);
    }
    return data;
  }

  function getTz() {
    return (state.status && state.status.timezone) || "UTC";
  }

  function formatDateTime(isoUtc) {
    if (!isoUtc) return "—";
    try {
      const dt = new Date(isoUtc);
      return new Intl.DateTimeFormat(undefined, {
        timeZone: getTz(),
        dateStyle: "medium",
        timeStyle: "short",
      }).format(dt);
    } catch {
      return isoUtc;
    }
  }

  function toDatetimeLocalValue(isoUtc) {
    const dt = isoUtc ? new Date(isoUtc) : new Date(Date.now() + 60 * 60 * 1000);
    const tz = getTz();
    try {
      const parts = new Intl.DateTimeFormat("en-CA", {
        timeZone: tz,
        year: "numeric",
        month: "2-digit",
        day: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
        hour12: false,
      }).formatToParts(dt);
      const map = Object.fromEntries(parts.map((p) => [p.type, p.value]));
      const hour = map.hour === "24" ? "00" : map.hour;
      return `${map.year}-${map.month}-${map.day}T${hour}:${map.minute}`;
    } catch {
      const pad = (n) => String(n).padStart(2, "0");
      return `${dt.getFullYear()}-${pad(dt.getMonth() + 1)}-${pad(dt.getDate())}T${pad(dt.getHours())}:${pad(dt.getMinutes())}`;
    }
  }

  function dateKeyInTz(isoUtc) {
    try {
      const parts = new Intl.DateTimeFormat("en-CA", {
        timeZone: getTz(),
        year: "numeric",
        month: "2-digit",
        day: "2-digit",
      }).formatToParts(new Date(isoUtc));
      const map = Object.fromEntries(parts.map((p) => [p.type, p.value]));
      return `${map.year}-${map.month}-${map.day}`;
    } catch {
      return isoUtc.slice(0, 10);
    }
  }

  function todayKeyInTz() {
    return dateKeyInTz(new Date().toISOString());
  }

  function formatBytes(bytes) {
    if (!bytes) return "0 B";
    const units = ["B", "KB", "MB", "GB"];
    let val = bytes;
    let idx = 0;
    while (val >= 1024 && idx < units.length - 1) {
      val /= 1024;
      idx += 1;
    }
    return `${val.toFixed(idx === 0 ? 0 : 1)} ${units[idx]}`;
  }

  function countHashtags(text) {
    const matches = (text || "").match(/#[^\s#]+/g);
    return matches ? matches.length : 0;
  }

  function updateCounter(text, targetEl, includeHashtags = true) {
    const len = (text || "").length;
    if (includeHashtags) {
      const tags = countHashtags(text);
      targetEl.textContent = `${len} / 2200 · ${tags} / 30 #`;
    } else {
      targetEl.textContent = `${len} / 2200`;
    }
  }

  function detectFileType(file) {
    const name = (file.name || "").toLowerCase();
    if (IMAGE_EXTS.some((ext) => name.endsWith(ext)) || file.type.startsWith("image/")) {
      return "photo";
    }
    if (VIDEO_EXTS.some((ext) => name.endsWith(ext)) || file.type.startsWith("video/")) {
      return "reel";
    }
    return null;
  }

  // ------------------------------------------------------------------
  // Auth / Views
  // ------------------------------------------------------------------
  function showLogin() {
    if (state.pollTimer) {
      clearInterval(state.pollTimer);
      state.pollTimer = null;
    }
    $("app-view").classList.add("hidden");
    $("login-view").classList.remove("hidden");
    $("login-error").classList.add("hidden");
  }

  function showApp() {
    $("login-view").classList.add("hidden");
    $("app-view").classList.remove("hidden");
    if (state.authEnabled) {
      $("logout-btn").classList.remove("hidden");
    } else {
      $("logout-btn").classList.add("hidden");
    }
    if (!state.pollTimer) {
      state.pollTimer = setInterval(() => {
        if (!document.hidden) {
          refreshAll({ silent: true });
        }
      }, 10000);
    }
  }

  async function init() {
    bindEvents();
    try {
      const auth = await fetch("/api/auth/me", { credentials: "same-origin" }).then((r) => r.json());
      state.authEnabled = !!auth.auth_enabled;
      state.authenticated = !!auth.authenticated;
      if (state.authEnabled && !state.authenticated) {
        showLogin();
        return;
      }
      showApp();
      await refreshAll();
      $("post-schedule").value = toDatetimeLocalValue();
      state.selectedCalDay = todayKeyInTz();
      renderCalendar();
    } catch (err) {
      showToast(`Startup error: ${err.message}`, "error");
    }
  }

  async function refreshAll({ silent = false } = {}) {
    try {
      const [statusData, filteredData, allData] = await Promise.all([
        apiFetch("/api/status"),
        apiFetch(
          `/api/posts?status=${encodeURIComponent(state.statusFilter)}&media_type=${encodeURIComponent(state.typeFilter)}`
        ),
        apiFetch("/api/posts?status=all&media_type=all&limit=500"),
      ]);
      state.status = statusData;
      state.posts = filteredData.posts || [];
      state.allPosts = allData.posts || [];
      renderStatus();
      renderPosts();
      renderCalendar();
      renderConfigDetails();
    } catch (err) {
      if (!silent) {
        showToast(err.message, "error");
      }
    }
  }

  // ------------------------------------------------------------------
  // Renderers
  // ------------------------------------------------------------------
  function renderStatus() {
    const s = state.status;
    if (!s) return;

    $("tz-badge").textContent = `Timezone: ${s.timezone}`;
    $("schedule-tz-label").textContent = s.timezone;
    $("edit-tz-label").textContent = s.timezone;
    $("media-limits-hint").textContent = `Photo ≤ ${s.max_image_mb} MB · Reel ≤ ${s.max_video_mb} MB`;

    $("stat-scheduled").textContent = s.stats.scheduled || 0;
    $("stat-publishing").textContent = s.stats.publishing || 0;
    $("stat-published").textContent = s.stats.published || 0;
    $("stat-failed").textContent = s.stats.failed || 0;

    $("mode-badge").classList.toggle("hidden", !s.dry_run);

    const schedBadge = $("scheduler-badge");
    const toggleBtn = $("toggle-scheduler-btn");
    if (s.scheduler_paused) {
      schedBadge.textContent = "Scheduler Paused";
      schedBadge.className = "badge badge-paused";
      toggleBtn.textContent = "Resume";
    } else if (s.scheduler_running) {
      schedBadge.textContent = "Scheduler Active";
      schedBadge.className = "badge badge-ok";
      toggleBtn.textContent = "Pause";
    } else {
      schedBadge.textContent = "Scheduler Stopped";
      schedBadge.className = "badge badge-failed";
      toggleBtn.textContent = "Pause";
    }

    const banner = $("warnings-banner");
    if (s.warnings && s.warnings.length) {
      banner.innerHTML = `<ul>${s.warnings.map((w) => `<li>${escapeHtml(w)}</li>`).join("")}</ul>`;
      banner.classList.remove("hidden");
    } else {
      banner.classList.add("hidden");
    }
  }

  function renderPostCardHtml(post) {
    const isReel = post.media_type === "reel";
    const statusClass = `badge-${escapeHtml(post.status)}`;
    let thumbHtml = "";
    if (post.cover_url && post.media_exists) {
      thumbHtml = `<img src="${escapeHtml(post.cover_url)}" alt="Reel cover" loading="lazy" />`;
    } else if (post.media_exists && post.media_url) {
      if (isReel) {
        thumbHtml = `<video src="${escapeHtml(post.media_url)}" muted playsinline preload="metadata"></video>`;
      } else {
        thumbHtml = `<img src="${escapeHtml(post.media_url)}" alt="Scheduled photo" loading="lazy" />`;
      }
    } else {
      thumbHtml = `<div class="post-thumb-fallback">${isReel ? "REEL" : "PHOTO"}<br/>Media removed</div>`;
    }

    const actions = [];
    if (post.status === "scheduled" || post.status === "failed" || post.status === "cancelled") {
      actions.push(`<button type="button" class="btn btn-primary btn-sm" data-action="publish" data-id="${escapeHtml(post.id)}">Publish Now</button>`);
      actions.push(`<button type="button" class="btn btn-secondary btn-sm" data-action="edit" data-id="${escapeHtml(post.id)}">Edit</button>`);
    }
    if (post.status === "failed" || post.status === "cancelled") {
      actions.push(`<button type="button" class="btn btn-secondary btn-sm" data-action="retry" data-id="${escapeHtml(post.id)}">Retry</button>`);
    }
    if (post.status === "scheduled") {
      actions.push(`<button type="button" class="btn btn-ghost btn-sm" data-action="cancel" data-id="${escapeHtml(post.id)}">Cancel</button>`);
    }
    actions.push(`<button type="button" class="btn btn-ghost btn-sm" data-action="logs" data-id="${escapeHtml(post.id)}">Logs</button>`);
    if (post.status !== "publishing") {
      actions.push(`<button type="button" class="btn btn-danger btn-sm" data-action="delete" data-id="${escapeHtml(post.id)}">Delete</button>`);
    }

    const timeLabel = post.status === "published" && post.published_at
      ? `Published: ${formatDateTime(post.published_at)}`
      : `Scheduled: ${formatDateTime(post.scheduled_at)}`;

    const permalinkHtml = post.ig_permalink
      ? `<a class="btn-link small" href="${escapeHtml(post.ig_permalink)}" target="_blank" rel="noopener noreferrer">View on Instagram &nearr;</a>`
      : "";

    const retryNote = post.status === "scheduled" && post.next_retry_at
      ? `<span>Next retry: ${escapeHtml(formatDateTime(post.next_retry_at))}</span>`
      : "";

    const errorHtml = post.last_error
      ? `<div class="post-error">${escapeHtml(post.last_error)}</div>`
      : "";

    return `
      <article class="post-card">
        <div class="post-thumb">
          ${thumbHtml}
          <span class="post-thumb-type">${isReel ? "REEL" : "PHOTO"}</span>
        </div>
        <div class="post-body">
          <div class="post-top">
            <div class="post-badges">
              <span class="badge ${statusClass}">${escapeHtml(post.status)}</span>
              ${isReel ? `<span class="badge badge-reel">${post.share_to_feed ? "Feed + Reels" : "Reels Tab"}</span>` : ""}
              ${post.attempts > 0 ? `<span class="muted small">Attempts: ${post.attempts}</span>` : ""}
            </div>
            ${permalinkHtml}
          </div>
          <div class="post-caption">${post.caption ? escapeHtml(post.caption) : '<span class="muted">No caption</span>'}</div>
          <div class="post-meta">
            <span>${escapeHtml(timeLabel)}</span>
            <span>${escapeHtml(formatBytes(post.file_size))}</span>
            ${retryNote}
          </div>
          ${errorHtml}
          <div class="post-actions">${actions.join("")}</div>
        </div>
      </article>
    `;
  }

  function renderPosts() {
    const list = $("posts-list");
    if (!state.posts.length) {
      list.innerHTML = `<div class="empty-state">No posts match this filter yet. Upload a Reel or Photo to get started!</div>`;
      return;
    }
    list.innerHTML = state.posts.map(renderPostCardHtml).join("");
  }

  function renderCalendar() {
    const grid = $("calendar-grid");
    const year = state.calYear;
    const month = state.calMonth;
    const firstDay = new Date(Date.UTC(year, month, 1));
    const monthLabel = new Intl.DateTimeFormat(undefined, { month: "long", year: "numeric", timeZone: "UTC" }).format(firstDay);
    $("calendar-title").textContent = monthLabel;

    const startWeekday = firstDay.getUTCDay();
    const daysInMonth = new Date(Date.UTC(year, month + 1, 0)).getUTCDate();
    const daysInPrev = new Date(Date.UTC(year, month, 0)).getUTCDate();

    const byDay = {};
    for (const post of state.allPosts) {
      const refIso = post.status === "published" && post.published_at ? post.published_at : post.scheduled_at;
      const key = dateKeyInTz(refIso);
      if (!byDay[key]) byDay[key] = [];
      byDay[key].push(post);
    }

    const todayKey = todayKeyInTz();
    if (!state.selectedCalDay) state.selectedCalDay = todayKey;

    const pad = (n) => String(n).padStart(2, "0");
    const cells = [];
    const totalCells = Math.ceil((startWeekday + daysInMonth) / 7) * 7;

    for (let i = 0; i < totalCells; i++) {
      let cellYear = year;
      let cellMonth = month;
      let dayNum = i - startWeekday + 1;
      let other = false;

      if (dayNum < 1) {
        other = true;
        cellMonth = month - 1;
        if (cellMonth < 0) {
          cellMonth = 11;
          cellYear -= 1;
        }
        dayNum = daysInPrev + dayNum;
      } else if (dayNum > daysInMonth) {
        other = true;
        cellMonth = month + 1;
        if (cellMonth > 11) {
          cellMonth = 0;
          cellYear += 1;
        }
        dayNum = dayNum - daysInMonth;
      }

      const key = `${cellYear}-${pad(cellMonth + 1)}-${pad(dayNum)}`;
      const dayPosts = byDay[key] || [];
      const chips = dayPosts
        .slice(0, 3)
        .map((p) => {
          const label = p.media_type === "reel" ? "Reel" : "Photo";
          return `<div class="cal-chip ${escapeHtml(p.status)}">${label}</div>`;
        })
        .join("");
      const more = dayPosts.length > 3 ? `<div class="muted" style="font-size:0.65rem">+${dayPosts.length - 3} more</div>` : "";

      cells.push(`
        <button type="button" class="cal-cell ${other ? "other-month" : ""} ${key === todayKey ? "today" : ""} ${key === state.selectedCalDay ? "selected" : ""}" data-day="${key}">
          <span class="cal-num">${dayNum}</span>
          <div class="cal-dots">${chips}${more}</div>
        </button>
      `);
    }
    grid.innerHTML = cells.join("");

    const selected = state.selectedCalDay;
    $("calendar-day-title").textContent = `Posts on ${selected}`;
    const dayPosts = byDay[selected] || [];
    $("calendar-day-posts").innerHTML = dayPosts.length
      ? dayPosts.map(renderPostCardHtml).join("")
      : `<div class="empty-state">No posts scheduled or published on ${escapeHtml(selected)}.</div>`;
  }

  function renderConfigDetails() {
    const s = state.status;
    if (!s) return;
    const dl = $("config-details");
    const rows = [
      ["Mode", s.dry_run ? "Dry Run (simulated)" : "Live Instagram Publishing"],
      ["API Endpoint", `https://${s.ig_api_host}/${s.ig_api_version}`],
      ["IG User ID", s.ig_configured ? s.ig_user_id_masked : "Not configured"],
      ["Public Base URL", s.public_base_url ? `${s.public_base_url} (${s.public_url_valid_https ? "HTTPS ok" : "needs HTTPS!"})` : "Not set"],
      ["Dashboard Auth", s.auth_enabled ? "Enabled (Password protected)" : "Disabled"],
      ["Email Notifications", s.email_notifications_configured ? "Enabled" : s.email_notifications_enabled ? "Incomplete SMTP settings" : "Disabled"],
      ["Timezone", s.timezone],
      ["Check Interval", `${s.scheduler_interval_seconds} seconds`],
      ["Max Retries", `${s.max_retries}`],
      ["Keep Media Files", s.keep_media_after_publish ? "Yes" : "No (auto-delete after publish)"],
      ["Storage Used", formatBytes(s.storage_bytes)],
      ["Last Scheduler Tick", s.last_tick_at ? formatDateTime(s.last_tick_at) : "—"],
    ];
    dl.innerHTML = rows.map(([k, v]) => `<dt>${escapeHtml(k)}</dt><dd>${escapeHtml(v)}</dd>`).join("");
  }

  // ------------------------------------------------------------------
  // File Selection & Upload
  // ------------------------------------------------------------------
  function clearSelectedFile() {
    state.selectedFile = null;
    if (state.previewUrl) {
      URL.revokeObjectURL(state.previewUrl);
      state.previewUrl = null;
    }
    $("post-file").value = "";
    $("reel-cover").value = "";
    $("thumb-offset").value = "";
    $("preview-image").classList.add("hidden");
    $("preview-video").classList.add("hidden");
    $("preview-video").removeAttribute("src");
    $("preview-wrap").classList.add("hidden");
    $("dropzone-placeholder").classList.remove("hidden");
    $("reel-options").classList.add("hidden");
  }

  function handleSelectedFile(file) {
    if (!file) return;
    const type = detectFileType(file);
    if (!type) {
      showToast("Unsupported file. Choose a Photo (.jpg/.png/.webp) or Reel (.mp4/.mov).", "error");
      return;
    }
    clearSelectedFile();
    state.selectedFile = file;
    state.previewUrl = URL.createObjectURL(file);

    $("dropzone-placeholder").classList.add("hidden");
    $("preview-wrap").classList.remove("hidden");
    $("preview-filename").textContent = `${file.name} (${formatBytes(file.size)})`;

    const pill = $("preview-type-pill");
    if (type === "reel") {
      pill.textContent = "REEL";
      pill.className = "badge badge-reel";
      const vid = $("preview-video");
      vid.src = state.previewUrl;
      vid.classList.remove("hidden");
      $("reel-options").classList.remove("hidden");
    } else {
      pill.textContent = "PHOTO";
      pill.className = "badge badge-info";
      const img = $("preview-image");
      img.src = state.previewUrl;
      img.classList.remove("hidden");
      $("reel-options").classList.add("hidden");
    }
  }

  async function submitNewPost(publishNow) {
    if (!state.selectedFile) {
      showToast("Please select a Photo or Reel first.", "error");
      return;
    }
    const scheduleVal = $("post-schedule").value;
    if (!publishNow && !scheduleVal) {
      showToast("Please choose a schedule date and time.", "error");
      return;
    }

    const fd = new FormData();
    fd.append("file", state.selectedFile);
    fd.append("caption", $("post-caption").value);
    fd.append("scheduled_at", publishNow ? "" : scheduleVal);
    fd.append("publish_now", publishNow ? "true" : "false");
    fd.append("share_to_feed", $("share-to-feed").checked ? "true" : "false");
    const offset = $("thumb-offset").value.trim();
    if (offset) fd.append("thumb_offset_ms", offset);
    const coverInput = $("reel-cover");
    if (coverInput.files && coverInput.files[0]) {
      fd.append("cover", coverInput.files[0]);
    }

    const schedBtn = $("schedule-btn");
    const pubBtn = $("publish-now-btn");
    schedBtn.disabled = true;
    pubBtn.disabled = true;
    try {
      const res = await apiFetch("/api/posts", { method: "POST", body: fd });
      const created = res.post;
      if (publishNow) {
        if (created.status === "published") {
          showToast("Post published successfully!", "success");
        } else if (created.status === "failed") {
          showToast(`Publish failed: ${created.last_error || "Check logs"}`, "error");
        } else {
          showToast(`Post queued (status: ${created.status}).`, "info");
        }
      } else {
        showToast(`Scheduled for ${formatDateTime(created.scheduled_at)}.`, "success");
      }
      clearSelectedFile();
      $("post-caption").value = "";
      updateCounter("", $("caption-counter"));
      $("post-schedule").value = toDatetimeLocalValue();
      await refreshAll();
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      schedBtn.disabled = false;
      pubBtn.disabled = false;
    }
  }

  // ------------------------------------------------------------------
  // Post Actions & Modals
  // ------------------------------------------------------------------
  async function handlePostAction(action, id) {
    const post = state.allPosts.find((p) => p.id === id);
    try {
      if (action === "publish") {
        if (!confirm("Publish this post right now?")) return;
        const res = await apiFetch(`/api/posts/${id}/publish-now`, { method: "POST" });
        if (res.post.status === "published") {
          showToast("Published successfully!", "success");
        } else if (res.post.status === "failed") {
          showToast(`Failed: ${res.post.last_error || "See logs"}`, "error");
        } else {
          showToast(`Status: ${res.post.status}`, "info");
        }
        await refreshAll();
      } else if (action === "retry") {
        await apiFetch(`/api/posts/${id}/retry`, { method: "POST" });
        showToast("Post queued for retry.", "success");
        await refreshAll();
      } else if (action === "cancel") {
        await apiFetch(`/api/posts/${id}/cancel`, { method: "POST" });
        showToast("Post cancelled.", "info");
        await refreshAll();
      } else if (action === "delete") {
        if (!confirm("Delete this post and its uploaded media file?")) return;
        await apiFetch(`/api/posts/${id}`, { method: "DELETE" });
        showToast("Post deleted.", "success");
        await refreshAll();
      } else if (action === "edit" && post) {
        openEditModal(post);
      } else if (action === "logs") {
        await openLogsModal(id);
      }
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  function openEditModal(post) {
    $("edit-post-id").value = post.id;
    $("edit-caption").value = post.caption || "";
    updateCounter(post.caption || "", $("edit-caption-counter"), false);
    $("edit-schedule").value = toDatetimeLocalValue(post.scheduled_at);
    const isReel = post.media_type === "reel";
    $("edit-reel-fields").classList.toggle("hidden", !isReel);
    if (isReel) {
      $("edit-share-to-feed").checked = !!post.share_to_feed;
      $("edit-thumb-offset").value = post.thumb_offset_ms != null ? String(post.thumb_offset_ms) : "";
    }
    $("edit-modal").classList.remove("hidden");
  }

  async function openLogsModal(postId) {
    const data = await apiFetch(`/api/posts/${postId}`);
    const p = data.post;
    const meta = [
      `Type: ${p.media_type.toUpperCase()}`,
      `Status: ${p.status}`,
      p.ig_container_id ? `Container: ${p.ig_container_id}` : null,
      p.ig_media_id ? `Media ID: ${p.ig_media_id}` : null,
    ].filter(Boolean);
    $("logs-meta").textContent = meta.join("  ·  ");

    const logs = data.logs || [];
    $("logs-list").innerHTML = logs.length
      ? logs
          .map(
            (l) => `
        <div class="log-item ${escapeHtml(l.level)}">
          <div class="log-time">${escapeHtml(formatDateTime(l.created_at))} · ${escapeHtml(l.level.toUpperCase())}</div>
          <div>${escapeHtml(l.message)}</div>
        </div>`
          )
          .join("")
      : `<div class="empty-state">No log entries recorded yet.</div>`;
    $("logs-modal").classList.remove("hidden");
  }

  function closeModal(modalId) {
    $(modalId).classList.add("hidden");
  }

  // ------------------------------------------------------------------
  // Events
  // ------------------------------------------------------------------
  function bindEvents() {
    // Login
    $("login-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      $("login-error").classList.add("hidden");
      try {
        await apiFetch("/api/auth/login", {
          method: "POST",
          body: {
            username: $("login-username").value.trim(),
            password: $("login-password").value,
          },
        });
        state.authenticated = true;
        showApp();
        $("post-schedule").value = toDatetimeLocalValue();
        await refreshAll();
      } catch (err) {
        $("login-error").textContent = err.message;
        $("login-error").classList.remove("hidden");
      }
    });

    $("logout-btn").addEventListener("click", async () => {
      await fetch("/api/auth/logout", { method: "POST", credentials: "same-origin" });
      state.authenticated = false;
      showLogin();
    });

    // Navigation tabs
    document.querySelectorAll(".nav-tab").forEach((btn) => {
      btn.addEventListener("click", () => {
        const tab = btn.dataset.tab;
        state.activeTab = tab;
        document.querySelectorAll(".nav-tab").forEach((b) => b.classList.toggle("active", b === btn));
        document.querySelectorAll(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === `tab-${tab}`));
      });
    });

    // Topbar actions
    $("refresh-btn").addEventListener("click", () => refreshAll());
    $("toggle-scheduler-btn").addEventListener("click", async () => {
      if (!state.status) return;
      const nextPaused = !state.status.scheduler_paused;
      try {
        await apiFetch("/api/scheduler/toggle", { method: "POST", body: { paused: nextPaused } });
        showToast(nextPaused ? "Scheduler paused." : "Scheduler resumed.", "info");
        await refreshAll();
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    // Dropzone
    const dropzone = $("dropzone");
    const fileInput = $("post-file");
    dropzone.addEventListener("click", (e) => {
      if (e.target.closest("#clear-file-btn") || e.target.closest("video")) return;
      fileInput.click();
    });
    dropzone.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        fileInput.click();
      }
    });
    fileInput.addEventListener("change", () => {
      if (fileInput.files && fileInput.files[0]) handleSelectedFile(fileInput.files[0]);
    });
    dropzone.addEventListener("dragover", (e) => {
      e.preventDefault();
      dropzone.classList.add("dragover");
    });
    dropzone.addEventListener("dragleave", () => dropzone.classList.remove("dragover"));
    dropzone.addEventListener("drop", (e) => {
      e.preventDefault();
      dropzone.classList.remove("dragover");
      const file = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
      if (file) handleSelectedFile(file);
    });
    $("clear-file-btn").addEventListener("click", (e) => {
      e.stopPropagation();
      clearSelectedFile();
    });

    // Caption counters
    $("post-caption").addEventListener("input", (e) => updateCounter(e.target.value, $("caption-counter")));
    $("edit-caption").addEventListener("input", (e) => updateCounter(e.target.value, $("edit-caption-counter"), false));

    // Create post
    $("create-post-form").addEventListener("submit", (e) => {
      e.preventDefault();
      submitNewPost(false);
    });
    $("publish-now-btn").addEventListener("click", () => submitNewPost(true));

    // Filters
    $("status-filters").addEventListener("click", (e) => {
      const btn = e.target.closest(".pill");
      if (!btn) return;
      state.statusFilter = btn.dataset.status;
      document.querySelectorAll("#status-filters .pill").forEach((b) => b.classList.toggle("active", b === btn));
      refreshAll();
    });
    $("type-filter").addEventListener("change", (e) => {
      state.typeFilter = e.target.value;
      refreshAll();
    });

    // Delegated post card actions (works for both Queue and Calendar day view)
    document.body.addEventListener("click", (e) => {
      const actionBtn = e.target.closest("[data-action][data-id]");
      if (actionBtn) {
        handlePostAction(actionBtn.dataset.action, actionBtn.dataset.id);
        return;
      }
      const closeTarget = e.target.closest("[data-close]");
      if (closeTarget) {
        closeModal(closeTarget.dataset.close);
        return;
      }
      const calCell = e.target.closest(".cal-cell[data-day]");
      if (calCell) {
        state.selectedCalDay = calCell.dataset.day;
        renderCalendar();
      }
    });

    // Calendar navigation
    $("cal-prev-btn").addEventListener("click", () => {
      state.calMonth -= 1;
      if (state.calMonth < 0) {
        state.calMonth = 11;
        state.calYear -= 1;
      }
      renderCalendar();
    });
    $("cal-next-btn").addEventListener("click", () => {
      state.calMonth += 1;
      if (state.calMonth > 11) {
        state.calMonth = 0;
        state.calYear += 1;
      }
      renderCalendar();
    });
    $("cal-today-btn").addEventListener("click", () => {
      const now = new Date();
      state.calYear = now.getFullYear();
      state.calMonth = now.getMonth();
      state.selectedCalDay = todayKeyInTz();
      renderCalendar();
    });

    // Edit form submit
    $("edit-post-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const id = $("edit-post-id").value;
      const body = {
        caption: $("edit-caption").value,
        scheduled_at: $("edit-schedule").value,
      };
      if (!$("edit-reel-fields").classList.contains("hidden")) {
        body.share_to_feed = $("edit-share-to-feed").checked;
        const rawOffset = $("edit-thumb-offset").value.trim();
        if (rawOffset === "") {
          body.clear_thumb_offset = true;
        } else {
          body.thumb_offset_ms = parseInt(rawOffset, 10);
        }
      }
      try {
        await apiFetch(`/api/posts/${id}`, { method: "PATCH", body });
        closeModal("edit-modal");
        showToast("Post updated.", "success");
        await refreshAll();
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    // Settings actions
    $("test-ig-btn").addEventListener("click", async () => {
      const box = $("ig-test-result");
      box.innerHTML = `<span class="muted small">Testing Instagram API connection…</span>`;
      try {
        const res = await fetch("/api/settings/test-instagram", {
          method: "POST",
          credentials: "same-origin",
        });
        const data = await res.json();
        if (!res.ok || !data.ok) {
          box.innerHTML = `<div class="post-error">${escapeHtml(data.error || data.detail || "Connection failed")}</div>`;
          return;
        }
        const acct = data.account || {};
        const quota = data.quota;
        let quotaHtml = "";
        if (quota && quota.config) {
          const used = quota.quota_usage ?? 0;
          const total = quota.config.quota_total ?? "?";
          quotaHtml = `<div>Daily publishing quota: <strong>${escapeHtml(used)} / ${escapeHtml(total)}</strong></div>`;
        }
        box.innerHTML = `
          <div><strong>Connected${data.dry_run ? " (Dry Run)" : ""}</strong></div>
          <div>Account: <strong>@${escapeHtml(acct.username || "unknown")}</strong> ${acct.account_type ? `(${escapeHtml(acct.account_type)})` : ""}</div>
          ${quotaHtml}
        `;
      } catch (err) {
        box.innerHTML = `<div class="post-error">${escapeHtml(err.message)}</div>`;
      }
    });

    $("test-email-btn").addEventListener("click", async () => {
      const btn = $("test-email-btn");
      const box = $("email-test-result");
      btn.disabled = true;
      box.innerHTML = `<span class="muted small">Sending test email…</span>`;
      try {
        const res = await fetch("/api/settings/test-email", {
          method: "POST",
          credentials: "same-origin",
        });
        const data = await res.json();
        if (!res.ok || !data.ok) {
          box.innerHTML = `<div class="post-error">${escapeHtml(data.error || data.detail || "Test email failed")}</div>`;
          return;
        }
        box.innerHTML = `<div><strong>Test email sent</strong> to ${escapeHtml(data.recipients.join(", "))}</div>`;
      } catch (err) {
        box.innerHTML = `<div class="post-error">${escapeHtml(err.message)}</div>`;
      } finally {
        btn.disabled = false;
      }
    });

    $("cleanup-media-btn").addEventListener("click", async () => {
      try {
        const res = await apiFetch("/api/maintenance/cleanup-media", { method: "POST" });
        showToast(`Removed ${res.removed_files} orphan file(s).`, "success");
        await refreshAll();
      } catch (err) {
        showToast(err.message, "error");
      }
    });
  }

  document.addEventListener("DOMContentLoaded", init);
})();
