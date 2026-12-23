"use strict";
const STYLE = "https://tiles.openfreemap.org/styles/fiord";
const BLANK = {version: 8, sources: {}, layers: [{id: "background", type: "background", paint: {"background-color": "#14213d"}}]};
const NC = [[-81.6, 34.8], [-78.0, 36.4]];
const SEASONS = {christmas: ["Christmas", 10, 20], halloween: ["Halloween", 9, 1], july4: ["July 4th", 5, 25]};  // name, start month (0-11), day
const LIST_MAX = 50;
const $ = id => document.getElementById(id);
const wide = matchMedia("(min-width: 768px)");
const calm = matchMedia("(prefers-reduced-motion: reduce)");

let map, regions = [], season, pins = [], shows = [], loaded = null, ticket = 0, pinTimer;

// Text from the API was scraped, so it only ever becomes text nodes.
function el(tag, props = {}, ...children) {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children.filter(c => c || c === 0));
  return node;
}
const plural = (n, one, many) => `${n.toLocaleString()} ${n === 1 ? one : many}`;
const say = text => { $("status").textContent = text; };

async function api(path) {
  const r = await fetch(path);
  if (!r.ok) throw new Error(r.status === 429 ? "Too many requests. Wait a minute, then try again." : "The map data didn't load. Try again in a minute.");
  return r.json();
}

// ---------- Words ----------
const day = (iso, tz) => new Intl.DateTimeFormat("en-US", {weekday: "short", month: "short", day: "numeric", timeZone: tz}).format(new Date(iso));
const dateOnly = text => day(`${text}T12:00:00Z`, "UTC");
// Midnight means the source gave a date but no time.
const clock = s => { const t = new Intl.DateTimeFormat("en-US", {hour: "numeric", minute: "2-digit", timeZone: s.tz}).format(new Date(s.starts_at)); return t === "12:00 AM" ? "" : t; };

function when(s) {
  if (!s.runs_until) return [day(s.starts_at, s.tz), clock(s)].filter(Boolean).join(", ");
  const start = new Date(s.starts_at) > new Date() ? `${day(s.starts_at, s.tz)} to ` : "Until ";
  return [start + dateOnly(s.runs_until), s.nightly_hours || (clock(s) && `from ${clock(s)}`)].filter(Boolean).join(", ");
}
function trouble(s) {
  if (s.show_status === "canceled") return "Canceled";
  if (s.show_status === "delayed") return "Delayed";
  if (s.show_status === "rain_date") return s.rain_date ? `Moved to ${dateOnly(s.rain_date)}` : "Postponed";
  return "";
}
// Paid placement is always labelled, whatever else the item says.
const tags = i => [i.featured && el("span", {className: "tag paid", textContent: "Sponsored"}), i.official && el("span", {className: "tag", textContent: "Official"})].filter(Boolean);
// Daily totals only: no cookie, no ID. A tap that isn't counted never gets in the visitor's way.
const counted = new Set();
function count(subject, id, event) {
  const key = `${subject} ${id} ${event}`;
  if (counted.has(key)) return;  // once per visit to the page
  counted.add(key);
  fetch("/stats", {method: "POST", keepalive: true, credentials: "omit", headers: {"Content-Type": "application/json"}, body: JSON.stringify({subject, id, event})}).catch(() => {});
}
const extras = p => [p.any_music_show && "Music show", p.any_candy && "Candy"].filter(Boolean).join(", ");

