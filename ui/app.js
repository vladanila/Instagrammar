const { invoke, convertFileSrc } = window.__TAURI__.core;
const { listen } = window.__TAURI__.event;

const state = {
  downloadsDir: "",
  currentJob: null,
  fileFilter: "all",
  showAllFiles: false,
  lastFilesKey: "",
  lastLogsKey: "",
  logsVisible: false,
};

const MAX_RENDERED_FILES = 250;

const els = {
  form: document.getElementById("downloadForm"),
  usernameInput: document.getElementById("usernameInput"),
  checkProfileBtn: document.getElementById("checkProfileBtn"),
  profilePreview: document.getElementById("profilePreview"),
  downloadsPreviewPath: document.getElementById("downloadsPreviewPath"),
  choiceCards: Array.from(document.querySelectorAll(".choice-card")),
  maxItemsInput: document.getElementById("maxItemsInput"),
  maxWorkersSelect: document.getElementById("maxWorkersSelect"),
  sessionSelect: document.getElementById("sessionSelect"),
  loginUserInput: document.getElementById("loginUserInput"),
  loginPassInput: document.getElementById("loginPassInput"),
  login2faInput: document.getElementById("login2faInput"),
  loginSessionBtn: document.getElementById("loginSessionBtn"),
  loginBtnText: document.getElementById("loginBtnText"),
  loginStatusMsg: document.getElementById("loginStatusMsg"),
  formError: document.getElementById("formError"),
  startDownloadBtn: document.getElementById("startDownloadBtn"),
  startBtnText: document.getElementById("startBtnText"),
  cancelDownloadBtn: document.getElementById("cancelDownloadBtn"),
  openDownloadsBtn: document.getElementById("openDownloadsBtn"),
  instaloaderStatusBtn: document.getElementById("instaloaderStatusBtn"),
  updaterDot: document.getElementById("updaterDot"),
  updaterText: document.getElementById("updaterText"),
  themeToggleBtn: document.getElementById("themeToggleBtn"),
  themeIconSun: document.getElementById("themeIconSun"),
  themeIconMoon: document.getElementById("themeIconMoon"),
  progressCard: document.getElementById("progressCard"),
  jobStatusBadge: document.getElementById("jobStatusBadge"),
  jobTitle: document.getElementById("jobTitle"),
  jobPhaseText: document.getElementById("jobPhaseText"),
  openAccountFolderBtn: document.getElementById("openAccountFolderBtn"),
  progressDetailText: document.getElementById("progressDetailText"),
  progressEtaText: document.getElementById("progressEtaText"),
  progressPercentText: document.getElementById("progressPercentText"),
  progressTrack: document.getElementById("progressTrack"),
  progressBar: document.getElementById("progressBar"),
  statProcessed: document.getElementById("statProcessed"),
  statDownloaded: document.getElementById("statDownloaded"),
  statConverted: document.getElementById("statConverted"),
  statSkipped: document.getElementById("statSkipped"),
  jobErrorBanner: document.getElementById("jobErrorBanner"),
  fileFilterTabs: Array.from(document.querySelectorAll(".seg-btn")),
  filesList: document.getElementById("filesList"),
  toggleLogsBtn: document.getElementById("toggleLogsBtn"),
  logsBox: document.getElementById("logsBox"),
  logsList: document.getElementById("logsList"),
  previewModal: document.getElementById("previewModal"),
  previewModalTitle: document.getElementById("previewModalTitle"),
  previewModalBody: document.getElementById("previewModalBody"),
  closeModalBtn: document.getElementById("closeModalBtn"),
};

function applyTheme(theme) {
  const dark = theme === "dark";
  document.body.classList.toggle("dark", dark);
  els.themeIconSun.classList.toggle("hidden", !dark);
  els.themeIconMoon.classList.toggle("hidden", dark);
  localStorage.setItem("instagrammar-theme", theme);
}

function initTheme() {
  const saved = localStorage.getItem("instagrammar-theme");
  if (saved === "dark" || saved === "light") {
    applyTheme(saved);
  } else {
    const prefersDark = window.matchMedia("(prefers-color-scheme: dark)").matches;
    applyTheme(prefersDark ? "dark" : "light");
  }
}

function cleanHandle(raw) {
  const value = (raw || "").trim();
  if (!value) return "<username>";
  if (value.toLowerCase().includes("instagram.com/")) {
    try {
      const url = new URL(value.includes("://") ? value : `https://${value}`);
      const parts = url.pathname.split("/").filter(Boolean);
      if (parts.length > 0) return parts[0].replace(/^@+/, "").toLowerCase() || "<username>";
    } catch {
      // Fallback below.
    }
  }
  return value.replace(/^@+/, "").replace(/\/+$/, "").toLowerCase() || "<username>";
}

