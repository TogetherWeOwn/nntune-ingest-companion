const CHUNK_BYTES = 32 * 1024 * 1024;
const TRACK_BYTES = 1024 * 1024 * 1024;
const REVIEW_MS = 5 * 60 * 1000;
const RETRIES = 6;
const RETRY_MS = 5000;
// The container can take several 15-second heartbeats to notice a cancelled preparation.
const CLEANUP_MS = 2 * 60 * 1000;
// The drop box still holds every accepted chunk after these, so the same request can be sent again.
const RETRY_CODES = [
  "request_busy",
  "container_unavailable",
  "incomplete_body",
  "prepare_timeout",
];
const byId = (id) => document.getElementById(id);
const drop = byId("drop");
const folder = byId("folder");
const files = byId("files");
const status = byId("status");
const tracks = byId("tracks");
const review = byId("review");
const prepared = byId("prepared");
const start = byId("start");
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
    const page = await new Promise((resolve, reject) =>
      reader.readEntries(resolve, reject),
    );
    if (page.length === 0) break;
    for (const child of page) children.push(...(await readEntry(child)));
  }
  return children;
}

const fileList = (items) =>
  Array.from(items, (file) => ({
    file,
    path: file.webkitRelativePath || file.name,
  }));

async function select(read) {
  if (controller) return;
  controller = new AbortController();
  clearTimeout(reviewTimer);
  review.hidden = prepared.hidden = start.hidden = tracks.hidden = true;
  tracks.replaceChildren();
  status.textContent = "Reading album files…";
  try {
    const entries = await read();
    selection = entries
      .filter(
        ({ path }) =>
          /\.flac$/i.test(path) &&
          !path
            .split("/")
            .some((part) => part === "__MACOSX" || part.startsWith("._")),
      )
      .sort((a, b) =>
        a.path.localeCompare(b.path, undefined, { numeric: true }),
      );
    if (!selection.length)
      throw new Error("Choose a folder or files containing FLAC tracks.");
    const size = selection.reduce((sum, { file }) => sum + file.size, 0);
    if (
      selection.length > 256 ||
      selection.some(({ file }) => !file.size || file.size > TRACK_BYTES) ||
      size > 2 * TRACK_BYTES
    ) {
      throw new Error(
        "An album can contain up to 256 tracks and 2 GiB. Each FLAC must be between 1 byte and 1 GiB.",
      );
    }
    status.textContent = `${trackCount(selection.length)} selected · ${(size / 1024 ** 2).toFixed(1)} MiB`;
    start.hidden = false;
  } catch (error) {
    selection = [];
    status.textContent = error.message;
  } finally {
    controller = undefined;
    folder.value = "";
    files.value = "";
  }
}

const trackCount = (count) => `${count} ${count === 1 ? "track" : "tracks"}`;