// ---------- Details ----------
function select(item, fly = true) {
  const isShow = "starts_at" in item;
  const lines = isShow
    ? [when(item), item.rain_date && item.show_status !== "rain_date" && `Rain date: ${dateOnly(item.rain_date)}`,
       item.title && item.title !== item.venue_name && item.venue_name, item.address, item.price_range, item.viewing_notes, item.parking_notes]
    : [`${plural(item.display_count, "decorated home", "decorated homes")} on this block`, item.city, extras(item),
       "The pin marks the block, not a house."];
  const close = el("button", {type: "button", textContent: "Close"});
  close.onclick = () => { $("detail").hidden = true; mark(null); };
  const title = isShow ? item.title || item.venue_name : item.street;
  const what = isShow ? ["listing", item.id] : ["block", item.block_id];
  const out = (event, text, href, className) => {
    const a = el("a", {className, textContent: text, target: "_blank", rel: item.featured ? "sponsored noopener" : "noopener", href});
    a.onclick = () => count(...what, event);
    return a;
  };
  count(...what, "view");
  $("detail").replaceChildren(
    el("h2", {textContent: title}),
    tags(item).length ? el("p", {}, ...tags(item)) : "",
    isShow && trouble(item) ? el("p", {className: "bad", textContent: trouble(item)}) : "",
    ...lines.filter(Boolean).map(t => el("p", {textContent: t})),
    item.last_checked_at ? el("p", {className: "sub", textContent: `Last checked ${day(item.last_checked_at)}`}) : "",
    el("div", {className: "row"},
      item.ticket_url && out("ticket", "Tickets", item.ticket_url, "go"),
      out("directions", "Directions", `https://www.google.com/maps/dir/?api=1&destination=${item.lat},${item.lng}`, item.ticket_url ? "go plain" : "go"),
      item.website_url && out("website", "Website", item.website_url, "go plain"), close));
  $("detail").hidden = false;
  open(true);
  $("body").scrollTop = 0;
  $("detail").focus({preventScroll: true});
  mark(item);
  if (fly) move({center: [item.lng, item.lat], zoom: Math.max(map.getZoom(), 14)});
}
function mark(item) {
  map.getSource("selected")?.setData(points(item ? [item] : []));
}

// ---------- List: the same places as the map, for keyboards and screen readers ----------
function row(item, title, sub, side, bad) {
  const b = el("button", {type: "button"}, el("span", {}, title, ...tags(item)), el("span", {className: "starts_at" in item ? "sub" : "count", textContent: side}),
    el("span", {className: bad ? "bad" : "sub", textContent: sub}));
  b.onclick = () => select(item);
  return el("li", {}, b);
}
function render() {
  const view = map.getBounds();
  const inView = list => list.filter(i => view.contains([i.lng, i.lat]));
  const s = inView(shows), p = inView(pins);
  const section = (title, items, make) => items.length ? [el("h2", {textContent: title}), el("ul", {}, ...items.slice(0, LIST_MAX).map(make)),
    items.length > LIST_MAX ? el("p", {className: "sub", textContent: `Showing ${LIST_MAX} of ${items.length}. Zoom in to see the rest.`}) : ""] : [];
  $("lists").replaceChildren(
    ...section("Shows and attractions", s, i => row(i, i.title || i.venue_name, trouble(i) || when(i), i.city || "", trouble(i))),
    ...section("Decorated blocks", p, i => row(i, i.street, [i.city, extras(i)].filter(Boolean).join(" · "), plural(i.display_count, "home", "homes"))));
  presented([...s, ...p]);
  const name = SEASONS[season][0];
  if (s.length || p.length) say(`${[s.length && plural(s.length, "show", "shows"), p.length && plural(p.length, "decorated block", "decorated blocks")].filter(Boolean).join(" and ")} in view`);
  else if (regions.some(r => r.seasons.includes(season))) say(`Nothing listed here yet for ${name}. Zoom out or pick another area.`);
  else say(live(season) ? `No ${name} places are listed yet. New ones are added every day.` : `${name} places appear ${starts(season)}.`);
}

// ---------- Season sponsor: the one for the area most places in view belong to ----------
function presented(places) {
  const box = $("sponsor"), tally = new Map();
  for (const i of places) tally.set(i.region_id, (tally.get(i.region_id) || 0) + 1);
  const [area] = [...tally].sort((a, b) => b[1] - a[1])[0] || [];
  const s = regions.find(r => r.id === area)?.sponsors.find(x => x.season === season);
  box.hidden = !s;
  if (!s) return box.replaceChildren();
  if (box.dataset.id === String(s.id) && box.firstChild) return;
  box.dataset.id = s.id;
  const inner = [s.logo && el("img", {src: s.logo, alt: "", height: 28}), el("span", {textContent: `Presented by ${s.name}`}), el("span", {className: "tag paid", textContent: "Sponsored"})].filter(Boolean);
  const link = s.link && el("a", {href: s.link, target: "_blank", rel: "sponsored noopener"}, ...inner);
  if (link) link.onclick = () => count("sponsor", s.id, "website");
  box.replaceChildren(...(link ? [link] : inner));
  count("sponsor", s.id, "view");
}