function getSelectedMediaType() {
  const checked = document.querySelector('input[name="mediaType"]:checked');
  return checked ? checked.value : "both";
}

function updateDynamicText() {
  const handle = cleanHandle(els.usernameInput.value);
  const mediaType = getSelectedMediaType();
  els.downloadsPreviewPath.textContent = `Downloads/${handle}/${handle}_...`;

  const titles = {
    photos: "Download Photos",
    reels: "Download Reels",
    both: "Download Photos & Reels",
  };
  els.startBtnText.textContent = titles[mediaType] || titles.both;
}

function showFormError(msg) {
  if (!msg) {
    els.formError.classList.add("hidden");
    els.formError.textContent = "";
    return;
  }
  els.formError.textContent = msg;
  els.formError.classList.remove("hidden");
}

function populateSessions(sessions, selectName = null) {
  const current = selectName ?? els.sessionSelect.value;
  els.sessionSelect.innerHTML = '<option value="">Public access (no login)</option>';
  for (const name of sessions || []) {
    const opt = document.createElement("option");
    opt.value = name;
    opt.textContent = `@${name} (saved session)`;
    els.sessionSelect.appendChild(opt);
  }
  if (current && (sessions || []).includes(current)) {
    els.sessionSelect.value = current;
  }
}

function renderUpdaterStatus(ev) {
  if (!ev) return;
  els.updaterDot.className = `status-dot ${ev.state || "checking"}`;
  els.updaterText.textContent = ev.message || "instaloader status";
  els.instaloaderStatusBtn.disabled = ev.state === "checking" || ev.state === "updating";
}

