/*
 * Transfers: one queue feeding four parallel streams.
 *
 * Large files travel in 2 MB parts, so a dropout only repeats the parts in flight, and picking
 * the same file again after a reload continues where it stopped. Browsers allow about six
 * connections per site: four here leaves room for live sync and saving notes.
 */
window.createTransfers = ({ listEl, onPinNeeded, onProgress, toast, formatBytes, escapeHtml, icon }) => {
  const STREAMS = 4;
  const PART = 2 * 1024 * 1024; // files up to this size go in one request
  const patience = (bytes) => 30000 + bytes / 20; // ms before a request is given up and sent again
  const CHECK_MS = 6000; // no answer to a part yet: ask the host whether it has arrived
  const READ_MS = 30000; // phones and cloud folders can be slow to hand over a piece of a file
  const MAX_TRIES = 8; // for errors reported by the host; network dropouts retry forever

  const randomId = () => Math.random().toString(36).slice(2) + Date.now().toString(36);
  const device = localStorage.getItem("share_device") || randomId();
  localStorage.setItem("share_device", device);

  const batches = [];
  const openKeys = new Set();
  let active = 0;
  let ticker = null;

  const CRC_TABLE = new Uint32Array(256).map((_, n) => {
    for (let k = 0; k < 8; k++) n = n & 1 ? (n >>> 1) ^ 0xedb88320 : n >>> 1;
    return n;
  });
  function crc32(buffer) {
    const bytes = new Uint8Array(buffer);
    let c = -1;
    for (let i = 0; i < bytes.length; i++) c = (c >>> 8) ^ CRC_TABLE[(c ^ bytes[i]) & 255];
    return ((c ^ -1) >>> 0).toString(16).padStart(8, "0");
  }

  // Compress parts only if a sample shrinks well and the link is slow enough for it to pay off.
  const PACKED = /\.(jpe?g|png|gif|webp|heic|avif|mp[34]|m4[av]|mov|mkv|webm|avi|aac|ogg|opus|flac|zip|gz|tgz|xz|zst|bz2|7z|rar|apk|jar|iso|docx|xlsx|pptx|pdf)$/i;
  const SLOW_LINK = 20e6; // bytes per second

  const gzip = (buffer) =>
    new Response(new Blob([buffer]).stream().pipeThrough(new CompressionStream("gzip"))).arrayBuffer();

  async function shrinks({ file, path }) {
    if (!window.CompressionStream || PACKED.test(path)) return false;
    const middle = Math.floor(file.size / 2);
    const sample = await new Blob([file.slice(0, 65536), file.slice(middle, middle + 65536)]).arrayBuffer();
    return (await gzip(sample)).byteLength < sample.byteLength * 0.75;
  }

  class Failure extends Error {
    constructor(status, message) {
      super(message || (status ? `Error ${status}` : "Network error"));
      this.status = status;
    }
  }

  // Problems on this device also go to the host's log, the only place where they can be looked up later
  const report = (text) =>
    fetch("/api/report", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ text }) }).catch(() => {});

  async function read(slice) {
    let timer;
    const late = new Promise((_, reject) => {
      timer = setTimeout(() => reject(Object.assign(new Error("reading takes too long"), { name: "Timeout" })), READ_MS);
    });
    try {
      return await Promise.race([slice.arrayBuffer(), late]);
    } finally {
      clearTimeout(timer);
    }
  }

  // Plain fetch, like the speed test. XMLHttpRequest would show progress inside a part, but on some
  // devices it never noticed the host's answer to one, and the upload stood still.
  async function request(batch, method, url, { body, headers = {}, type = "json", ctl = new AbortController() } = {}) {
    const timer = setTimeout(() => ctl.abort(), patience(body?.byteLength || PART));
    batch.live.add(ctl);
    try {
      const res = await fetch(url, { method, headers, body, signal: ctl.signal, cache: "no-store" });
      const data = await (res.ok && type === "blob" ? res.blob() : res.json().catch(() => null));
      if (!res.ok) throw new Failure(res.status, data?.error);
      return data;
    } catch (err) {
      throw err instanceof Failure ? err : new Failure(0);
    } finally {
      clearTimeout(timer);
      batch.live.delete(ctl);
    }
  }

  // --- Queue -------------------------------------------------------------------------------

  function createBatch(kind, title, size) {
    const el = document.createElement("div");
    el.className = "upload-item";
    el.innerHTML = `
      ${icon(kind)}
      <div class="file-info">
        <div class="upload-title-row"><span class="file-name" title="${escapeHtml(title)}">${escapeHtml(title)}</span><b class="upload-pct">0%</b></div>
        <div class="upload-stat file-meta">Starting…</div>
      </div>
      <button class="btn btn-ghost" data-act="toggle">Pause</button>
      <button class="btn btn-icon danger" data-act="cancel" title="Cancel" aria-label="Cancel">${icon("x")}</button>
      <div class="progress-track"><div class="progress-fill"></div></div>
      <div class="upload-files"></div>`;
    const batch = {
      kind, title, size, el,
      state: "run", // run | wait (retrying soon) | paused | failed | done | cancelled
      todo: [], waiting: [], opening: false, running: 0, live: new Set(),
      sent: 0, fails: 0, failed: [], samples: [], started: performance.now(), moved: 0, wire: 0,
    };
    el.querySelector('[data-act="toggle"]').onclick = () => (batch.state === "paused" || batch.state === "failed" ? resume(batch) : pause(batch));
    el.querySelector('[data-act="cancel"]').onclick = () => cancel(batch);
    listEl.prepend(el);
    batches.push(batch);
    ticker ??= setInterval(tick, 500);
    return batch;
  }

  function pump() {
    while (active < STREAMS) {
      const batch = batches.find((b) => b.state === "run" && (b.todo.length || (b.waiting.length && !b.opening)));
      if (!batch) return;
      const task = batch.todo.shift() || openNext(batch);
      active++;
      batch.running++;
      run(batch, task).finally(() => {
        active--;
        batch.running--;
        go(batch);
      });
    }
  }

  // Large files go one after the other, so they finish one by one instead of all at the very end
  function openNext(batch) {
    const item = batch.waiting.shift();
    const go = () => {
      batch.opening = true;
      return openSession(batch, item).finally(() => (batch.opening = false));
    };
    return { item, size: 0, go };
  }

  function go(batch) {
    if (batch.state === "run" && !batch.running && !batch.todo.length && !batch.waiting.length) settle(batch);
    pump();
  }

  async function run(batch, task) {
    try {
      await task.go();
      batch.sent += task.size;
      batch.moved += task.size;
      batch.fails = 0;
    } catch (err) {
      if (batch.state === "cancelled") return;
      const retry = () => batch.todo.unshift(task);
      if (batch.state === "paused") return retry();
      if (err.status === 401) {
        retry();
        pause(batch);
        return onPinNeeded();
      }
      const local = !(err instanceof Failure); // this device could not read the file
      if (!err.status && !local) report(`${batch.kind} of ${task.item.path}: no answer from the host, attempt ${batch.fails + 1}`);
      if (local) report(`${batch.kind} of ${task.item.path}: ${err.name} ${err.message} (try ${(task.tries || 0) + 1})`);
      batch.why = local ? "This device is slow to read the file, trying again…" : "Connection lost, trying again…";
      const network = err.status === 0;
      const hiccup = err.status === 422 || err.status === 500 || err.status === 429 || (local && (task.tries || 0) < 3);
      if (network || (hiccup && (task.tries = (task.tries || 0) + 1) < MAX_TRIES)) {
        retry();
        return backOff(batch);
      }
      // Stop working on this file, but carry on with the rest of the batch.
      const reason = local ? "cannot read the file (moved or changed?)" : err.message;
      batch.todo = batch.todo.filter((t) => t.item !== task.item);
      if (!batch.failed.some((f) => f.item === task.item)) batch.failed.push({ item: task.item, reason });
    }
  }

  function backOff(batch) {
    if (batch.state !== "run") return;
    batch.state = "wait";
    const delay = Math.min(15000, 500 * 2 ** batch.fails++);
    batch.timer = setTimeout(() => wake(batch), delay);
  }

  function wake(batch) {
    if (batch.state !== "wait") return;
    clearTimeout(batch.timer);
    batch.state = "run";
    go(batch);
  }

  function pause(batch) {
    if (batch.state !== "run" && batch.state !== "wait") return;
    clearTimeout(batch.timer);
    batch.state = "paused";
    batch.live.forEach((ctl) => ctl.abort());
    tick();
  }

  function resume(batch) {
    if (batch.state === "failed") {
      const again = batch.failed.map((f) => f.item);
      batch.failed = [];
      again.forEach((item) => batch.begin(item));
    }
    batch.state = "run";
    batch.samples = [];
    batch.fails = 0;
    go(batch);
    tick();
  }

  function cancel(batch) {
    batch.state = "cancelled";
    clearTimeout(batch.timer);
    batch.live.forEach((ctl) => ctl.abort());
    batch.onCancel?.();
    close(batch);
  }

  function close(batch) {
    const at = batches.indexOf(batch);
    if (at < 0) return; // already dismissed
    batches.splice(at, 1);
    batch.onClose?.();
    batch.el.remove();
    tick();
    if (!batches.length) {
      clearInterval(ticker);
      ticker = null;
    }
  }

  function settle(batch) {
    if (batch.failed.length) {
      batch.state = "failed";
      return tick();
    }
    batch.state = "done";
    batch.onDone?.();
    tick();
    setTimeout(() => close(batch), 4000);
  }

  // --- Progress display --------------------------------------------------------------------

  function formatEta(seconds) {
    if (seconds < 60) return `${Math.ceil(seconds)} s left`;
    if (seconds < 3600) return `${Math.ceil(seconds / 60)} min left`;
    return `${Math.floor(seconds / 3600)} h ${Math.ceil((seconds % 3600) / 60)} min left`;
  }

  // One decimal for big transfers: whole percents take so long that they look stuck
  const percent = (part, whole) => (whole ? (Math.floor((part / whole) * 1000) / 10).toFixed(whole > 2e8 && part < whole ? 1 : 0) : 0);

  // Several files sent together: a line for each, or just a count if there are many
  function drawFiles(b) {
    if (!(b.items?.length > 1)) return;
    const box = b.el.querySelector(".upload-files");
    if (b.items.length > 12) {
      box.textContent = `${b.items.filter((i) => i.sent).length} of ${b.items.length} files sent`;
      return;
    }
    if (!box.children.length) {
      box.innerHTML = b.items.map((i) => `<div><span class="file-name" title="${escapeHtml(i.path)}">${escapeHtml(i.path)}</span><span></span><i></i></div>`).join("");
    }
    b.items.forEach((item, n) => {
      const shown = item.counted || 0;
      const pct = percent(Math.min(shown, item.file.size), item.file.size);
      const failed = b.failed.some((f) => f.item === item);
      const [, stat, bar] = box.children[n].children;
      stat.textContent = item.sent ? "Sent" : failed ? "Failed" : shown || item.session ? `${pct}%` : "Waiting";
      bar.style.width = `${item.sent ? 100 : pct}%`;
      box.children[n].className = item.sent ? "sent" : failed ? "failed" : "";
    });
  }

  function tick() {
    const now = performance.now();
    const overall = { count: 0, shown: 0, size: 0, moving: false };
    for (const b of batches) {
      const shown = Math.min(b.size, b.sent);
      const pct = percent(shown, b.size);
      if (b.state !== "done") {
        overall.shown += shown;
        overall.size += b.size;
        overall.moving ||= b.state === "run";
      }
      b.samples.push([now, b.moved]);
      if (b.samples.length > 30) b.samples.shift();
      const [t0, n0] = b.samples[0];
      const speed = now > t0 ? Math.max(0, (b.moved - n0) / ((now - t0) / 1000)) : 0;

      let text;
      if (b.state === "run" && !b.running && !shown) text = b.kind === "upload" && b === batches.find((x) => x.state === "run") ? "Preparing…" : "Waiting for its turn";
      else if (b.state === "run") {
        text = `${formatBytes(shown)} of ${formatBytes(b.size)}`;
        if (speed > 0) text += ` · ${formatBytes(speed)}/s · ${formatEta((b.size - shown) / speed)}`;
        else if (b.samples.length === 30) text += " · Nothing has moved for 15 seconds";
      } else if (b.state === "wait") text = b.why;
      else if (b.state === "paused") text = `Paused at ${formatBytes(shown)} of ${formatBytes(b.size)}`;
      else if (b.state === "done") {
        text = `Done · ${formatBytes(b.moved / Math.max(0.1, (now - b.started) / 1000))}/s on average`;
      } else {
        const { item, reason } = b.failed[0];
        text = `${item.path}: ${reason}` + (b.failed.length > 1 ? ` (and ${b.failed.length - 1} more)` : "");
      }

      b.el.dataset.state = b.state;
      b.el.querySelector(".upload-pct").textContent = `${b.state === "done" ? 100 : pct}%`;
      drawFiles(b);
      b.el.querySelector(".progress-fill").style.width = `${b.state === "done" ? 100 : pct}%`;
      const stat = b.el.querySelector(".upload-stat");
      stat.textContent = text;
      stat.classList.toggle("error-text", b.state === "failed");
      const toggle = b.el.querySelector('[data-act="toggle"]');
      toggle.textContent = b.state === "paused" ? "Resume" : b.state === "failed" ? "Retry" : "Pause";
      toggle.hidden = b.state === "done";
      if (b.state !== "done") overall.count++;
    }
    onProgress({ ...overall, pct: percent(overall.shown, overall.size) });
  }

  // --- Uploads -----------------------------------------------------------------------------

  // items: [{ file, path }]
  function upload(items) {
    if (!items.length) return;
    const total = items.reduce((sum, { file }) => sum + file.size, 0);
    const folder = items[0].path.split("/")[0] + "/";
    const together = items.length > 1 && items.every(({ path }) => path.startsWith(folder));
    const title = items.length === 1 ? items[0].path : `${together ? `${folder} · ` : ""}${items.length} files`;
    const batch = createBatch("upload", title, total);
    batch.items = items;

    batch.begin = (item) => {
      batch.sent -= item.counted || 0;
      item.counted = 0;
      if (item.file.size <= PART) {
        item.key ??= randomId();
        batch.todo.push({ item, size: item.file.size, go: () => sendSmall(batch, item).then(() => {
          item.counted = item.file.size;
          item.sent = true;
        }) });
      } else {
        batch.waiting.push(item);
      }
    };
    batch.onCancel = () => {
      for (const { session } of items) {
        if (session) fetch(`/api/uploads/${session}`, { method: "DELETE" }).catch(() => {});
      }
    };
    batch.onClose = () => items.forEach((item) => openKeys.delete(item.key));
    batch.onDone = () => toast(`Uploaded ${title}`);
    report(`upload of ${items.length} files, ${formatBytes(total)}, from ${navigator.userAgent}`);
    items.forEach(batch.begin);
    pump();
  }

  async function sendSmall(batch, item) {
    const body = await read(item.file);
    await request(batch, "PUT", "/api/files", {
      body,
      headers: {
        "X-File-Name": encodeURIComponent(item.path),
        "X-Upload-Key": item.key, // makes a retry after a lost answer harmless
        "X-Crc32": crc32(body),
        "Content-Type": item.file.type || "application/octet-stream",
      },
    });
  }

  async function openSession(batch, item) {
    const count = (size) => (item.counted += size);
    const { file, path } = item;
    if (!item.key) {
      const key = `${device}|${path}|${file.size}|${file.lastModified}`;
      item.key = openKeys.has(key) ? `${key}|${randomId()}` : key;
      openKeys.add(item.key);
    }
    const body = JSON.stringify({
      key: item.key, name: path, mime: file.type, size: file.size,
      skip_existing: !!item.recheck,
    });
    const session = await request(batch, "POST", "/api/uploads", { body, headers: { "Content-Type": "application/json" } });
    if (session.file) {
      batch.sent += file.size;
      item.sent = true;
      return count(file.size);
    }
    item.session = session.id;
    item.shrinks = await shrinks(item).catch(() => false);

    const have = new Set(session.have);
    const step = session.part_size;
    if (have.size * step >= file.size) {
      item.recheck = true; // the host is just finishing it: ask again shortly
      throw new Failure(0);
    }
    const tasks = [];
    for (let n = 0; n * step < file.size; n++) {
      const from = n * step;
      const size = Math.min(step, file.size - from);
      if (have.has(n)) {
        batch.sent += size;
        count(size);
      } else {
        tasks.push({ item, size, go: () => sendPart(batch, item, n, file.slice(from, from + size)).then((done) => partDone(batch, item, done, () => count(size))) });
      }
    }
    item.left = tasks.length;
    if (have.size) toast(`Continuing ${path}`);
    batch.todo = tasks.concat(batch.todo);
  }

  async function sendPart(batch, item, n, slice) {
    const raw = await read(slice);
    const headers = { "X-Crc32": crc32(raw), "Content-Type": "application/octet-stream" };
    const elapsed = (performance.now() - batch.started) / 1000;
    let body = raw;
    if (item.shrinks && elapsed > 0.5 && batch.wire / elapsed < SLOW_LINK) {
      body = await gzip(raw);
      headers["Content-Encoding"] = "gzip";
    }
    const ctl = new AbortController();
    const sending = request(batch, "PUT", `/api/uploads/${item.session}/${n}`, { body, headers, ctl });
    const res = await Promise.race([sending, arrived(item, n, sending)]);
    ctl.abort(); // does nothing if it was answered
    batch.wire += body.byteLength;
    if (res?.file) item.session = null;
    return !!res?.file;
  }

  // The host may have stored a part although its answer never got through to this page
  async function arrived(item, n, sending) {
    const url = `/api/uploads/${item.session}`; // forgotten once the file is complete
    let open = true;
    const end = () => (open = false);
    sending.then(end, end);
    for (;;) {
      await new Promise((resolve) => setTimeout(resolve, CHECK_MS));
      if (!open) return new Promise(() => {}); // answered after all
      const state = await fetch(url, { cache: "no-store" }).then((r) => r.json(), () => null);
      if (open && (state?.file || state?.have?.includes(n))) {
        report(`${item.path}: part ${n} arrived, but its answer never reached the page`);
        return { file: state.file };
      }
    }
  }

  // The host confirms the whole file with its last part. If that never came, the host crashed and
  // lost parts it had accepted: ask what is missing and send it, instead of claiming success.
  function partDone(batch, item, confirmed, count) {
    count();
    item.sent ||= confirmed;
    if (--item.left > 0 || item.sent) return;
    item.recheck = true;
    batch.begin(item);
  }

  // --- Downloads ---------------------------------------------------------------------------

  // Parallel ranges are faster on a weak link, but the file is held by the browser until it is
  // complete, so very large files use the browser's own (resumable) download instead.
  const phone = matchMedia("(pointer: coarse)").matches;
  const canDownload = (size) => size >= 4 * PART && size <= (phone ? 128 : 512) * 1024 * 1024;

  function download(file) {
    const item = { path: file.name };
    const batch = createBatch("download", file.name, file.size);
    const pieces = [];
    batch.begin = () => {
      for (let n = 0; n * PART < file.size; n++) {
        if (pieces[n]) continue;
        const from = n * PART;
        const size = Math.min(PART, file.size - from);
        batch.todo.push({
          item, size,
          go: async () => {
            const blob = await request(batch, "GET", `/api/files/${file.id}`, {
              type: "blob",
              headers: { Range: `bytes=${from}-${from + size - 1}` },
            });
            if (blob.size !== size) throw new Failure(0);
            pieces[n] = blob;
          },
        });
      }
    };
    batch.onDone = () => {
      const a = document.createElement("a");
      a.href = URL.createObjectURL(new Blob(pieces, { type: file.mime }));
      a.download = file.name.split("/").pop();
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(a.href), 120000);
    };
    batch.begin();
    pump();
  }

  // Phones freeze a page that is not on screen, and its uploads with it
  let hiddenAt = 0;
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) hiddenAt = Date.now();
    else if (batches.some((b) => b.state === "run" || b.state === "wait")) {
      report(`page back after ${Math.round((Date.now() - hiddenAt) / 1000)} s in the background, with transfers running`);
      batches.forEach(wake);
    }
  });
  window.addEventListener("online", () => batches.forEach(wake));
  window.addEventListener("beforeunload", (e) => {
    if (batches.some((b) => b.state !== "done")) e.preventDefault();
  });

  return {
    upload, download, canDownload,
    owns: (id) => batches.some((b) => b.items?.some((item) => item.session === id)),
    retryNow: () => batches.forEach(wake),
    resumePaused: () => batches.filter((b) => b.state === "paused").forEach(resume),
  };
};
