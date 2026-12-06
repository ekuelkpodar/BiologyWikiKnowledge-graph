/* Biology Knowledge Graph Explorer — a static, dependency-free single-page app.
   Data comes from data/graph.json (written by `python -m kg.export_site`). */
"use strict";

const REL_TEXT = {
  ADVISED: ["Doctoral students", "Doctoral advisors", "advised"],
  STUDENT_OF: ["Teachers", "Students", "was a student of"],
  INFLUENCED: ["Influenced", "Influenced by", "influenced"],
  EDUCATED_AT: ["Educated at", "People educated here", "was educated at"],
  EMPLOYED_BY: ["Employers", "People employed here", "was employed by"],
  WORKS_IN: ["Fields", "People working in this field", "works in"],
  RECEIVED: ["Awards", "Recipients", "received"],
  CITIZEN_OF: ["Citizenship", "Citizens", "is a citizen of"],
  BORN_IN: ["Born in", "People born here", "was born in"],
  DIED_IN: ["Died in", "People who died here", "died in"],
  LOCATED_IN: ["Located in", "Located here", "is located in"],
  AUTHORED: ["Notable works", "Authors", "wrote"],
  HAS_OCCUPATION: ["Occupations", "People with this occupation", "has the occupation"],
};
const CATEGORY_TEXT = {
  verified_biologist: "Verified biologist",
  fictional: "Fictional character",
  unverified: "Not enough evidence",
};
const SORTS = {
  influence: ["Influence score", (i) => G.P.inf[i], (v) => v.toFixed(2)],
  fame: ["Wikipedia editions", (i) => G.P.sl[i], (v) => `${fmt(v)} editions`],
  descendants: ["Academic descendants", (i) => G.P.des[i], (v) => `${fmt(v)} descendants`],
  degree: ["Connections", (i) => G.N.deg[i], (v) => `${fmt(v)} connections`],
  name: ["Name (A–Z)", null, null],
};
const PAGE = 50;

let G = null; // the loaded graph
const view = document.getElementById("view");
const tip = document.getElementById("tip");
const fmt = (n) => Number(n).toLocaleString("en-US");
const esc = (s) =>
  String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
const fold = (s) => String(s).normalize("NFD").replace(/[̀-ͯ]/g, "").toLowerCase();
const cssVar = (label) => `var(--c-${label.toLowerCase()})`;

/* ---------------------------------------------------------------- loading */

async function boot() {
  try {
    const res = await fetch("data/graph.json");
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    prepare(await res.json());
  } catch (err) {
    view.innerHTML = `<p class="status">Could not load the graph data (${esc(err.message)}).
      Build it with <code>make site</code> and serve the <code>web/dist</code> folder.</p>`;
    return;
  }
  mountQuickSearch();
  window.addEventListener("hashchange", route);
  route();
}

function prepare(raw) {
  const N = raw.nodes, P = raw.persons, E = raw.edges;
  const n = N.q.length, m = E.s.length;
  G = { raw, N, P, E, n, m, people: raw.people, labels: raw.labels, rels: raw.rels };
  G.rel = Object.fromEntries(raw.rels.map((r, i) => [r, i]));
  G.byQid = new Map(N.q.map((q, i) => [q, i]));
  G.folded = N.name.map(fold);
  G.out = Array.from({ length: n }, () => []);
  G.inn = Array.from({ length: n }, () => []);
  for (let e = 0; e < m; e++) {
    G.out[E.s[e]].push(e);
    G.inn[E.t[e]].push(e);
  }
  G.primary = N.lab.map((mask) => raw.labels.find((_, b) => mask & (1 << b)) || "Person");
  // rank of each person by influence (1 = highest)
  const ranked = [];
  for (let i = 0; i < G.people; i++) if (P.inf[i] != null) ranked.push(i);
  ranked.sort((a, b) => P.inf[b] - P.inf[a]);
  G.infRank = new Map(ranked.map((i, k) => [i, k + 1]));
  G.ranked = ranked;
}

const hasLabel = (i, label) => (G.N.lab[i] & (1 << G.labels.indexOf(label))) !== 0;
const labelsOf = (i) => G.labels.filter((_, b) => G.N.lab[i] & (1 << b));
const isPerson = (i) => i < G.people;

function targets(i, rel) {
  return G.out[i].filter((e) => G.E.r[e] === G.rel[rel]).map((e) => G.E.t[e]);
}
function sources(i, rel) {
  return G.inn[i].filter((e) => G.E.r[e] === G.rel[rel]).map((e) => G.E.s[e]);
}
const uniq = (xs) => [...new Set(xs)];
const mentorsOf = (i) => uniq([...sources(i, "ADVISED"), ...targets(i, "STUDENT_OF")]);
const studentsOf = (i) => uniq([...targets(i, "ADVISED"), ...sources(i, "STUDENT_OF")]);

function years(i) {
  if (!isPerson(i)) return "";
  const b = G.P.by[i], d = G.P.dy[i];
  if (b == null && d == null) return "";
  return `${b ?? "?"}–${d ?? ""}`;
}
function link(i, text) {
  return `<a href="#/e/${encodeURIComponent(G.N.q[i])}">${esc(text ?? G.N.name[i])}</a>`;
}
function typeChip(label) {
  return `<span class="chip"><span class="dot" style="background:${cssVar(label)}"></span>${esc(label)}</span>`;
}

/* ---------------------------------------------------------------- search */

