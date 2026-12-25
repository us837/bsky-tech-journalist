// Kuffer dashboard. All times are shown in India time, whatever the device is set to.
const IST_OFFSET = 330 * 60_000;
const MAX_CHARS = 300;
const TABS = {
  draft: "Drafts",
  scheduled: "Scheduled",
  posted: "Posted",
  failed: "Failed",
};
const EMPTY = {
  draft: "No drafts waiting. The bot adds new ones through the day.",
  scheduled: "Nothing scheduled. Approve a draft and it shows up here.",
  posted: "Nothing posted yet.",
  failed: "No failed posts.",
};

const $ = (selector, root = document) => root.querySelector(selector);
const segmenter = new Intl.Segmenter();
const cards = new Map(); // Post ID -> { element, post, dirty }
let posts = [];
let tab = TABS[location.hash.slice(1)] ? location.hash.slice(1) : "draft";

// --- Server ---
async function api(method, path, body, type) {
  const isFile = body instanceof Blob;
  let res;
  try {
    res = await fetch(`/api/${path}`, {
      method,
      headers: body ? { "Content-Type": isFile ? type : "application/json" } : {},
      body: isFile ? body : body && JSON.stringify(body),
    });
  } catch {
    throw new Error("No connection to Kuffer. Try again.");
  }
  const reply = await res.json().catch(() => ({}));
  if (res.status === 401 && path !== "login") showLogin();
  if (!res.ok) throw new Error(reply.error || `Kuffer returned an error (${res.status})`);
  return reply;
}

async function refresh() {
  ({ posts } = await api("GET", "posts"));
  $("#login").hidden = true;
  $("#app").hidden = false;
  render();
}

function showLogin() {
  $("#app").hidden = true;
  $("#login").hidden = false;
  $("#password").focus();
}

// --- Time ---
const toInput = (iso) => new Date(Date.parse(iso) + IST_OFFSET).toISOString().slice(0, 16);
const fromInput = (value) => new Date(Date.parse(`${value}:00Z`) - IST_OFFSET).toISOString();
const format = (iso, options) =>
  new Intl.DateTimeFormat("en-IN", { timeZone: "Asia/Kolkata", ...options }).format(new Date(iso));
const clock = (iso) => format(iso, { hour: "numeric", minute: "2-digit" });

function dayName(iso) {
  const day = (time) => Math.floor((time + IST_OFFSET) / 86_400_000);
  const away = day(Date.parse(iso)) - day(Date.now());
  const date = format(iso, { weekday: "long", day: "numeric", month: "long" });
  return { 0: `Today, ${date}`, 1: `Tomorrow, ${date}`, [-1]: `Yesterday, ${date}` }[away] ?? date;
}

// --- Messages ---
let toastTimer;
function toast(message, action, onAction) {
  const box = $("#toast");
  $("span", box).textContent = message;
  const button = $("button", box);
  button.hidden = !action;
  button.textContent = action || "";
  button.onclick = () => {
    box.hidden = true;
    onAction();
  };
  box.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (box.hidden = true), action ? 8000 : 4000);
}

/** Runs an action with its button disabled, then shows the new state. */
async function run(button, action) {
  if (button) button.disabled = true;
  try {
    await action();
    await refresh();
  } catch (error) {
    toast(error.message);
  } finally {
    if (button) button.disabled = false;
  }
}

// --- List ---
function tabOf(post) {
  // Once its time has passed, Buffer has posted it and there is nothing left to show.
  if (post.status === "in_buffer") return Date.parse(post.dueAt) > Date.now() ? "scheduled" : null;
  return post.status === "posting" ? "scheduled" : post.status;
}

function render() {
  const counts = Object.fromEntries(
    Object.keys(TABS).map((name) => [name, posts.filter((p) => tabOf(p) === name).length])
  );
  $("#tabs").replaceChildren(
    ...Object.entries(TABS)
      .filter(([name]) => name !== "failed" || counts.failed || tab === "failed")
      .map(([name, label]) => {
        const button = document.createElement("button");
        button.textContent = name === "posted" ? label : `${label} ${counts[name]}`;
        if (name === tab) button.setAttribute("aria-current", "true");
        button.onclick = () => {
          tab = name;
          history.replaceState(null, "", `#${name}`);
          render();
        };
        return button;
      })
  );

  const shown = posts.filter((p) => tabOf(p) === tab);
  if (tab === "posted") shown.sort((a, b) => b.postedAt.localeCompare(a.postedAt));
  const alive = new Set(posts.map((p) => p.id));
  for (const id of cards.keys()) if (!alive.has(id)) cards.delete(id);

  const nodes = [];
  let heading;
  for (const post of shown) {
    const day = dayName(post.postedAt || post.dueAt);
    if (day !== heading) {
      heading = day;
      const title = document.createElement("h2");
      const count = document.createElement("span");
      const sameDay = shown.filter((p) => dayName(p.postedAt || p.dueAt) === day).length;
      count.textContent = `${sameDay} ${sameDay === 1 ? "post" : "posts"}`;
      title.append(day, count);
      nodes.push(title);
    }
    nodes.push(cardFor(post));
  }
  if (!nodes.length) {
    const empty = document.createElement("p");
    empty.className = "empty";
    empty.textContent = EMPTY[tab];
    nodes.push(empty);
  }
  const main = $("#posts");
  // Moving a node would drop the cursor out of a field being typed in.
  if (nodes.length !== main.childNodes.length || nodes.some((n, i) => !same(n, main.childNodes[i]))) {
    main.replaceChildren(...nodes);
  }
}

