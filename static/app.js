(() => {
  const clientId = Math.random().toString(36).slice(2, 10);
  let pin = localStorage.getItem("share_pin") || "";
  let notes = [];
  let activeNoteId = localStorage.getItem("share_active_note") || "main";
  let clips = [];
  let files = [];
  let lanUrl = window.location.origin;
  let onHost = false;
  let eventSource = null;
  let saveTimer = null;
  let isRemoteApplying = false;

  // DOM Elements
  const $ = (id) => document.getElementById(id);
  const connBadge = $("conn-badge");
  const peerCount = $("peer-count");
  const lanUrlBtn = $("lan-url-btn");
  const lanUrlText = $("lan-url-text");
  const qrBtn = $("qr-btn");
  const qrModal = $("qr-modal");
  const qrClose = $("qr-close");
  const qrContainer = $("qr-container");
  const qrUrlLabel = $("qr-url-label");
  const qrCopyBtn = $("qr-copy-btn");
  const themeBtn = $("theme-btn");

  const noteTabsEl = $("note-tabs");
  const newTabBtn = $("new-tab-btn");
  const noteEditor = $("note-editor");
  const syncStatus = $("sync-status");
  const editorStats = $("editor-stats");
  const monoBtn = $("mono-btn");
  const wrapBtn = $("wrap-btn");
  const copyNoteBtn = $("copy-note-btn");
  const clearNoteBtn = $("clear-note-btn");

  const clipInput = $("clip-input");
  const sendClipBtn = $("send-clip-btn");
  const clearClipsBtn = $("clear-clips-btn");
  const clipsList = $("clips-list");
  const clipsCount = $("clips-count");
  const mobClipsCnt = $("mob-clips-cnt");

  const uploadZone = $("upload-zone");
  const fileInput = $("file-input");
  const storageMeta = $("storage-meta");
  const uploadProgressList = $("upload-progress-list");
  const clearFilesBtn = $("clear-files-btn");
  const speedBtn = $("speed-btn");
  const speedResult = $("speed-result");
  const filesList = $("files-list");
  const filesCount = $("files-count");
  const mobFilesCnt = $("mob-files-cnt");

  const dropOverlay = $("drop-overlay");
  const previewModal = $("preview-modal");
  const previewTitle = $("preview-title");
  const previewBody = $("preview-body");
  const previewDownload = $("preview-download");
  const previewClose = $("preview-close");

  const pinModal = $("pin-modal");
  const pinInput = $("pin-input");
  const pinSubmit = $("pin-submit");
  const pinError = $("pin-error");
  const toastEl = $("toast");

  // Helpers
  let toastTimer = null;
  function showToast(msg) {
    toastEl.textContent = msg;
    toastEl.classList.remove("hidden");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => toastEl.classList.add("hidden"), 2200);
  }

  function formatBytes(bytes) {
    if (!bytes) return "0 B";
    const units = ["B", "KB", "MB", "GB", "TB"];
    const i = Math.min(units.length - 1, Math.floor(Math.log(bytes) / Math.log(1024)));
    return (bytes / Math.pow(1024, i)).toFixed(i === 0 ? 0 : 1) + " " + units[i];
  }

  function formatTime(ts) {
    const d = new Date(ts * 1000);
    return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  }

  function escapeHtml(str) {
    return str.replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }

  function linkify(text) {
    const escaped = escapeHtml(text);
    return escaped.replace(/(https?:\/\/[^\s<]+)/g, '<a href="$1" target="_blank" rel="noopener noreferrer">$1</a>');
  }

  async function copyText(text, label = "Copied!") {
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(text);
      } else {
        const ta = document.createElement("textarea");
        ta.value = text;
        ta.style.position = "fixed";
        ta.style.opacity = "0";
        document.body.appendChild(ta);
        ta.select();
        document.execCommand("copy");
        document.body.removeChild(ta);
      }
      showToast(label);
    } catch {
      showToast("Copy failed — select and press Ctrl+C");
    }
  }

  function authHeaders(extra = {}) {
    const h = { ...extra };
    if (pin) h["X-Share-Pin"] = pin;
    return h;
  }

  function pinQuery(prefix = "?") {
    return pin ? `${prefix}pin=${encodeURIComponent(pin)}` : "";
  }

  function askForPin() {
    pinModal.classList.remove("hidden");
    pinInput.focus();
  }

  async function api(path, opts = {}) {
    const res = await fetch(path, {
      ...opts,
      headers: authHeaders(opts.headers || {}),
    });
    if (res.status === 401) {
      askForPin();
      throw new Error("PIN_REQUIRED");
    }
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      throw new Error(err.error || `HTTP ${res.status}`);
    }
    return res.json();
  }

  // Theme
  const savedTheme = localStorage.getItem("share_theme") || "dark";
  document.documentElement.setAttribute("data-theme", savedTheme);
  themeBtn.textContent = savedTheme === "dark" ? "\u2600" : "\u263E";
  themeBtn.addEventListener("click", () => {
    const cur = document.documentElement.getAttribute("data-theme");
    const next = cur === "dark" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", next);
    localStorage.setItem("share_theme", next);
    themeBtn.textContent = next === "dark" ? "\u2600" : "\u263E";
  });

  // Side tabs (desktop)
  document.querySelectorAll(".side-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".side-tab").forEach((b) => b.classList.remove("active"));
      document.querySelectorAll(".side-panel").forEach((p) => p.classList.remove("active"));
      btn.classList.add("active");
      $("panel-" + btn.dataset.side).classList.add("active");
    });
  });

  // Mobile view switcher
  document.querySelectorAll(".mobile-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".mobile-tab").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      const view = btn.dataset.view;
      const np = $("pane-notepad");
      const side = document.querySelector(".pane-side");
      if (view === "notepad") {
        np.classList.add("active-mobile");
        side.classList.remove("active-mobile");
      } else {
        np.classList.remove("active-mobile");
        side.classList.add("active-mobile");
        document.querySelectorAll(".side-panel").forEach((p) => p.classList.remove("active"));
        $("panel-" + view).classList.add("active");
      }
    });
  });

  // -------------------------------------------------------------------------
  // Notes Rendering & Sync
  // -------------------------------------------------------------------------
  function updateEditorStats() {
    const val = noteEditor.value;
    const lines = val ? val.split("\n").length : 1;
    editorStats.textContent = `${val.length.toLocaleString()} chars · ${lines} ${lines === 1 ? "line" : "lines"}`;
  }

  function renderTabs() {
    if (!notes.find((n) => n.id === activeNoteId) && notes.length > 0) {
      activeNoteId = notes[0].id;
    }
    noteTabsEl.innerHTML = "";
    notes.forEach((n) => {
      const tab = document.createElement("button");
      tab.className = "note-tab" + (n.id === activeNoteId ? " active" : "");
      tab.innerHTML = `<span class="tab-title">${escapeHtml(n.title)}</span>` +
        (n.id !== "main" ? `<span class="tab-close" title="Delete tab">&times;</span>` : "");

      tab.addEventListener("click", (e) => {
        if (e.target.classList.contains("tab-close")) {
          e.stopPropagation();
          if (confirm(`Delete tab "${n.title}"?`)) {
            api(`/api/notes/${n.id}`, { method: "DELETE" }).catch(() => {});
          }
          return;
        }
        selectNote(n.id);
      });

      tab.addEventListener("dblclick", () => {
        const nextTitle = prompt("Rename tab:", n.title);
        if (nextTitle && nextTitle.trim() && nextTitle.trim() !== n.title) {
          api(`/api/notes/${n.id}`, {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ title: nextTitle.trim(), client_id: clientId }),
          }).catch(() => {});
        }
      });

      noteTabsEl.appendChild(tab);
    });
  }

  function selectNote(id) {
    activeNoteId = id;
    localStorage.setItem("share_active_note", id);
    const note = notes.find((n) => n.id === id);
    isRemoteApplying = true;
    noteEditor.value = note ? note.content : "";
    isRemoteApplying = false;
    updateEditorStats();
    renderTabs();
  }

  noteEditor.addEventListener("input", () => {
    if (isRemoteApplying) return;
    updateEditorStats();
    const note = notes.find((n) => n.id === activeNoteId);
    if (note) note.content = noteEditor.value;
    syncStatus.textContent = "Syncing…";
    syncStatus.classList.add("syncing");
    clearTimeout(saveTimer);
    saveTimer = setTimeout(async () => {
      try {
        await api(`/api/notes/${activeNoteId}`, {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ content: noteEditor.value, client_id: clientId }),
        });
        syncStatus.textContent = "Synced";
        syncStatus.classList.remove("syncing");
      } catch {
        syncStatus.textContent = "Offline";
      }
    }, 180);
  });

  newTabBtn.addEventListener("click", async () => {
    const title = prompt("New tab name:", `Note ${notes.length + 1}`);
    if (!title || !title.trim()) return;
    try {
      const res = await api("/api/notes", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ title: title.trim(), content: "", client_id: clientId }),
      });
      if (!notes.find((n) => n.id === res.note.id)) notes.push(res.note);
      selectNote(res.note.id);
    } catch (e) {
      showToast("Could not create tab");
    }
  });

  monoBtn.addEventListener("click", () => {
    monoBtn.classList.toggle("active");
    noteEditor.classList.toggle("mono");
  });

  wrapBtn.addEventListener("click", () => {
    wrapBtn.classList.toggle("active");
    noteEditor.classList.toggle("wrap");
  });

  copyNoteBtn.addEventListener("click", () => copyText(noteEditor.value, "Note copied!"));

  clearNoteBtn.addEventListener("click", () => {
    if (!noteEditor.value) return;
    if (!confirm("Clear all text in this tab?")) return;
    noteEditor.value = "";
    noteEditor.dispatchEvent(new Event("input"));
  });

  // -------------------------------------------------------------------------
  // Quick Clips
  // -------------------------------------------------------------------------
  function renderClips() {
    clipsCount.textContent = clips.length;
    mobClipsCnt.textContent = clips.length;
    if (clips.length === 0) {
      clipsList.innerHTML = `<div class="empty-state">No quick clips yet.<br/>Paste a command or link above to share it with one-click copy.</div>`;
      return;
    }
    clipsList.innerHTML = "";
    clips.forEach((c) => {
      const card = document.createElement("div");
      card.className = "clip-card";
      card.innerHTML = `
        <div class="clip-content">${linkify(c.content)}</div>
        <div class="clip-footer">
          <span class="muted-meta">${escapeHtml(c.sender || "LAN")} · ${formatTime(c.created_at)}</span>
          <div class="btn-row">
            <button class="btn-primary btn-xs copy-clip-btn">Copy</button>
            <button class="btn-ghost btn-xs danger-text del-clip-btn">&times;</button>
          </div>
        </div>
      `;
      card.querySelector(".copy-clip-btn").addEventListener("click", () => copyText(c.content, "Clip copied!"));
      card.querySelector(".del-clip-btn").addEventListener("click", () => {
        api(`/api/clips/${c.id}`, { method: "DELETE" }).catch(() => {});
      });
      clipsList.appendChild(card);
    });
  }

  async function submitClip() {
    const content = clipInput.value.trim();
    if (!content) return;
    clipInput.value = "";
    try {
      await api("/api/clips", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ content }),
      });
    } catch {
      showToast("Failed to send clip");
    }
  }

  sendClipBtn.addEventListener("click", submitClip);
  clipInput.addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
      e.preventDefault();
      submitClip();
    }
  });

  clearClipsBtn.addEventListener("click", () => {
    if (clips.length === 0) return;
    if (confirm("Clear all quick clips?")) {
      api("/api/clips", { method: "DELETE" }).catch(() => {});
    }
  });

  // -------------------------------------------------------------------------
  // Shared Files (Streaming Upload + Preview + Download)
  // -------------------------------------------------------------------------
  function renderFiles(storage) {
    filesCount.textContent = files.length;
    mobFilesCnt.textContent = files.length;
    if (storage) {
      storageMeta.textContent = `${storage.file_count} ${storage.file_count === 1 ? "file" : "files"} · ${formatBytes(storage.total_bytes)}`;
    }
    if (files.length === 0) {
      filesList.innerHTML = `<div class="empty-state">No shared files yet.<br/>Drag &amp; drop files anywhere or press <b>Ctrl+V</b> to paste a screenshot.</div>`;
      return;
    }
    filesList.innerHTML = "";
    files.forEach((f) => {
      const card = document.createElement("div");
      card.className = "file-card";
      const dlUrl = `/api/files/${f.id}${pinQuery("?")}`;
      const canPreview = f.mime.startsWith("image/") || (f.mime.startsWith("text/") && f.size < 512 * 1024);

      card.innerHTML = `
        <div class="file-info">
          <div class="file-name" title="${escapeHtml(f.name)}">${escapeHtml(f.name)}</div>
          <div class="file-meta">${formatBytes(f.size)} · ${formatTime(f.created_at)}</div>
        </div>
        <div class="file-actions">
          ${canPreview ? `<button class="btn-ghost btn-xs preview-btn">View</button>` : ""}
          <a class="btn-primary btn-xs save-btn" href="${dlUrl}" download>Save</a>
          <button class="btn-ghost btn-xs danger-text del-file-btn">&times;</button>
        </div>
      `;

      if (canPreview) {
        card.querySelector(".preview-btn").addEventListener("click", () => openPreview(f));
      }
      if (transfers.canDownload(f.size)) {
        card.querySelector(".save-btn").addEventListener("click", (e) => {
          e.preventDefault();
          transfers.download(f);
        });
      }
      card.querySelector(".del-file-btn").addEventListener("click", () => {
        api(`/api/files/${f.id}`, { method: "DELETE" }).catch(() => {});
      });
      filesList.appendChild(card);
    });
  }

  async function openPreview(file) {
    previewTitle.textContent = file.name;
    previewDownload.href = `/api/files/${file.id}${pinQuery("?")}`;
    previewBody.innerHTML = `<span class="muted-meta">Loading preview…</span>`;
    previewModal.classList.remove("hidden");

    const inlineUrl = `/api/files/${file.id}?inline=1${pinQuery("&")}`;
    if (file.mime.startsWith("image/")) {
      previewBody.innerHTML = `<img src="${inlineUrl}" alt="${escapeHtml(file.name)}" />`;
    } else {
      try {
        const res = await fetch(inlineUrl, { headers: authHeaders() });
        const text = await res.text();
        const pre = document.createElement("pre");
        pre.textContent = text;
        previewBody.innerHTML = "";
        previewBody.appendChild(pre);
      } catch {
        previewBody.innerHTML = `<span class="error-text">Unable to load preview.</span>`;
      }
    }
  }

  previewClose.addEventListener("click", () => previewModal.classList.add("hidden"));
  previewModal.querySelector(".modal-backdrop").addEventListener("click", () => previewModal.classList.add("hidden"));

  const transfers = createTransfers({
    listEl: uploadProgressList,
    authHeaders,
    onPinNeeded: askForPin,
    toast: showToast,
    formatBytes,
    escapeHtml,
  });

  function handleFiles(fileList) {
    transfers.upload(Array.from(fileList, (file) => ({ file, path: file.name })));
    // Switch to files tab automatically when uploading
    document.querySelector('.side-tab[data-side="files"]')?.click();
  }

  uploadZone.addEventListener("click", () => fileInput.click());
  fileInput.addEventListener("change", () => {
    if (fileInput.files.length) handleFiles(fileInput.files);
    fileInput.value = "";
  });

  clearFilesBtn.addEventListener("click", () => {
    if (files.length === 0) return;
    if (confirm("Delete ALL shared files from the host?")) {
      api("/api/files", { method: "DELETE" }).catch(() => {});
    }
  });

  // Speed test: four streams for a few seconds each way, like a real transfer
  async function measure(send) {
    const start = performance.now();
    const until = start + 4000;
    let bytes = 0;
    const worker = async () => {
      let size = 128 * 1024;
      while (performance.now() < until) {
        const t = performance.now();
        await send(size);
        bytes += size;
        if (performance.now() - t < 300) size = Math.min(size * 2, 8 * 1024 * 1024);
      }
    };
    await Promise.all([worker(), worker(), worker(), worker()]);
    return bytes / ((performance.now() - start) / 1000);
  }

  async function testSpeed() {
    const call = async (url, opts = {}) => {
      const res = await fetch(url, { ...opts, headers: authHeaders() });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      return res.arrayBuffer();
    };
    const say = (text) => (speedResult.textContent = text);
    speedBtn.disabled = true;
    speedResult.hidden = false;
    try {
      say("Checking delay…");
      const delays = [];
      for (let i = 0; i < 7; i++) {
        const t = performance.now();
        await call("/api/health");
        delays.push(performance.now() - t);
      }
      const delay = delays.sort((a, b) => a - b)[3];
      say("Testing upload…");
      const junk = crypto.getRandomValues(new Uint8Array(65536));
      const blob = new Blob(Array(128).fill(junk));
      const up = await measure((n) => call("/api/speed", { method: "POST", body: blob.slice(0, n) }));
      say("Testing download…");
      const down = await measure((n) => call(`/api/speed?bytes=${n}`));

      const slow = Math.min(up, down) / 1e6;
      const advice = onHost
        ? "This is the host itself, so it says nothing about your Wi-Fi. Open this page on the other device to test the link."
        : slow >= 40 ? "Excellent link."
        : slow >= 10 ? "Good link."
        : slow >= 3 ? "Fair. Moving either device closer to the router should help."
        : "Weak link. Move closer to the router or use a cable, and run ./share.sh doctor on the host.";
      const secs = 1e9 / Math.min(up, down);
      const time = secs < 90 ? `${Math.ceil(secs)} seconds` : `${Math.round(secs / 60)} minutes`;
      say(`Upload ${formatBytes(up)}/s · Download ${formatBytes(down)}/s · Delay ${Math.round(delay)} ms. ` +
        `${advice}${onHost ? "" : ` A 1 GB file takes up to ${time}.`}`);
    } catch {
      say("The test was interrupted. Check the connection and try again.");
    }
    speedBtn.disabled = false;
  }
  speedBtn.addEventListener("click", testSpeed);

  // Global Drag & Drop
  let dragDepth = 0;
  window.addEventListener("dragenter", (e) => {
    if (e.dataTransfer?.types?.includes("Files")) {
      e.preventDefault();
      dragDepth++;
      dropOverlay.classList.remove("hidden");
    }
  });
  window.addEventListener("dragover", (e) => {
    if (e.dataTransfer?.types?.includes("Files")) e.preventDefault();
  });
  window.addEventListener("dragleave", () => {
    dragDepth = Math.max(0, dragDepth - 1);
    if (dragDepth === 0) dropOverlay.classList.add("hidden");
  });
  window.addEventListener("drop", (e) => {
    e.preventDefault();
    dragDepth = 0;
    dropOverlay.classList.add("hidden");
    if (e.dataTransfer?.files?.length) handleFiles(e.dataTransfer.files);
  });

  // Paste screenshot/files directly (Ctrl+V)
  window.addEventListener("paste", (e) => {
    const items = e.clipboardData?.items;
    if (!items) return;
    const pastedFiles = [];
    for (const item of items) {
      if (item.kind === "file") {
        const f = item.getAsFile();
        if (f) {
          const ext = (f.type.split("/")[1] || "png").replace("jpeg", "jpg");
          const named = f.name && f.name !== "image.png"
            ? f
            : new File([f], `screenshot_${Date.now()}.${ext}`, { type: f.type });
          pastedFiles.push(named);
        }
      }
    }
    if (pastedFiles.length) {
      e.preventDefault();
      handleFiles(pastedFiles);
    }
  });

  // LAN URL Copy & QR Modal
  lanUrlBtn.addEventListener("click", () => copyText(lanUrl, `Copied ${lanUrl}`));
  qrBtn.addEventListener("click", () => qrModal.classList.remove("hidden"));
  qrClose.addEventListener("click", () => qrModal.classList.add("hidden"));
  qrModal.querySelector(".modal-backdrop").addEventListener("click", () => qrModal.classList.add("hidden"));
  qrCopyBtn.addEventListener("click", () => copyText(lanUrl, `Copied ${lanUrl}`));

  // PIN Unlock
  pinSubmit.addEventListener("click", async () => {
    pin = pinInput.value.trim();
    localStorage.setItem("share_pin", pin);
    pinError.classList.add("hidden");
    try {
      await bootstrap();
      pinModal.classList.add("hidden");
      transfers.resumePaused();
    } catch {
      pinError.classList.remove("hidden");
    }
  });
  pinInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter") pinSubmit.click();
  });

  // -------------------------------------------------------------------------
  // SSE Live Sync
  // -------------------------------------------------------------------------
  function connectSSE() {
    if (eventSource) eventSource.close();
    eventSource = new EventSource(`/api/events${pinQuery("?")}`);

    eventSource.onopen = () => {
      connBadge.className = "badge badge-online";
      transfers.retryNow();
    };

    eventSource.onerror = () => {
      connBadge.className = "badge badge-offline";
      peerCount.textContent = "Reconnecting…";
    };

    eventSource.addEventListener("peers", (e) => {
      const { count } = JSON.parse(e.data);
      connBadge.className = "badge badge-online";
      peerCount.textContent = `${count} ${count === 1 ? "device" : "devices"} online`;
    });

    eventSource.addEventListener("note_created", (e) => {
      const { note } = JSON.parse(e.data);
      if (!notes.find((n) => n.id === note.id)) {
        notes.push(note);
        renderTabs();
      }
    });

    eventSource.addEventListener("note_updated", (e) => {
      const { note, client_id } = JSON.parse(e.data);
      const idx = notes.findIndex((n) => n.id === note.id);
      if (idx >= 0) notes[idx] = note;
      else notes.push(note);

      renderTabs();
      if (note.id === activeNoteId && client_id !== clientId) {
        const start = noteEditor.selectionStart;
        const end = noteEditor.selectionEnd;
        isRemoteApplying = true;
        noteEditor.value = note.content;
        noteEditor.setSelectionRange(Math.min(start, note.content.length), Math.min(end, note.content.length));
        isRemoteApplying = false;
        updateEditorStats();
      }
    });

    eventSource.addEventListener("note_deleted", (e) => {
      const { id } = JSON.parse(e.data);
      notes = notes.filter((n) => n.id !== id);
      if (activeNoteId === id) selectNote("main");
      else renderTabs();
    });

    eventSource.addEventListener("clip_created", (e) => {
      const { clip } = JSON.parse(e.data);
      if (!clips.find((c) => c.id === clip.id)) {
        clips.unshift(clip);
        renderClips();
      }
    });

    eventSource.addEventListener("clip_deleted", (e) => {
      const { id } = JSON.parse(e.data);
      clips = clips.filter((c) => c.id !== id);
      renderClips();
    });

    eventSource.addEventListener("clips_cleared", () => {
      clips = [];
      renderClips();
    });

    eventSource.addEventListener("file_added", (e) => {
      const { file, storage } = JSON.parse(e.data);
      if (!files.find((f) => f.id === file.id)) {
        files.unshift(file);
      }
      renderFiles(storage);
    });

    eventSource.addEventListener("file_deleted", (e) => {
      const { id, storage } = JSON.parse(e.data);
      files = files.filter((f) => f.id !== id);
      renderFiles(storage);
    });

    eventSource.addEventListener("files_cleared", (e) => {
      const { storage } = JSON.parse(e.data);
      files = [];
      renderFiles(storage);
    });
  }

  // Initial Load
  async function bootstrap() {
    const [info, notesRes, clipsRes, filesRes] = await Promise.all([
      api("/api/info"),
      api("/api/notes"),
      api("/api/clips"),
      api("/api/files"),
    ]);

    if (info.urls && info.urls.length > 0) {
      lanUrl = info.urls[0];
      lanUrlText.textContent = lanUrl.replace(/^https?:\/\//, "");
      qrUrlLabel.textContent = lanUrl;
    }
    onHost = info.on_host;
    if (info.qr_svg) {
      qrContainer.innerHTML = info.qr_svg;
    }
    notes = notesRes.notes || [];
    clips = clipsRes.clips || [];
    files = filesRes.files || [];

    selectNote(activeNoteId);
    renderClips();
    renderFiles(filesRes.storage);
    connectSSE();
  }

  bootstrap().catch(() => {});
})();
