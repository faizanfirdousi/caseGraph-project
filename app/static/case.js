// CaseGraph investigator views: Overview, Connections (graph, replay, path finder,
// explained connections) and the sidebar case list.
// Uses globals from app.js: el, wsPath, currentWsId, workspacesList, switchTab, openDocumentAtSpan.

const TYPE_COLORS = {
  Person: "#e8a87c",
  Organization: "#5cb8f0",
  Location: "#5eead4",
  Event: "#f87171",
  Product: "#b4a3f5",
};
const typeColor = t => TYPE_COLORS[t] || "#9a9a9a";

const PAGES = {
  overview: ["Overview", "What the documents establish, where they disagree, and what still rests on one source."],
  graph: ["Connections", "How the people, organizations, places and events are linked, and the sentence behind each link."],
  ask: ["Ask", "Answers cite the exact sentences they rely on, and every quote is checked against the document."],
  discrepancies: ["Contradictions", "Facts the sources report differently. Review each one."],
  snapshots: ["Changes", "What the case looked like at one point compared with another."],
  documents: ["Documents", "Everything in this case, with the claims extracted from each document."],
};

let ov = null;          // overview payload for the current case
let gd = null;          // graph payload for the current case
let dataWs = null;
let mainG = null;       // main graph controller
let miniG = null;       // overview graph controller
let snapIdx = -1;
let playTimer = null;

const human = s => String(s || "").replace(/_/g, " ").toLowerCase();
const cap = s => (s ? s.charAt(0).toUpperCase() + s.slice(1) : s);
const dayDate = s => {
  if (!s) return "?";
  const d = new Date(String(s).length <= 10 ? `${s}T00:00:00Z` : s);
  return isNaN(d) ? String(s).slice(0, 10) : d.toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" });
};
const when = s => {
  if (!s) return "?";
  const d = new Date(s);
  return isNaN(d) ? String(s) : d.toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
};
const trunc = (s, n) => (s && s.length > n ? `${s.slice(0, n - 1)}…` : s || "");
const sourcesText = n => (n <= 0 ? "no source found" : n === 1 ? "1 source" : `${n} independent sources`);

function bars(n) {
  const on = Math.min(3, Math.max(0, n));
  return el("span", { className: `bars ${n <= 1 ? "weak" : ""}` },
    [5, 8, 12].map((h, i) => el("i", { className: i < on ? "on" : "", style: { height: `${h}px` } })));
}

function support(n) {
  return el("span", { className: "row", style: { gap: "0" } }, [bars(n), sourcesText(n)]);
}

function openLink(src, label) {
  if (!src || !src.version_id) return null;
  return el("a", {
    href: "#",
    onClick: e => { e.preventDefault(); openDocumentAtSpan(src.version_id, src.char_start ?? null, src.char_end ?? null, src.claim_key || null); },
  }, label || "Open document");
}

function nodeById(id) { return (gd?.nodes || []).find(n => n.id === id); }
function nameOf(id) { return nodeById(id)?.name || id; }

async function ensureData(force) {
  if (!force && dataWs === currentWsId && ov && gd) return;
  const ws = currentWsId;
  const [o, g] = await Promise.all([
    fetch(wsPath("/overview")).then(r => r.json()),
    fetch(wsPath("/graph")).then(r => r.json()),
  ]);
  if (ws !== currentWsId) return;
  ov = o; gd = g; dataWs = ws;
  snapIdx = (gd.snapshots || []).length - 1;
}

// ------------------------------------------------------------------ chrome

function setPage(tab) {
  const [title, desc] = PAGES[tab] || PAGES.overview;
  document.getElementById("page-title").textContent = title;
  const ws = (typeof workspacesList !== "undefined" ? workspacesList : []).find(w => w.workspace_id === currentWsId);
  document.getElementById("page-sub").textContent = ws ? `${ws.name} · ${desc}` : desc;
  document.title = `${title} · CaseGraph`;
}

function renderCaseList() {
  const box = document.getElementById("case-list");
  const list = typeof workspacesList !== "undefined" ? workspacesList : [];
  box.replaceChildren(...list.map(w => el("div", {
    className: `case-item ${w.workspace_id === currentWsId ? "active" : ""}`,
    title: w.name,
    onClick: () => {
      if (w.workspace_id === currentWsId) return;
      const sel = document.getElementById("ws-select");
      sel.value = w.workspace_id;
      sel.dispatchEvent(new Event("change"));
    },
  }, [
    el("span", { className: "sdot", style: { background: w.workspace_id === currentWsId ? "#5cb8f0" : w.fictional ? "#eab308" : "#5f5f5f" } }),
    el("span", { className: "n" }, w.name),
  ])));
}

function fixNotice() {
  const ws = (workspacesList || []).find(w => w.workspace_id === currentWsId);
  const n = document.getElementById("notice-banner");
  if (ws && ws.fictional) { n.textContent = "FICTIONAL DEMO DATA"; n.style.display = ""; }
  else { n.textContent = ""; n.style.display = "none"; }
}