function formatBytes(bytes) {
  if (!bytes && bytes !== 0) return "";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

function formatDuration(totalSeconds) {
  const secs = Math.max(0, Math.round(totalSeconds));
  const hrs = Math.floor(secs / 3600);
  const mins = Math.floor((secs % 3600) / 60);
  const rem = secs % 60;
  return hrs > 0
    ? `${hrs}h ${String(mins).padStart(2, "0")}m`
    : `${mins}:${String(rem).padStart(2, "0")}`;
}

function escapeHtml(text) {
  const div = document.createElement("div");
  div.textContent = String(text ?? "");
  return div.innerHTML;
}

async function runStartup() {
  try {
    await listen("instaloader-status", (event) => {
      renderUpdaterStatus(event.payload);
    });

    await listen("download-progress", (event) => {
      const payload = event.payload || {};
      if (payload.event === "progress" && payload.job) {
        renderJob(payload.job);
      } else if (payload.event === "error") {
        els.startDownloadBtn.disabled = false;
        els.cancelDownloadBtn.classList.add("hidden");
        showFormError(payload.error || "Download failed.");
      }
    });

    // Trigger PyPI check & auto-update immediately when user opens the app
    invoke("check_and_update_instaloader")
      .then((status) => {
        renderUpdaterStatus(status);
        return invoke("get_app_info");
      })
      .then((info) => {
        state.downloadsDir = info.downloads_dir || "";
        populateSessions(info.sessions || []);
      })
      .catch((err) => {
        renderUpdaterStatus({
          state: "error",
          message: "Setup warning",
        });
        showFormError(String(err));
      });
  } catch (err) {
    showFormError(`Failed initializing desktop bridge: ${err}`);
  }
}

async function checkProfile() {
  showFormError("");
  const username = els.usernameInput.value.trim();
  if (!username) {
    showFormError("Please enter an Instagram username or profile link.");
    return;
  }

  els.checkProfileBtn.disabled = true;
  els.profilePreview.classList.add("hidden");
  try {
    const profile = await invoke("check_profile", {
      username,
      sessionUsername: els.sessionSelect.value || null,
    });
    const priv = profile.is_private ? "Private" : "Public";
    els.profilePreview.innerHTML = `
      <div>
        <strong>@${escapeHtml(profile.username)}</strong>
        ${profile.full_name ? `<span> &middot; ${escapeHtml(profile.full_name)}</span>` : ""}
        <span class="mini-tag ${profile.is_private ? "mini-webp" : "mini-photo"}">${priv}</span>
      </div>
      <div class="profile-chip-stats">
        <span><strong>${Number(profile.mediacount || 0).toLocaleString()}</strong> posts</span>
        <span><strong>${Number(profile.followers || 0).toLocaleString()}</strong> followers</span>
      </div>
    `;
    els.profilePreview.classList.remove("hidden");
  } catch (err) {
    showFormError(String(err));
  } finally {
    els.checkProfileBtn.disabled = false;
  }
}

async function loginSession() {
  els.loginStatusMsg.textContent = "";
  const username = els.loginUserInput.value.trim();
  const password = els.loginPassInput.value;
  const twoFactorCode = els.login2faInput.value.trim();
  if (!username) {
    els.loginStatusMsg.textContent = "Enter your Instagram username.";
    return;
  }

  els.loginSessionBtn.disabled = true;
  if (els.loginBtnText) els.loginBtnText.textContent = "Signing in...";
  try {
    const res = await invoke("login_session", {
      username,
      password,
      twoFactorCode: twoFactorCode || null,
    });
    if (res.status === "two_factor_required") {
      els.login2faInput.classList.remove("hidden");
      els.login2faInput.focus();
      els.loginStatusMsg.textContent = "Enter your 2FA code and click Sign In.";
      return;
    }
    els.loginPassInput.value = "";
    els.login2faInput.value = "";
    els.login2faInput.classList.add("hidden");
    populateSessions(res.sessions || [], res.session_username);
    els.loginStatusMsg.textContent = `Session saved for @${res.session_username}.`;
  } catch (err) {
    els.loginStatusMsg.textContent = String(err);
  } finally {
    els.loginSessionBtn.disabled = false;
    if (els.loginBtnText) els.loginBtnText.textContent = "Sign In";
  }
}

async function startDownload(event) {
  event.preventDefault();
  showFormError("");

  const username = els.usernameInput.value.trim();
  if (!username) {
    showFormError("Please enter an Instagram username or profile link.");
    els.usernameInput.focus();
    return;
  }

  const rawMax = els.maxItemsInput.value.trim();
  const maxItems = rawMax ? Number.parseInt(rawMax, 10) : null;
  if (rawMax && (!Number.isInteger(maxItems) || maxItems < 1)) {
    showFormError("Max items must be a positive whole number.");
    return;
  }

  const maxWorkers = Number.parseInt(els.maxWorkersSelect.value, 10) || 6;
  state.showAllFiles = false;
  state.lastFilesKey = "";
  state.lastLogsKey = "";
  els.startDownloadBtn.disabled = true;

  try {
    await invoke("start_download", {
      username,
      mediaType: getSelectedMediaType(),
      maxItems,
      maxWorkers,
      sessionUsername: els.sessionSelect.value || null,
    });
    els.progressCard.classList.remove("hidden");
    els.cancelDownloadBtn.classList.remove("hidden");
  } catch (err) {
    showFormError(String(err));
    els.startDownloadBtn.disabled = false;
  }
}

function renderJob(job) {
  state.currentJob = job;
  els.progressCard.classList.remove("hidden");
  els.jobStatusBadge.textContent = job.status;
  els.jobStatusBadge.className = `state-badge ${job.status}`;
  els.jobTitle.textContent = `@${job.username} \u2022 ${job.media_type}`;
  els.jobPhaseText.textContent = job.phase || "";

  const isActive = job.status === "queued" || job.status === "running";
  els.startDownloadBtn.disabled = isActive;
  els.cancelDownloadBtn.classList.toggle("hidden", !isActive);
  els.openAccountFolderBtn.classList.toggle("hidden", !job.output_dir);

  updateProgressBar(job, isActive);

  els.statProcessed.textContent = String(job.processed_posts || 0);
  els.statDownloaded.textContent = String(job.downloaded_count || 0);
  els.statConverted.textContent = String(job.converted_webp_count || 0);
  els.statSkipped.textContent = String(job.skipped_count || 0);

  if (job.error) {
    els.jobErrorBanner.textContent = job.error;
    els.jobErrorBanner.classList.remove("hidden");
  } else {
    els.jobErrorBanner.classList.add("hidden");
    els.jobErrorBanner.textContent = "";
  }

  const files = job.downloaded_files || [];
  const fKey = `${job.job_id}:${files.length}:${state.fileFilter}:${state.showAllFiles}`;
  if (fKey !== state.lastFilesKey) {
    state.lastFilesKey = fKey;
    renderFilesList(files, job.output_dir);
  }

  const logs = job.logs || [];
  const lastMsg = logs.length > 0 ? logs[logs.length - 1].message : "";
  const lKey = `${job.job_id}:${logs.length}:${lastMsg}`;
  if (lKey !== state.lastLogsKey) {
    state.lastLogsKey = lKey;
    renderLogs(logs);
  }
}

function updateProgressBar(job, isActive) {
  const hasPct = job.progress_percent !== null && job.progress_percent !== undefined;
  const pct = hasPct ? Number(job.progress_percent) : null;
  const total = job.progress_total;
  const current = job.progress_current || 0;
  const unit = job.progress_unit || "posts";

  if (total !== null && total !== undefined && total > 0) {
    const extra =
      unit === "posts" && (job.downloaded_count || 0) > 0
        ? ` \u2022 ${job.downloaded_count} saved`
        : "";
    els.progressDetailText.textContent = `${current} / ${total} ${unit}${extra}`;
  } else if (job.processed_posts > 0) {
    els.progressDetailText.textContent = `Scanning (${job.processed_posts} posts)...`;
  } else {
    els.progressDetailText.textContent = job.phase || "Preparing...";
  }

  if (pct !== null) {
    els.progressPercentText.textContent =
      pct > 0 && pct < 10 ? `${pct.toFixed(1)}%` : `${Math.round(pct)}%`;
    els.progressTrack.setAttribute("aria-valuenow", String(Math.round(pct)));
  } else {
    els.progressPercentText.textContent = isActive ? "Scanning..." : "--%";
    els.progressTrack.removeAttribute("aria-valuenow");
  }

  if (isActive && job.started_at) {
    const elapsed = Math.max(0, Date.now() / 1000 - job.started_at);
    if (pct !== null && pct >= 2 && pct < 100 && elapsed >= 2) {
      const eta = elapsed * ((100 - pct) / pct);
      els.progressEtaText.textContent = `${formatDuration(elapsed)} \u2022 ETA ~${formatDuration(eta)}`;
    } else {
      els.progressEtaText.textContent = formatDuration(elapsed);
    }
    els.progressEtaText.classList.remove("hidden");
  } else if (!isActive && job.started_at && job.finished_at) {
    els.progressEtaText.textContent = `Time ${formatDuration(job.finished_at - job.started_at)}`;
    els.progressEtaText.classList.remove("hidden");
  } else {
    els.progressEtaText.classList.add("hidden");
  }

  els.progressBar.className = "progress-fill";
  if (job.status === "completed") {
    els.progressBar.style.width = "100%";
    els.progressBar.classList.add("done");
  } else if (job.status === "failed") {
    els.progressBar.style.width = pct !== null ? `${Math.max(4, pct)}%` : "100%";
    els.progressBar.classList.add("failed");
  } else if (job.status === "cancelled") {
    els.progressBar.style.width = pct !== null ? `${Math.max(4, pct)}%` : "100%";
    els.progressBar.classList.add("cancelled");
  } else if (job.progress_mode === "determinate" && pct !== null) {
    els.progressBar.style.width = `${Math.max(2, pct)}%`;
  } else {
    els.progressBar.style.width = "35%";
    els.progressBar.classList.add("indeterminate");
  }
}

function renderFilesList(files, outputDir) {
  const filtered = files.filter((file) => {
    if (state.fileFilter === "photo") return file.kind === "photo";
    if (state.fileFilter === "reel") return file.kind === "reel";
    if (state.fileFilter === "webp") return Boolean(file.converted_from_webp);
    return true;
  });

  if (filtered.length === 0) {
    els.filesList.innerHTML = '<div class="empty-msg">No matching files saved yet.</div>';
    return;
  }

  const visible =
    state.showAllFiles || filtered.length <= MAX_RENDERED_FILES
      ? filtered
      : filtered.slice(-MAX_RENDERED_FILES);

  const frag = document.createDocumentFragment();
  if (!state.showAllFiles && filtered.length > MAX_RENDERED_FILES) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "btn btn-tinted btn-sm";
    btn.textContent = `Showing latest ${MAX_RENDERED_FILES} of ${filtered.length} — Show all`;
    btn.addEventListener("click", () => {
      state.showAllFiles = true;
      state.lastFilesKey = "";
      renderFilesList(files, outputDir);
    });
    frag.appendChild(btn);
  }

  for (const item of visible) {
    const row = document.createElement("div");
    row.className = "file-row";
    row.tabIndex = 0;
    row.setAttribute("role", "button");

    const tag =
      item.kind === "reel"
        ? '<span class="mini-tag mini-reel">Reel</span>'
        : '<span class="mini-tag mini-photo">Photo</span>';
    const webpTag = item.converted_from_webp
      ? '<span class="mini-tag mini-webp">WebP&rarr;JPG</span>'
      : "";

    row.innerHTML = `
      <div class="file-left">
        ${tag}
        <span class="file-name">${escapeHtml(item.filename)}</span>
      </div>
      <div class="file-right">
        ${webpTag}
        <span>${formatBytes(item.size_bytes)}</span>
      </div>
    `;

    row.addEventListener("click", () => openPreviewModal(item, outputDir));
    row.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        openPreviewModal(item, outputDir);
      }
    });
    frag.appendChild(row);
  }

  els.filesList.innerHTML = "";
  els.filesList.appendChild(frag);
}