drop.addEventListener("dragover", (event) => {
  event.preventDefault();
  drop.setAttribute("data-dragging", "");
});
drop.addEventListener("dragleave", (event) => {
  if (!drop.contains(event.relatedTarget))
    drop.removeAttribute("data-dragging");
});
drop.addEventListener("drop", (event) => {
  event.preventDefault();
  drop.removeAttribute("data-dragging");
  const entries = Array.from(event.dataTransfer.items)
    .map((item) => item.webkitGetAsEntry?.())
    .filter(Boolean);
  const fallback = fileList(event.dataTransfer.files);
  void select(async () => {
    if (entries.length)
      return (await Promise.all(entries.map(readEntry))).flat();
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

const requestError = (result, fallback, lost) =>
  Object.assign(new Error(result?.reason || fallback), {
    retry: lost || RETRY_CODES.includes(result?.code),
  });

async function withRetry(signal, send) {
  for (let attempt = 0; ; attempt += 1) {
    try {
      return await send();
    } catch (error) {
      if (signal.aborted || !error.retry || attempt === RETRIES) throw error;
    }
    const message = status.textContent;
    status.textContent = "The upload was interrupted. Resuming…";
    await new Promise((resolve) => {
      setTimeout(resolve, RETRY_MS);
      signal.addEventListener("abort", resolve, { once: true });
    });
    signal.throwIfAborted();
    status.textContent = message;
  }
}

async function uploadTrack(batch, index, { file }, bar, signal) {
  const url = `${batch.url}/tracks/${index}`;
  for (let offset = 0; offset < file.size; offset += CHUNK_BYTES) {
    signal.throwIfAborted();
    const chunk = file.slice(offset, offset + CHUNK_BYTES);
    const digest = await crypto.subtle.digest(
      "SHA-256",
      await chunk.arrayBuffer(),
    );
    signal.throwIfAborted();
    const hash = Array.from(new Uint8Array(digest), (byte) =>
      byte.toString(16).padStart(2, "0"),
    ).join("");
    const opens = index === 0 && offset === 0 ? 1 : 0;
    await withRetry(signal, async () => {
      batch.unansweredOpens += opens;
      try {
        await sendChunk(url, chunk, {
          offset,
          size: file.size,
          hash,
          signal,
          bar,
        });
      } catch (error) {
        if (error.answered) batch.unansweredOpens -= opens;
        throw error;
      }
      batch.unansweredOpens -= opens;
    });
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
      else if (
        xhr.status === 200 &&
        xhr.response?.received === offset + chunk.size
      )
        resolve();
      else
        reject(
          Object.assign(
            requestError(
              xhr.response,
              "Upload failed. Check your Access session and try again.",
              xhr.status === 0,
            ),
            // The drop box has finished with this request. After a 5xx it may not have.
            { answered: xhr.status < 500 && Boolean(xhr.response?.code) },
          ),
        );
    });
    signal.addEventListener("abort", abort, { once: true });
    xhr.send(chunk);
  });
}

async function preparation(url, releaseId, signal) {
  const response = await fetch(url + "/prepare", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    signal,
    body: JSON.stringify({
      trackCount: selection.length,
      mb_release_id: releaseId,
    }),
  });
  if (
    !response.ok ||
    !response.headers.get("Content-Type")?.startsWith("application/x-ndjson")
  ) {
    const result = await response.json().catch(() => null);
    throw requestError(
      result,
      "Preparation failed. Check your Access session and try again.",
    );
  }
  let buffer = "";
  let result;
  for await (const chunk of response.body.pipeThrough(
    new TextDecoderStream(),
  )) {
    buffer += chunk;
    let newline;
    while ((newline = buffer.indexOf("\n")) >= 0) {
      const frame = JSON.parse(buffer.slice(0, newline));
      buffer = buffer.slice(newline + 1);
      if (frame.status !== "working") result = frame;
    }
  }
  if (!result)
    throw new Error("Preparation ended unexpectedly. Upload the album again.");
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
    detail.textContent = [
      candidate.edition,
      trackCount(candidate.tracks),
      candidate.id,
    ]
      .filter(Boolean)
      .join(" · ");
    row.append(button, detail);
    candidates.append(row);
  }
  releaseInput.value = "";
  review.hidden = false;
  reviewTimer = setTimeout(() => {
    if (review.contains(document.activeElement)) folder.focus();
    review.hidden = true;
    selection = [];
    status.textContent =
      "The review window expired. Choose the album again to retry.";
  }, REVIEW_MS);
}