// ---------- Seasons ----------
function starts(key) {
  const [, m, d] = SEASONS[key], now = new Date();
  const next = new Date(now.getFullYear() + (now > new Date(now.getFullYear(), m, d) ? 1 : 0), m, d);
  return `from ${new Intl.DateTimeFormat("en-US", {month: "long", day: "numeric", year: "numeric"}).format(next)}`;
}
function live(key) {
  const now = new Date(), md = (now.getMonth() + 1) * 100 + now.getDate();
  return {christmas: md >= 1120 || md <= 106, halloween: md >= 1001 && md <= 1101, july4: md >= 625 && md <= 706}[key];
}
function firstSeason() {
  const keys = Object.keys(SEASONS);
  return keys.find(k => regions.some(r => r.seasons.includes(k))) || keys.find(live)
    || keys.sort((a, b) => new Date(starts(a).slice(5)) - new Date(starts(b).slice(5)))[0];
}

// ---------- Data ----------
const points = items => ({type: "FeatureCollection", features: items.map((i, n) => ({type: "Feature",
  geometry: {type: "Point", coordinates: [i.lng, i.lat]}, properties: {n, count: i.display_count || 0, paid: !!i.featured, off: i.show_status === "canceled"}}))});

async function loadPins() {
  const b = map.getBounds();
  if (loaded && loaded.season === season && loaded.box.contains(b.getSouthWest()) && loaded.box.contains(b.getNorthEast())) return render();
  const dx = (b.getEast() - b.getWest()) / 2, dy = (b.getNorth() - b.getSouth()) / 2, mine = ++ticket;
  const box = new maplibregl.LngLatBounds([Math.max(-180, b.getWest() - dx), Math.max(-90, b.getSouth() - dy)],
                                         [Math.min(180, b.getEast() + dx), Math.min(90, b.getNorth() + dy)]);
  try {
    const data = await api(`/pins?season=${season}&bbox=${box.toArray().flat().map(n => n.toFixed(5))}`);
    if (mine !== ticket) return;  // a newer view or season won
    pins = data.pins;
    loaded = data.truncated ? null : {season, box};
    map.getSource("blocks").setData(points(pins));
    render();
  } catch (e) { if (mine === ticket) say(e.message); }
}
async function setSeason(key) {
  season = key;
  pins = []; shows = []; loaded = null; ticket++;
  $("detail").hidden = true;
  mark(null);
  map.getSource("blocks").setData(points([]));
  map.getSource("shows").setData(points([]));
  document.querySelectorAll("[data-season]").forEach(b => b.setAttribute("aria-pressed", b.dataset.season === key));
  say("Loading…");
  try {
    const [free, paid] = await Promise.all([api(`/shows?season=${key}`), api(`/attractions?season=${key}`)]);
    if (season !== key) return;
    shows = [...paid.attractions, ...free.shows].filter(s => s.show_status !== "completed" && s.lat != null)
      .sort((a, b) => b.featured - a.featured || new Date(a.starts_at) - new Date(b.starts_at));
    map.getSource("shows").setData(points(shows));
  } catch (e) { return say(e.message); }
  await loadPins();
}

// ---------- Map ----------
const open = yes => {
  $("body").hidden = !yes;
  $("panel").classList.toggle("closed", !yes);
  $("toggle").setAttribute("aria-expanded", yes);
  $("toggle").textContent = yes ? "Hide list" : "Show list";
};
// Keeps places out from under the panel.
const padding = () => wide.matches ? {top: 40, bottom: 40, right: 40, left: 420}
  : {top: 30, left: 30, right: 30, bottom: Math.min($("panel").offsetHeight + 20, innerHeight * 0.6)};
const move = to => map.easeTo({...to, padding: {top: 0, bottom: 0, left: 0, right: 0},
  offset: wide.matches ? [190, 0] : [0, -$("panel").offsetHeight / 2], duration: calm.matches ? 0 : 600});
const fit = box => map.fitBounds(box, {padding: padding(), maxZoom: 14, duration: calm.matches ? 0 : 600});