function onTabShown(tab) {
  setPage(tab);
  if (mainG) (tab === "graph" ? mainG.resume() : mainG.pause());
  if (miniG) (tab === "overview" ? miniG.resume() : miniG.pause());
  const menu = document.getElementById("case-menu");
  if (menu) menu.open = false;
}

async function onCaseChanged() {
  if (playTimer) togglePlay();
  if (mainG) { mainG.destroy(); mainG = null; }
  if (miniG) { miniG.destroy(); miniG = null; }
  ov = null; gd = null; dataWs = null;
  renderCaseList();
  fixNotice();
  const active = document.querySelector(".tabs .tab.active[data-tab]")?.dataset.tab || "overview";
  setPage(active);
  try { await ensureData(true); } catch (e) { return; }
  document.getElementById("nb-contra").textContent = ov?.stats?.contradictions ? String(ov.stats.contradictions) : "";
  document.getElementById("nb-docs").textContent = ov?.stats?.documents ? String(ov.stats.documents) : "";
  if (initialTab && PAGES[initialTab]) {
    const t = initialTab;
    initialTab = null;
    switchTab(t);
    return;
  }
  if (active === "overview") loadOverview();
  if (active === "graph") loadGraph();
}

// ------------------------------------------------------------------ graph renderer

function makeGraph(host, opts) {
  const mini = Boolean(opts.mini);
  const st = { hlN: new Set(), hlL: new Set(), cut: null, fresh: new Set(), freshAt: 0, sel: null };
  const shown = gd.nodes.filter(n => n.degree > 0);
  const maxDeg = Math.max(1, ...shown.map(n => n.degree));
  const nodes = shown.map(n => ({ id: n.id, name: n.name, type: n.type, deg: n.degree, disc: n.discrepancies, t: n.first_known_at }));
  const links = gd.edges.map(e => ({ id: e.id, source: e.source, target: e.target, type: e.type, n: e.independent_sources, t: e.first_known_at }));
  const radius = n => (mini ? 2.6 : 3.4) + (mini ? 4 : 6) * Math.sqrt(n.deg / maxDeg);
  const anyHl = () => st.hlN.size > 0 || st.hlL.size > 0;
  const known = t => !st.cut || !t || t <= st.cut;

  const fg = ForceGraph()(host)
    .width(host.clientWidth)
    .height(host.clientHeight)
    .backgroundColor("#1b1b1b")
    .graphData({ nodes, links })
    .autoPauseRedraw(false)
    .warmupTicks(120)
    .cooldownTicks(80)
    .minZoom(0.4)
    .maxZoom(6)
    .nodeVisibility(n => known(n.t))
    .linkVisibility(l => known(l.t))
    .nodeCanvasObject((n, ctx, s) => {
      const r = radius(n);
      const on = !anyHl() || st.hlN.has(n.id);
      ctx.globalAlpha = on ? 1 : 0.16;
      if (st.fresh.has(n.id)) {
        const p = ((Date.now() - st.freshAt) % 1400) / 1400;
        ctx.beginPath(); ctx.arc(n.x, n.y, r + 2 + p * 10, 0, 2 * Math.PI);
        ctx.strokeStyle = `rgba(92,184,240,${0.7 * (1 - p)})`; ctx.lineWidth = 1.2 / s * 1.5; ctx.stroke();
      }
      ctx.beginPath(); ctx.arc(n.x, n.y, r, 0, 2 * Math.PI);
      ctx.fillStyle = typeColor(n.type); ctx.fill();
      if (st.sel === n.id || (anyHl() && st.hlN.has(n.id))) {
        ctx.beginPath(); ctx.arc(n.x, n.y, r + 2.2, 0, 2 * Math.PI);
        ctx.strokeStyle = "#ececec"; ctx.lineWidth = 1.2; ctx.stroke();
      }
      if (n.disc && !mini) {
        ctx.beginPath(); ctx.arc(n.x + r * 0.75, n.y - r * 0.75, Math.max(1.6, r * 0.32), 0, 2 * Math.PI);
        ctx.fillStyle = "#ef4444"; ctx.fill();
        ctx.strokeStyle = "#1b1b1b"; ctx.lineWidth = 0.8; ctx.stroke();
      }
      const showLabel = mini ? n.deg >= maxDeg * 0.5 || st.hlN.has(n.id) : s > 0.9 || n.deg >= maxDeg * 0.4 || st.hlN.has(n.id);
      if (showLabel) {
        const fs = (mini ? 10 : 11.5) / s;
        ctx.font = `${fs}px Inter, system-ui, sans-serif`;
        ctx.textAlign = "center"; ctx.textBaseline = "top";
        ctx.fillStyle = on ? (st.hlN.has(n.id) ? "#ffffff" : "#c4c4c4") : "#8b8b8b";
        ctx.fillText(trunc(n.name, 28), n.x, n.y + r + 3 / s);
      }
      ctx.globalAlpha = 1;
    })
    .nodePointerAreaPaint((n, color, ctx) => {
      ctx.fillStyle = color; ctx.beginPath(); ctx.arc(n.x, n.y, radius(n) + 3, 0, 2 * Math.PI); ctx.fill();
    })
    .linkColor(l => (st.hlL.has(l.id) ? "#5cb8f0" : anyHl() ? "rgba(140,140,140,0.10)" : "rgba(160,160,160,0.32)"))
    .linkWidth(l => (st.hlL.has(l.id) ? 2 : 1))
    .linkLineDash(l => (l.n <= 1 ? [3, 2.5] : null))
    .linkDirectionalArrowLength(mini ? 0 : 3.2)
    .linkDirectionalArrowRelPos(1)
    .linkDirectionalParticles(l => (st.hlL.has(l.id) ? 3 : 0))
    .linkDirectionalParticleWidth(2.4)
    .linkDirectionalParticleSpeed(0.007)
    .linkDirectionalParticleColor(() => "#5cb8f0")
    .linkCanvasObjectMode(() => "after")
    .linkCanvasObject((l, ctx, s) => {
      if (mini) return;
      if (!(st.hlL.has(l.id) || (!anyHl() && s > 1.8))) return;
      const a = l.source, b = l.target;
      if (typeof a !== "object" || typeof b !== "object") return;
      const fs = 10 / s;
      const label = human(l.type);
      ctx.font = `${fs}px Inter, system-ui, sans-serif`;
      const w = ctx.measureText(label).width;
      const x = (a.x + b.x) / 2, y = (a.y + b.y) / 2;
      ctx.fillStyle = "#1b1b1b";
      ctx.fillRect(x - w / 2 - 2 / s, y - fs / 2 - 1.5 / s, w + 4 / s, fs + 3 / s);
      ctx.fillStyle = st.hlL.has(l.id) ? "#5cb8f0" : "#8b8b8b";
      ctx.textAlign = "center"; ctx.textBaseline = "middle";
      ctx.fillText(label, x, y);
    })
    .onNodeHover(n => { host.style.cursor = n ? "pointer" : "default"; })
    .onLinkHover(l => { host.style.cursor = l ? "pointer" : "default"; });

  fg.d3Force("charge").strength(mini ? -90 : -200).distanceMax(mini ? 90 : 150);
  fg.d3Force("link").distance(mini ? 38 : 70);
  let fitted = false;
  const maxFitZoom = mini ? 1.6 : 2.2;
  const fitAll = ms => {
    fg.zoomToFit(ms, mini ? 24 : 60);
    setTimeout(() => { if (fg.zoom() > maxFitZoom) fg.zoom(maxFitZoom, 200); }, ms + 30);
  };
  setTimeout(() => fitAll(0), 60);
  fg.onEngineStop(() => { if (!fitted) { fitted = true; fitAll(400); } });
  if (opts.onNode) fg.onNodeClick(n => opts.onNode(n.id));
  if (opts.onLink) fg.onLinkClick(l => opts.onLink(l.id));
  if (opts.onBackground) fg.onBackgroundClick(() => opts.onBackground());

  const refresh = () => {
    fg.linkDirectionalParticles(fg.linkDirectionalParticles());
    fg.nodeVisibility(fg.nodeVisibility());
    fg.linkVisibility(fg.linkVisibility());
  };
  const onResize = () => fg.width(host.clientWidth).height(host.clientHeight);
  window.addEventListener("resize", onResize);

  return {
    fg,
    highlight(nodeIds, linkIds, fit) {
      st.hlN = new Set(nodeIds);
      st.hlL = new Set(linkIds);
      links.forEach(l => {
        if (st.hlL.has(l.id)) {
          st.hlN.add(typeof l.source === "object" ? l.source.id : l.source);
          st.hlN.add(typeof l.target === "object" ? l.target.id : l.target);
        }
      });
      refresh();
      if (fit !== false && st.hlN.size) {
        fg.zoomToFit(500, 110, n => st.hlN.has(n.id));
        setTimeout(() => { if (fg.zoom() > 3) fg.zoom(3, 250); }, 560);
      }
    },
    select(id) { st.sel = id; },
    clear() { st.hlN = new Set(); st.hlL = new Set(); st.sel = null; refresh(); },
    neighbors(id) {
      return links.filter(l => (l.source.id || l.source) === id || (l.target.id || l.target) === id).map(l => l.id);
    },
    setCut(cut, prev) {
      st.cut = cut;
      st.fresh = new Set();
      if (prev) {
        nodes.forEach(n => { if (n.t && n.t > prev && (!cut || n.t <= cut)) st.fresh.add(n.id); });
        st.freshAt = Date.now();
      }
      refresh();
    },
    fit() { fg.zoomToFit(400, mini ? 16 : 50); },
    pause() { fg.pauseAnimation(); },
    resume() { onResize(); fg.resumeAnimation(); },
    destroy() {
      window.removeEventListener("resize", onResize);
      fg.pauseAnimation();
      if (typeof fg._destructor === "function") fg._destructor();
      host.replaceChildren();
    },
  };
}

