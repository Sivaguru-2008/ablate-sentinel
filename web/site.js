"use strict";
const $ = selector => document.querySelector(selector);
const menu = $(".menu");
const links = $("#links");
function toggleMenu(open) {
  menu.setAttribute("aria-expanded", String(open));
  links.classList.toggle("open", open);
}
menu.onclick = () => toggleMenu(!links.classList.contains("open"));
document.addEventListener("click", event => {
  if (!menu.contains(event.target)) toggleMenu(false);
});
document.addEventListener("keydown", event => {
  if (event.key === "Escape" && links.classList.contains("open")) {
    toggleMenu(false);
    menu.focus();
  }
});

const dialog = $("#reader");
const body = $("#body");
let previous = "";
function openReader(id) {
  if (!/^(?:case-[A-F]|guide|trace|video)$/.test(id)) return false;
  const template = document.getElementById(id);
  if (!(template instanceof HTMLTemplateElement)) return false;
  body.replaceChildren(template.content.cloneNode(true));
  if (!dialog.open) dialog.showModal();
  dialog.scrollTop = 0;
  const film = body.querySelector("video");
  if (film) film.play().catch(() => { /* Browser controls remain available. */ });
  return true;
}
function route() {
  const id = location.hash.slice(1);
  if (openReader(id)) return;
  previous = location.hash;
  if (dialog.open) dialog.close();
}
window.addEventListener("hashchange", route);
dialog.addEventListener("click", event => {
  if (event.target === dialog) dialog.close();
});
dialog.addEventListener("close", () => {
  body.replaceChildren();
  if (location.hash !== previous)
    history.replaceState(null, "", previous || location.pathname + location.search);
});
$("#watch").onclick = event => {
  event.preventDefault();
  openReader("video");
};
route();

const result = $("#result");
const retries = [...document.querySelectorAll("[data-retry]")];
const submit = $("#retry");
const original = submit.innerHTML;
let selected = "B";
function render(done) {
  const view = document.getElementById((done ? "finished-" : "waiting-") + selected);
  result.replaceChildren(view.content.cloneNode(true));
  result.classList.remove("change");
  requestAnimationFrame(() => result.classList.add("change"));
  submit.dataset.done = String(done);
  if (done) submit.textContent = "Reset demo";
  else submit.innerHTML = original;
}
for (const button of retries) {
  button.onclick = () => {
    selected = button.dataset.retry;
    for (const other of retries) other.setAttribute("aria-pressed", String(other === button));
    render(false);
  };
}
submit.onclick = () => {
  const done = submit.dataset.done !== "true";
  render(done);
  if (done && result.getBoundingClientRect().bottom > innerHeight)
    result.scrollIntoView({block: "center", behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth"});
};
