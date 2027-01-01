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
    // Re-open the popover so toasts sit above any open dialog.
    if (container.showPopover) {
      if (container.matches(":popover-open")) container.hidePopover();
      container.showPopover();
    }
    setTimeout(() => {
      el.remove();
      if (!container.childElementCount && container.hidePopover) container.hidePopover();
    }, type === "error" ? 7000 : 4200);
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

  // Like apiFetch for FormData, but reports upload progress (0-100).
  function uploadWithProgress(url, formData, onProgress) {
    return new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      xhr.open("POST", url);
      xhr.upload.addEventListener("progress", (e) => {
        if (e.lengthComputable) onProgress(Math.round((e.loaded / e.total) * 100));
      });
      xhr.addEventListener("error", () => reject(new Error("Upload failed. Check your connection and try again.")));
      xhr.addEventListener("load", () => {
        if (xhr.status === 401) {
          showLogin();
          reject(new Error("Authentication required"));
          return;
        }
        let data = {};
        try {
          data = JSON.parse(xhr.responseText);
        } catch {
          data = {};
        }
        if (xhr.status >= 200 && xhr.status < 300) {
          resolve(data);
        } else if (xhr.status === 413) {
          reject(new Error("The server or proxy rejected this file as too large."));
        } else {
          const detail = typeof data.detail === "string" ? data.detail : data.error;
          reject(new Error(detail || `Upload failed (${xhr.status})`));
        }
      });
      xhr.send(formData);
    });
  }

  function askConfirm({ title, body, action, danger = false }) {
    const dialog = $("confirm-modal");
    $("confirm-title").textContent = title;
    $("confirm-body").textContent = body;
    $("confirm-ok").textContent = action;
    $("confirm-ok").className = `btn ${danger ? "btn-danger" : "btn-primary"}`;
    dialog.returnValue = "";
    dialog.showModal();
    return new Promise((resolve) => {
      dialog.addEventListener("close", () => resolve(dialog.returnValue === "ok"), { once: true });
    });
  }

  function confirmPublish() {
    const dryRun = state.status && state.status.dry_run;
    return askConfirm({
      title: "Publish this post now?",
      body: dryRun ? "Dry run is on, so nothing will be sent to Instagram." : "It will go live on Instagram right away.",
      action: "Publish now",
    });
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

  function formatTime(isoUtc) {
    return new Intl.DateTimeFormat(undefined, { timeZone: getTz(), timeStyle: "short" }).format(new Date(isoUtc));
  }

  // "Today", "Tomorrow" or "Wednesday, 30 December" for a YYYY-MM-DD key.
  function dayLabel(key) {
    const keyAt = (offset) => dateKeyInTz(new Date(Date.now() + offset * 86400000).toISOString());
    if (key === keyAt(0)) return "Today";
    if (key === keyAt(1)) return "Tomorrow";
    if (key === keyAt(-1)) return "Yesterday";
    const opts = { weekday: "long", day: "numeric", month: "long", timeZone: "UTC" };
    if (key.slice(0, 4) !== keyAt(0).slice(0, 4)) opts.year = "numeric";
    return new Intl.DateTimeFormat(undefined, opts).format(new Date(`${key}T00:00:00Z`));
  }

  function postTime(post) {
    if (post.status === "published" && post.published_at) return post.published_at;
    if (post.status === "scheduled" && post.next_retry_at) return post.next_retry_at;
    return post.scheduled_at;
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
    targetEl.classList.toggle("over", countHashtags(text) > 30);
    if (includeHashtags || countHashtags(text) > 30) {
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
    document.querySelectorAll("dialog[open]").forEach((d) => d.close());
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

    $("schedule-tz-label").textContent = s.timezone;
    $("edit-tz-label").textContent = s.timezone;
    $("media-limits-hint").textContent = `Photos up to ${s.max_image_mb} MB, reels up to ${s.max_video_mb} MB`;

    let counts = s.stats;
    if (state.typeFilter !== "all") {
      const ofType = state.allPosts.filter((p) => p.media_type === state.typeFilter);
      counts = { total: ofType.length };
      for (const p of ofType) counts[p.status] = (counts[p.status] || 0) + 1;
    }
    for (const key of ["total", "scheduled", "publishing", "published", "failed", "cancelled"]) {
      $(`stat-${key}`).textContent = counts[key] || 0;
    }
    $("stat-failed").closest(".pill").classList.toggle("has-failed", (counts.failed || 0) > 0);

    $("mode-badge").classList.toggle("hidden", !s.dry_run);

    const schedBadge = $("scheduler-badge");
    const toggleBtn = $("toggle-scheduler-btn");
    toggleBtn.textContent = s.scheduler_paused ? "Resume" : "Pause";
    if (s.scheduler_paused) {
      schedBadge.textContent = "Scheduler paused";
      schedBadge.className = "status status-publishing";
    } else if (s.scheduler_running) {
      schedBadge.textContent = "Scheduler running";
      schedBadge.className = "status status-published";
    } else {
      schedBadge.textContent = "Scheduler stopped";
      schedBadge.className = "status status-failed";
    }

    const next = state.allPosts
      .filter((p) => p.status === "scheduled")
      .sort((a, b) => postTime(a).localeCompare(postTime(b)))[0];
    if (!next) {
      $("next-post").textContent = "Nothing scheduled";
    } else if (s.scheduler_paused) {
      $("next-post").textContent = "Paused. Scheduled posts won't go out until you resume.";
    } else if (new Date(postTime(next)) <= new Date()) {
      $("next-post").textContent = "Next post is due now";
    } else {
      const day = dayLabel(dateKeyInTz(postTime(next)));
      const dayText = ["Today", "Tomorrow"].includes(day) ? day.toLowerCase() : day;
      $("next-post").textContent = `Next post ${dayText} at ${formatTime(postTime(next))}`;
    }

    const banner = $("warnings-banner");
    if (s.warnings && s.warnings.length) {
      banner.innerHTML = `<ul>${s.warnings.map((w) => `<li>${escapeHtml(w)}</li>`).join("")}</ul>`;
      banner.classList.remove("hidden");
    } else {
      banner.classList.add("hidden");
    }
  }

  const STATUS_LABELS = {
    scheduled: "Scheduled",
    publishing: "Publishing",
    published: "Published",
    failed: "Failed",
    cancelled: "Cancelled",
  };

  const WEBSITE_SECTIONS = { learn: "Learn in a minute", weekly: "Weekly update" };

  function websiteLabel(post) {
    const section = WEBSITE_SECTIONS[post.website_section];
    const s = state.status;
    if (!section || !s || !s.website_configured) return null;
    if (post.status !== "published") return `Website: ${section}, once published`;
    if (!s.website_enabled) return "Website: updates are off";
    if (s.website_pending) return s.website_error ? "Website: update failed, will retry" : "Website: updating";
    return post.website_synced_at ? `Website: ${section}` : "Website: replaced by newer posts";
  }

  // The same three fields appear in the composer ("post-website") and the dialog ("website").
  function setWebsiteFields(prefix, { section = "none", title = "", summary = "" } = {}) {
    $(`${prefix}-section`).value = section;
    $(`${prefix}-title`).value = title;
    $(`${prefix}-summary`).value = summary;
    updateWebsiteFields(prefix);
  }

  function updateWebsiteFields(prefix, mediaType) {
    const select = $(`${prefix}-section`);
    if (mediaType) {
      select.querySelector('[value="learn"]').disabled = mediaType !== "reel";
      if (mediaType !== "reel" && select.value === "learn") select.value = "none";
    }
    const shown = select.value !== "none";
    $(`${prefix}-details`).classList.toggle("hidden", !shown);
    $(`${prefix}-title`).required = shown;
    $(`${prefix}-summary-field`).classList.toggle("hidden", select.value !== "weekly");
  }

  function readWebsiteFields(prefix) {
    const section = $(`${prefix}-section`).value;
    return {
      section,
      title: section === "none" ? "" : $(`${prefix}-title`).value.trim(),
      summary: section === "weekly" ? $(`${prefix}-summary`).value.trim() : "",
    };
  }

  function openWebsiteModal(post) {
    $("website-post-id").value = post.id;
    setWebsiteFields("website", {
      section: post.website_section,
      title: post.website_title,
      summary: post.website_summary,
    });
    updateWebsiteFields("website", post.media_type);
    $("website-form-note").textContent =
      post.status === "published"
        ? "The website updates as soon as you save. Instagram doesn't change."
        : "This goes on the website after the post is published on Instagram.";
    $("website-modal").showModal();
  }

  function renderPostCardHtml(post, { showDate = false } = {}) {
    const isReel = post.media_type === "reel";
    const id = escapeHtml(post.id);
    let thumbHtml = `<div class="post-thumb-fallback">File removed</div>`;
    if (post.cover_url && post.media_exists) {
      thumbHtml = `<img src="${escapeHtml(post.cover_url)}" alt="Reel cover" loading="lazy" />`;
    } else if (post.media_exists && post.media_url) {
      thumbHtml = isReel
        ? `<video src="${escapeHtml(post.media_url)}#t=0.1" muted playsinline preload="metadata"></video>`
        : `<img src="${escapeHtml(post.media_url)}" alt="Photo" loading="lazy" />`;
    }

    const button = (action, label, cls) =>
      `<button type="button" class="${cls}" data-action="${action}" data-id="${id}">${label}</button>`;
    const visible = [];
    const menu = [];
    if (post.ig_permalink) {
      visible.push(
        `<a class="btn btn-secondary btn-sm" href="${escapeHtml(post.ig_permalink)}" target="_blank" rel="noopener noreferrer">View on Instagram<svg class="icon"><use href="#i-external" /></svg></a>`
      );
    }
    if (post.status === "failed" || post.status === "cancelled") {
      visible.push(button("retry", post.status === "failed" ? "Retry" : "Post again", "btn btn-secondary btn-sm"));
    }
    if (["scheduled", "failed", "cancelled"].includes(post.status)) {
      visible.push(button("edit", "Edit", "btn btn-secondary btn-sm"));
      menu.push(button("publish", "Publish now", ""));
    }
    if (state.status && state.status.website_configured) {
      if (post.status === "published") visible.push(button("website", "Website", "btn btn-secondary btn-sm"));
      else menu.push(button("website", "Show on website", ""));
    }
    menu.push(button("logs", "Activity log", ""));
    if (post.status === "scheduled") menu.push(button("cancel", "Cancel post", ""));
    if (post.status !== "publishing") menu.push(button("delete", "Delete", "danger"));

    const thumb = post.media_exists && post.media_url
      ? `<button type="button" class="post-thumb" data-action="view" data-id="${id}" aria-label="${isReel ? "Play reel" : "View photo"}">${thumbHtml}${isReel ? '<span class="thumb-play"><svg class="icon"><use href="#i-play" /></svg></span>' : ""}</button>`
      : `<div class="post-thumb">${thumbHtml}</div>`;

    const time = postTime(post);
    const meta = [isReel ? (post.share_to_feed ? "Reel" : "Reel, not on grid") : "Photo", formatBytes(post.file_size)];
    if (post.status === "scheduled" && post.next_retry_at) meta.push(`Retrying after ${post.attempts} failed ${post.attempts === 1 ? "try" : "tries"}`);

    const website = websiteLabel(post);
    if (website) meta.push(website);

    return `
      <article class="post-card">
        ${thumb}
        <div class="post-body">
          <div class="post-top">
            <span class="post-time">${escapeHtml(showDate ? formatDateTime(time) : formatTime(time))}</span>
            <span class="status status-${escapeHtml(post.status)}">${escapeHtml(STATUS_LABELS[post.status] || post.status)}</span>
          </div>
          <div class="post-caption ${post.caption ? "" : "empty"}">${post.caption ? escapeHtml(post.caption) : "No caption"}</div>
          ${post.last_error ? `<div class="notice notice-error">${escapeHtml(post.last_error)}</div>` : ""}
          <div class="post-foot">
            <div class="post-meta">${meta.map((m) => `<span>${escapeHtml(m)}</span>`).join("")}</div>
            <div class="post-actions">
              ${visible.join("")}
              <details class="menu">
                <summary class="btn btn-quiet btn-sm btn-icon" aria-label="More actions"><svg class="icon"><use href="#i-more" /></svg></summary>
                <div class="menu-items">${menu.join("")}</div>
              </details>
            </div>
          </div>
        </div>
      </article>
    `;
  }

  // Skip re-rendering when nothing changed, so polling doesn't reload thumbnails or
  // close an open menu. Media URLs are ignored because their signature changes on every
  // request; the half-hour bucket renews them well before they normally expire.
  function renderIfChanged(el, posts, extra, buildHtml) {
    const content = posts.map(({ media_url, cover_url, ...rest }) => rest);
    const s = state.status || {};
    const website = [s.website_configured, s.website_enabled, s.website_pending, !!s.website_error];
    const signature = JSON.stringify([content, extra, website, todayKeyInTz(), getTz(), Math.floor(Date.now() / 1800000)]);
    if (el.renderSignature === signature) return;
    el.renderSignature = signature;
    el.innerHTML = buildHtml();
  }

  function renderDaysHtml(posts) {
    const days = new Map();
    for (const post of posts) {
      const key = dateKeyInTz(postTime(post));
      if (!days.has(key)) days.set(key, []);
      days.get(key).push(post);
    }
    return [...days]
      .map(
        ([key, items]) => `
        <div class="day">
          <h3 class="day-label">${escapeHtml(dayLabel(key))}</h3>
          <div class="post-list">${items.map((p) => renderPostCardHtml(p)).join("")}</div>
        </div>`
      )
      .join("");
  }

  function renderQueueHtml() {
    if (!state.posts.length) {
      const filtered = state.statusFilter !== "all" || state.typeFilter !== "all";
      return filtered
        ? `<div class="empty-state">No posts match these filters.</div>`
        : `<div class="empty-state"><strong>No posts yet</strong>Add a photo or reel to schedule your first one.</div>`;
    }
    const withStatus = (status) =>
      state.posts.filter((p) => p.status === status).sort((a, b) => postTime(a).localeCompare(postTime(b)));
    const flat = (posts) => `<div class="post-list">${posts.map((p) => renderPostCardHtml(p, { showDate: true })).join("")}</div>`;
    const groups = [
      ["Publishing now", withStatus("publishing"), flat],
      ["Failed", withStatus("failed").reverse(), flat],
      ["Upcoming", withStatus("scheduled"), renderDaysHtml],
      ["Published", withStatus("published").reverse(), renderDaysHtml],
      ["Cancelled", withStatus("cancelled").reverse(), flat],
    ];
    return groups
      .filter(([, posts]) => posts.length)
      .map(([title, posts, render]) => `<section class="group"><h2>${title}</h2>${render(posts)}</section>`)
      .join("");
  }

  function renderPosts() {
    renderIfChanged($("posts-list"), state.posts, [state.statusFilter, state.typeFilter], renderQueueHtml);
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
      const key = dateKeyInTz(postTime(post));
      if (!byDay[key]) byDay[key] = [];
      byDay[key].push(post);
    }

    for (const posts of Object.values(byDay)) {
      posts.sort((a, b) => postTime(a).localeCompare(postTime(b)));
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
          return `<span class="cal-chip status status-${escapeHtml(p.status)}"><span>${escapeHtml(formatTime(postTime(p)))} ${label}</span></span>`;
        })
        .join("");
      const more = dayPosts.length > 3 ? `<span class="cal-more">+${dayPosts.length - 3} more</span>` : "";

      cells.push(`
        <button type="button" class="cal-cell ${other ? "other-month" : ""} ${key === todayKey ? "today" : ""} ${key === state.selectedCalDay ? "selected" : ""}" data-day="${key}" aria-pressed="${key === state.selectedCalDay}" aria-label="${escapeHtml(dayLabel(key))}, ${dayPosts.length} ${dayPosts.length === 1 ? "post" : "posts"}">
          <span class="cal-num">${dayNum}</span>
          <span class="cal-events">${chips}${more}</span>
        </button>
      `);
    }
    const html = cells.join("");
    if (grid.renderedHtml !== html) {
      const focusedDay = grid.contains(document.activeElement) ? document.activeElement.dataset.day : null;
      grid.renderedHtml = html;
      grid.innerHTML = html;
      if (focusedDay) grid.querySelector(`[data-day="${focusedDay}"]`)?.focus();
    }

    const selected = state.selectedCalDay;
    $("calendar-day-title").textContent = dayLabel(selected);
    $("cal-new-post-btn").classList.toggle("hidden", selected < todayKey);
    const selectedPosts = byDay[selected] || [];
    renderIfChanged($("calendar-day-posts"), selectedPosts, selected, () =>
      selectedPosts.length
        ? `<div class="post-list">${selectedPosts.map((p) => renderPostCardHtml(p)).join("")}</div>`
        : `<div class="empty-state">No posts on this day.</div>`
    );
  }

  function renderConfigDetails() {
    const s = state.status;
    if (!s) return;
    const dl = $("config-details");
    const rows = [
      ["Mode", s.dry_run ? "Dry run (nothing is sent to Instagram)" : "Live"],
      ["Instagram user ID", s.ig_configured ? s.ig_user_id_masked : "Not set"],
      ["Instagram API", `${s.ig_api_host}/${s.ig_api_version}`],
      ["Public URL", s.public_base_url ? `${s.public_base_url}${s.public_url_valid_https ? "" : " (needs HTTPS)"}` : "Not set"],
      ["Dashboard password", s.auth_enabled ? "On" : "Off"],
      ["Timezone", s.timezone],
      ["Checks for due posts", `Every ${s.scheduler_interval_seconds} seconds`],
      ["Last check", s.last_tick_at ? formatDateTime(s.last_tick_at) : "Not yet"],
      ["Retries after a failure", `Up to ${s.max_retries}`],
      ["Files after publishing", s.keep_media_after_publish ? "Kept" : "Deleted"],
    ];
    $("storage-used").textContent = formatBytes(s.storage_bytes);
    $("email-summary").textContent = s.email_notifications_configured
      ? "On. You get an email each time a post is published."
      : s.email_notifications_enabled
        ? "On, but the SMTP settings in .env are incomplete."
        : "Off. Set EMAIL_NOTIFICATIONS_ENABLED and the SMTP settings in .env to turn them on.";
    let website = "Off. Set WEBSITE_URL and WEBSITE_SYNC_SECRET in .env to show chosen posts on your website.";
    if (s.website_configured && !s.website_enabled) {
      website = `Off. ${s.website_disabled_reason}`;
    } else if (s.website_enabled) {
      website = s.website_synced_at
        ? `Sends chosen posts to ${s.website_url}. Last updated ${formatDateTime(s.website_synced_at)}.`
        : `Sends chosen posts to ${s.website_url}. Nothing sent yet.`;
      if (s.website_pending && s.website_error) website += ` Last try failed: ${s.website_error} It will try again.`;
    }
    $("website-summary").textContent = website;
    $("sync-website-btn").disabled = !s.website_enabled;
    $("post-website").classList.toggle("hidden", !s.website_configured);
    $("test-email-btn").disabled = !s.email_notifications_configured;
    $("setup-checklist").classList.toggle("hidden", !s.dry_run && s.ig_configured && s.public_url_valid_https);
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
    $("preview-error").classList.add("hidden");
    $("preview-video").classList.add("hidden");
    $("preview-video").removeAttribute("src");
    $("preview-wrap").classList.add("hidden");
    $("dropzone-placeholder").classList.remove("hidden");
    $("reel-options").classList.add("hidden");
    $("post-website-section").querySelector('[value="learn"]').disabled = false;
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

    updateWebsiteFields("post-website", type);
    const pill = $("preview-type-pill");
    if (type === "reel") {
      pill.textContent = "Reel";
      const vid = $("preview-video");
      vid.src = state.previewUrl;
      vid.classList.remove("hidden");
      $("reel-options").classList.remove("hidden");
    } else {
      pill.textContent = "Photo";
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

    if (!publishNow && scheduleVal < toDatetimeLocalValue(new Date().toISOString())) {
      showToast("That time has already passed. Pick a later time, or use Publish now.", "error");
      return;
    }
    const site = readWebsiteFields("post-website");
    if (site.section !== "none" && !site.title) {
      showToast("Add a website title, or choose Don't show.", "error");
      $("post-website-title").focus();
      return;
    }
    if (publishNow && !(await confirmPublish())) return;

    const fd = new FormData();
    fd.append("file", state.selectedFile);
    fd.append("caption", $("post-caption").value);
    fd.append("website_section", site.section);
    fd.append("website_title", site.title);
    fd.append("website_summary", site.summary);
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
    const activeBtn = publishNow ? pubBtn : schedBtn;
    const idleLabel = activeBtn.textContent;
    const progress = $("upload-progress");
    const setProgress = (percent) => {
      $("upload-progress-bar").style.width = `${percent}%`;
      progress.setAttribute("aria-valuenow", String(percent));
      activeBtn.textContent = percent < 100 ? `Uploading ${percent}%` : "Processing…";
    };
    schedBtn.disabled = true;
    pubBtn.disabled = true;
    setProgress(0);
    progress.classList.remove("hidden");
    try {
      const res = await uploadWithProgress("/api/posts", fd, setProgress);
      const created = res.post;
      if (publishNow) {
        if (created.status === "published") {
          showToast("Post published.", "success");
        } else if (created.status === "failed") {
          showToast(`Publish failed: ${created.last_error || "See the activity log"}`, "error");
        } else {
          showToast("Publishing in the background.", "info");
        }
      } else {
        showToast(`Scheduled for ${formatDateTime(created.scheduled_at)}.`, "success");
      }
      clearSelectedFile();
      $("post-caption").value = "";
      setWebsiteFields("post-website");
      updateCounter("", $("caption-counter"));
      $("post-schedule").value = toDatetimeLocalValue();
      setComposerOpen(false);
      await refreshAll();
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      schedBtn.disabled = false;
      pubBtn.disabled = false;
      activeBtn.textContent = idleLabel;
      progress.classList.add("hidden");
    }
  }

  // ------------------------------------------------------------------
  // Post Actions & Modals
  // ------------------------------------------------------------------
  async function handlePostAction(action, id) {
    const post = state.allPosts.find((p) => p.id === id);
    try {
      if (action === "publish") {
        if (!(await confirmPublish())) return;
        const res = await apiFetch(`/api/posts/${id}/publish-now`, { method: "POST" });
        if (res.post.status === "published") {
          showToast("Post published.", "success");
        } else if (res.post.status === "failed") {
          showToast(`Failed: ${res.post.last_error || "See the activity log"}`, "error");
        } else {
          showToast("Publishing in the background.", "info");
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
        const ok = await askConfirm({
          title: "Delete this post?",
          body: post && post.status === "published"
            ? `This removes it and its file from InstaBot${WEBSITE_SECTIONS[post.website_section] && state.status.website_enabled ? ", and takes it off the website" : ""}. The post stays on Instagram.`
            : "This permanently deletes the post and its uploaded file.",
          action: "Delete",
          danger: true,
        });
        if (!ok) return;
        await apiFetch(`/api/posts/${id}`, { method: "DELETE" });
        showToast("Post deleted.", "success");
        await refreshAll();
      } else if (action === "edit" && post) {
        openEditModal(post);
      } else if (action === "website" && post) {
        openWebsiteModal(post);
      } else if (action === "view") {
        await openMediaModal(id);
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
    $("edit-modal").showModal();
  }

  async function openMediaModal(postId) {
    // Fetch the post again so the signed media URL is fresh.
    const { post } = await apiFetch(`/api/posts/${postId}`);
    if (!post.media_exists) throw new Error("The uploaded file is no longer on the server.");
    const isReel = post.media_type === "reel";
    const el = document.createElement(isReel ? "video" : "img");
    el.addEventListener("error", () => {
      const note = document.createElement("div");
      note.className = "notice notice-warning";
      note.append(
        isReel
          ? "This browser can't play this video. It may use HEVC, which many browsers don't support. "
          : "This image couldn't be loaded. "
      );
      const link = document.createElement("a");
      link.href = post.media_url;
      link.download = post.original_filename;
      link.textContent = "Download the file";
      note.append(link);
      el.replaceWith(note);
    });
    if (isReel) {
      el.controls = true;
      el.autoplay = true;
      el.playsInline = true;
      if (post.cover_url) el.poster = post.cover_url;
    } else {
      el.alt = "Uploaded photo";
    }
    el.src = post.media_url;
    $("media-modal-title").textContent = post.original_filename;
    $("media-stage").replaceChildren(el);
    $("media-modal").showModal();
  }

  async function openLogsModal(postId) {
    const data = await apiFetch(`/api/posts/${postId}`);
    const p = data.post;
    const meta = [
      p.media_type === "reel" ? "Reel" : "Photo",
      STATUS_LABELS[p.status] || p.status,
      p.ig_container_id ? `Container: ${p.ig_container_id}` : null,
      p.ig_media_id ? `Media ID: ${p.ig_media_id}` : null,
    ].filter(Boolean);
    $("logs-meta").textContent = meta.join(" · ");

    const logs = data.logs || [];
    $("logs-list").innerHTML = logs.length
      ? logs
          .map(
            (l) => `
        <div class="log-item ${escapeHtml(l.level)}">
          <div>
            <div>${escapeHtml(l.message)}</div>
            <div class="log-time">${escapeHtml(formatDateTime(l.created_at))}</div>
          </div>
        </div>`
          )
          .join("")
      : `<div class="empty-state">No activity yet.</div>`;
    $("logs-modal").showModal();
  }

  function closeModal(modalId) {
    $(modalId).close();
  }

  // On narrow screens the composer is collapsed behind the "New post" button.
  function setComposerOpen(open) {
    $("composer").classList.toggle("open", open);
    $("new-post-btn").setAttribute("aria-expanded", String(open));
  }

  function showTab(tab) {
    state.activeTab = tab;
    document.querySelectorAll(".nav-tab").forEach((b) => {
      const active = b.dataset.tab === tab;
      b.classList.toggle("active", active);
      if (active) b.setAttribute("aria-current", "page");
      else b.removeAttribute("aria-current");
    });
    document.querySelectorAll(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === `tab-${tab}`));
    window.scrollTo(0, 0);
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
        // Load the server timezone first; the default schedule time depends on it.
        await refreshAll();
        $("post-schedule").value = toDatetimeLocalValue();
        state.selectedCalDay = todayKeyInTz();
        renderCalendar();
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
      btn.addEventListener("click", () => showTab(btn.dataset.tab));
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

    $("new-post-btn").addEventListener("click", () => {
      setComposerOpen(!$("composer").classList.contains("open"));
    });
    $("cal-new-post-btn").addEventListener("click", () => {
      const day = state.selectedCalDay;
      const defaultValue = toDatetimeLocalValue();
      $("post-schedule").value = day === todayKeyInTz() ? defaultValue : `${day}T${defaultValue.slice(11)}`;
      showTab("queue");
      setComposerOpen(true);
      $("dropzone").focus();
    });

    // Stop playback when the viewer closes, however it was closed.
    $("media-modal").addEventListener("close", () => {
      const video = $("media-stage").querySelector("video");
      if (video) video.pause();
      $("media-stage").replaceChildren();
    });
    $("preview-video").addEventListener("error", () => {
      if (!$("preview-video").getAttribute("src")) return;
      $("preview-video").classList.add("hidden");
      $("preview-error").classList.remove("hidden");
    });

    // Close dialogs when the backdrop is clicked, and menus when clicking elsewhere.
    document.querySelectorAll("dialog").forEach((dialog) => {
      dialog.addEventListener("mousedown", (e) => {
        if (e.target !== dialog) return;
        const box = dialog.getBoundingClientRect();
        const inside = e.clientX >= box.left && e.clientX <= box.right && e.clientY >= box.top && e.clientY <= box.bottom;
        if (!inside) dialog.close();
      });
    });
    document.addEventListener("click", (e) => {
      const current = e.target.closest(".menu > summary") ? e.target.closest(".menu") : null;
      document.querySelectorAll(".menu[open]").forEach((m) => {
        if (m !== current) m.open = false;
      });
    });
    document.addEventListener("keydown", (e) => {
      if (e.key !== "Escape") return;
      document.querySelectorAll(".menu[open]").forEach((m) => {
        m.open = false;
        m.querySelector("summary").focus();
      });
    });

    // Dropzone
    const dropzone = $("dropzone");
    const fileInput = $("post-file");
    dropzone.addEventListener("click", (e) => {
      if (e.target.closest("#clear-file-btn") || e.target.closest("video")) return;
      fileInput.click();
    });
    dropzone.addEventListener("keydown", (e) => {
      if (e.target !== dropzone) return;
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
      document.querySelectorAll("#status-filters .pill").forEach((b) => {
        b.classList.toggle("active", b === btn);
        b.setAttribute("aria-pressed", String(b === btn));
      });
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

    // Website fields
    for (const prefix of ["post-website", "website"]) {
      $(`${prefix}-section`).addEventListener("change", () => updateWebsiteFields(prefix));
    }
    $("website-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        await apiFetch(`/api/posts/${$("website-post-id").value}/website`, {
          method: "PUT",
          body: readWebsiteFields("website"),
        });
        closeModal("website-modal");
        showToast("Website settings saved.", "success");
        await refreshAll();
        // The website is updated in the background; pick up the result soon.
        setTimeout(() => refreshAll({ silent: true }), 2500);
      } catch (err) {
        showToast(err.message, "error");
      }
    });
    $("sync-website-btn").addEventListener("click", async () => {
      const btn = $("sync-website-btn");
      const box = $("website-result");
      btn.disabled = true;
      box.innerHTML = `<span class="muted small">Updating the website…</span>`;
      try {
        await apiFetch("/api/settings/website-sync", { method: "POST" });
        box.innerHTML = `<div class="notice notice-ok">The website is up to date.</div>`;
      } catch (err) {
        box.innerHTML = `<div class="notice notice-error">${escapeHtml(err.message)}</div>`;
      }
      await refreshAll({ silent: true });
    });

    // Settings actions
    $("test-ig-btn").addEventListener("click", async () => {
      const box = $("ig-test-result");
      box.innerHTML = `<span class="muted small">Testing connection…</span>`;
      try {
        const res = await fetch("/api/settings/test-instagram", {
          method: "POST",
          credentials: "same-origin",
        });
        const data = await res.json();
        if (!res.ok || !data.ok) {
          box.innerHTML = `<div class="notice notice-error">${escapeHtml(data.error || data.detail || "Connection failed")}</div>`;
          return;
        }
        const acct = data.account || {};
        const quota = data.quota;
        let quotaHtml = "";
        if (quota && quota.config) {
          const used = quota.quota_usage ?? 0;
          const total = quota.config.quota_total ?? "?";
          quotaHtml = `<div>${escapeHtml(used)} of ${escapeHtml(total)} posts used in the last 24 hours</div>`;
        }
        box.innerHTML = `
          <div class="notice notice-ok">
            <div>Connected to <strong>@${escapeHtml(acct.username || "unknown")}</strong>${data.dry_run ? " (dry run)" : ""}</div>
            ${quotaHtml}
          </div>
        `;
      } catch (err) {
        box.innerHTML = `<div class="notice notice-error">${escapeHtml(err.message)}</div>`;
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
          box.innerHTML = `<div class="notice notice-error">${escapeHtml(data.error || data.detail || "Test email failed")}</div>`;
          return;
        }
        box.innerHTML = `<div class="notice notice-ok">Test email sent to ${escapeHtml(data.recipients.join(", "))}</div>`;
      } catch (err) {
        box.innerHTML = `<div class="notice notice-error">${escapeHtml(err.message)}</div>`;
      } finally {
        btn.disabled = false;
      }
    });

    $("cleanup-media-btn").addEventListener("click", async () => {
      try {
        const res = await apiFetch("/api/maintenance/cleanup-media", { method: "POST" });
        showToast(res.removed_files ? `Removed ${res.removed_files} unused ${res.removed_files === 1 ? "file" : "files"}.` : "No unused files to remove.", "success");
        await refreshAll();
      } catch (err) {
        showToast(err.message, "error");
      }
    });
  }

  document.addEventListener("DOMContentLoaded", init);
})();