function legend() {
  return [
    ...Object.entries(TYPE_COLORS).map(([t, c]) => el("span", null, [el("span", { className: "sdot", style: { background: c } }), t])),
    el("span", null, [el("span", { className: "lsolid" }), "2+ sources"]),
    el("span", null, [el("span", { className: "ldash" }), "1 source"]),
    el("span", null, [el("span", { className: "sdot", style: { background: "#ef4444" } }), "sources disagree"]),
  ];
}

// ------------------------------------------------------------------ overview

async function loadOverview() {
  if (!currentWsId) return;
  const box = document.getElementById("overview-body");
  if (!(dataWs === currentWsId && ov)) box.replaceChildren(el("div", { className: "empty" }, "Loading…"));
  try { await ensureData(false); } catch (e) {
    box.replaceChildren(el("div", { className: "card meta" }, "Could not load this case."));
    return;
  }
  const s = ov.stats || {};
  if (!s.documents) { box.replaceChildren(); return; }

  const stat = (label, value, hint, onClick) => el("div", { className: `stat ${onClick ? "click" : ""}`, onClick }, [
    el("div", { className: "stat-l" }, label),
    el("div", { className: "stat-v" }, String(value)),
    el("div", { className: "stat-h" }, hint),
  ]);
  const stats = el("div", { className: "stats" }, [
    stat("Documents", s.documents, `from ${s.publishers} publisher${s.publishers === 1 ? "" : "s"}`, () => switchTab("documents")),
    stat("Independent sources", s.independent_sources, "copies of one story count once"),
    stat("Connections", s.connections, `${s.corroborated_connections} backed by 2+ sources`, () => switchTab("graph")),
    stat("Contradictions", s.contradictions, s.contradictions ? "need review" : "none found", () => switchTab("discrepancies")),
    stat("Changed facts", s.changed_facts, "revised as reporting came in", () => switchTab("snapshots")),
  ]);

  // Connection map (mini graph)
  const graphHost = el("div", { className: "graph-box" });
  const mapCard = el("div", { className: "card", style: { marginBottom: "0" } }, [
    el("div", { className: "card-h" }, [
      el("div", null, [
        el("div", { className: "card-t" }, "Connection map"),
        el("div", { className: "card-s" }, `${s.entities} entities linked by ${s.connections} connections. Click any node to explore.`),
      ]),
      el("button", { className: "secondary mini", onClick: () => switchTab("graph") }, "Open"),
    ]),
    graphHost,
    el("div", { className: "legend" }, legend()),
  ]);

  // Who reported what (heatmap)
  const heatCard = el("div", { className: "card", style: { marginBottom: "0" } }, [
    el("div", { className: "card-t" }, "Who reported what"),
    el("div", { className: "card-s" }, "Facts and links per entity, by publisher. Gaps show what only some sources cover."),
    heatmap(),
  ]);

  const parts = [stats, el("div", { className: "grid-a" }, [mapCard, heatCard])];

  // Contradictions table
  if ((ov.contradictions || []).length) {
    parts.push(el("div", { className: "section-t" }, [
      "Contradictions",
      el("button", { className: "link", onClick: () => switchTab("discrepancies") }, `Review all ${s.contradictions} →`),
    ]));
    parts.push(el("div", { className: "table-wrap" }, el("table", null, [
      el("thead", null, el("tr", null, ["ID", "What", "Reported values", "Sources", "Status"].map(h => el("th", null, h)))),
      el("tbody", null, ov.contradictions.map((c, i) => el("tr", { className: "click", onClick: () => switchTab("discrepancies") }, [
        el("td", null, el("span", { className: "idc" }, [el("span", { className: "sdot", style: { background: "#ef4444" } }), `CTR-${String(i + 1).padStart(2, "0")}`])),
        el("td", null, [el("span", { style: { color: "var(--text)" } }, cap(human(c.predicate))), el("div", { className: "meta" }, c.subject)]),
        el("td", { className: "vs" }, [trunc(c.a.value_raw, 40), el("span", { className: "x" }, "vs"), trunc(c.b.value_raw, 40)]),
        el("td", { className: "sources-cell" }, `${c.a.publisher || "?"} · ${c.b.publisher || "?"}`),
        el("td", null, statusPill(c.review_status)),
      ]))),
    ])));
  }

  // Single-source connections
  if ((ov.single_source || []).length) {
    parts.push(el("div", { className: "section-t" }, [
      "Rests on one source",
      el("span", { className: "meta" }, `${s.single_source_connections} of ${s.connections} connections`),
    ]));
    parts.push(el("div", { className: "table-wrap" }, el("table", null, [
      el("thead", null, el("tr", null, ["ID", "Connection", "Source", "Support"].map(h => el("th", null, h)))),
      el("tbody", null, ov.single_source.map((e, i) => el("tr", { className: "click", onClick: () => focusEdge(e.id) }, [
        el("td", null, el("span", { className: "idc" }, [el("span", { className: "sdot", style: { background: "#eab308" } }), `LNK-${String(i + 1).padStart(2, "0")}`])),
        el("td", null, [el("span", { style: { color: "var(--text)" } }, e.sentence || `${e.from} ${human(e.type)} ${e.to}`),
          el("div", { className: "meta" }, `“${trunc(e.quote, 110)}”`)]),
        el("td", { className: "sources-cell" }, e.publisher || "?"),
        el("td", null, support(e.independent_sources)),
      ]))),
    ])));
  }

  // Timeline
  if ((ov.timeline || []).length > 1) {
    parts.push(el("div", { className: "section-t" }, [
      "How the case came together",
      el("button", { className: "link", onClick: () => { switchTab("graph"); setTimeout(togglePlay, 400); } }, "Replay on the map →"),
    ]));
    parts.push(el("div", { className: "table-wrap" }, el("table", null, [
      el("thead", null, el("tr", null, ["Batch", "Added to the case", "Document", "Publisher", "Published"].map(h => el("th", null, h)))),
      el("tbody", null, ov.timeline.flatMap((t, i) => t.arrived.map((d, j) => el("tr", { className: "click", onClick: () => openDocumentAtSpan(d.version_id, null, null, null) }, [
        el("td", null, j === 0 ? `#${i + 1}` : ""),
        el("td", { className: "sources-cell" }, j === 0 ? when(t.known_at) : ""),
        el("td", { style: { color: "var(--text)" } }, trunc(d.title || d.version_id, 90)),
        el("td", { className: "sources-cell" }, d.publisher || "?"),
        el("td", { className: "sources-cell" }, dayDate(d.published_at)),
      ])))),
    ])));
  }

  box.replaceChildren(...parts);
  if (miniG) { miniG.destroy(); miniG = null; }
  if (gd.nodes.some(n => n.degree > 0) && typeof ForceGraph === "function") {
    miniG = makeGraph(graphHost, { mini: true, onNode: id => focusEntity(id), onLink: id => focusEdge(id) });
  }
}