function addLayers(font) {
  const empty = points([]);
  map.addSource("blocks", {type: "geojson", data: empty, cluster: true, clusterMaxZoom: 13, clusterRadius: 45,
    clusterProperties: {homes: ["+", ["get", "count"]]}});
  map.addSource("shows", {type: "geojson", data: empty});
  map.addSource("selected", {type: "geojson", data: empty});
  const homes = ["coalesce", ["get", "homes"], ["get", "count"]];
  const size = ["interpolate", ["linear"], homes, 1, 11, 10, 15, 100, 22, 1000, 30];
  map.addLayer({id: "glow", type: "circle", source: "blocks", paint: {"circle-color": "#ffd166", "circle-opacity": 0.25, "circle-blur": 0.7, "circle-radius": ["interpolate", ["linear"], homes, 1, 22, 10, 28, 100, 38, 1000, 48]}});
  map.addLayer({id: "blocks", type: "circle", source: "blocks", paint: {"circle-color": "#ffd166", "circle-radius": size, "circle-stroke-width": 2, "circle-stroke-color": "#0f1a30"}});
  if (font) map.addLayer({id: "counts", type: "symbol", source: "blocks", layout: {"text-field": ["to-string", homes], "text-font": font, "text-size": 13, "text-allow-overlap": true}, paint: {"text-color": "#2a1d00"}});
  map.addLayer({id: "shows", type: "circle", source: "shows", paint: {"circle-color": ["case", ["get", "off"], "#ffb4a9", "#7ee0c0"], "circle-radius": ["case", ["get", "paid"], 14, 9], "circle-stroke-width": 3, "circle-stroke-color": ["case", ["get", "paid"], "#ffffff", "#0f1a30"]}, layout: {"circle-sort-key": ["case", ["get", "paid"], 1, 0]}});
  map.addLayer({id: "selected", type: "circle", source: "selected", paint: {"circle-radius": 19, "circle-opacity": 0, "circle-stroke-width": 3, "circle-stroke-color": "#ffffff"}});
  map.on("click", async e => {
    const near = [[e.point.x - 8, e.point.y - 8], [e.point.x + 8, e.point.y + 8]];  // fingers are wider than pins
    const [hit] = map.queryRenderedFeatures(near, {layers: ["shows", "blocks"]});
    if (!hit) return;
    if (hit.properties.cluster) {
      const zoom = await map.getSource("blocks").getClusterExpansionZoom(hit.properties.cluster_id);
      return move({center: hit.geometry.coordinates, zoom});
    }
    select((hit.layer.id === "shows" ? shows : pins)[hit.properties.n], false);
  });
  for (const id of ["shows", "blocks"]) {
    map.on("mouseenter", id, () => { map.getCanvas().style.cursor = "pointer"; });
    map.on("mouseleave", id, () => { map.getCanvas().style.cursor = ""; });
  }
}

async function start() {
  const base = fetch(STYLE).then(r => r.ok ? r.json() : BLANK).catch(() => BLANK);  // pins still work without street tiles
  const known = api("/regions").then(d => d.regions).catch(() => []);
  const style = await base;
  map = new maplibregl.Map({container: "map", style, bounds: NC, fitBoundsOptions: {padding: padding()}, attributionControl: false,
    dragRotate: false, pitchWithRotate: false, maxZoom: 18, minZoom: 3});
  map.touchZoomRotate.disableRotation();
  map.addControl(new maplibregl.AttributionControl({compact: true}), "top-right");
  map.addControl(new maplibregl.NavigationControl({showCompass: false}), "bottom-right");
  map.getCanvas().setAttribute("aria-label", "Map of holiday displays. The list has the same places.");
  await new Promise(done => map.once("load", done));
  const text = style.layers.find(l => l.type === "symbol" && l.layout?.["text-font"]);
  addLayers(text?.layout["text-font"]);
  regions = await known;
  $("regions").replaceChildren(...regions.map(r => {
    const b = el("button", {type: "button", textContent: r.name});
    b.onclick = () => fit([r.bbox.slice(0, 2), r.bbox.slice(2)]);
    return b;
  }));
  document.querySelectorAll("[data-season]").forEach(b => { b.onclick = () => setSeason(b.dataset.season); });
  if (regions.length) map.fitBounds(regions.reduce((box, r) => box.extend(r.bbox.slice(0, 2)).extend(r.bbox.slice(2)), new maplibregl.LngLatBounds()),
    {padding: padding(), maxZoom: 13, duration: 0});
  await setSeason(firstSeason());
  map.on("moveend", () => { clearTimeout(pinTimer); pinTimer = setTimeout(loadPins, 200); });
}

$("toggle").onclick = () => open($("body").hidden);
$("near").onclick = () => {
  if (!navigator.geolocation) return say("This browser can't share your location.");
  say("Finding your location…");
  navigator.geolocation.getCurrentPosition(
    p => move({center: [p.coords.longitude, p.coords.latitude], zoom: 12}),
    () => say("Your location isn't available. You can still move the map or pick an area."), {timeout: 10000, maximumAge: 300000});
};
start().catch(e => { console.error(e); say("The map couldn't start in this browser. Try updating it."); });
