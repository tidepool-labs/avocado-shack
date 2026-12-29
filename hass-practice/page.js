"use strict";

const conversation = document.querySelector("#conversation");
const welcome = document.querySelector("#welcome");
const form = document.querySelector("#compose");
const message = document.querySelector("#message");
const status = document.querySelector("#status");
const file = document.querySelector("#file");
const attachment = document.querySelector("#attachment-status");
const remove = document.querySelector("#remove-photo");
let busy = false;
let attached = null;

function node(tag, text, cls) {
  const element = document.createElement(tag);
  if (text) element.textContent = text;
  if (cls) element.className = cls;
  return element;
}

function displayDate(value) {
  if (!value || /^\d{4}-\d{2}-\d{2}$/.test(value)) return value;
  const date = new Date(value);
  return new Intl.DateTimeFormat("en-US", {
    dateStyle: "medium", timeStyle: "short", timeZone: "America/Los_Angeles"
  }).format(date) + " Pacific";
}

function show(card, owner = false, interactive = true) {
  welcome.hidden = true;
  const row = node("li", "", owner ? "owner" : "hass");
  row.append(node("p", card.text));
  if (card.facts?.length) {
    const facts = node("dl");
    for (const fact of card.facts) {
      const entry = node("div");
      const value = node("dd", fact.value);
      value.append(node("small", [displayDate(fact.date), fact.source].filter(Boolean).join(" · ")));
      entry.append(node("dt", fact.label), value);
      facts.append(entry);
    }
    row.append(facts);
  }
  if (card.photo && /^(photo|upload)\/[A-Za-z0-9-]+$/.test(card.photo)) {
    const image = node("img");
    image.src = card.photo;
    image.alt = "Product photo in the practice copy";
    row.append(image);
  }
  const actions = node("div", "", "actions");
  function button(label, endpoint, body, cls) {
    const control = node("button", label, cls);
    control.type = "button";
    control.addEventListener("click", () => respond(endpoint, body));
    actions.append(control);
  }
  if (interactive) {
    for (const choice of card.choices || []) {
      button(choice.label, "select", {item: choice.item, field: choice.field});
    }
    if (card.preview) {
      const label = card.preview_kind === "listing" ? "Yes, save practice listing" : "Yes, change practice price";
      button(label, "yes", {id: card.preview}, "primary");
    }
    if (card.undo) button("Undo practice change", "undo", {id: card.undo});
    for (const undo of card.undos || []) button(undo.label, "undo", {id: undo.id});
    if (card.newest_drafts) button("Newest listings", "drafts", {before: null});
    if (card.older_drafts) button("Older listings", "drafts", {before: card.older_drafts});
  }
  if (actions.childElementCount) row.append(actions);
  conversation.append(row);
}

async function respond(endpoint, body, photo = null) {
  if (busy) return;
  busy = true;
  form.querySelector("button").disabled = true;
  status.textContent = photo ? "Preparing your photo…" : "Checking the practice copy…";
  try {
    if (photo) {
      body.photo = await encodePhoto(photo);
      status.textContent = "Checking the practice copy…";
    }
    const response = await fetch(endpoint, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(body),
    });
    const card = await response.json();
    if (response.ok) {
      for (const action of conversation.querySelectorAll(".actions")) action.remove();
      if (photo) setAttachment(null);
    }
    show(card);
    status.textContent = "";
    window.scrollTo(0, document.documentElement.scrollHeight);
  } catch (error) {
    status.textContent = error instanceof PhotoError
      ? "I couldn’t open that photo. Try a JPEG or PNG under 25 MB."
      : "The practice page lost its connection. Open it again to check the latest receipt.";
  } finally {
    busy = false;
    form.querySelector("button").disabled = false;
  }
}

form.addEventListener("submit", (event) => {
  event.preventDefault();
  const text = message.value.trim();
  if (busy || (!text && !attached)) return;
  show({text: attached ? (text || "Product photo") : text}, true);
  message.value = "";
  message.blur();
  respond(attached ? "upload" : "turn", {text}, attached);
});

for (const example of document.querySelectorAll("[data-example]")) {
  example.addEventListener("click", () => {
    message.value = example.dataset.example;
    form.requestSubmit();
  });
}

class PhotoError extends Error {}

async function encodePhoto(photo) {
  try {
    if (photo.size > 25_000_000) throw new Error("Upload too large");
    const bitmap = await createImageBitmap(photo);
    const scale = Math.min(1, 1280 / Math.max(bitmap.width, bitmap.height));
    const canvas = node("canvas");
    canvas.width = Math.max(1, Math.round(bitmap.width * scale));
    canvas.height = Math.max(1, Math.round(bitmap.height * scale));
    canvas.getContext("2d").drawImage(bitmap, 0, 0, canvas.width, canvas.height);
    bitmap.close();
    const jpeg = await new Promise((resolve) => canvas.toBlob(resolve, "image/jpeg", .82));
    if (!jpeg || jpeg.size > 2_000_000) throw new Error("Photo requires conversion");
    return await new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.addEventListener("load", () => resolve(reader.result.split(",")[1]));
      reader.addEventListener("error", reject);
      reader.readAsDataURL(jpeg);
    });
  } catch {
    throw new PhotoError();
  }
}

function setAttachment(photo) {
  attached = photo;
  attachment.textContent = photo ? "Photo attached. Add a caption or tap Send." : "Use product-only photos.";
  remove.hidden = !photo;
}

file.addEventListener("change", () => {
  if (!busy && file.files[0]) setAttachment(file.files[0]);
  file.value = "";
});
remove.addEventListener("click", () => { if (!busy) setAttachment(null); });

fetch("activity").then((response) => response.json()).then((cards) => {
  if (!conversation.childElementCount) {
    cards.forEach((card, index) => show(card, false, index === cards.length - 1));
  }
}).catch(() => {});