function statusPill(status) {
  const s = status || "unreviewed";
  const cls = s === "confirmed" ? "done" : s === "dismissed" ? "muted" : s === "needs_evidence" ? "warn" : "open";
  const label = s === "unreviewed" ? "Open" : cap(human(s));
  return el("span", { className: `status ${cls}` }, label);
}

function heatmap() {
  const pubs = new Map();
  const rows = [];
  const nodes = [...gd.nodes].sort((a, b) => (b.degree + b.claims.length) - (a.degree + a.claims.length)).slice(0, 9);
  nodes.forEach(n => {
    const counts = new Map();
    n.claims.forEach(c => { if (c.publisher) counts.set(c.publisher, (counts.get(c.publisher) || 0) + 1); });
    gd.edges.filter(e => e.source === n.id || e.target === n.id).forEach(e => {
      new Set(e.sources.map(x => x.publisher).filter(Boolean)).forEach(p => counts.set(p, (counts.get(p) || 0) + 1));
    });
    counts.forEach((v, p) => pubs.set(p, (pubs.get(p) || 0) + v));
    rows.push({ n, counts });
  });
  const cols = [...pubs.entries()].sort((a, b) => b[1] - a[1]).slice(0, 6).map(([p]) => p);
  if (!rows.length || !cols.length) return el("div", { className: "meta" }, "Not enough data yet.");
  const max = Math.max(1, ...rows.flatMap(r => cols.map(c => r.counts.get(c) || 0)));
  const shade = v => {
    if (!v) return "#262626";
    const k = v / max;
    return k > 0.75 ? "#5cb8f0" : k > 0.5 ? "#4593c4" : k > 0.25 ? "#346f96" : "#2a4f68";
  };
  const grid = el("div", { className: "heat", style: { gridTemplateColumns: `minmax(90px, 1.3fr) repeat(${cols.length}, minmax(0, 1fr))` } });
  rows.forEach(r => {
    grid.appendChild(el("div", { className: "hr", title: r.n.name }, r.n.name));
    cols.forEach(c => {
      const v = r.counts.get(c) || 0;
      grid.appendChild(el("div", { className: "hc", style: { background: shade(v) }, title: `${r.n.name} · ${c}: ${v}` }));
    });
  });
  grid.appendChild(el("div"));
  cols.forEach(c => grid.appendChild(el("div", { className: "hh", title: c }, trunc(c, 12))));
  return grid;
}