function search(query, { limit = 8, filter = null } = {}) {
  const q = fold(query.trim());
  if (!q) return [];
  const hits = [];
  for (let i = 0; i < G.n; i++) {
    if (filter && !filter(i)) continue;
    const name = G.folded[i];
    const at = name.indexOf(q);
    if (at < 0) continue;
    const tier = name === q ? 0 : at === 0 ? 1 : name[at - 1] === " " ? 2 : 3;
    hits.push([tier, -(G.N.deg[i] || 0), i]);
  }
  hits.sort((a, b) => a[0] - b[0] || a[1] - b[1]);
  return hits.slice(0, limit).map((h) => h[2]);
}

/* A text input with a suggestion list. onPick receives the chosen node index. */
function autocomplete(host, { placeholder, label, onPick, filter = null, keepText = false }) {
  const id = `ac-${Math.random().toString(36).slice(2, 8)}`;
  host.classList.add("ac");
  host.innerHTML = `<input type="search" id="${id}" placeholder="${esc(placeholder)}" aria-label="${esc(label)}"
      autocomplete="off" role="combobox" aria-expanded="false" aria-controls="${id}-list">
    <ul class="ac-list" id="${id}-list" role="listbox" hidden></ul>`;
  const input = host.querySelector("input"), list = host.querySelector("ul");
  let hits = [], active = -1;
  const close = () => { list.hidden = true; input.setAttribute("aria-expanded", "false"); active = -1; };
  const pick = (i) => {
    input.value = keepText ? G.N.name[i] : "";
    close();
    onPick(i);
  };
  const paint = () => {
    list.innerHTML = hits.map((i, k) => {
      const sub = [G.primary[i], years(i), G.N.desc[i]].filter(Boolean).join(" · ");
      return `<li role="option" data-k="${k}" aria-selected="${k === active}">${esc(G.N.name[i])}<span class="sub">${esc(sub)}</span></li>`;
    }).join("");
    list.hidden = hits.length === 0;
    input.setAttribute("aria-expanded", String(hits.length > 0));
  };
  input.addEventListener("input", () => { hits = search(input.value, { filter }); active = -1; paint(); });
  input.addEventListener("keydown", (ev) => {
    if (ev.key === "ArrowDown" || ev.key === "ArrowUp") {
      if (!hits.length) return;
      ev.preventDefault();
      active = (active + (ev.key === "ArrowDown" ? 1 : -1) + hits.length) % hits.length;
      paint();
    } else if (ev.key === "Enter" && hits.length) {
      ev.preventDefault();
      pick(hits[Math.max(active, 0)]);
    } else if (ev.key === "Escape") close();
  });
  list.addEventListener("mousedown", (ev) => {
    const li = ev.target.closest("li");
    if (li) { ev.preventDefault(); pick(hits[Number(li.dataset.k)]); }
  });
  input.addEventListener("blur", close);
  return input;
}

function mountQuickSearch() {
  autocomplete(document.getElementById("quick"), {
    placeholder: "Search people, institutions, awards…",
    label: "Search the graph",
    onPick: (i) => { location.hash = `#/e/${G.N.q[i]}`; },
  });
}

/* ---------------------------------------------------------------- routing */

