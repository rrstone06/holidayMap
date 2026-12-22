// Loads api/static/map.js without a browser and checks that every place a featured item appears says "Sponsored".
const fs = require("fs"), path = require("path"), vm = require("vm"), assert = require("assert");
class Node {
  constructor(tag) { this.tag = tag; this.children = []; this.dataset = {}; this.style = {}; this.own = ""; this.classList = {toggle() {}}; }
  append(...c) { this.children.push(...c); }
  replaceChildren(...c) { this.children = c; }
  get firstChild() { return this.children[0]; }
  set textContent(t) { this.own = t; this.children = []; }
  get textContent() { return this.own + this.children.map(c => typeof c === "string" ? c : c.textContent).join(" "); }
  setAttribute() {} focus() {} addEventListener() {}
}
const ids = {};
const context = {
  document: {createElement: t => new Node(t), getElementById: id => ids[id] ??= new Node(id), querySelectorAll: () => []},
  matchMedia: () => ({matches: true}), fetch: () => new Promise(() => {}), navigator: {}, console, Intl, Date, setTimeout, clearTimeout, innerHeight: 800,
};
vm.createContext(context);
const code = fs.readFileSync(path.join(__dirname, "../api/static/map.js"), "utf8");
vm.runInContext(code + `
  map = {getBounds: () => ({contains: () => true}), getZoom: () => 10, getSource: () => ({setData() {}}), easeTo() {}};
  season = "christmas";
  const base = {id: 1, region_id: 7, title: "Paid lights", venue_name: "Farm", city: "Cary", lat: 0, lng: 0, starts_at: "2026-12-01T18:00:00-05:00", tz: "America/New_York", featured: true};
  shows = [base, {...base, id: 2, title: "Free lights", featured: false}];
  regions = [{id: 7, seasons: ["christmas"], sponsors: [{id: 1, season: "christmas", name: "Acme"}]}];
  render(); select(base, false);
  globalThis.out = {list: $("lists").textContent, detail: $("detail").textContent, sponsor: $("sponsor").textContent, hidden: $("sponsor").hidden};
  select(shows[1], false); out.free = $("detail").textContent;
  regions[0].sponsors = []; render(); out.empty = $("sponsor").hidden && $("sponsor").textContent === "";`, context);
const {out} = context;
assert.match(out.list, /Paid lights\s+Sponsored/);
assert.strictEqual(out.list.match(/Sponsored/g).length, 1);
assert.match(out.detail, /Sponsored/);
assert.match(out.sponsor, /Presented by Acme\s+Sponsored/);
assert.strictEqual(out.hidden, false);
assert.doesNotMatch(out.free, /Sponsored/);
assert.ok(out.empty);