// ------------------------------------------------------------------ connections page

function panelSet(...items) {
  document.getElementById("graph-panel").replaceChildren(...items.flat().filter(x => x !== null && x !== undefined && x !== false));
}

function hubs() {
  return [...gd.nodes].filter(n => n.degree > 0).slice(0, 6);
}

function showIntro() {
  const s = ov?.stats || {};
  panelSet(
    el("div", { className: "p-title" }, "Explore the case"),
    el("div", { className: "p-sub" }, `${s.entities || 0} entities · ${s.connections || 0} connections · ${s.single_source_connections || 0} rest on one source`),
    el("ul", { className: "help" }, [
      el("li", null, "Click a node to see everything the documents say about it."),
      el("li", null, "Click a line to see the sentences that establish the connection."),
      el("li", null, "Use the path finder above to ask how two entities are linked."),
      el("li", null, "Press Replay to watch the case build up as documents arrived."),
    ]),
    el("div", { className: "p-sec" }, "Most connected"),
    ...hubs().map(n => el("div", { className: "sent", onClick: () => selectEntity(n.id) }, [
      el("div", { className: "sent-t" }, [el("span", { className: "sdot", style: { background: typeColor(n.type), marginRight: "8px" } }), el("b", null, n.name)]),
      el("div", { className: "sent-m" }, `${n.type} · ${n.degree} connection${n.degree === 1 ? "" : "s"}${n.discrepancies ? ` · sources disagree on ${n.discrepancies} fact${n.discrepancies === 1 ? "" : "s"}` : ""}`),
    ])),
  );
}

