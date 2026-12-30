(() => {
  const clientId = Math.random().toString(36).slice(2, 10);
  let notes = [];
  let activeNoteId = localStorage.getItem("share_active_note") || "main";
  let clips = [];
  let files = [];
  let lanUrl = window.location.origin;
  let onHost = false;
  let eventSource = null;
  let composing = false; // an input method (Kannada, Hindi, Japanese…) is mid-word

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

  function askForPin() {
    pinModal.classList.remove("hidden");
    pinInput.focus();
  }

  async function api(path, { method = "GET", body } = {}) {
    const res = await fetch(path, {
      method,
      body: body && JSON.stringify(body),
      headers: body ? { "Content-Type": "application/json" } : {},
    });
    const data = await res.json().catch(() => ({}));
    if (res.ok) return data;
    if (res.status === 401 && data.pin_required) askForPin();
    throw Object.assign(new Error(data.error || `HTTP ${res.status}`), { status: res.status, data });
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
          api(`/api/notes/${n.id}`, { method: "PUT", body: { title: nextTitle.trim() } }).catch(() => {});
        }
      });

      noteTabsEl.appendChild(tab);
    });
  }

  function selectNote(id) {
    activeNoteId = id;
    localStorage.setItem("share_active_note", id);
    const note = notes.find((n) => n.id === id);
    noteEditor.value = note ? note.content : "";
    updateEditorStats();
    renderTabs();
  }

  // Each note remembers `base`, the text the host is known to have at `version`. Whatever
  // differs from it still has to be saved, and remote edits are merged against it.
  function receiveNote(theirs, reload = false) {
    const note = notes.find((n) => n.id === theirs.id);
    if (!note) {
      notes.push({ ...theirs, base: theirs.content });
      if (!reload) renderTabs(); // a reload draws the tabs once, at the end
      return;
    }
    if (note.title !== theirs.title) {
      note.title = theirs.title;
      if (!reload) renderTabs();
    }
    if (note.saving || (composing && note.id === activeNoteId)) {
      if (!note.later || theirs.version > note.later.version) note.later = theirs;
      return;
    }
    if (theirs.version <= note.version && !reload) return;
    const merged = mergeText(note.base, note.content, theirs.content);
    note.version = theirs.version;
    note.base = theirs.content;
    if (merged !== note.content) {
      note.content = merged;
      if (note.id === activeNoteId) replaceEditorText(merged);
    }
    if (note.content !== note.base) saveSoon(note);
  }

  function applyLater(note) {
    const later = note.later;
    note.later = null;
    if (later) receiveNote(later);
  }

  // Change the text without moving the cursor away from the words it was next to.
  function replaceEditorText(text) {
    const old = noteEditor.value;
    const max = Math.min(old.length, text.length);
    let head = 0;
    while (head < max && old[head] === text[head]) head++;
    let tail = 0;
    while (tail < max - head && old[old.length - 1 - tail] === text[text.length - 1 - tail]) tail++;
    const move = (at) => (at <= head ? at : at >= old.length - tail ? at + text.length - old.length : head);
    const [start, end, scroll] = [move(noteEditor.selectionStart), move(noteEditor.selectionEnd), noteEditor.scrollTop];
    noteEditor.value = text;
    noteEditor.setSelectionRange(start, end);
    noteEditor.scrollTop = scroll;
    updateEditorStats();
  }

  function saveSoon(note, delay = 180) {
    clearTimeout(note.timer);
    note.timer = setTimeout(() => saveNote(note), delay);
    showSyncStatus();
  }

  async function saveNote(note) {
    clearTimeout(note.timer);
    if (note.saving || note.content === note.base) return showSyncStatus();
    note.saving = true;
    const content = note.content;
    let delay = 0;
    try {
      const res = await api(`/api/notes/${note.id}`, {
        method: "PUT",
        body: { content, base_version: note.version, client_id: clientId },
      });
      note.version = res.note.version;
      note.base = content;
      note.offline = false;
    } catch (err) {
      if (err.status === 409) note.later = err.data.note;
      else {
        note.offline = true;
        delay = 3000;
      }
    }
    note.saving = false;
    if (!composing) applyLater(note);
    if (note.content !== note.base && notes.includes(note)) saveSoon(note, delay);
    showSyncStatus();
  }

  function showSyncStatus() {
    const unsaved = notes.filter((n) => n.content !== n.base);
    const offline = unsaved.some((n) => n.offline);
    syncStatus.textContent = offline ? "Offline, will retry" : unsaved.length ? "Syncing…" : "Synced";
    syncStatus.classList.toggle("syncing", unsaved.length > 0);
  }

  noteEditor.addEventListener("input", () => {
    updateEditorStats();
    const note = notes.find((n) => n.id === activeNoteId);
    if (!note) return;
    note.content = noteEditor.value;
    saveSoon(note);
  });
  noteEditor.addEventListener("compositionstart", () => (composing = true));
  noteEditor.addEventListener("compositionend", () => {
    composing = false;
    const note = notes.find((n) => n.id === activeNoteId);
    if (note && !note.saving) setTimeout(() => applyLater(note)); // after the final input event
  });

  newTabBtn.addEventListener("click", async () => {
    const title = prompt("New tab name:", `Note ${notes.length + 1}`);
    if (!title || !title.trim()) return;
    try {
      const res = await api("/api/notes", { method: "POST", body: { title: title.trim(), content: "" } });
      receiveNote(res.note);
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
      await api("/api/clips", { method: "POST", body: { content } });
    } catch {
      if (!clipInput.value) clipInput.value = content; // give the text back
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
      const dlUrl = `/api/files/${f.id}`;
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
    previewDownload.href = `/api/files/${file.id}`;
    previewBody.innerHTML = `<span class="muted-meta">Loading preview…</span>`;
    previewModal.classList.remove("hidden");

    const inlineUrl = `/api/files/${file.id}?inline=1`;
    if (file.mime.startsWith("image/")) {
      previewBody.innerHTML = `<img src="${inlineUrl}" alt="${escapeHtml(file.name)}" />`;
    } else {
      try {
        const res = await fetch(inlineUrl);
        if (!res.ok) throw new Error();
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
      const res = await fetch(url, opts);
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

  // PIN Unlock: the host answers with a cookie, so the PIN itself is never stored or put in a URL
  localStorage.removeItem("share_pin");
  pinSubmit.addEventListener("click", async () => {
    pinError.classList.add("hidden");
    try {
      await api("/api/login", { method: "POST", body: { pin: pinInput.value.trim() } });
      pinInput.value = "";
      pinModal.classList.add("hidden");
      connect();
      transfers.resumePaused();
    } catch (err) {
      pinError.textContent = err.status ? err.message : "Cannot reach the host";
      pinError.classList.remove("hidden");
    }
  });
  pinInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter") pinSubmit.click();
  });

  // -------------------------------------------------------------------------
  // SSE Live Sync
  // -------------------------------------------------------------------------
  const live = {
    ping() {},
    peers({ count }) {
      peerCount.textContent = `${count} ${count === 1 ? "device" : "devices"} online`;
    },
    note_created: ({ note }) => receiveNote(note),
    note_updated: ({ note }) => receiveNote(note),
    note_deleted({ id }) {
      notes = notes.filter((n) => n.id !== id);
      if (activeNoteId === id) selectNote("main");
      else renderTabs();
      showSyncStatus();
    },
    clip_created({ clip }) {
      if (clips.some((c) => c.id === clip.id)) return;
      clips.unshift(clip);
      renderClips();
    },
    clip_deleted({ id }) {
      clips = clips.filter((c) => c.id !== id);
      renderClips();
    },
    clips_cleared() {
      clips = [];
      renderClips();
    },
    file_added({ file, storage }) {
      if (!files.some((f) => f.id === file.id)) files.unshift(file);
      renderFiles(storage);
    },
    file_deleted({ id, storage }) {
      files = files.filter((f) => f.id !== id);
      renderFiles(storage);
    },
    files_cleared({ storage }) {
      files = [];
      renderFiles(storage);
    },
  };

  let backlog = null; // events that arrive while the full state is loading
  let lastEvent = 0;
  let reconnectTimer = null;

  // Every (re)connection loads the full state, so nothing missed while away stays missing.
  function connect() {
    clearTimeout(reconnectTimer);
    eventSource?.close();
    const source = (eventSource = new EventSource(`/api/events?client=${clientId}`));
    lastEvent = Date.now();
    for (const [name, handle] of Object.entries(live)) {
      source.addEventListener(name, (e) => {
        lastEvent = Date.now();
        const data = JSON.parse(e.data);
        if (backlog) backlog.push([handle, data]);
        else handle(data);
      });
    }
    source.onopen = async () => {
      connBadge.className = "badge badge-online";
      backlog = [];
      try {
        await loadEverything();
      } catch (err) {
        backlog = null;
        if (source === eventSource) reconnect(err.status === 401 ? null : 2000);
        return;
      }
      const missed = backlog || [];
      backlog = null;
      missed.forEach(([handle, data]) => handle(data));
      notes.filter((n) => n.content !== n.base).forEach((n) => saveSoon(n, 0));
      transfers.retryNow();
    };
    source.onerror = async () => {
      if (source !== eventSource) return;
      connBadge.className = "badge badge-offline";
      peerCount.textContent = "Reconnecting…";
      if (source.readyState !== EventSource.CLOSED) return; // the browser retries on its own
      const refused = await api("/api/info").then(() => false, (err) => err.status === 401);
      if (source === eventSource) reconnect(refused ? null : 2000);
    };
  }

  function reconnect(delay) {
    eventSource?.close();
    clearTimeout(reconnectTimer);
    if (delay !== null) reconnectTimer = setTimeout(connect, delay); // null: waiting for the PIN
  }

  // The host pings every 20 s. Silence means a dead connection, typically after sleep.
  function checkAlive() {
    if (eventSource?.readyState === EventSource.OPEN && Date.now() - lastEvent > 45000) connect();
  }
  setInterval(checkAlive, 10000);
  document.addEventListener("visibilitychange", () => document.hidden || checkAlive());
  window.addEventListener("online", () => pinModal.classList.contains("hidden") && connect());

  async function loadEverything() {
    const [info, notesRes, clipsRes, filesRes] = await Promise.all([
      api("/api/info"),
      api("/api/notes"),
      api("/api/clips"),
      api("/api/files"),
    ]);
    lanUrl = info.urls[0];
    lanUrlText.textContent = lanUrl.replace(/^https?:\/\//, "");
    qrUrlLabel.textContent = lanUrl;
    onHost = info.on_host;
    if (info.qr_svg) qrContainer.innerHTML = info.qr_svg;

    const first = !notes.length;
    notes = notes.filter((n) => notesRes.notes.some((r) => r.id === n.id));
    notesRes.notes.forEach((note) => receiveNote(note, true));
    if (first || !notes.some((n) => n.id === activeNoteId)) {
      selectNote(notes.some((n) => n.id === activeNoteId) ? activeNoteId : "main");
    } else {
      renderTabs();
    }
    clips = clipsRes.clips;
    files = filesRes.files;
    renderClips();
    renderFiles(filesRes.storage);
    showSyncStatus();
  }

  connect();
})();