function renderLogs(logs) {
  const frag = document.createDocumentFragment();
  for (const entry of logs) {
    const div = document.createElement("div");
    div.className = `log-line ${entry.level || "info"}`;
    div.textContent = `[${entry.time}] ${entry.message}`;
    frag.appendChild(div);
  }
  els.logsList.innerHTML = "";
  els.logsList.appendChild(frag);
  els.logsList.scrollTop = els.logsList.scrollHeight;
}

function openPreviewModal(item, outputDir) {
  const sep = outputDir.includes("\\") ? "\\" : "/";
  const fullPath = `${outputDir}${sep}${item.filename}`;
  const assetUrl = convertFileSrc(fullPath);
  els.previewModalTitle.textContent = item.filename;
  if (item.kind === "reel") {
    els.previewModalBody.innerHTML = `<video src="${assetUrl}" controls autoplay playsinline></video>`;
  } else {
    els.previewModalBody.innerHTML = `<img src="${assetUrl}" alt="${escapeHtml(item.filename)}" />`;
  }
  els.previewModal.classList.remove("hidden");
}

function closePreviewModal() {
  els.previewModal.classList.add("hidden");
  els.previewModalBody.innerHTML = "";
}

els.choiceCards.forEach((card) => {
  const radio = card.querySelector('input[type="radio"]');
  radio.addEventListener("change", () => {
    els.choiceCards.forEach((c) => c.classList.remove("selected"));
    if (radio.checked) card.classList.add("selected");
    updateDynamicText();
  });
});