async function loadGraph() {
  if (!currentWsId) return;
  const host = document.getElementById("graph-canvas");
  host.style.width = "100%";
  host.style.height = "100%";
  try { await ensureData(false); } catch (e) {
    host.replaceChildren(el("div", { className: "empty" }, "Could not load the graph."));
    return;
  }
  renderControls();
  document.getElementById("graph-legend").replaceChildren(...legend());
  if (mainG) { mainG.resume(); pendingFocus(); return; }
  if (!gd.nodes.some(n => n.degree > 0)) {
    host.replaceChildren(el("div", { className: "empty" }, "No connections extracted yet."));
    showIntro();
    return;
  }
  mainG = makeGraph(host, {
    onNode: id => selectEntity(id),
    onLink: id => selectEdge(id),
    onBackground: () => { mainG.clear(); showIntro(); },
  });
  applyCut(false);
  if (!pendingFocus()) showIntro();
}

let pending = null;
let initialTab = new URLSearchParams(window.location.search).get("tab");
function pendingFocus() {
  if (!pending || !mainG) return false;
  const p = pending; pending = null;
  p();
  return true;
}

function renderControls() {
  const snaps = gd.snapshots || [];
  const slider = document.getElementById("time-slider");
  slider.max = Math.max(0, snaps.length - 1);
  slider.value = Math.max(0, snapIdx);
  slider.disabled = snaps.length < 2;
  document.getElementById("play-btn").disabled = snaps.length < 2;
  updateTimeLabel();
  const opts = [...gd.nodes].filter(n => n.degree > 0).sort((a, b) => a.name.localeCompare(b.name));
  ["path-from", "path-to"].forEach((id, i) => {
    const sel = document.getElementById(id);
    const prev = sel.value;
    sel.replaceChildren(new Option(i ? "Choose…" : "Choose…", ""));
    opts.forEach(n => sel.add(new Option(n.name, n.id)));
    sel.value = prev;
  });
}

function updateTimeLabel() {
  const snaps = gd?.snapshots || [];
  const label = document.getElementById("time-label");
  if (!snaps.length) { label.textContent = ""; return; }
  const i = Math.max(0, snapIdx);
  label.textContent = snaps.length < 2
    ? `Known as of ${when(snaps[i])}`
    : `Batch ${i + 1} of ${snaps.length} · known by ${when(snaps[i])}`;
}

function applyCut(markFresh) {
  if (!mainG) return;
  const snaps = gd.snapshots || [];
  const cut = snaps[Math.max(0, snapIdx)] || null;
  const prev = markFresh && snapIdx > 0 ? snaps[snapIdx - 1] : null;
  mainG.setCut(snapIdx >= snaps.length - 1 ? null : cut, prev);
  updateTimeLabel();
}

function toLatest() {
  const snaps = gd?.snapshots || [];
  if (snapIdx !== snaps.length - 1) {
    snapIdx = snaps.length - 1;
    document.getElementById("time-slider").value = snapIdx;
    applyCut(false);
  }
}

function togglePlay() {
  const btn = document.getElementById("play-btn");
  if (playTimer) { clearInterval(playTimer); playTimer = null; btn.textContent = "Replay"; return; }
  const snaps = gd?.snapshots || [];
  if (snaps.length < 2 || !mainG) return;
  mainG.clear(); showIntro();
  snapIdx = 0;
  document.getElementById("time-slider").value = 0;
  applyCut(false);
  btn.textContent = "Stop";
  playTimer = setInterval(() => {
    if (snapIdx >= snaps.length - 1) { togglePlay(); return; }
    snapIdx += 1;
    document.getElementById("time-slider").value = snapIdx;
    applyCut(true);
  }, 1700);
}

function sentenceNode(text, bold) {
  // Bold the entity names inside a plain-language sentence.
  if (!text) return bold.filter(Boolean).join(" → ");
  const names = bold.filter(Boolean).sort((a, b) => b.length - a.length);
  if (!names.length) return text;
  const parts = [];
  let rest = text;
  while (rest) {
    let best = -1, nm = null;
    names.forEach(n => { const i = rest.indexOf(n); if (i !== -1 && (best === -1 || i < best)) { best = i; nm = n; } });
    if (best === -1) { parts.push(rest); break; }
    if (best > 0) parts.push(rest.slice(0, best));
    parts.push(el("b", null, nm));
    rest = rest.slice(best + nm.length);
  }
  return parts;
}

