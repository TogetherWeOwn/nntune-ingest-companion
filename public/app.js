const CHUNK_BYTES = 32 * 1024 * 1024;
const TRACK_BYTES = 1024 * 1024 * 1024;
const REVIEW_MS = 5 * 60 * 1000;
const byId = (id) => document.getElementById(id);
const drop = byId("drop");
const folder = byId("folder");
const files = byId("files");
const status = byId("status");
const tracks = byId("tracks");
const review = byId("review");
const cancel = byId("cancel");
const releaseInput = byId("release-id");
let selection = [];
let controller;
let reviewTimer;

function entryFile(entry) {
  return new Promise((resolve, reject) => entry.file(resolve, reject));
}

async function readEntry(entry) {
  if (entry.isFile) {
    const file = await entryFile(entry);
    return [{ file, path: entry.fullPath.slice(1) }];
  }
  if (!entry.isDirectory) return [];
  const reader = entry.createReader();
  const children = [];
  // Chromium may return only the next 100 directory entries per call.
  for (;;) {
    const page = await new Promise((resolve, reject) => reader.readEntries(resolve, reject));
    if (page.length === 0) break;
    for (const child of page) children.push(...await readEntry(child));
  }
  return children;
}

const fileList = (items) => Array.from(items, (file) => ({ file, path: file.webkitRelativePath || file.name }));

async function select(read) {
  if (controller) return;
  controller = new AbortController();
  try {
    const entries = await read();
    controller = undefined;
    selection = entries.filter(({ path }) => /\.flac$/i.test(path)
      && !path.split("/").some((part) => part === "__MACOSX" || part.startsWith("._")))
      .sort((a, b) => a.path.localeCompare(b.path, undefined, { numeric: true }));
    clearTimeout(reviewTimer);
    review.hidden = true;
    if (!selection.length) throw new Error("Choose a folder or files containing FLAC tracks.");
    if (selection.length > 256 || selection.some(({ file }) => !file.size || file.size > TRACK_BYTES)
        || selection.reduce((sum, { file }) => sum + file.size, 0) > 2 * TRACK_BYTES) {
      throw new Error("An album can contain up to 256 tracks and 2 GiB. Each FLAC must be between 1 byte and 1 GiB.");
    }
    await uploadAlbum();
  } catch (error) {
    selection = [];
    controller = undefined;
    status.textContent = error.message;
  } finally {
    folder.value = "";
    files.value = "";
  }
}

drop.addEventListener("dragover", (event) => {
  event.preventDefault();
  drop.setAttribute("data-dragging", "");
});
drop.addEventListener("dragleave", (event) => {
  if (!drop.contains(event.relatedTarget)) drop.removeAttribute("data-dragging");
});
drop.addEventListener("drop", (event) => {
  event.preventDefault();
  drop.removeAttribute("data-dragging");
  const entries = Array.from(event.dataTransfer.items)
    .map((item) => item.webkitGetAsEntry?.()).filter(Boolean);
  const fallback = fileList(event.dataTransfer.files);
  void select(async () => {
    if (entries.length) return (await Promise.all(entries.map(readEntry))).flat();
    return fallback;
  });
});
for (const input of [folder, files]) {
  input.addEventListener("change", () => {
    const entries = fileList(input.files);
    if (entries.length) void select(() => entries);
  });
}

function renderTrack({ file, path }, index) {
  const row = document.createElement("li");
  const label = document.createElement("label");
  const bar = document.createElement("progress");
  bar.id = `track-${index}`;
  bar.max = file.size;
  bar.value = 0;
  label.htmlFor = bar.id;
  label.textContent = path;
  row.append(label, bar);
  tracks.append(row);
  return bar;
}

async function uploadTrack(url, { file }, bar, signal) {
  for (let offset = 0; offset < file.size; offset += CHUNK_BYTES) {
    signal.throwIfAborted();
    const chunk = file.slice(offset, offset + CHUNK_BYTES);
    const digest = await crypto.subtle.digest("SHA-256", await chunk.arrayBuffer());
    signal.throwIfAborted();
    const hash = Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0")).join("");
    await sendChunk(url, chunk, { offset, size: file.size, hash, signal, bar });
    bar.value = offset + chunk.size;
  }
}

