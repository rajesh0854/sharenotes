(() => {
  const clientId = Math.random().toString(36).slice(2, 10);
  let notes = [];
  let activeNoteId = localStorage.getItem("share_active_note") || "main";
  let clips = [];
  let files = [];
  let storage = null;
  const uploads = new Map(); // files still arriving at the host, by id
  const openFolders = new Set();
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
  const qrContainer = $("qr-container");
  const qrUrlLabel = $("qr-url-label");
  const qrCopyBtn = $("qr-copy-btn");
  const themeBtn = $("theme-btn");
  const transferPill = $("transfer-pill");
  const pageTitle = document.title;

  const noteTabsEl = $("note-tabs");
  const newTabBtn = $("new-tab-btn");
  const noteEditor = $("note-editor");
  const syncStatus = $("sync-status");
  const editorStats = $("editor-stats");
  const monoBtn = $("mono-btn");
  const wrapBtn = $("wrap-btn");
  const copyNoteBtn = $("copy-note-btn");
  const renameNoteBtn = $("rename-note-btn");
  const clearNoteBtn = $("clear-note-btn");

  const clipInput = $("clip-input");
  const sendClipBtn = $("send-clip-btn");
  const clearClipsBtn = $("clear-clips-btn");
  const clipsHeader = $("clips-header");
  const clipsList = $("clips-list");
  const clipsCount = $("clips-count");
  const mobClipsCnt = $("mob-clips-cnt");

  const uploadZone = $("upload-zone");
  const fileInput = $("file-input");
  const folderInput = $("folder-input");
  const folderBtn = $("folder-btn");
  const zipBtn = $("zip-btn");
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

  const pinModal = $("pin-modal");
  const pinInput = $("pin-input");
  const pinSubmit = $("pin-submit");
  const pinError = $("pin-error");
  const toastEl = $("toast");
  const toastText = $("toast-text");
  const toastUndo = $("toast-undo");
  const askModal = $("ask-modal");
  const askInput = $("ask-input");

  // Helpers
  const icon = (name) => `<svg class="icon" aria-hidden="true"><use href="#i-${name}"/></svg>`;

  let toastTimer = null;
  function hideToast() {
    toastEl.classList.add("hidden");
    toastEl.hidePopover?.();
  }

  function showToast(msg, undo) {
    clearTimeout(toastTimer);
    hideToast();
    toastText.textContent = msg;
    toastUndo.hidden = !undo;
    toastUndo.onclick = () => {
      hideToast();
      undo();
    };
    toastEl.classList.remove("hidden");
    toastEl.showPopover?.(); // above any open dialog
    toastTimer = setTimeout(hideToast, undo ? UNDO_MS : 2200);
  }

  // Asks in a dialog. Resolves to the text typed (if `value` is given) or true; null if cancelled.
  function ask({ title, text = "", value, ok, danger = false }) {
    $("ask-title").textContent = title;
    $("ask-text").textContent = text;
    $("ask-text").hidden = !text;
    $("ask-ok").textContent = ok;
    $("ask-ok").classList.toggle("danger", danger);
    askInput.hidden = value === undefined;
    askInput.value = value ?? "";
    askModal.showModal();
    if (value !== undefined) askInput.select();
    return new Promise((resolve) => {
      askModal.firstElementChild.onsubmit = () => resolve(value === undefined || askInput.value.trim() || null);
      askModal.onclose = () => askModal.open || resolve(null); // does nothing if already answered
    });
  }

  document.querySelectorAll("dialog").forEach((dialog) => {
    dialog.querySelectorAll("[data-close]").forEach((btn) => btn.addEventListener("click", () => dialog.close()));
    dialog.addEventListener("mousedown", (e) => {
      if (e.target !== dialog || dialog === pinModal) return;
      const box = dialog.getBoundingClientRect(); // the area around the box counts as the dialog too
      const inside = e.clientX >= box.left && e.clientX <= box.right && e.clientY >= box.top && e.clientY <= box.bottom;
      if (!inside) dialog.close();
    });
  });

  // Deleting one clip or file hides it at once and tells the host a little later, leaving time to undo.
  const UNDO_MS = 5000;
  const removing = new Map(); // id -> { url, timer }
  function removeSoon(kind, id, what, redraw) {
    const url = `/api/${kind}/${id}`;
    const restore = () => {
      clearTimeout(removing.get(id)?.timer);
      removing.delete(id);
      redraw();
    };
    const timer = setTimeout(() => {
      removing.get(id).timer = null;
      api(url, { method: "DELETE" }).catch((err) => {
        if (err.status === 404) return;
        restore();
        showToast(`Could not delete ${what}`);
      });
    }, UNDO_MS);
    removing.set(id, { url, timer });
    redraw();
    showToast(`Deleted ${what}`, restore);
  }
  window.addEventListener("pagehide", () => {
    for (const item of removing.values()) {
      if (!item.timer) continue;
      clearTimeout(item.timer);
      item.timer = null;
      fetch(item.url, { method: "DELETE", keepalive: true }).catch(() => {});
    }
  });

  function formatBytes(bytes) {
    if (!bytes) return "0 B";
    const units = ["B", "KB", "MB", "GB", "TB"];
    const i = Math.min(units.length - 1, Math.floor(Math.log(bytes) / Math.log(1024)));
    return (bytes / Math.pow(1024, i)).toFixed(i === 0 ? 0 : 1) + " " + units[i];
  }

  function formatTime(ts) {
    const d = new Date(ts * 1000);
    const time = d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
    if (d.toDateString() === new Date().toDateString()) return time;
    return `${d.toLocaleDateString([], { day: "numeric", month: "short" })}, ${time}`;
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
        // Everything outside an open dialog is inert and cannot be selected
        (document.querySelector("dialog[open]") || document.body).appendChild(ta);
        ta.select();
        const copied = document.execCommand("copy");
        ta.remove();
        if (!copied) throw new Error();
      }
      showToast(label);
    } catch {
      showToast("Copy failed — select and press Ctrl+C");
    }
  }

  function askForPin() {
    if (pinModal.open) return;
    document.querySelectorAll("dialog[open]").forEach((dialog) => dialog.close());
    pinModal.showModal();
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
  function setTheme(theme) {
    document.documentElement.dataset.theme = theme;
    themeBtn.innerHTML = icon(theme === "dark" ? "sun" : "moon");
    document.querySelector('meta[name="theme-color"]').content = theme === "dark" ? "#151a21" : "#f4f6f9";
  }
  setTheme(document.documentElement.dataset.theme);
  themeBtn.addEventListener("click", () => {
    const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
    setTheme(next);
    localStorage.setItem("share_theme", next);
  });

  // Views: "clips" and "files" share the side pane, phones show one of the three at a time
  function showView(view) {
    const side = view !== "notepad";
    $("pane-notepad").classList.toggle("active-mobile", !side);
    document.querySelector(".pane-side").classList.toggle("active-mobile", side);
    document.querySelectorAll(".mobile-tab").forEach((b) => b.classList.toggle("active", b.dataset.view === view));
    if (!side) return;
    localStorage.setItem("share_side", view);
    document.querySelectorAll(".side-tab").forEach((b) => b.classList.toggle("active", b.dataset.view === view));
    document.querySelectorAll(".side-panel").forEach((p) => p.classList.toggle("active", p.id === `panel-${view}`));
  }
  document.querySelectorAll("[data-view]").forEach((btn) => btn.addEventListener("click", () => showView(btn.dataset.view)));
  if (localStorage.getItem("share_side") === "files") showView("files");
  showView("notepad"); // on phones; the side pane keeps the tab chosen above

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
      const tab = document.createElement("div");
      const active = n.id === activeNoteId;
      tab.className = "note-tab" + (active ? " active" : "");
      tab.innerHTML = `<button class="tab-name"${active ? ' aria-current="true"' : ""}>${escapeHtml(n.title)}</button>` +
        (active && n.id !== "main" ? `<button class="tab-close" title="Delete this note" aria-label="Delete this note">${icon("x")}</button>` : "");
      const name = tab.querySelector(".tab-name");
      name.addEventListener("click", () => n.id !== activeNoteId && selectNote(n.id));
      name.addEventListener("dblclick", renameNote);
      tab.querySelector(".tab-close")?.addEventListener("click", async () => {
        const sure = await ask({ title: `Delete "${n.title}"?`, text: "The note is deleted for everyone.", ok: "Delete note", danger: true });
        if (sure) api(`/api/notes/${n.id}`, { method: "DELETE" }).catch(() => showToast("Could not delete the note"));
      });
      noteTabsEl.appendChild(tab);
      if (active) tab.scrollIntoView({ block: "nearest", inline: "nearest" });
    });
  }

  async function renameNote() {
    const note = notes.find((n) => n.id === activeNoteId);
    if (!note) return;
    const title = await ask({ title: "Rename this note", value: note.title, ok: "Rename" });
    if (title && title !== note.title) {
      api(`/api/notes/${note.id}`, { method: "PUT", body: { title } }).catch(() => showToast("Could not rename the note"));
    }
  }
  renameNoteBtn.addEventListener("click", renameNote);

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
    // Saved while the reload was under way: what it brought is older than what the host has now
    if (theirs.version < note.version && note.savedAt > loadStarted) return;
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
      note.savedAt = performance.now();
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
    // With a remote edit waiting for the current word to end, saving again could only fail
    if (note.content !== note.base && notes.includes(note) && !note.later) saveSoon(note, delay);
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
    // After the final input event
    setTimeout(() => notes.filter((n) => !n.saving).forEach(applyLater));
  });

  newTabBtn.addEventListener("click", async () => {
    const title = await ask({ title: "Name the new note", value: `Note ${notes.length + 1}`, ok: "Create note" });
    if (!title) return;
    try {
      const res = await api("/api/notes", { method: "POST", body: { title, content: "" } });
      receiveNote(res.note);
      selectNote(res.note.id);
      noteEditor.focus();
    } catch {
      showToast("Could not create the note");
    }
  });

  // Editor options are remembered on this device
  for (const [btn, name] of [[monoBtn, "mono"], [wrapBtn, "wrap"]]) {
    const set = (on) => {
      noteEditor.classList.toggle(name, on);
      btn.setAttribute("aria-pressed", on);
      localStorage.setItem(`share_${name}`, on ? "1" : "0");
    };
    set(localStorage.getItem(`share_${name}`) !== "0");
    btn.addEventListener("click", () => set(!noteEditor.classList.contains(name)));
  }

  copyNoteBtn.addEventListener("click", () => copyText(noteEditor.value, "Note copied!"));

  clearNoteBtn.addEventListener("click", async () => {
    if (!noteEditor.value) return;
    const id = activeNoteId;
    const sure = await ask({ title: "Clear this note?", text: "Its text is removed on every device.", ok: "Clear note", danger: true });
    if (!sure || id !== activeNoteId) return;
    noteEditor.value = "";
    noteEditor.dispatchEvent(new Event("input"));
  });

  // -------------------------------------------------------------------------
  // Quick Clips
  // -------------------------------------------------------------------------
  function renderClips() {
    const shown = clips.filter((c) => !removing.has(c.id));
    clipsCount.textContent = mobClipsCnt.textContent = shown.length;
    clipsHeader.hidden = !shown.length;
    if (!shown.length) {
      clipsList.innerHTML = `<div class="empty-state">${icon("clip")}Clips you send show up here, ready to copy on any device.</div>`;
      return;
    }
    clipsList.innerHTML = "";
    shown.forEach((c) => {
      const card = document.createElement("div");
      card.className = "clip-card";
      card.innerHTML = `
        <div class="clip-content">${linkify(c.content)}</div>
        <div class="clip-footer">
          <span class="muted-meta">${escapeHtml(c.sender || "LAN")} · ${formatTime(c.created_at)}</span>
          <button class="btn btn-icon danger del-clip-btn" title="Delete" aria-label="Delete this clip">${icon("trash")}</button>
          <button class="btn btn-soft copy-clip-btn">${icon("copy")}Copy</button>
        </div>
      `;
      card.querySelector(".copy-clip-btn").addEventListener("click", () => copyText(c.content, "Clip copied!"));
      card.querySelector(".del-clip-btn").addEventListener("click", () => removeSoon("clips", c.id, "the clip", renderClips));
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

  clearClipsBtn.addEventListener("click", async () => {
    if (await ask({ title: "Delete all clips?", text: "They are deleted for everyone.", ok: "Delete clips", danger: true })) {
      api("/api/clips", { method: "DELETE" }).catch(() => {});
    }
  });

  // -------------------------------------------------------------------------
  // Shared Files (Streaming Upload + Preview + Download)
  // -------------------------------------------------------------------------
  let renderTimer = null;
  function renderFiles(newStorage) {
    if (newStorage) storage = newStorage;
    renderTimer ??= setTimeout(() => {
      renderTimer = null;
      drawFiles();
    }, 60); // a folder of small files arrives in bursts
  }

  function drawFiles() {
    const shown = files.filter((f) => !removing.has(f.id));
    filesCount.textContent = mobFilesCnt.textContent = shown.length;
    zipBtn.hidden = shown.length < 2;
    clearFilesBtn.hidden = !shown.length;
    if (storage) {
      storageMeta.textContent = `${storage.file_count} ${storage.file_count === 1 ? "file" : "files"} · ${formatBytes(storage.total_bytes)}`;
    }

    // Files shared as a folder are shown as one card
    const cards = [];
    const folders = new Map();
    for (const f of shown) {
      const slash = f.name.indexOf("/");
      if (slash < 0) {
        cards.push(() => fileCard(f, f.name));
        continue;
      }
      const name = f.name.slice(0, slash);
      if (!folders.has(name)) {
        folders.set(name, []);
        cards.push(() => folderCard(name, folders.get(name)));
      }
      folders.get(name).push(f);
    }
    const arriving = [...uploads.values()].filter((u) => !transfers.owns(u.id)).map(arrivingCard);
    filesList.replaceChildren(...arriving, ...cards.map((make) => make()));
    if (!filesList.children.length) {
      filesList.innerHTML = `<div class="empty-state">${icon("folder")}Files you share show up here, ready to save on any device.</div>`;
    }
  }

  const KINDS = [
    ["image", /\.(jpe?g|png|gif|webp|heic|avif|svg|bmp|ico|psd)$/i],
    ["video", /\.(mp4|m4v|mov|mkv|webm|avi|3gp)$/i],
    ["audio", /\.(mp3|m4a|aac|wav|ogg|opus|flac)$/i],
    ["archive", /\.(zip|gz|tgz|xz|zst|bz2|7z|rar|tar|iso|deb|rpm|apk|jar)$/i],
    ["doc", /\.(pdf|docx?|odt|rtf|epub|pptx?|odp|xlsx?|ods|csv)$/i],
    ["code", /\.(txt|md|log|json|ya?ml|toml|ini|conf|xml|html?|css|[jt]sx?|py|sh|c|h|cpp|java|go|rs|rb|php|sql|ipynb)$/i],
  ];
  const kindOf = (name) => KINDS.find(([, pattern]) => pattern.test(name))?.[0] || "file";
  const tile = (kind) => `<span class="tile k-${kind}">${icon(kind)}</span>`;

  // Only small pictures get a thumbnail: it is the picture itself, and must not compete with transfers.
  const THUMB_MAX = 300 * 1024;
  const thumbs = new Map(); // kept across redraws, so they neither flicker nor load twice
  function thumbFor(f) {
    if (!thumbs.has(f.id)) {
      const img = new Image();
      img.loading = "lazy";
      img.alt = "";
      img.onerror = () => img.remove();
      img.src = `/api/files/${f.id}?inline=1`;
      thumbs.set(f.id, img);
    }
    return thumbs.get(f.id);
  }

  // `open` makes the name itself a button, e.g. to preview the file
  function card({ kind, title, meta, buttons, open }) {
    const el = document.createElement("div");
    el.className = "file-card";
    const tag = open ? "button" : "div";
    el.innerHTML = `
      <${tag} class="file-main">
        ${tile(kind)}
        <span class="file-info">
          <div class="file-name" title="${escapeHtml(title)}">${escapeHtml(title)}</div>
          <div class="file-meta">${escapeHtml(meta)}</div>
        </span>
      </${tag}>
      ${buttons}
      <button class="btn btn-icon danger del-btn" title="Delete" aria-label="Delete ${escapeHtml(title)}">${icon("trash")}</button>`;
    if (open) el.querySelector(".file-main").addEventListener("click", open);
    return el;
  }

  const saveLink = (url, label = "Save") =>
    `<a class="btn btn-soft save-btn" href="${url}" title="${label}" aria-label="${label}" download>${icon("download")}<span class="label">${label}</span></a>`;

  function fileCard(f, title) {
    const picture = f.mime.startsWith("image/");
    const canPreview = picture || (f.mime.startsWith("text/") && f.size < 512 * 1024);
    const el = card({
      kind: picture ? "image" : kindOf(f.name),
      title,
      meta: `${formatBytes(f.size)} · ${formatTime(f.created_at)}`,
      buttons: (canPreview ? `<button class="btn btn-icon preview-btn" title="View" aria-label="View">${icon("eye")}</button>` : "") +
        saveLink(`/api/files/${f.id}`),
      open: canPreview && (() => openPreview(f)),
    });
    if (canPreview) el.querySelector(".preview-btn").addEventListener("click", () => openPreview(f));
    if (picture && f.size <= THUMB_MAX) el.querySelector(".tile").append(thumbFor(f));
    if (transfers.canDownload(f.size)) {
      el.querySelector(".save-btn").addEventListener("click", (e) => {
        e.preventDefault();
        transfers.download(f);
      });
    }
    el.querySelector(".del-btn").addEventListener("click", () => removeSoon("files", f.id, `"${title}"`, renderFiles));
    return el;
  }

  function folderCard(name, items) {
    const query = `folder=${encodeURIComponent(name)}`;
    const size = items.reduce((sum, f) => sum + f.size, 0);
    const open = openFolders.has(name);
    const count = `${items.length} ${items.length === 1 ? "file" : "files"}`;
    const toggle = () => {
      if (!openFolders.delete(name)) openFolders.add(name);
      drawFiles();
      [...filesList.querySelectorAll(".show-btn")].find((b) => b.dataset.folder === name)?.focus();
    };
    const el = card({
      kind: "folder",
      title: name,
      meta: `${count} · ${formatBytes(size)}`,
      buttons: `<button class="btn btn-icon show-btn" title="${open ? "Hide" : "Show"} files" aria-label="Show files" aria-expanded="${open}">${icon("chevron")}</button>` +
        saveLink(`/api/zip?${query}`, "Save zip"),
      open: toggle,
    });
    el.querySelector(".show-btn").dataset.folder = name;
    el.querySelector(".show-btn").addEventListener("click", toggle);
    el.querySelector(".del-btn").addEventListener("click", async () => {
      if (await ask({ title: `Delete "${name}"?`, text: `This deletes ${count} from the host.`, ok: "Delete folder", danger: true })) {
        api(`/api/files?${query}`, { method: "DELETE" }).catch(() => showToast("Could not delete the folder"));
      }
    });
    if (!open) return el;
    const group = document.createElement("div");
    group.className = "folder-group";
    group.append(el, ...items.slice(0, 300).map((f) => fileCard(f, f.name.slice(name.length + 1))));
    if (items.length > 300) group.insertAdjacentHTML("beforeend", `<div class="muted-meta">${items.length - 300} more in the zip</div>`);
    return group;
  }

  // A file another device is still sending. It can be saved already: the rest follows as it arrives.
  function arrivingCard(u) {
    const pct = ((u.have / u.size) * 100).toFixed(u.size > 2e8 ? 1 : 0);
    const stopped = Date.now() - u.seen > 20000;
    const el = card({
      kind: kindOf(u.name),
      title: u.name,
      meta: stopped
        ? `Stopped at ${pct}% of ${formatBytes(u.size)}. Send it again to continue.`
        : `Arriving, ${pct}% · ${formatBytes(u.have)} of ${formatBytes(u.size)}`,
      buttons: stopped ? "" : saveLink(`/api/files/${u.id}`),
    });
    el.classList.toggle("stopped", stopped);
    el.querySelector(".file-info").insertAdjacentHTML("beforeend",
      `<div class="progress-track"><div class="progress-fill" style="width:${pct}%"></div></div>`);
    el.querySelector(".del-btn").addEventListener("click", async () => {
      if (stopped || await ask({ title: "Cancel this upload?", text: `"${u.name}" is still arriving.`, ok: "Cancel upload", danger: true })) {
        api(`/api/uploads/${u.id}`, { method: "DELETE" }).catch(() => {});
      }
    });
    return el;
  }
  setInterval(() => uploads.size && renderFiles(), 10000);

  async function openPreview(file) {
    previewTitle.textContent = file.name;
    previewDownload.href = `/api/files/${file.id}`;
    previewBody.innerHTML = `<span class="muted-meta">Loading preview…</span>`;
    previewModal.showModal();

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

  previewModal.addEventListener("close", () => previewBody.replaceChildren());

  const transfers = createTransfers({
    listEl: uploadProgressList,
    onPinNeeded: askForPin,
    // Always in sight, also while writing a note or on another tab of the browser
    onProgress({ count, pct, moving }) {
      transferPill.hidden = !count;
      document.body.classList.toggle("transferring", count > 0);
      transferPill.querySelector("span").textContent = `${pct}%`;
      transferPill.title = moving ? "Show transfers" : "Transfer stopped. Click to see why.";
      transferPill.classList.toggle("stopped", !moving);
      document.title = count ? `${pct}% · ShareNotes` : pageTitle;
    },
    toast: showToast,
    formatBytes,
    escapeHtml,
    icon,
  });

  function handleFiles(fileList) {
    sendItems(Array.from(fileList, (file) => ({ file, path: file.webkitRelativePath || file.name })));
  }

  function sendItems(items) {
    if (!items.length) return;
    transfers.upload(items);
    showView("files");
  }

  // Dropped folders are walked through, keeping their structure in the file names
  async function readDrop(dataTransfer) {
    const entries = [...dataTransfer.items]
      .filter((i) => i.kind === "file")
      .map((i) => i.webkitGetAsEntry?.() || i.getAsFile()); // only available during the event
    const items = [];
    let unreadable = 0;
    const walk = async (entry, prefix) => {
      try {
        if (entry instanceof File) items.push({ file: entry, path: entry.name });
        else if (entry.isFile) {
          items.push({ file: await new Promise((ok, no) => entry.file(ok, no)), path: prefix + entry.name });
        } else {
          const reader = entry.createReader();
          for (;;) {
            const some = await new Promise((ok, no) => reader.readEntries(ok, no));
            if (!some.length) break;
            for (const child of some) await walk(child, `${prefix}${entry.name}/`);
          }
        }
      } catch {
        unreadable++;
      }
    };
    for (const entry of entries) if (entry) await walk(entry, "");
    if (unreadable) showToast(`${unreadable} ${unreadable === 1 ? "item" : "items"} could not be read`);
    return items;
  }

  uploadZone.addEventListener("click", () => fileInput.click());
  folderBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    folderInput.click();
  });
  for (const input of [fileInput, folderInput]) {
    input.addEventListener("click", (e) => e.stopPropagation());
    input.addEventListener("change", () => {
      if (input.files.length) handleFiles(input.files);
      input.value = "";
    });
  }

  clearFilesBtn.addEventListener("click", async () => {
    if (await ask({ title: "Delete all shared files?", text: "They are removed from the host for everyone.", ok: "Delete all files", danger: true })) {
      api("/api/files", { method: "DELETE" }).catch(() => showToast("Could not delete the files"));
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
      const figures = [["Upload", `${formatBytes(up)}/s`], ["Download", `${formatBytes(down)}/s`], ["Delay", `${Math.round(delay)} ms`]];
      speedResult.innerHTML = `<dl class="speed-figures">${figures.map(([k, v]) => `<div><dt>${k}</dt><dd>${v}</dd></div>`).join("")}</dl>` +
        `<p class="muted-meta">${advice}${onHost ? "" : ` A 1 GB file takes up to ${time}.`}</p>`;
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
  window.addEventListener("drop", async (e) => {
    if (!e.dataTransfer?.types?.includes("Files")) return; // dragging text into a note
    e.preventDefault();
    dragDepth = 0;
    dropOverlay.classList.add("hidden");
    sendItems(await readDrop(e.dataTransfer));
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
  qrBtn.addEventListener("click", () => qrModal.showModal());
  qrCopyBtn.addEventListener("click", () => copyText(lanUrl, `Copied ${lanUrl}`));

  // PIN Unlock: the host answers with a cookie, so the PIN itself is never stored or put in a URL
  localStorage.removeItem("share_pin");
  pinSubmit.addEventListener("click", async () => {
    pinError.classList.add("hidden");
    try {
      await api("/api/login", { method: "POST", body: { pin: pinInput.value.trim() } });
      pinInput.value = "";
      pinModal.close();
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
  // Nothing works without the PIN, so Escape does not close this one
  pinModal.addEventListener("keydown", (e) => e.key === "Escape" && e.preventDefault());
  pinModal.addEventListener("cancel", (e) => e.preventDefault());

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
      uploads.delete(file.id);
      if (!files.some((f) => f.id === file.id)) files.unshift(file);
      renderFiles(storage);
    },
    files_deleted({ ids, storage }) {
      const gone = new Set(ids);
      files = files.filter((f) => !gone.has(f.id));
      ids.forEach((id) => thumbs.delete(id));
      renderFiles(storage);
    },
    upload({ upload }) {
      uploads.set(upload.id, { ...upload, seen: Date.now() - upload.idle * 1000 });
      renderFiles();
    },
    upload_gone({ id }) {
      uploads.delete(id);
      renderFiles();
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
  window.addEventListener("online", () => pinModal.open || connect());

  let loadStarted = 0;
  async function loadEverything() {
    loadStarted = performance.now();
    const [info, notesRes, clipsRes, filesRes, uploadsRes] = await Promise.all([
      api("/api/info"),
      api("/api/notes"),
      api("/api/clips"),
      api("/api/files"),
      api("/api/uploads"),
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
    uploads.clear();
    uploadsRes.uploads.forEach((upload) => live.upload({ upload }));
    renderClips();
    renderFiles(filesRes.storage);
    showSyncStatus();
  }

  connect();
})();