function parseHash() {
  const raw = location.hash.replace(/^#\/?/, "");
  const [path, qs = ""] = raw.split("?");
  return { parts: path.split("/").filter(Boolean).map(decodeURIComponent), params: new URLSearchParams(qs) };
}
function setParams(base, params) {
  const clean = new URLSearchParams();
  for (const [k, v] of params) if (v !== "" && v != null) clean.set(k, v);
  const qs = clean.toString();
  history.replaceState(null, "", `#/${base}${qs ? "?" + qs : ""}`);
}

function route() {
  const { parts, params } = parseHash();
  const page = parts[0] || "browse";
  const nav = { e: "browse" }[page] || page;
  document.querySelectorAll("nav a").forEach((a) => {
    if (a.dataset.nav === nav) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
  });
  hideTip();
  if (page === "e") renderEntity(parts[1]);
  else if (page === "rankings") renderRankings();
  else if (page === "path") renderPath(params);
  else if (page === "about") renderAbout();
  else renderBrowse(params);
  if (page !== "browse") window.scrollTo(0, 0);
}

/* ---------------------------------------------------------------- browse */

function facetOptions(rel, top = 200) {
  const counts = new Map();
  for (let e = 0; e < G.m; e++) {
    if (G.E.r[e] === G.rel[rel] && isPerson(G.E.s[e])) counts.set(G.E.t[e], (counts.get(G.E.t[e]) || 0) + 1);
  }
  return [...counts].sort((a, b) => b[1] - a[1]).slice(0, top)
    .map(([i, c]) => `<option value="${G.N.q[i]}">${esc(G.N.name[i])} (${fmt(c)})</option>`).join("");
}

function renderBrowse(params) {
  document.title = "Browse — Biology Knowledge Graph";
  const centuries = [];
  for (let c = 21; c >= 15; c--) centuries.push(`<option value="${c}">${c}th century</option>`);
  const schoolId = params.get("school");
  view.innerHTML = `
    <h1>Browse the graph</h1>
    <p class="muted">${fmt(G.people)} people and ${fmt(G.n - G.people)} institutions, places, awards, fields,
      occupations and works, joined by ${fmt(G.m)} relationships from Wikidata.</p>
    <form class="card filters" id="filters" onsubmit="return false">
      <div class="wide"><label for="f-q">Name contains</label><input type="search" id="f-q" name="q" placeholder="e.g. Darwin"></div>
      <div><label for="f-type">Type</label><select id="f-type" name="type">
        ${G.labels.map((l) => `<option value="${l}">${l}</option>`).join("")}</select></div>
      <div data-person><label for="f-century">Born in</label><select id="f-century" name="century">
        <option value="">Any century</option>${centuries.join("")}</select></div>
      <div data-person><label for="f-country">Citizenship</label><select id="f-country" name="country">
        <option value="">Any country</option>${facetOptions("CITIZEN_OF")}</select></div>
      <div data-person><label for="f-field">Field</label><select id="f-field" name="field">
        <option value="">Any field</option>${facetOptions("WORKS_IN")}</select></div>
      <div data-person><label for="f-gender">Gender</label><select id="f-gender" name="gender">
        <option value="">Any</option><option value="1">Female</option><option value="0">Male</option><option value="2">Other</option></select></div>
      <div><label for="f-sort">Sort by</label><select id="f-sort" name="sort"></select></div>
      <div data-person><label class="check"><input type="checkbox" name="bio" value="1"> Verified biologists only</label></div>
    </form>
    <div class="count-row"><div id="count" class="muted" role="status"></div><div id="school-note" class="small"></div></div>
    <ul class="results" id="results"></ul>
    <p><button id="more" hidden>Show more</button></p>`;

  const form = document.getElementById("filters");
  for (const [k, v] of params) {
    const el = form.elements[k];
    if (!el) continue;
    if (el.type === "checkbox") el.checked = v === "1"; else el.value = v;
  }
  let shown = PAGE;

  const refresh = (resetPage) => {
    if (resetPage) shown = PAGE;
    const f = Object.fromEntries(new FormData(form));
    const person = f.type === "Person";
    form.querySelectorAll("[data-person]").forEach((d) => { d.hidden = !person; });
    // sort options depend on the type
    const sortEl = form.elements.sort;
    const allowed = person ? Object.keys(SORTS) : ["degree", "name"];
    if (sortEl.dataset.for !== f.type) {
      const keep = allowed.includes(f.sort) ? f.sort : person ? (params.get("sort") || "fame") : "degree";
      sortEl.innerHTML = allowed.map((k) => `<option value="${k}">${SORTS[k][0]}</option>`).join("");
      sortEl.value = allowed.includes(keep) ? keep : allowed[0];
      sortEl.dataset.for = f.type;
      f.sort = sortEl.value;
    }

    const q = fold(f.q || "").trim();
    const country = person && f.country ? G.byQid.get(f.country) : null;
    const field = person && f.field ? G.byQid.get(f.field) : null;
    const start = person ? 0 : G.people, end = person ? G.people : G.n;
    const rows = [];
    for (let i = start; i < end; i++) {
      if (!hasLabel(i, f.type)) continue;
      if (q && !G.folded[i].includes(q)) continue;
      if (person) {
        if (f.century) {
          const by = G.P.by[i];
          if (by == null || Math.floor((by - 1) / 100) + 1 !== Number(f.century)) continue;
        }
        if (f.gender !== "" && f.gender != null && G.P.g[i] !== Number(f.gender)) continue;
        if (f.bio && G.P.bio[i] !== 1) continue;
        if (schoolId && String(G.P.sch[i]) !== schoolId) continue;
        if (country != null && !targets(i, "CITIZEN_OF").includes(country)) continue;
        if (field != null && !targets(i, "WORKS_IN").includes(field)) continue;
      }
      rows.push(i);
    }
    const [, key, show] = SORTS[f.sort];
    if (key) rows.sort((a, b) => (key(b) ?? -1) - (key(a) ?? -1) || G.folded[a].localeCompare(G.folded[b]));
    else rows.sort((a, b) => G.folded[a].localeCompare(G.folded[b]));

    document.getElementById("count").textContent =
      `${fmt(rows.length)} ${rows.length === 1 ? "result" : "results"}`;
    document.getElementById("school-note").innerHTML = schoolId && person
      ? `Showing the school of ${esc(G.raw.schools[schoolId] || "?")} · <a href="#/">clear</a>` : "";
    document.getElementById("results").innerHTML = rows.slice(0, shown).map((i) => {
      const v = key ? key(i) : null;
      const sub = [years(i), G.N.desc[i]].filter(Boolean).join(" · ");
      return `<li class="card"><span class="name">${link(i)}</span>
        <span class="metric">${v != null ? esc(show(v)) : ""}</span>
        ${sub ? `<span class="desc">${esc(sub)}</span>` : ""}</li>`;
    }).join("") || `<li class="muted">Nothing matches these filters.</li>`;
    document.getElementById("more").hidden = rows.length <= shown;

    const personOnly = ["century", "country", "field", "gender", "bio"];
    const keepParams = new URLSearchParams(Object.entries(f).filter(
      ([k, v]) => v && !(k === "type" && v === "Person") && (person || !personOnly.includes(k))));
    if (schoolId && person) keepParams.set("school", schoolId);
    setParams("", keepParams);
  };
  form.addEventListener("input", () => refresh(true));
  document.getElementById("more").addEventListener("click", () => { shown += PAGE; refresh(false); });
  refresh(true);
}

/* ---------------------------------------------------------------- entity */

const detailCache = new Map();
async function loadDetail(qid) {
  const shard = String(Number(qid.replace(/\D/g, "") || 0) % 64).padStart(2, "0");
  if (!detailCache.has(shard)) {
    detailCache.set(shard, fetch(`data/detail/${shard}.json`).then((r) => (r.ok ? r.json() : {})).catch(() => ({})));
  }
  return (await detailCache.get(shard))[qid] || {};
}

function edgeYears(e) {
  const a = G.E.a[e], b = G.E.b[e];
  if (a == null && b == null) return "";
  if (b == null || b === a) return String(a);
  return `${a ?? "?"}–${b}`;
}

function relationGroups(i) {
  const groups = [];
  for (const rel of G.rels) {
    const r = G.rel[rel];
    for (const [dir, list, other] of [[0, G.out[i], G.E.t], [1, G.inn[i], G.E.s]]) {
      const es = list.filter((e) => G.E.r[e] === r);
      if (!es.length) continue;
      const dated = es.some((e) => G.E.a[e] != null);
      es.sort((x, y) => dated
        ? (G.E.a[x] ?? 9999) - (G.E.a[y] ?? 9999)
        : (G.N.deg[other[y]] || 0) - (G.N.deg[other[x]] || 0));
      groups.push({ title: REL_TEXT[rel][dir], items: es.map((e) => [other[e], edgeYears(e)]) });
    }
  }
  return groups;
}

function groupHtml(g, k) {
  const CAP = 10;
  const li = ([j, yr]) => `<li>${link(j)}${yr ? ` <span class="yr">${esc(yr)}</span>` : ""}</li>`;
  const extra = g.items.length > CAP
    ? `<p class="small"><button class="linkish" data-expand="${k}">Show all ${fmt(g.items.length)}</button></p>` : "";
  return `<section class="card group"><h3>${esc(g.title)} <span class="muted">(${fmt(g.items.length)})</span></h3>
    <ul data-list="${k}">${g.items.slice(0, CAP).map(li).join("")}</ul>${extra}</section>`;
}

/* Nested list of mentors (up) or students (down), breadth-limited. */
function lineage(i, next, depth, seen, budget) {
  if (depth === 0) return "";
  const kids = next(i).filter((j) => !seen.has(j));
  if (!kids.length) return "";
  kids.sort((a, b) => (G.P.inf[b] || 0) - (G.P.inf[a] || 0));
  let html = "<ul>";
  let hidden = 0;
  for (const j of kids) {
    if (budget.left <= 0) { hidden++; continue; }
    budget.left--;
    seen.add(j);
    html += `<li>${link(j)} <span class="muted small">${esc(years(j))}</span>${lineage(j, next, depth - 1, seen, budget)}</li>`;
  }
  if (hidden) html += `<li class="muted small">and ${fmt(hidden)} more</li>`;
  return html + "</ul>";
}

function categoryChip(i) {
  const cat = G.raw.categories[G.P.cat[i]];
  if (cat == null) return "";
  const text = CATEGORY_TEXT[cat] || cat.replace(/_/g, " ").replace(/^./, (c) => c.toUpperCase());
  const conf = G.P.conf[i] != null ? ` · ${Math.round(G.P.conf[i] * 100)}% confidence` : "";
  const cls = G.P.bio[i] === 1 ? "good" : "warn";
  return `<span class="chip ${cls}" title="From the pipeline's biologist classifier">${esc(text)}${conf}</span>`;
}

function renderEntity(qid) {
  const i = G.byQid.get(qid);
  if (i == null) {
    view.innerHTML = `<h1>Not found</h1><p>No node with the id ${esc(qid)}. <a href="#/">Back to browse</a>.</p>`;
    return;
  }
  const name = G.N.name[i];
  document.title = `${name} — Biology Knowledge Graph`;
  const person = isPerson(i);
  const groups = relationGroups(i);
  const links = [`<a href="https://www.wikidata.org/wiki/${qid}" rel="noopener">Wikidata</a>`];
  if (person && G.P.wiki[i]) {
    links.push(`<a href="https://en.wikipedia.org/wiki/${encodeURIComponent(G.P.wiki[i].replace(/ /g, "_"))}" rel="noopener">Wikipedia</a>`);
  }
  if (G.N.lat[i] != null && G.N.lon[i] != null) {
    links.push(`<a href="https://www.openstreetmap.org/?mlat=${G.N.lat[i]}&mlon=${G.N.lon[i]}#map=9/${G.N.lat[i]}/${G.N.lon[i]}" rel="noopener">Map</a>`);
  }

  let tiles = "";
  if (person && G.P.inf[i] != null) {
    const sid = G.P.sch[i];
    tiles = `<div class="tiles">
      <div class="card tile"><div class="label">Influence score</div><div class="value">${G.P.inf[i].toFixed(2)}</div>
        <div class="note">Rank ${fmt(G.infRank.get(i))} of ${fmt(G.ranked.length)} · average is 1.00</div></div>
      <div class="card tile"><div class="label">Academic descendants</div><div class="value">${fmt(G.P.des[i])}</div>
        <div class="note">Students, their students, and so on</div></div>
      <div class="card tile"><div class="label">Academic generation</div><div class="value">${fmt(G.P.gen[i])}</div>
        <div class="note">Longest recorded chain of teachers above</div></div>
      <div class="card tile"><div class="label">School</div>
        <div class="value" style="font-size:17px"><a href="#/?school=${sid}&sort=influence">${esc(G.raw.schools[sid] || "—")}</a></div>
        <div class="note">Mentorship cluster, named after its top member</div></div>
    </div>`;
  }

  let lineageHtml = "";
  if (person) {
    const up = lineage(i, mentorsOf, 4, new Set([i]), { left: 40 });
    const down = lineage(i, studentsOf, 3, new Set([i]), { left: 60 });
    if (up || down) {
      lineageHtml = `<h2>Academic lineage</h2><div class="groups">
        ${up ? `<section class="card tree"><h3>Teachers and advisors, going back</h3>${up}</section>` : ""}
        ${down ? `<section class="card tree"><h3>Students, going forward</h3>${down}</section>` : ""}</div>`;
    }
  }

  view.innerHTML = `
    <div class="entity-head"><h1>${esc(name)}</h1></div>
    <p class="entity-head">${labelsOf(i).map(typeChip).join(" ")} ${person ? categoryChip(i) : ""}
      <span class="muted">${esc(years(i))}</span></p>
    ${G.N.desc[i] ? `<p class="lede">${esc(G.N.desc[i])}</p>` : ""}
    <p class="small">${links.join(" · ")} · <a href="#/path?from=${qid}">Find a path from here</a></p>
    <div id="detail"></div>
    ${tiles}
    <h2>Connections</h2>
    <div class="card graph" id="graph"></div>
    ${lineageHtml}
    <h2>All relationships <span class="muted">(${fmt(G.N.deg[i] || 0)})</span></h2>
    <div class="groups" id="groups">${groups.map(groupHtml).join("") || `<p class="muted">No relationships recorded.</p>`}</div>`;

  document.getElementById("groups").addEventListener("click", (ev) => {
    const btn = ev.target.closest("[data-expand]");
    if (!btn) return;
    const g = groups[Number(btn.dataset.expand)];
    document.querySelector(`[data-list="${btn.dataset.expand}"]`).innerHTML =
      g.items.map(([j, yr]) => `<li>${link(j)}${yr ? ` <span class="yr">${esc(yr)}</span>` : ""}</li>`).join("");
    btn.parentElement.remove();
  });
  drawNeighbourhood(document.getElementById("graph"), i);

  if (person) {
    loadDetail(qid).then((d) => {
      const host = document.getElementById("detail");
      if (!host || G.byQid.get(parseHash().parts[1]) !== i) return;
      const dates = [d.born && `Born ${d.born}`, d.died && `Died ${d.died}`].filter(Boolean).join(" · ");
      const flags = (d.flags || []).length
        ? `<p class="small muted">Data-quality flags: ${d.flags.map((f) => esc(f.replace(/_/g, " "))).join(", ")}</p>` : "";
      host.innerHTML = `${dates ? `<p class="small muted">${esc(dates)}</p>` : ""}
        ${d.intro ? `<p class="intro">${esc(d.intro)} <span class="muted small">(from Wikipedia)</span></p>` : ""}${flags}`;
    });
  }
}

/* ------------------------------------------------- neighbourhood drawing */

function pickNeighbours(i, cap) {
  // every relationship type gets a fair share, best-connected first
  const byRel = new Map();
  for (const [list, other] of [[G.out[i], G.E.t], [G.inn[i], G.E.s]]) {
    for (const e of list) {
      const key = G.E.r[e] * 2 + (other === G.E.t ? 0 : 1);
      if (!byRel.has(key)) byRel.set(key, []);
      byRel.get(key).push(other[e]);
    }
  }
  const queues = [...byRel.values()].map((q) => uniq(q).sort((a, b) => (G.N.deg[b] || 0) - (G.N.deg[a] || 0)));
  const chosen = new Set();
  let progressed = true;
  while (chosen.size < cap && progressed) {
    progressed = false;
    for (const q of queues) {
      while (q.length && chosen.has(q[0])) q.shift();
      if (q.length && chosen.size < cap) { chosen.add(q.shift()); progressed = true; }
    }
  }
  return [...chosen];
}

function drawNeighbourhood(host, centre) {
  const total = uniq([...G.out[centre].map((e) => G.E.t[e]), ...G.inn[centre].map((e) => G.E.s[e])]).length;
  if (!total) { host.innerHTML = `<p class="muted">This node has no connections.</p>`; return; }
  const CAP = 36;
  const ids = [centre, ...pickNeighbours(centre, CAP)];
  const pos = new Map(ids.map((id, k) => [id, k]));
  const links = [];
  const seen = new Set();
  for (const id of ids) {
    for (const e of G.out[id]) {
      const t = G.E.t[e];
      if (!pos.has(t)) continue;
      const key = id < t ? `${id}-${t}` : `${t}-${id}`;
      if (seen.has(key)) continue;
      seen.add(key);
      links.push({ a: pos.get(id), b: pos.get(t), e });
    }
  }

  // small force layout, run to rest before drawing
  const W = 900, H = 520, n = ids.length;
  const x = new Float64Array(n), y = new Float64Array(n);
  for (let k = 1; k < n; k++) {
    const ang = (2 * Math.PI * k) / (n - 1);
    x[k] = Math.cos(ang) * 200; y[k] = Math.sin(ang) * 150;
  }
  for (let step = 0; step < 300; step++) {
    const cool = 1 - step / 300;
    const dx = new Float64Array(n), dy = new Float64Array(n);
    for (let a = 0; a < n; a++) {
      for (let b = a + 1; b < n; b++) {
        let vx = x[a] - x[b], vy = (y[a] - y[b]) * 1.6; // squash: the canvas is wide
        const d2 = vx * vx + vy * vy + 0.01, f = 9000 / d2;
        vx *= f / Math.sqrt(d2); vy *= f / Math.sqrt(d2);
        dx[a] += vx; dy[a] += vy; dx[b] -= vx; dy[b] -= vy;
      }
    }
    for (const l of links) {
      const vx = x[l.b] - x[l.a], vy = y[l.b] - y[l.a];
      const d = Math.sqrt(vx * vx + vy * vy) + 0.01;
      const want = l.a === 0 || l.b === 0 ? 170 : 110;
      const f = (d - want) * 0.03;
      dx[l.a] += (vx / d) * f * 10; dy[l.a] += (vy / d) * f * 10;
      dx[l.b] -= (vx / d) * f * 10; dy[l.b] -= (vy / d) * f * 10;
    }
    for (let k = 1; k < n; k++) {
      const len = Math.sqrt(dx[k] * dx[k] + dy[k] * dy[k]) + 0.01, lim = 12 * cool + 0.5;
      x[k] += (dx[k] / len) * Math.min(len, lim);
      y[k] += (dy[k] / len) * Math.min(len, lim);
    }
  }
  // fit to the canvas
  let minX = 0, maxX = 0, minY = 0, maxY = 0;
  for (let k = 0; k < n; k++) { minX = Math.min(minX, x[k]); maxX = Math.max(maxX, x[k]); minY = Math.min(minY, y[k]); maxY = Math.max(maxY, y[k]); }
  const padX = 90, padY = 34;
  const sx = (W - 2 * padX) / Math.max(maxX - minX, 1), sy = (H - 2 * padY) / Math.max(maxY - minY, 1);
  const X = (k) => padX + (x[k] - minX) * sx, Y = (k) => padY + (y[k] - minY) * sy;

  const short = (s) => (s.length > 26 ? s.slice(0, 25) + "…" : s);
  const used = uniq(ids.map((id) => G.primary[id]));
  const svg = `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="Connections of ${esc(G.N.name[centre])}">
    <g>${links.map((l, k) => `<line class="edge" data-l="${k}" x1="${X(l.a).toFixed(1)}" y1="${Y(l.a).toFixed(1)}" x2="${X(l.b).toFixed(1)}" y2="${Y(l.b).toFixed(1)}"/>`).join("")}</g>
    <g>${ids.map((id, k) => `<g class="node${k === 0 ? " centre" : ""}" data-k="${k}" transform="translate(${X(k).toFixed(1)},${Y(k).toFixed(1)})">
        <circle r="${k === 0 ? 11 : 7}" fill="${cssVar(G.primary[id])}" tabindex="0" role="link" aria-label="${esc(G.N.name[id])}, ${esc(G.primary[id])}"/>
        <text y="${k === 0 ? 26 : 20}" text-anchor="middle">${esc(short(G.N.name[id]))}</text></g>`).join("")}</g>
  </svg>`;
  const note = total > CAP
    ? `Showing ${CAP} of ${fmt(total)} connected nodes, spread across relationship types. The full list is below.`
    : `All ${fmt(total)} connected nodes. Click a node to open it.`;
  host.innerHTML = `${svg}<div class="legend">${used.map((l) => `<span><span class="dot" style="background:${cssVar(l)}"></span>${l}</span>`).join("")}</div>
    <p class="small muted" style="margin:6px 0 0">${note}</p>`;

  const nodeEls = host.querySelectorAll(".node"), lineEls = host.querySelectorAll(".edge");
  const describe = (k) => {
    const id = ids[k];
    const rels = links.filter((l) => (l.a === k && l.b === 0) || (l.b === k && l.a === 0)).map((l) => {
      const e = l.e, rel = G.rels[G.E.r[e]];
      return `${G.N.name[G.E.s[e]]} ${REL_TEXT[rel][2]} ${G.N.name[G.E.t[e]]}`;
    });
    return `<strong>${esc(G.N.name[id])}</strong><br>${esc([G.primary[id], years(id)].filter(Boolean).join(" · "))}` +
      (rels.length ? `<br>${rels.map(esc).join("<br>")}` : "");
  };
  const focus = (k, ev) => {
    const near = new Set([k]);
    links.forEach((l, li) => {
      const hot = l.a === k || l.b === k;
      lineEls[li].classList.toggle("hot", hot);
      if (hot) { near.add(l.a); near.add(l.b); }
    });
    nodeEls.forEach((el, kk) => el.classList.toggle("dim", !near.has(kk)));
    const box = nodeEls[k].getBoundingClientRect();
    showTip(describe(k), ev && ev.clientX ? ev.clientX : box.right, ev && ev.clientY ? ev.clientY : box.bottom);
  };
  const blur = () => {
    lineEls.forEach((el) => el.classList.remove("hot"));
    nodeEls.forEach((el) => el.classList.remove("dim"));
    hideTip();
  };
  nodeEls.forEach((el, k) => {
    const go = () => { if (k !== 0) location.hash = `#/e/${G.N.q[ids[k]]}`; };
    el.addEventListener("mousemove", (ev) => focus(k, ev));
    el.addEventListener("mouseleave", blur);
    el.addEventListener("click", go);
    const c = el.querySelector("circle");
    c.addEventListener("focus", () => focus(k, null));
    c.addEventListener("blur", blur);
    c.addEventListener("keydown", (ev) => { if (ev.key === "Enter") go(); });
  });
}

function showTip(html, cx, cy) {
  tip.innerHTML = html;
  tip.hidden = false;
  const r = tip.getBoundingClientRect();
  tip.style.left = `${Math.max(8, Math.min(cx + 14, window.innerWidth - r.width - 8))}px`;
  tip.style.top = `${Math.max(8, Math.min(cy + 14, window.innerHeight - r.height - 8))}px`;
}
function hideTip() { tip.hidden = true; }

/* ---------------------------------------------------------------- rankings */

function rankTable(title, blurb, rows, valueHead, valueFmt = fmt) {
  const max = Math.max(...rows.map((r) => r.value), 1e-9);
  return `<section class="card"><h3>${esc(title)}</h3><p class="small muted">${esc(blurb)}</p>
    <div class="table-wrap"><table><thead><tr><th></th><th>Name</th><th class="num">${esc(valueHead)}</th><th aria-hidden="true"></th></tr></thead>
    <tbody>${rows.map((r, k) => `<tr><td class="rank">${k + 1}</td>
      <td>${r.html}${r.sub ? ` <span class="muted small">${esc(r.sub)}</span>` : ""}</td>
      <td class="num">${esc(valueFmt(r.value))}</td>
      <td class="barcell" aria-hidden="true"><div class="bar" style="width:${((r.value / max) * 100).toFixed(1)}%"></div></td></tr>`).join("")}
    </tbody></table></div></section>`;
}

function topPeople(metric, n) {
  const idx = [];
  for (let i = 0; i < G.people; i++) if (metric[i] != null && metric[i] > 0) idx.push(i);
  idx.sort((a, b) => metric[b] - metric[a] || G.folded[a].localeCompare(G.folded[b]));
  return idx.slice(0, n).map((i) => ({ html: link(i), sub: years(i), value: metric[i] }));
}
function topTargets(rel, n) {
  const counts = new Map();
  for (let e = 0; e < G.m; e++) if (G.E.r[e] === G.rel[rel]) counts.set(G.E.t[e], (counts.get(G.E.t[e]) || 0) + 1);
  return [...counts].sort((a, b) => b[1] - a[1]).slice(0, n).map(([i, c]) => ({ html: link(i), value: c }));
}

function renderRankings() {
  document.title = "Rankings — Biology Knowledge Graph";
  const sizes = new Map();
  for (let i = 0; i < G.people; i++) if (G.P.sch[i] != null) sizes.set(G.P.sch[i], (sizes.get(G.P.sch[i]) || 0) + 1);
  const schools = [...sizes].sort((a, b) => b[1] - a[1]).slice(0, 15).map(([sid, c]) => ({
    html: `<a href="#/?school=${sid}&sort=influence">School of ${esc(G.raw.schools[sid] || "?")}</a>`, value: c,
  }));
  const N = 15;
  view.innerHTML = `
    <h1>Rankings</h1>
    <p class="muted">Computed over the mentorship network: ${fmt(G.ranked.length)} of ${fmt(G.people)} people have a recorded
      advisor, teacher, student or influence. People without one are not ranked. Wikidata records these links unevenly,
      so read the lists as "best documented", not as a verdict.</p>
    <div class="rank-grid">
      ${rankTable("Most influential", "PageRank over advisor, teacher and influence links; the average person scores 1.00.", topPeople(G.P.inf, N), "Score", (v) => v.toFixed(2))}
      ${rankTable("Largest academic families", "Students, students of students, and so on.", topPeople(G.P.des, N), "Descendants")}
      ${rankTable("Largest schools", "Clusters of people linked by mentorship, named after their top member.", schools, "Members")}
      ${rankTable("Where people studied", "Institutions by number of people educated there.", topTargets("EDUCATED_AT", N), "People")}
      ${rankTable("Where people worked", "Institutions by number of people employed there.", topTargets("EMPLOYED_BY", N), "People")}
      ${rankTable("Most-awarded honours", "Awards by number of recipients in the graph.", topTargets("RECEIVED", N), "Recipients")}
      ${rankTable("Fields", "Fields by number of people working in them.", topTargets("WORKS_IN", N), "People")}
      ${rankTable("Birthplaces", "Places by number of people born there.", topTargets("BORN_IN", N), "People")}
    </div>`;
}

/* ---------------------------------------------------------------- path */

function shortestPath(from, to, allow) {
  const prev = new Int32Array(G.n).fill(-2), via = new Int32Array(G.n).fill(-1);
  prev[from] = -1;
  let frontier = [from];
  while (frontier.length && prev[to] === -2) {
    const next = [];
    for (const u of frontier) {
      for (const [list, other] of [[G.out[u], G.E.t], [G.inn[u], G.E.s]]) {
        for (const e of list) {
          const v = other[e];
          if (prev[v] !== -2 || !allow(e, v)) continue;
          prev[v] = u; via[v] = e;
          next.push(v);
        }
      }
    }
    frontier = next;
  }
  if (prev[to] === -2) return null;
  const steps = [];
  for (let v = to; v !== from; v = prev[v]) steps.push({ node: v, edge: via[v] });
  return steps.reverse();
}

function renderPath(params) {
  document.title = "Find a path — Biology Knowledge Graph";
  const state = { from: G.byQid.get(params.get("from")), to: G.byQid.get(params.get("to")), mode: params.get("mode") || "people" };
  view.innerHTML = `
    <h1>Find a path</h1>
    <p class="muted">The shortest chain of relationships between any two nodes — for example, how a living geneticist
      connects to Charles Darwin.</p>
    <div class="card">
      <div class="path-form">
        <div><label>From</label><div id="p-from"></div></div>
        <div><label>To</label><div id="p-to"></div></div>
        <div><label for="p-mode">Follow</label><select id="p-mode">
          <option value="people">Mentorship links only (advisor, teacher, influence)</option>
          <option value="specific">Also shared institutions, awards and works</option>
          <option value="all">Every relationship (often trivial: shared country or occupation)</option></select></div>
      </div>
      <div id="p-result" role="status"></div>
    </div>`;
  const mode = document.getElementById("p-mode");
  mode.value = state.mode;
  const mentorship = new Set(["ADVISED", "STUDENT_OF", "INFLUENCED"].map((r) => G.rel[r]));
  const generic = new Set(["HAS_OCCUPATION", "CITIZEN_OF", "LOCATED_IN", "WORKS_IN", "BORN_IN", "DIED_IN"].map((r) => G.rel[r]));
  const allow = {
    people: (e) => mentorship.has(G.E.r[e]),
    specific: (e) => !generic.has(G.E.r[e]),
    all: () => true,
  };
  const run = () => {
    const out = document.getElementById("p-result");
    const p = new URLSearchParams();
    if (state.from != null) p.set("from", G.N.q[state.from]);
    if (state.to != null) p.set("to", G.N.q[state.to]);
    if (state.mode !== "people") p.set("mode", state.mode);
    setParams("path", p);
    if (state.from == null || state.to == null) { out.innerHTML = `<p class="muted" style="margin:14px 0 0">Pick two nodes to connect.</p>`; return; }
    if (state.from === state.to) { out.innerHTML = `<p class="muted" style="margin:14px 0 0">Those are the same node.</p>`; return; }
    const steps = shortestPath(state.from, state.to, allow[state.mode]);
    if (!steps) {
      out.innerHTML = `<p style="margin:14px 0 0">No path found with these links. Try a wider "Follow" setting.</p>`;
      return;
    }
    let html = `<p style="margin:14px 0 0"><strong>${steps.length} ${steps.length === 1 ? "step" : "steps"}</strong></p>
      <ol class="chain"><li>${link(state.from)} <span class="muted small">${esc(years(state.from))}</span></li>`;
    for (const s of steps) {
      const e = s.edge, rel = G.rels[G.E.r[e]], yr = edgeYears(e);
      html += `<li class="hop">${esc(G.N.name[G.E.s[e]])} ${REL_TEXT[rel][2]} ${esc(G.N.name[G.E.t[e]])}${yr ? ` (${esc(yr)})` : ""}</li>
        <li>${link(s.node)} <span class="muted small">${esc(isPerson(s.node) ? years(s.node) : G.primary[s.node])}</span></li>`;
    }
    out.innerHTML = html + "</ol>";
  };
  const mk = (id, key, placeholder) => {
    const input = autocomplete(document.getElementById(id), {
      placeholder, label: placeholder, keepText: true, onPick: (i) => { state[key] = i; run(); },
    });
    if (state[key] != null) input.value = G.N.name[state[key]];
  };
  mk("p-from", "from", "Start: a person or anything else");
  mk("p-to", "to", "End: a person or anything else");
  mode.addEventListener("change", () => { state.mode = mode.value; run(); });
  run();
}

/* ---------------------------------------------------------------- about */

function renderAbout() {
  document.title = "About — Biology Knowledge Graph";
  const byLabel = G.labels.map((l) => [l, G.N.lab.filter((mask) => mask & (1 << G.labels.indexOf(l))).length]);
  const byRel = G.rels.map((r, k) => [r, G.E.r.filter((x) => x === k).length]);
  const verified = G.P.bio.filter((b) => b === 1).length;
  const rows = (pairs) => pairs.sort((a, b) => b[1] - a[1]).map(([k, v]) => `<tr><td>${esc(k)}</td><td class="num">${fmt(v)}</td></tr>`).join("");
  view.innerHTML = `
    <h1>About this graph</h1>
    <p class="intro">A knowledge graph of people whom Wikidata tags as biologists, with the institutions, awards, fields,
      places and works connected to them. A pipeline cleans the raw list, enriches it from Wikidata and Wikipedia,
      checks whether each person really is a biologist, and computes the influence and lineage numbers shown here.</p>
    <p class="intro">The <em>biologist</em> tag alone proves little: ${fmt(verified)} of the ${fmt(G.people)} people here pass the
      pipeline's check. The rest are mentors and students pulled in by a relationship, people with too little evidence,
      and some who are plainly something else. Each person's page shows the verdict and its confidence.</p>
    <h2>Download the data</h2>
    <p><a href="download/biokg-graph.zip">biokg-graph.zip</a> — nodes and relationships as Parquet and CSV, the RDF/OWL
      ontology, and the RDF export when it was built. Node ids are Wikidata QIDs.</p>
    <h2>What is in it</h2>
    <div class="rank-grid">
      <section class="card"><div class="table-wrap"><table><thead><tr><th>Node type</th><th class="num">Count</th></tr></thead><tbody>${rows(byLabel)}</tbody></table></div></section>
      <section class="card"><div class="table-wrap"><table><thead><tr><th>Relationship</th><th class="num">Count</th></tr></thead><tbody>${rows(byRel)}</tbody></table></div></section>
    </div>
    <h2>Sources and licences</h2>
    <p class="intro">Structured facts come from <a href="https://www.wikidata.org/" rel="noopener">Wikidata</a> (CC0). Introductions
      come from <a href="https://en.wikipedia.org/" rel="noopener">English Wikipedia</a> (CC BY-SA 4.0). Wikidata's coverage is
      uneven, so a missing advisor or award usually means it is not recorded, not that it does not exist.</p>`;
}

boot();