const same = (a, b) => a === b || (a.tagName !== "ARTICLE" && a.isEqualNode(b));

function cardFor(post) {
  const known = cards.get(post.id);
  const overdue = post.status === "draft" && Date.parse(post.dueAt) <= Date.now();
  const version = JSON.stringify([post, overdue]);
  if (known && known.version === version) return known.element;
  // Keep unsaved typing, unless the post can no longer be edited.
  if (known?.dirty && ["draft", "scheduled", "failed"].includes(post.status)) {
    known.post = post;
    return known.element;
  }
  const card = buildCard(post, overdue);
  card.version = version;
  cards.set(post.id, card);
  return card.element;
}

function buildCard(post, overdue) {
  const element = $("#card").content.firstElementChild.cloneNode(true);
  const card = { element, post, dirty: false };
  const editable = ["draft", "scheduled", "failed"].includes(post.status);
  const text = $("textarea", element);
  const time = $(".when input", element);
  text.value = post.text;
  text.readOnly = !editable;
  time.value = toInput(post.dueAt);
  time.hidden = !editable;

  $(".state", element).textContent = {
    draft: overdue ? "This time has passed. Choose a new one." : "Not approved yet",
    scheduled: post.retryAt ? `Trying again at ${clock(post.retryAt)}` : "Will be posted",
    posting: "Posting now…",
    in_buffer: `${clock(post.dueAt)}. Approved in Buffer, which will post it. Change it there.`,
    failed: "Not posted",
    posted: post.postedAt && `Posted at ${clock(post.postedAt)}`,
  }[post.status];
  $(".state", element).classList.toggle("error", overdue);
  $(".error[hidden]", element).textContent = post.error || "";
  $(".content .error", element).hidden = !post.error;

  const count = () => {
    const length = [...segmenter.segment(text.value.trim())].length;
    $(".count", element).textContent = `${length} / ${MAX_CHARS}`;
    $(".count", element).classList.toggle("over", length > MAX_CHARS);
  };
  count();
  $(".count", element).hidden = !editable;

  const changes = () => ({
    ...(text.value !== post.text && { text: text.value }),
    ...(time.value !== toInput(post.dueAt) && { dueAt: time.value ? fromInput(time.value) : "" }),
  });
  const add = (parent, label, className, action) => {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = label;
    button.className = className;
    button.onclick = () => run(button, action);
    $(parent, element).append(button);
    return button;
  };
  const path = `posts/${post.id}`;
  const save = async (extra = {}) => {
    const body = { ...changes(), ...extra };
    if (Object.keys(body).length) await api("PATCH", path, body);
    card.dirty = false;
    card.version = null; // Rebuild from the saved state
  };

  if (editable) {
    if (post.status !== "scheduled") {
      add(".actions", "Approve", "primary", async () => {
        const due = time.value && fromInput(time.value);
        await save({ status: "scheduled", dueAt: due || "" });
        toast(`Approved for ${dayName(due).split(",")[0]} at ${clock(due)}`);
      });
    }
    const saveButton = add(".actions", "Save changes", "", async () => {
      await save();
      toast("Saved");
    });
    saveButton.hidden = true;
    const edited = () => {
      card.dirty = Object.keys(changes()).length > 0;
      saveButton.hidden = !card.dirty;
      count();
    };
    text.addEventListener("input", edited);
    time.addEventListener("input", edited);

    if (post.status === "scheduled") {
      add(".actions", "Back to drafts", "", () => save({ status: "draft" }));
    }
    add(".actions", "Post now", "", async () => {
      if (!confirm("Publish this post on Bluesky now?")) return;
      const { text: newText } = changes();
      if (newText !== undefined) await api("PATCH", path, { text: newText });
      await api("POST", `${path}/now`);
      card.dirty = false;
      card.version = null;
      toast("Posting now…");
      setTimeout(() => refresh().catch(() => {}), 4000);
    });
    add(".actions", "Delete", "quiet end", async () => {
      await api("DELETE", path);
      cards.delete(post.id);
      toast("Post deleted", "Undo", () => run(null, () => api("POST", `${path}/restore`)));
    });
  }
  if (post.uri) {
    const [, , did, , rkey] = post.uri.split("/");
    const link = document.createElement("a");
    link.className = "post-link";
    link.href = `https://bsky.app/profile/${did}/post/${rkey}`;
    link.target = "_blank";
    link.rel = "noopener";
    link.textContent = "View on Bluesky";
    $(".actions", element).append(link);
  }

  const image = $("img", element);
  const placeholder = $(".no-image", element);
  if (post.imageStatus === "done") {
    image.src = `/api/${path}/image?v=${post.imageVersion}`;
    image.alt = post.imageAlt || "Image without a description";
    image.title = post.imageAlt;
    image.hidden = false;
  } else {
    placeholder.textContent =
      post.status === "in_buffer"
        ? "See Buffer for its image"
        : editable && post.imageStatus === "needed"
          ? "The bot draws an image on its next run"
          : "No image";
    placeholder.hidden = false;
  }
  if (editable) {
    const has = post.imageStatus === "done";
    add(".image-actions", has ? "Replace" : "Upload", "quiet", async () => {
      const file = await chooseFile();
      if (file) await uploadImage(path, file);
    });
    if (post.imageStatus !== "needed") {
      add(".image-actions", has ? "Redraw" : "Draw one", "quiet", async () => {
        if (has && !confirm("Remove this image and have the bot draw a new one on its next run?")) return;
        await api("POST", `${path}/redraw`);
      });
    }
    if (has) {
      add(".image-actions", "Alt text", "quiet", async () => {
        const alt = prompt("Describe the image for people who can't see it:", post.imageAlt);
        if (alt !== null) await api("PATCH", path, { imageAlt: alt });
      });
    }
    if (post.imageStatus !== "none") {
      add(".image-actions", has ? "Remove" : "Don't draw", "quiet", () => api("DELETE", `${path}/image`));
    }
  }
  return card;
}