els.fileFilterTabs.forEach((tab) => {
  tab.addEventListener("click", () => {
    els.fileFilterTabs.forEach((t) => t.classList.remove("active"));
    tab.classList.add("active");
    state.fileFilter = tab.dataset.filter || "all";
    if (state.currentJob) {
      state.lastFilesKey = "";
      renderFilesList(
        state.currentJob.downloaded_files || [],
        state.currentJob.output_dir || ""
      );
    }
  });
});

els.usernameInput.addEventListener("input", updateDynamicText);
els.loginUserInput.addEventListener("input", () => {
  els.login2faInput.value = "";
  els.login2faInput.classList.add("hidden");
});
els.checkProfileBtn.addEventListener("click", checkProfile);
els.loginSessionBtn.addEventListener("click", loginSession);
els.form.addEventListener("submit", startDownload);
els.cancelDownloadBtn.addEventListener("click", () => {
  invoke("cancel_download").catch(() => {});
});
els.openDownloadsBtn.addEventListener("click", () => {
  invoke("open_folder", { folderPath: null }).catch((e) => showFormError(String(e)));
});
els.openAccountFolderBtn.addEventListener("click", () => {
  if (!state.currentJob?.output_dir) return;
  invoke("open_folder", { folderPath: state.currentJob.output_dir }).catch((e) =>
    showFormError(String(e))
  );
});
els.instaloaderStatusBtn.addEventListener("click", () => {
  invoke("check_and_update_instaloader")
    .then(renderUpdaterStatus)
    .catch((e) => showFormError(String(e)));
});
els.themeToggleBtn.addEventListener("click", () => {
  const isDark = document.body.classList.contains("dark");
  applyTheme(isDark ? "light" : "dark");
});
els.toggleLogsBtn.addEventListener("click", () => {
  state.logsVisible = !state.logsVisible;
  els.logsBox.classList.toggle("hidden", !state.logsVisible);
  els.toggleLogsBtn.textContent = state.logsVisible ? "Hide Log" : "Show Log";
});
els.closeModalBtn.addEventListener("click", closePreviewModal);
els.previewModal.addEventListener("click", (e) => {
  if (e.target === els.previewModal) closePreviewModal();
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && !els.previewModal.classList.contains("hidden")) {
    closePreviewModal();
  }
});

initTheme();
updateDynamicText();
runStartup();