function sendChunk(url, chunk, { offset, size, hash, signal, bar }) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    const abort = () => xhr.abort();
    xhr.open("PUT", url);
    xhr.responseType = "json";
    xhr.timeout = 11 * 60 * 1000;
    xhr.setRequestHeader("X-Chunk-Offset", String(offset));
    xhr.setRequestHeader("X-Track-Size", String(size));
    xhr.setRequestHeader("X-Chunk-SHA256", hash);
    xhr.upload.addEventListener("progress", ({ loaded }) => {
      bar.value = offset + Math.min(loaded, chunk.size - 1);
    });
    xhr.addEventListener("loadend", () => {
      signal.removeEventListener("abort", abort);
      if (signal.aborted) reject(signal.reason);
      else if (xhr.status === 200 && xhr.response?.received === offset + chunk.size) resolve();
      else reject(new Error(xhr.response?.reason || "Upload failed. Check your Access session and try again."));
    });
    signal.addEventListener("abort", abort, { once: true });
    xhr.send(chunk);
  });
}

async function preparation(url, releaseId, signal) {
  const response = await fetch(url + "/prepare", {
    method: "POST", headers: { "Content-Type": "application/json" }, signal,
    body: JSON.stringify({ trackCount: selection.length, releaseId }),
  });
  if (!response.ok || !response.headers.get("Content-Type")?.startsWith("application/x-ndjson")) {
    const result = await response.json().catch(() => null);
    throw new Error(result?.reason || "Preparation failed. Check your Access session and try again.");
  }
  let buffer = "";
  let result;
  for await (const chunk of response.body.pipeThrough(new TextDecoderStream())) {
    buffer += chunk;
    let newline;
    while ((newline = buffer.indexOf("\n")) >= 0) {
      const frame = JSON.parse(buffer.slice(0, newline));
      buffer = buffer.slice(newline + 1);
      if (frame.status !== "working") result = frame;
    }
  }
  if (!result) throw new Error("Preparation ended unexpectedly. Upload the album again.");
  return result;
}

function showReview(result) {
  status.textContent = "This album needs review.";
  byId("review-reason").textContent = result.reason;
  const candidates = byId("candidates");
  candidates.replaceChildren();
  for (const candidate of result.candidates) {
    const row = document.createElement("li");
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = `Use ${candidate.title} — ${candidate.artist}`;
    button.addEventListener("click", () => void uploadAlbum(candidate.id));
    const detail = document.createElement("div");
    detail.textContent = [candidate.edition, `${candidate.tracks} tracks`, candidate.id].filter(Boolean).join(" · ");
    row.append(button, detail);
    candidates.append(row);
  }
  releaseInput.value = "";
  review.hidden = false;
  reviewTimer = setTimeout(() => {
    review.hidden = true;
    selection = [];
    status.textContent = "The review window expired. Choose the album again to retry.";
  }, REVIEW_MS);
}

async function uploadAlbum(releaseId) {
  if (controller || !selection.length) return;
  clearTimeout(reviewTimer);
  review.hidden = true;
  tracks.replaceChildren();
  controller = new AbortController();
  const { signal } = controller;
  const url = "/api/batches/" + crypto.randomUUID();
  cancel.hidden = false;
  folder.disabled = files.disabled = true;
  let needsReview = false;
  let receivedResult = false;
  try {
    status.textContent = releaseId ? "Sending the album again for the selected release…" : "Uploading FLAC tracks…";
    const bars = selection.map(renderTrack);
    for (const [index, entry] of selection.entries()) {
      await uploadTrack(`${url}/tracks/${index}`, entry, bars[index], signal);
    }
    status.textContent = "Checking audio and matching the release…";
    const result = await preparation(url, releaseId, signal);
    receivedResult = true;
    if (result.status === "needs-review") {
      needsReview = true;
      showReview(result);
    } else if (result.status === "prepared") {
      const cover = result.coverEmbedded ? "Cover art embedded." : "No eligible cover art found.";
      status.textContent = `Prepared ${result.trackCount} track(s) for ${result.release.title}. ${cover} Prep-only mode.`;
    } else {
      throw new Error(result.reason);
    }
  } catch (error) {
    status.textContent = signal.aborted ? "Album cancelled." : error.message;
  } finally {
    if (!receivedResult) {
      await fetch(url, { method: "DELETE", signal: AbortSignal.timeout(5000) }).catch(() => {});
    }
    if (!needsReview) selection = [];
    controller = undefined;
    cancel.hidden = true;
    folder.disabled = files.disabled = false;
  }
}

cancel.addEventListener("click", () => controller?.abort());
byId("override").addEventListener("submit", (event) => {
  event.preventDefault();
  void uploadAlbum(releaseInput.value.toLowerCase());
});