// --- Images ---
function chooseFile() {
  return new Promise((resolve) => {
    const input = document.createElement("input");
    input.type = "file";
    input.accept = "image/*";
    input.onchange = () => resolve(input.files[0]);
    input.oncancel = () => resolve(null);
    input.click();
  });
}

/** Shrinks any picture to what Bluesky accepts, then uploads it. */
async function uploadImage(path, file) {
  const bitmap = await createImageBitmap(file).catch(() => {
    throw new Error("This file could not be read as an image");
  });
  let scale = Math.min(1, 2000 / Math.max(bitmap.width, bitmap.height));
  for (let quality = 0.9; ; quality -= 0.15) {
    const canvas = document.createElement("canvas");
    canvas.width = Math.max(1, Math.round(bitmap.width * scale));
    canvas.height = Math.max(1, Math.round(bitmap.height * scale));
    const context = canvas.getContext("2d");
    context.fillStyle = "#fff"; // JPEG has no transparency
    context.fillRect(0, 0, canvas.width, canvas.height);
    context.drawImage(bitmap, 0, 0, canvas.width, canvas.height);
    const blob = await new Promise((done) => canvas.toBlob(done, "image/jpeg", quality));
    if (blob.size <= 950_000) {
      const alt = prompt("Describe the image for people who can't see it (optional):", "") ?? "";
      const query = new URLSearchParams({ width: canvas.width, height: canvas.height, alt });
      await api("PUT", `${path}/image?${query}`, blob, "image/jpeg");
      return;
    }
    if (quality < 0.6) {
      quality = 0.9;
      scale *= 0.7;
    }
  }
}

// --- Page ---
$("#login").onsubmit = async (event) => {
  event.preventDefault();
  const button = $("#login button");
  button.disabled = true;
  $("#login-error").textContent = "";
  try {
    await api("POST", "login", { password: $("#password").value });
    $("#password").value = "";
    await refresh();
  } catch (error) {
    $("#login-error").textContent = error.message;
  }
  button.disabled = false;
};

$("#logout").onclick = async () => {
  await api("POST", "logout").catch(() => {});
  location.reload();
};

$("#new").onclick = () => $("#compose").showModal();
$("#compose-cancel").onclick = () => $("#compose").close();
$("#compose form").onsubmit = (event) => {
  event.preventDefault();
  run($("#compose .primary"), async () => {
    const dueAt = new Date(Date.now() + 60 * 60_000).toISOString();
    await api("POST", "posts", { text: $("#compose textarea").value, dueAt });
    $("#compose textarea").value = "";
    $("#compose").close();
    tab = "draft";
  });
};

addEventListener("beforeunload", (event) => {
  if ([...cards.values()].some((card) => card.dirty)) event.preventDefault();
});

const update = () => {
  if (document.activeElement?.matches("textarea, input")) return; // Don't disturb typing
  if (!document.hidden && !$("#app").hidden) refresh().catch(() => {});
};
setInterval(update, 60_000);
document.addEventListener("visibilitychange", update);

refresh().catch((error) => {
  if ($("#login").hidden) toast(error.message);
});