// Resolves only when the drop box holds no audio for the batch and none can still arrive.
// A closed ID refuses a late first chunk, but the container can forget it.
async function deleteBatch({ url, unansweredOpens }) {
  const deadline = Date.now() + CLEANUP_MS;
  for (let backoff = 1000; ; backoff = Math.min(backoff * 2, 8000)) {
    const response = await fetch(url, {
      method: "DELETE",
      signal: AbortSignal.timeout(5000),
    }).catch(() => null);
    if (!response) throw new Error("The drop box did not answer.");
    const result = await response.json().catch(() => null);
    const absent =
      (response.status === 200 && result?.status === "cancelled") ||
      (response.status === 410 && result?.code === "batch_expired");
    if (absent && !unansweredOpens) return;
    const retryAfter = Number(response.headers.get("Retry-After")) * 1000 || 0;
    const wait = Math.max(backoff, retryAfter);
    if (
      (absent
        ? result.closed
        : !["request_busy", "container_unavailable"].includes(result?.code)) ||
      Date.now() + wait > deadline
    )
      throw new Error(
        absent
          ? "The first part got no reply and may still arrive."
          : result?.reason || "The drop box sent an unexpected reply.",
      );
    await new Promise((resolve) => setTimeout(resolve, wait));
  }
}

async function discardAlbum(batch, failure) {
  status.textContent = `${failure ?? "Cancelling album."} Deleting the uploaded audio…`;
  try {
    await deleteBatch(batch);
    status.textContent = failure ?? "Album cancelled.";
  } catch (error) {
    status.textContent = `${failure ?? "Cancellation is not confirmed."} Uploaded audio may still be in the drop box. It expires five minutes after the last part arrives, or later if a request is still running. Cause: ${error.message}`;
  }
}

function hideCancel() {
  if (document.activeElement === cancel) status.focus();
  cancel.hidden = true;
}

async function uploadAlbum(releaseId) {
  if (controller || !selection.length) return;
  clearTimeout(reviewTimer);
  if (
    document.activeElement === start ||
    review.contains(document.activeElement)
  )
    status.focus();
  review.hidden = start.hidden = true;
  tracks.replaceChildren();
  controller = new AbortController();
  const { signal } = controller;
  const batch = {
    url: "/api/batches/" + crypto.randomUUID(),
    // First chunks that were sent but got no definite reply. Each could still open the batch.
    unansweredOpens: 0,
  };
  cancel.hidden = false;
  folder.disabled = files.disabled = true;
  let needsReview = false;
  let receivedResult = false;
  try {
    status.textContent = releaseId
      ? "Sending the album again for the selected release…"
      : "Uploading FLAC tracks…";
    const bars = selection.map(renderTrack);
    tracks.hidden = false;
    for (const [index, entry] of selection.entries()) {
      await uploadTrack(batch, index, entry, bars[index], signal);
    }
    status.textContent = "Checking audio and matching the release…";
    const result = await withRetry(signal, () =>
      preparation(batch.url, releaseId, signal),
    );
    receivedResult = true;
    if (result.status === "needs-review") {
      needsReview = true;
      showReview(result);
    } else if (result.status === "prepared") {
      const cover = result.coverEmbedded
        ? "Cover art embedded."
        : "No eligible cover art found.";
      byId("prepared-title").textContent = result.release.title;
      byId("prepared-details").textContent = [
        result.release.artist,
        result.release.edition,
        trackCount(result.trackCount),
        cover,
      ]
        .filter(Boolean)
        .join(" · ");
      prepared.hidden = false;
      status.textContent = `Prepared ${trackCount(result.trackCount)}.`;
    } else {
      throw new Error(result.reason);
    }
  } catch (error) {
    hideCancel();
    // The drop box deletes the audio before it sends a final result.
    if (receivedResult) status.textContent = error.message;
    else await discardAlbum(batch, signal.aborted ? undefined : error.message);
  } finally {
    if (!needsReview) selection = [];
    controller = undefined;
    hideCancel();
    folder.disabled = files.disabled = false;
    if (needsReview && document.activeElement === status)
      byId("review-title").focus();
  }
}

start.addEventListener("click", () => void uploadAlbum());
cancel.addEventListener("click", () => controller?.abort());
byId("override").addEventListener("submit", (event) => {
  event.preventDefault();
  void uploadAlbum(releaseInput.value.toLowerCase());
});
