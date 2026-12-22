"use strict";
// Queue buttons save in the background, so the page never reloads between decisions. Without this file they still work.
let saving = 0, lastGone = 0;
const saved = document.getElementById("saved");
const say = (text, bad) => { saved.textContent = text; saved.className = bad ? "bad" : ""; };

function count(queue, by) {
  document.querySelectorAll(`[data-count="${queue}"]`).forEach(n => { n.textContent = Math.max(0, Number(n.textContent) + by); });
}
function complain(item, text) {
  let note = item.querySelector(".problem");
  if (!note) item.firstElementChild.append(note = Object.assign(document.createElement("div"), {className: "problem bad"}));
  note.textContent = text;
}

document.addEventListener("submit", async e => {
  const form = e.target, item = form.closest(".item"), button = e.submitter;
  if (!item || !button) return;
  e.preventDefault();
  if (Date.now() - lastGone < 300) return;  // a double click must not decide the item that just moved up
  const queue = item.closest("section").dataset.queue, stays = button.value === "locate";
  const body = new URLSearchParams(new FormData(form, button));
  if (stays) button.disabled = true;
  else {
    const same = i => i?.querySelector(`button[value="${button.value}"]`);
    const siblings = [...item.parentElement.querySelectorAll(".item:not([hidden])")], at = siblings.indexOf(item);
    item.hidden = true;
    count(queue, -1);
    (same(siblings[at + 1]) || same(siblings[at - 1]))?.focus({preventScroll: true});
    lastGone = Date.now();
  }
  saving++;
  try {
    const r = await fetch(form.getAttribute("action"), {method: "POST", body, headers: {"X-Inline": "1"}});
    const answer = await r.json();
    if (!r.ok) throw new Error(typeof answer.detail === "string" ? answer.detail : "That didn't save.");
    say(answer.message);
    if (answer.done) {
      if (stays) { item.hidden = true; count(queue, -1); }
      item.remove();
    } else {
      back(item, queue, stays);
      complain(item, answer.message);
    }
  } catch (err) {
    back(item, queue, stays);
    const text = err instanceof TypeError || err instanceof SyntaxError ? "That didn't save. Reload the page, sign in if asked, and try again." : err.message;
    complain(item, text);
    say(text, true);
  } finally {
    saving--;
    button.disabled = false;
  }
  const section = document.querySelector(`section[data-queue="${queue}"]`);
  const left = Number(section.querySelector("[data-count]").textContent);
  if (!saving && left > 0 && !section.querySelector(".item")) location.reload();  // fetch the next batch
});
function back(item, queue, stays) {
  if (stays) return;
  item.hidden = false;
  count(queue, 1);
}
addEventListener("beforeunload", e => { if (saving) e.preventDefault(); });