function selectEntity(id) {
  const n = nodeById(id);
  if (!n || !mainG) return;
  if (playTimer) togglePlay();
  toLatest();
  mainG.select(id);
  mainG.highlight([id], mainG.neighbors(id), true);
  const edges = gd.edges.filter(e => e.source === id || e.target === id);
  const byPred = {};
  n.claims.forEach(c => { (byPred[c.predicate] = byPred[c.predicate] || []).push(c); });

  panelSet(
    el("div", { className: "row", style: { gap: "10px" } }, [
      el("span", { className: "sdot", style: { background: typeColor(n.type), width: "10px", height: "10px" } }),
      el("div", { className: "p-title" }, n.name),
    ]),
    el("div", { className: "p-sub" }, `${n.type} · first appears ${when(n.first_known_at)}`),
    n.discrepancies ? el("div", { className: "note", style: { borderColor: "rgba(239,68,68,.35)", color: "#fca5a5" } },
      `Sources disagree on ${n.discrepancies} fact${n.discrepancies === 1 ? "" : "s"} about ${n.name}.`) : null,
    el("div", { className: "row", style: { marginTop: "14px", gap: "8px" } }, [
      el("button", { className: "secondary mini", onClick: () => { document.getElementById("path-from").value = id; } }, "Path from here"),
      el("button", { className: "secondary mini", onClick: () => { document.getElementById("path-to").value = id; } }, "Path to here"),
      el("button", { className: "secondary mini", onClick: () => { document.getElementById("q-input").value = `What do the sources say about ${n.name}?`; switchTab("ask"); } }, "Ask about this"),
    ]),
    edges.length ? el("div", { className: "p-sec" }, `Connections · ${edges.length}`) : null,
    ...edges.map(e => {
      const src = e.sources.find(x => x.version_id) || {};
      return el("div", { className: "sent", onClick: () => selectEdge(e.id) }, [
        el("div", { className: "sent-t" }, sentenceNode(e.sentence, [nameOf(e.source), nameOf(e.target)])),
        el("div", { className: "sent-m" }, [support(e.independent_sources), src.publisher ? `· ${src.publisher}` : null]),
      ]);
    }),
    Object.keys(byPred).length ? el("div", { className: "p-sec" }, "What the documents say") : null,
    ...Object.entries(byPred).map(([pred, cs]) => {
      const distinct = new Set(cs.map(c => String(c.value || "").toLowerCase().trim()));
      return el("div", { className: "sent", style: { cursor: "default" } }, [
        el("div", { className: "row", style: { justifyContent: "space-between" } }, [
          el("span", { className: "sent-t" }, cap(human(pred))),
          distinct.size > 1 ? el("span", { className: "status warn" }, `${distinct.size} different values`) : null,
        ]),
        el("div", { className: "vals" }, cs.map(c => el("div", { className: "val" }, [
          el("span", null, [el("b", null, c.value || "?"), el("span", { className: "meta" }, ` · ${c.attributed_to || c.publisher || "?"}, ${dayDate(c.published_at)}`)]),
          openLink({ version_id: c.version_id, char_start: c.char_start, char_end: c.char_end, claim_key: c.claim_key }, "Source"),
        ]))),
      ]);
    }),
  );
}

function selectEdge(id) {
  const e = gd.edges.find(x => x.id === id);
  if (!e || !mainG) return;
  if (playTimer) togglePlay();
  toLatest();
  mainG.select(null);
  mainG.highlight([], [id], true);
  const srcs = e.sources.filter(s => s.version_id);
  const a = nodeById(e.source), b = nodeById(e.target);
  const disputed = [a, b].filter(x => x && x.discrepancies);
  panelSet(
    el("div", { className: "p-sec", style: { marginTop: "0" } }, "Connection"),
    el("div", { className: "story" }, sentenceNode(e.sentence, [a?.name, b?.name])),
    el("div", { className: "sent-m", style: { marginTop: "8px" } }, [support(e.independent_sources), `· first known ${when(e.first_known_at)}`]),
    e.independent_sources <= 1 ? el("div", { className: "note" }, "Only one source states this. Look for corroboration before relying on it.") : null,
    el("div", { className: "p-sec" }, srcs.length === 1 ? "The sentence behind it" : "The sentences behind it"),
    ...(srcs.length ? srcs.map(s => el("div", { style: { marginBottom: "14px" } }, [
      el("div", { className: "q" }, `“${s.quote || ""}”`),
      el("div", { className: "sent-m" }, [`${s.publisher || "?"} · ${dayDate(s.published_at)} ·`, openLink(s)]),
    ])) : [el("div", { className: "meta" }, "No document in this case resolves for this connection.")]),
    el("div", { className: "p-sec" }, "Entities"),
    ...[a, b].filter(Boolean).map(n => el("div", { className: "sent", onClick: () => selectEntity(n.id) }, [
      el("div", { className: "sent-t" }, [el("span", { className: "sdot", style: { background: typeColor(n.type), marginRight: "8px" } }), el("b", null, n.name)]),
      el("div", { className: "sent-m" }, `${n.type} · ${n.degree} connection${n.degree === 1 ? "" : "s"}`),
    ])),
    disputed.length ? el("div", { className: "meta", style: { marginTop: "10px" } },
      `Sources disagree about facts on ${disputed.map(x => x.name).join(" and ")}. See Contradictions.`) : null,
  );
}

