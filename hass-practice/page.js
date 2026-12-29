"use strict";

const conversation = document.querySelector("#conversation");
const welcome = document.querySelector("#welcome");
const form = document.querySelector("#compose");
const message = document.querySelector("#message");
const status = document.querySelector("#status");
const file = document.querySelector("#file");
let busy = false;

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
    if (card.preview) button("Yes, change practice price", "yes", {id: card.preview}, "primary");
    if (card.undo) button("Undo practice change", "undo", {id: card.undo});
  }
  if (actions.childElementCount) row.append(actions);
  conversation.append(row);
}

async function respond(endpoint, body, image = false) {
  if (busy) return;
  busy = true;
  form.querySelector("button").disabled = true;
  status.textContent = image ? "Saving photo…" : "Checking the practice copy…";
  try {
    const response = await fetch(endpoint, {
      method: "POST",
      headers: {"Content-Type": image ? "image/jpeg" : "application/json"},
      body: image ? body : JSON.stringify(body),
    });
    const card = await response.json();
    if (response.ok && endpoint !== "upload") {
      for (const action of conversation.querySelectorAll(".actions")) action.remove();
    }
    show(card);
    conversation.lastElementChild.scrollIntoView({block: "end"});
    status.textContent = "";
  } catch {
    status.textContent = "The practice page lost its connection. Open it again to check the latest receipt.";
  } finally {
    busy = false;
    form.querySelector("button").disabled = false;
  }
}

form.addEventListener("submit", (event) => {
  event.preventDefault();
  const text = message.value.trim();
  if (busy || !text) return;
  show({text}, true);
  message.value = "";
  respond("turn", {text});
});

for (const example of document.querySelectorAll("[data-example]")) {
  example.addEventListener("click", () => {
    message.value = example.dataset.example;
    form.requestSubmit();
  });
}

file.addEventListener("change", async () => {
  const photo = file.files[0];
  file.value = "";
  if (busy || !photo) return;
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
    if (!jpeg) throw new Error("Photo requires conversion");
    await respond("upload", jpeg, true);
  } catch {
    status.textContent = "I couldn’t open that photo. Try a JPEG or PNG.";
  }
});

fetch("activity").then((response) => response.json()).then((cards) => {
  if (!conversation.childElementCount) {
    cards.forEach((card, index) => show(card, false, index === cards.length - 1));
  }
}).catch(() => {});