async function findConnection(fromId, toId) {
  if (!mainG || document.getElementById("tab-graph").classList.contains("hidden")) {
    await new Promise(resolve => { pending = resolve; switchTab("graph"); });
  }
  if (fromId) document.getElementById("path-from").value = fromId;
  if (toId) document.getElementById("path-to").value = toId;
  const a = document.getElementById("path-from").value;
  const b = document.getElementById("path-to").value;
  if (!a || !b || a === b) { panelSet(el("div", { className: "meta" }, "Choose two different entities above.")); return; }
  if (playTimer) togglePlay();
  toLatest();
  panelSet(el("div", { className: "meta" }, "Searching the graph…"));
  const res = await fetch(wsPath(`/graph/path?src=${encodeURIComponent(a)}&dst=${encodeURIComponent(b)}`));
  const data = await res.json();
  if (!res.ok) { panelSet(el("div", { className: "meta", style: { color: "#f87171" } }, data.detail || "Path search failed.")); return; }
  mainG.select(null);
  if (!data.found) {
    mainG.highlight([a, b], [], true);
    panelSet(
      el("div", { className: "p-title" }, "No connection found"),
      el("div", { className: "story", style: { marginTop: "10px", color: "var(--text2)" } }, data.narrative),
    );
    return;
  }
  mainG.highlight([a, b], data.steps.map(s => s.relation_id), true);
  const w = data.weakest_link;
  panelSet(
    el("div", { className: "p-sec", style: { marginTop: "0" } }, `${data.steps.length} step${data.steps.length === 1 ? "" : "s"}`),
    el("div", { className: "p-title" }, `${data.from.name} → ${data.to.name}`),
    el("div", { className: "story", style: { marginTop: "10px", color: "var(--text2)" } }, data.narrative),
    w && w.independent_sources <= 1 && data.steps.length > 1
      ? el("div", { className: "note" }, ["Weakest step: ", el("b", null, w.sentence), " rests on a single source."])
      : null,
    el("div", { className: "steps" }, data.steps.map((s, i) => {
      const src = s.sources[0];
      return el("div", { className: "step" }, [
        el("span", { className: "step-n" }, String(i + 1)),
        el("div", null, [
          el("div", { className: "sent-t" }, sentenceNode(s.sentence, [s.from.name, s.to.name])),
          el("div", { className: "sent-m" }, [support(s.independent_sources)]),
          src ? el("div", { className: "q" }, `“${trunc(src.quote, 220)}”`) : null,
          src ? el("div", { className: "sent-m" }, [`${src.publisher || "?"} · ${dayDate(src.published_at)} ·`, openLink(src)]) : null,
        ]),
      ]);
    })),
  );
}

function focusEntity(id) {
  if (mainG && !document.getElementById("tab-graph").classList.contains("hidden")) { selectEntity(id); return; }
  pending = () => selectEntity(id);
  switchTab("graph");
}

function focusEdge(id) {
  if (mainG && !document.getElementById("tab-graph").classList.contains("hidden")) { selectEdge(id); return; }
  pending = () => selectEdge(id);
  switchTab("graph");
}

// Called from app.js: show the graph path an answer used.
function answerOnGraph(graphFacts, question) {
  const ids = graphFacts.map(f => f.relation_id).filter(Boolean);
  const show = () => {
    toLatest();
    mainG.select(null);
    mainG.highlight([], ids, true);
    panelSet(
      el("div", { className: "p-sec", style: { marginTop: "0" } }, "Answer path"),
      el("div", { className: "p-title" }, trunc(question, 120)),
      el("div", { className: "p-sub" }, "The connections the answer relied on, each with its source sentence."),
      el("div", { className: "steps" }, graphFacts.map((f, i) => {
        const src = (f.sources || [])[0];
        const edge = gd.edges.find(e => e.id === f.relation_id);
        return el("div", { className: "step" }, [
          el("span", { className: "step-n" }, String(i + 1)),
          el("div", null, [
            el("div", { className: "sent-t" }, edge ? sentenceNode(edge.sentence, [f.from?.name, f.to?.name]) : `${f.from?.name} ${human(f.type)} ${f.to?.name}`),
            src ? el("div", { className: "q" }, `“${trunc(src.quote, 200)}”`) : null,
            src ? el("div", { className: "sent-m" }, [`${src.publisher || "?"} · ${dayDate(src.published_at)} ·`, openLink(src)]) : null,
          ]),
        ]);
      })),
    );
  };
  if (mainG && !document.getElementById("tab-graph").classList.contains("hidden")) { show(); return; }
  pending = show;
  switchTab("graph");
}

document.addEventListener("DOMContentLoaded", () => {
  document.getElementById("time-slider").addEventListener("input", ev => {
    if (playTimer) togglePlay();
    snapIdx = Number(ev.target.value);
    applyCut(true);
  });
  document.getElementById("play-btn").addEventListener("click", togglePlay);
  document.getElementById("path-btn").addEventListener("click", () => findConnection());
  document.getElementById("fit-btn").addEventListener("click", () => { if (mainG) { mainG.clear(); mainG.fit(); } showIntro(); });
  document.addEventListener("click", ev => {
    const menu = document.getElementById("case-menu");
    if (menu && menu.open && !menu.contains(ev.target)) menu.open = false;
  });
});
