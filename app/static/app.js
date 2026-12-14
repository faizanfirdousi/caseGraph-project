let currentWsId = null;
let workspacesList = [];
let ingestIsEnabled = false;
let ingestMode = "paste";
let lastPreviewPayload = null;
let jobPollTimer = null;
let activeJobId = null;

function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  if (attrs && typeof attrs === "object") {
    for (const [k, v] of Object.entries(attrs)) {
      if (v === null || v === undefined || v === false) continue;
      if (k === "className") node.className = String(v);
      else if (k === "textContent") node.textContent = String(v);
      else if (k === "value") node.value = String(v);
      else if (k === "style" && typeof v === "object") Object.assign(node.style, v);
      else if (k.startsWith("on") && typeof v === "function") node.addEventListener(k.slice(2).toLowerCase(), v);
      else node.setAttribute(k, v === true ? "" : String(v));
    }
  }
  for (const ch of children.flat(Infinity)) {
    if (ch === null || ch === undefined || ch === false) continue;
    node.appendChild(typeof ch === "string" || typeof ch === "number" ? document.createTextNode(String(ch)) : ch);
  }
  return node;
}

function wsFromHash() {
  const m = (window.location.hash || "").match(/ws=([a-f0-9]{32})/);
  return m ? m[1] : null;
}

function setWsHash(wsId) {
  if (wsId && window.location.hash !== `#ws=${wsId}`) {
    window.location.hash = `ws=${wsId}`;
  }
}

function wsPath(suffix) {
  return `/workspaces/${encodeURIComponent(currentWsId)}${suffix}`;
}

function switchTab(tabName) {
  document.querySelectorAll(".tabs .tab[data-tab]").forEach(b => {
    b.classList.toggle("active", b.dataset.tab === tabName);
  });
  ["overview", "graph", "ask", "documents", "snapshots", "discrepancies"].forEach(t => {
    document.getElementById("tab-" + t).classList.toggle("hidden", t !== tabName);
  });
  if (typeof onTabShown === "function") onTabShown(tabName);
  if (tabName === "overview") loadOverview();
  if (tabName === "graph") loadGraph(false);
  if (tabName === "documents") loadDocuments();
  if (tabName === "snapshots") runDiff();
  if (tabName === "discrepancies") loadDiscrepancies();
}

document.querySelectorAll(".tabs .tab[data-tab]").forEach(btn => {
  btn.addEventListener("click", () => switchTab(btn.dataset.tab));
});

document.querySelectorAll(".ex-q").forEach(btn => {
  btn.addEventListener("click", () => {
    document.getElementById("q-input").value = btn.dataset.q;
    runAsk();
  });
});

async function refreshWorkspaces(preferredId) {
  const data = await (await fetch("/workspaces")).json();
  workspacesList = data.workspaces || [];
  const sel = document.getElementById("ws-select");
  sel.replaceChildren();
  workspacesList.forEach(w => {
    sel.add(new Option(`${w.name} (${w.slug})`, w.workspace_id));
  });

  const candidate = preferredId || wsFromHash() || data.default_workspace_id;
  const found = workspacesList.find(w => w.workspace_id === candidate) || workspacesList[0];
  if (!found) return;
  currentWsId = found.workspace_id;
  sel.value = currentWsId;
  setWsHash(currentWsId);
  updateBanner(found);
  await loadWorkspaceScope();
}

function updateBanner(ws) {
  const banner = document.getElementById("notice-banner");
  banner.textContent = ws.notice || "CASE WORKSPACE — ATTRIBUTE, NEVER ASSERT";
  banner.classList.toggle("real", !ws.fictional);

  const exRow = document.getElementById("fictional-examples");
  exRow.classList.toggle("hidden", !ws.fictional);
  const qIn = document.getElementById("q-input");
  if (ws.fictional) {
    if (!qIn.value.trim()) qIn.value = "How many shipping containers were damaged at Port Meridian?";
  } else if (qIn.value === "How many shipping containers were damaged at Port Meridian?") {
    qIn.value = "";
  }
}

async function loadWorkspaceScope() {
  if (!currentWsId) return;
  const h = await (await fetch("/healthz")).json();
  ingestIsEnabled = Boolean(h.ingest_enabled);
  // Self-serve: starting a case needs ingest on; archive/delete stays blocked in public mode.
  const newWsBtn = document.getElementById("new-ws-btn");
  if (newWsBtn) newWsBtn.classList.toggle("hidden", !ingestIsEnabled);
  const archiveWsBtn = document.getElementById("archive-ws-btn");
  if (archiveWsBtn) archiveWsBtn.classList.toggle("hidden", Boolean(h.public_mode));
  const backendBadge = document.getElementById("backend-badge");
  if (backendBadge) {
    backendBadge.textContent = `Graph DB: ${h.backend === "hydradb" ? "HydraDB" : h.backend}`
      + (h.public_mode ? " · public demo" : "");
  }
  document.getElementById("ingest-disabled-note").classList.toggle("hidden", ingestIsEnabled);
  ["open-ingest-btn", "load-sample-btn", "docs-add-btn", "cta-paste-btn", "cta-upload-btn", "cta-sample-btn"].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.disabled = !ingestIsEnabled;
  });

  const [wsMetaRes, snapRes, discRes, docsRes, jobsRes] = await Promise.all([
    fetch(wsPath("")).then(r => r.json()),
    fetch(wsPath("/snapshots")).then(r => r.json()),
    fetch(wsPath("/discrepancies")).then(r => r.json()),
    fetch(wsPath("/documents")).then(r => r.json()),
    fetch(wsPath("/jobs")).then(r => r.json()),
  ]);
  const snaps = snapRes.snapshots || [];
  const nDisc = (discRes.discrepancies || []).length;
  const docs = docsRes.documents || [];
  const jobs = jobsRes.jobs || [];
  const wsInfo = wsMetaRes || activeWs || {};
  const spentStr = `$${Number(wsInfo.spent_usd || 0).toFixed(4)}`;
  const capStr = wsInfo.spend_cap_usd !== null && wsInfo.spend_cap_usd !== undefined
    ? ` / $${Number(wsInfo.spend_cap_usd).toFixed(2)} cap`
    : "";

  document.getElementById("health-meta").textContent =
    `case=${wsInfo.slug || currentWsId.slice(0, 8)} · backend=${h.backend} · answer_mode=${h.answer_mode} · docs=${docs.length} · snapshots=${snaps.length} · discrepancies=${nDisc} · Spent so far: ${spentStr}${capStr}`;

  document.getElementById("empty-case-cta").classList.toggle("hidden", docs.length > 0);

  const snapSel = document.getElementById("snap-select");
  const sinceSel = document.getElementById("diff-since");
  const untilSel = document.getElementById("diff-until");
  snapSel.replaceChildren(new Option("Latest snapshot", ""));
  sinceSel.replaceChildren();
  untilSel.replaceChildren();
  snaps.forEach((s, idx) => {
    const label = `${s.known_at} (${s.n_documents} docs, ${s.n_claims} claims)`;
    snapSel.add(new Option(label, s.known_at));
    sinceSel.add(new Option(label, s.known_at));
    untilSel.add(new Option(label, s.known_at));
    if (idx === 0) sinceSel.value = s.known_at;
    if (idx === snaps.length - 1) untilSel.value = s.known_at;
  });

  document.getElementById("ask-result").replaceChildren();
  document.getElementById("doc-reader-panel").classList.add("hidden");
  document.getElementById("doc-reader-panel").replaceChildren();
  renderDocuments(docs);
  await runDiff();
  await loadDiscrepancies();

  if (typeof onCaseChanged === "function") onCaseChanged();

  const activeJob = jobs.find(j => j.status === "queued" || j.status === "running") || jobs[0];
  if (activeJob && (activeJob.status === "queued" || activeJob.status === "running" || activeJob.job_id === activeJobId || activeJob.status === "failed")) {
    await pollJobOnce(currentWsId, activeJob.job_id);
  } else {
    document.getElementById("active-job-panel").classList.add("hidden");
  }
}

function renderDocuments(docs) {
  document.getElementById("docs-count-meta").textContent = `${docs.length} version(s)`;
  const wrap = document.getElementById("docs-table-wrap");
  if (!docs.length) {
    wrap.replaceChildren(el("div", { className: "meta" }, "No documents in this workspace yet."));
    return;
  }
  const tbody = el(
    "tbody",
    null,
    docs.map(d => {
      const roleClass = d.dedup_role === "origin" ? "ok" : d.dedup_role === "derived" ? "dup" : "";
      const stClass = d.status === "committed" ? "supported" : d.status === "failed" ? "insufficient" : "partially_supported";
      return el("tr", {
        className: "doc-row",
        onClick: () => openDocumentReader(d.version_id),
      }, [
        el("td", null, [
          el("div", null, el("strong", null, d.title || "")),
          el("div", { className: "meta" }, d.canonical_url || String(d.version_id || "").slice(0, 12)),
        ]),
        el("td", null, d.publisher || ""),
        el("td", { className: "meta" }, d.published_at || "—"),
        el("td", { className: "meta" }, d.known_at || "—"),
        el("td", null, [
          el("span", { className: `badge ${roleClass}`.trim() }, d.dedup_role || "unclustered"),
          d.cluster_id ? el("span", { className: "meta" }, ` ${String(d.cluster_id).slice(0, 8)}`) : null,
        ]),
        el("td", null, String(d.claim_count ?? 0)),
        el("td", { className: "meta" }, d.cost_unknown ? "unknown" : `$${Number(d.cost_usd || 0).toFixed(5)}`),
        el("td", null, el("span", { className: `badge ${stClass}` }, d.status || "")),
      ]);
    })
  );
  wrap.replaceChildren(
    el("table", null, [
      el("thead", null, el("tr", null, [
        el("th", null, "Title"),
        el("th", null, "Publisher"),
        el("th", null, "Published"),
        el("th", null, "Batch (known_at)"),
        el("th", null, "Dedup"),
        el("th", null, "Claims"),
        el("th", null, "Cost"),
        el("th", null, "Status"),
      ])),
      tbody,
    ])
  );
}

async function loadDocuments() {
  if (!currentWsId) return;
  const data = await (await fetch(wsPath("/documents"))).json();
  renderDocuments(data.documents || []);
}

function buildHighlightedNodes(body, claims, activeKey, extraSpan, onSelectClaim) {
  const text = String(body || "");
  const spans = (claims || [])
    .filter(c => Number.isInteger(c.char_start) && Number.isInteger(c.char_end) && c.char_start >= 0 && c.char_end <= text.length && c.char_start < c.char_end)
    .map(c => ({ claim_key: c.claim_key, char_start: c.char_start, char_end: c.char_end }));
  if (extraSpan && Number.isInteger(extraSpan.char_start) && Number.isInteger(extraSpan.char_end)
      && extraSpan.char_start >= 0 && extraSpan.char_end <= text.length && extraSpan.char_start < extraSpan.char_end) {
    const dup = spans.some(s => s.char_start === extraSpan.char_start && s.char_end === extraSpan.char_end);
    if (!dup) {
      spans.push({ claim_key: extraSpan.claim_key || "__jump__", char_start: extraSpan.char_start, char_end: extraSpan.char_end });
    }
  }
  if (!spans.length) {
    return [document.createTextNode(text)];
  }
  const pts = new Set([0, text.length]);
  spans.forEach(s => { pts.add(s.char_start); pts.add(s.char_end); });
  const boundaries = Array.from(pts).sort((a, b) => a - b);

  const out = [];
  for (let i = 0; i < boundaries.length - 1; i++) {
    const a = boundaries[i];
    const b = boundaries[i + 1];
    if (a >= b) continue;
    const piece = text.slice(a, b);
    const covering = spans.filter(s => s.char_start <= a && s.char_end >= b);
    if (!covering.length) {
      out.push(document.createTextNode(piece));
      continue;
    }
    const keys = covering.map(c => c.claim_key);
    const cls = ["doc-mark"];
    if (covering.length > 1) cls.push("overlap");
    if (activeKey && keys.includes(activeKey)) cls.push("active");
    const mark = el("mark", {
      className: cls.join(" "),
      "data-claim-keys": keys.join(","),
      onClick: () => { if (onSelectClaim) onSelectClaim(keys[0]); },
    }, piece);
    out.push(mark);
  }
  return out;
}

async function openDocumentReader(versionId, jumpOpts) {
  if (!currentWsId || !versionId) return;
  const panel = document.getElementById("doc-reader-panel");
  panel.classList.remove("hidden");
  panel.replaceChildren(el("div", { className: "meta" }, "Loading document reader..."));

  const res = await fetch(wsPath(`/documents/${encodeURIComponent(versionId)}`));
  const data = await res.json();
  if (!res.ok) {
    panel.replaceChildren(el("div", { style: { color: "var(--bad)" } }, data.detail || "Failed loading document."));
    return;
  }

  const doc = data.document || {};
  const claims = data.claims || [];
  const versions = data.versions || [];

  let targetKey = jumpOpts?.claimKey || null;
  const jumpStart = jumpOpts?.charStart;
  const jumpEnd = jumpOpts?.charEnd;
  if (!targetKey && Number.isInteger(jumpStart) && Number.isInteger(jumpEnd)) {
    const exact = claims.find(c => c.char_start === jumpStart && c.char_end === jumpEnd);
    const overlap = claims.find(c => Number.isInteger(c.char_start) && Number.isInteger(c.char_end) && c.char_start <= jumpStart && c.char_end >= jumpEnd);
    targetKey = (exact || overlap)?.claim_key || "__jump__";
  }
  const extraSpan = Number.isInteger(jumpStart) && Number.isInteger(jumpEnd)
    ? { claim_key: "__jump__", char_start: jumpStart, char_end: jumpEnd }
    : null;

  let selectedKey = targetKey;
  const bodyContainer = el("div", { className: "reader-body" });
  const marginContainer = el("div", { className: "reader-margin" });

  const dedupText = doc.dedup_role === "derived"
    ? `derived copy of ${doc.origin_title || doc.origin_publisher || String(doc.origin_version_id || "").slice(0, 10)}`
    : (doc.dedup_role || "unclustered");
  const dedupCls = doc.dedup_role === "origin" ? "ok" : doc.dedup_role === "derived" ? "dup" : "";

  const verSelect = el("select", {
    "aria-label": "Document version switcher",
    onChange: e => openDocumentReader(e.target.value),
  }, versions.map((v, idx) =>
    new Option(
      `v${idx + 1} · ${v.published_at || v.version_id.slice(0, 8)}${v.known_at ? " · batch " + v.known_at : ""}`,
      v.version_id
    )
  ));
  verSelect.value = doc.version_id;

  function syncHighlightSelection(scrollTarget) {
    bodyContainer.querySelectorAll("mark.doc-mark").forEach(m => {
      const keys = (m.getAttribute("data-claim-keys") || "").split(",");
      m.classList.toggle("active", Boolean(selectedKey && keys.includes(selectedKey)));
    });
    marginContainer.querySelectorAll(".claim-card").forEach(card => {
      const isMatch = card.getAttribute("data-claim-key") === selectedKey;
      card.classList.toggle("active", isMatch);
      if (isMatch && scrollTarget === "margin") {
        card.scrollIntoView({ block: "nearest", behavior: "smooth" });
      }
    });
    if (scrollTarget === "body" && selectedKey) {
      const firstMark = Array.from(bodyContainer.querySelectorAll("mark.doc-mark")).find(m =>
        (m.getAttribute("data-claim-keys") || "").split(",").includes(selectedKey)
      );
      if (firstMark) firstMark.scrollIntoView({ block: "center", behavior: "smooth" });
    }
  }

  const nodes = buildHighlightedNodes(doc.body || "", claims, selectedKey, extraSpan, ck => {
    selectedKey = ck;
    syncHighlightSelection("margin");
  });
  bodyContainer.replaceChildren(...nodes);

  if (!claims.length) {
    marginContainer.replaceChildren(el("div", { className: "meta" }, "No active claims extracted for this version."));
  } else {
    const cards = claims.map(c =>
      el("div", {
        className: `claim-card${selectedKey === c.claim_key ? " active" : ""}`,
        "data-claim-key": c.claim_key,
        onClick: () => {
          selectedKey = c.claim_key;
          syncHighlightSelection("body");
        },
      }, [
        el("div", { className: "row", style: { justifyContent: "space-between", marginBottom: "4px" } }, [
          el("strong", null, `${c.subject_id || ""} · ${c.predicate || ""}`),
          el("span", { className: "badge" }, c.review_status || "unreviewed"),
        ]),
        el("div", null, el("strong", null, c.value_raw || "")),
        el("div", { className: "meta" }, `Attribution: ${c.attributed_to || doc.publisher || "unknown"}`),
        el("div", { className: "meta" }, `Time: ${c.event_time || "—"} (${c.time_precision || "unknown"})${c.page ? " · p." + c.page : ""}`),
        c.quote ? el("div", { className: "meta", style: { marginTop: "4px", fontStyle: "italic" } }, `"${c.quote}"`) : null,
      ])
    );
    marginContainer.replaceChildren(...cards);
  }

  panel.replaceChildren(
    el("div", { className: "row", style: { justifyContent: "space-between", marginBottom: "8px" } }, [
      el("div", null, [
        el("h2", { style: { margin: "0 0 4px" } }, doc.title || "Untitled Document"),
        el("div", { className: "meta" }, `${doc.publisher || ""}${doc.author ? " · " + doc.author : ""} · published ${doc.published_at || "—"} · batch ${doc.known_at || "uncommitted"}`),
      ]),
      el("div", { className: "row" }, [
        el("span", { className: `badge ${dedupCls}`.trim() }, dedupText),
        versions.length > 1 ? verSelect : null,
        el("button", { className: "secondary", onClick: () => panel.classList.add("hidden") }, "Close reader"),
      ]),
    ]),
    el("div", { className: "reader-grid" }, [
      bodyContainer,
      el("div", null, [
        el("div", { style: { marginBottom: "8px" } }, el("strong", null, `Extracted Claims (${claims.length})`)),
        marginContainer,
      ]),
    ])
  );

  if (selectedKey) syncHighlightSelection("body");
}

async function openDocumentAtSpan(versionId, charStart, charEnd, claimKey) {
  if (!versionId) return;
  switchTab("documents");
  await openDocumentReader(versionId, { charStart, charEnd, claimKey });
}

async function runAsk() {
  if (!currentWsId) return;
  const question = document.getElementById("q-input").value.trim();
  const known_at = document.getElementById("snap-select").value || null;
  const as_of = document.getElementById("asof-input").value.trim() || null;
  const box = document.getElementById("ask-result");
  box.replaceChildren(el("div", { className: "card" }, "Running retrieval & citation verifier..."));
  const res = await fetch(wsPath("/ask"), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ question, known_at, as_of }),
  });
  const data = await res.json();
  if (!res.ok) {
    const msg = typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail || "Request failed");
    box.replaceChildren(el("div", { className: "card", style: { color: "var(--bad)" } }, msg));
    return;
  }
  const sig = data.confidence_signals || {};
  const isStub = (data.answer_mode || "llm") !== "llm";
  const claimsNodes = (data.claims || []).map(c =>
    el("div", { className: "quote-box" }, [
      el("div", { className: "row", style: { justifyContent: "space-between" } }, [
        el("div", { className: "meta" }, [
          `${String(c.document_id || "").slice(0, 12)} · ${c.published_at || "?"} · `,
          el("strong", { style: { color: isStub ? "var(--warn)" : "var(--ok)" } },
            isStub ? "STUB QUOTE (UNVERIFIED)" : "VERIFIED QUOTE"),
        ]),
        c.version_id
          ? el("button", {
              className: "secondary",
              style: { padding: "4px 8px", fontSize: "0.8rem" },
              onClick: () => openDocumentAtSpan(c.version_id, c.char_start, c.char_end, null),
            }, "Open in document")
          : null,
      ]),
      el("div", null, el("strong", null, c.text || "")),
      el("div", null, el("mark", null, c.quote || "")),
    ])
  );
  if (!claimsNodes.length) {
    claimsNodes.push(el("div", { className: "meta", style: { marginTop: "8px" } },
      isStub ? "No quotes emitted (stub mode)." : "No verified quotes emitted."));
  }

  const graphFacts = data.graph_path || [];
  const graphNode = graphFacts.length
    ? el("div", { className: "graph-path" }, [
        el("div", { className: "row", style: { justifyContent: "space-between" } }, [
          el("strong", null, "Graph path used (SelfGraph case graph)"),
          el("span", { className: "row" }, [
            el("span", { className: "meta" }, `${graphFacts.length} relation(s), each backed by a source quote`),
            el("button", { className: "secondary mini", onClick: () => answerOnGraph(graphFacts, question) }, "Show on graph →"),
          ]),
        ]),
        ...graphFacts.map(f => {
          const src = (f.sources || [])[0] || {};
          return el("div", { className: "gp-row" }, [
            el("div", { className: "gp-triple" }, [
              el("span", { className: "gp-node", title: f.from?.type || "" }, f.from?.name || f.from?.id || "?"),
              el("span", { className: "gp-edge" }, `—${f.type || "RELATED"}→`),
              el("span", { className: "gp-node", title: f.to?.type || "" }, f.to?.name || f.to?.id || "?"),
            ]),
            el("div", { className: "meta" }, [
              `${src.publisher || "?"} · ${src.published_at || "?"}${(f.sources || []).length > 1 ? ` · +${f.sources.length - 1} more source(s)` : ""} · `,
              el("mark", null, src.quote || ""),
              src.version_id
                ? el("button", {
                    className: "secondary gp-open",
                    onClick: () => openDocumentAtSpan(src.version_id, src.char_start, src.char_end, null),
                  }, "Open source")
                : null,
            ]),
          ]);
        }),
      ])
    : el("div", { className: "meta", style: { marginTop: "8px" } },
        "No graph relations matched this question; answer relies on passage retrieval only.");

  const unknownsNode = (data.unknowns || []).length
    ? el("div", { style: { marginTop: "10px" } }, [
        el("strong", null, "Unknowns:"),
        el("ul", null, data.unknowns.map(u => el("li", null, u))),
      ])
    : null;

  const missingTerms = (data.broken_chain?.ungrounded_terms || []).filter(Boolean);
  const brokenNode = data.broken_chain
    ? el("div", { className: "quote-box", style: { borderLeftColor: "var(--bad)" } }, [
        el("strong", null, "Broken evidence chain: "),
        `${data.broken_chain.reason || ""}${missingTerms.length ? ` (missing: ${missingTerms.join(", ")})` : ""}`,
      ])
    : null;

  const verifiedCount = sig.support?.verified_claims ?? 0;
  const indepBadgeText = (data.status === "insufficient" || verifiedCount === 0)
    ? `Retrieved ${sig.source?.articles ?? 0} article(s) (${sig.source?.independent_clusters ?? 0} independent source cluster(s))`
    : ((data.independence || {}).badge || "");

  const stubBanner = isStub
    ? el("div", { className: "stub-banner" },
        "STUB: no LLM — answers are extractive placeholders, not model output. Quotes below are NOT model-verified.")
    : null;
  const statusBadge = isStub
    ? el("span", { className: "badge stub" }, "STUB: no LLM")
    : el("span", { className: `badge ${data.status || ""}` }, data.status || "");

  box.replaceChildren(
    el("div", { className: "card" }, [
      stubBanner,
      el("div", { className: "row", style: { justifyContent: "space-between" } }, [
        statusBadge,
        el("span", { className: "badge indep" }, indepBadgeText),
      ]),
      el("h2", { style: { margin: "12px 0 6px" } }, data.answer || ""),
      el("div", { className: "grid4" }, [
        el("div", { className: "signal" }, [el("strong", null, "Retrieval"), `${sig.retrieval?.documents_packed ?? 0} docs · top=${sig.retrieval?.top_score ?? 0}`]),
        el("div", { className: "signal" }, [el("strong", null, "Extraction"), `mean conf=${sig.extraction?.mean_confidence ?? "n/a"}`]),
        el("div", { className: "signal" }, [el("strong", null, "Source Independence"), `${sig.source?.articles ?? 0} articles / ${sig.source?.independent_clusters ?? 0} clusters`]),
        el("div", { className: "signal" }, [el("strong", null, "Quote Support"), `${sig.support?.verified_claims ?? 0} verified / ${sig.support?.rejected_claims ?? 0} rejected`]),
      ]),
      brokenNode,
      graphNode,
      el("div", null, [
        el("strong", null, isStub ? "Extracted Passages (stub, unverified)" : "Verified Citations"),
        ...claimsNodes,
      ]),
      unknownsNode,
    ])
  );
}

async function runDiff() {
  const since = document.getElementById("diff-since").value;
  const until = document.getElementById("diff-until").value;
  const out = document.getElementById("diff-result");
  if (!currentWsId || !since || !until) {
    out.replaceChildren(el("div", { className: "card meta" }, "No snapshots committed in this workspace yet."));
    return;
  }
  const res = await fetch(wsPath(`/diff?since=${encodeURIComponent(since)}&until=${encodeURIComponent(until)}`));
  const d = await res.json();
  const addedNodes = (d.added || []).map(c =>
    el("div", { className: "quote-box", style: { borderLeftColor: "var(--ok)" } }, [
      el("strong", null, `${c.subject_id || ""} · ${c.predicate || ""}`),
      ` = ${c.value_raw || ""} `,
      el("span", { className: "badge" }, c.review_status || "unreviewed"),
      el("div", { className: "meta" }, `Attributed to ${c.attributed_to || c.publisher || "unknown"} — "${c.quote || ""}"`),
    ])
  );
  if (!addedNodes.length) addedNodes.push(el("div", { className: "meta" }, "None"));

  const retiredNodes = (d.retired || []).map(c =>
    el("div", { className: "quote-box", style: { borderLeftColor: "var(--muted)" } }, [
      `${c.subject_id || ""} · ${c.predicate || ""} = ${c.value_raw || ""} `,
      el("span", { className: "badge" }, c.review_status || "unreviewed"),
    ])
  );
  if (!retiredNodes.length) retiredNodes.push(el("div", { className: "meta" }, "None"));

  out.replaceChildren(
    el("div", { className: "card" }, [
      el("h3", null, `Added claims (${(d.added || []).length})`),
      ...addedNodes,
      el("h3", { style: { marginTop: "16px" } }, `Retired claims (${(d.retired || []).length})`),
      ...retiredNodes,
    ])
  );
}

async function loadDiscrepancies() {
  if (!currentWsId) return;
  const data = await (await fetch(wsPath("/discrepancies"))).json();
  const items = data.discrepancies || [];
  const listEl = document.getElementById("disc-list");
  if (!items.length) {
    listEl.replaceChildren(el("div", { className: "card meta" }, "No discrepancies detected in this workspace."));
    return;
  }
  const nodes = items.map(d =>
    el("div", { className: "card" }, [
      el("div", { className: "row", style: { justifyContent: "space-between" } }, [
        el("strong", null, `${String(d.predicate || "").replace(/_/g, " ").replace(/^./, c => c.toUpperCase())} · ${String(d.subject_id || "").split(":").pop().replace(/-/g, " ")}`),
        el("div", null, [
          el("span", { className: "badge partially_supported" }, d.verdict || ""),
          " ",
          el("span", { className: "badge" }, d.review_status || ""),
        ]),
      ]),
      el("p", { className: "meta" }, d.explanation || ""),
      el("div", { className: "side" }, [
        el("div", { className: "quote-box" }, [
          el("div", { className: "row", style: { justifyContent: "space-between" } }, [
            el("div", { className: "meta" }, `Attributed to ${d.claim_a?.attributed_to || d.claim_a?.publisher || "unknown"} · ${d.claim_a?.published_at || "?"}`),
            d.claim_a?.version_id
              ? el("button", {
                  className: "secondary",
                  style: { padding: "4px 8px", fontSize: "0.78rem" },
                  onClick: () => openDocumentAtSpan(d.claim_a.version_id, d.claim_a.char_start, d.claim_a.char_end, d.claim_a.claim_key),
                }, "Open in document")
              : null,
          ]),
          el("div", null, el("strong", null, d.claim_a?.value_raw || "")),
          el("div", null, `"${d.claim_a?.quote || ""}"`),
        ]),
        el("div", { className: "quote-box" }, [
          el("div", { className: "row", style: { justifyContent: "space-between" } }, [
            el("div", { className: "meta" }, `Attributed to ${d.claim_b?.attributed_to || d.claim_b?.publisher || "unknown"} · ${d.claim_b?.published_at || "?"}`),
            d.claim_b?.version_id
              ? el("button", {
                  className: "secondary",
                  style: { padding: "4px 8px", fontSize: "0.78rem" },
                  onClick: () => openDocumentAtSpan(d.claim_b.version_id, d.claim_b.char_start, d.claim_b.char_end, d.claim_b.claim_key),
                }, "Open in document")
              : null,
          ]),
          el("div", null, el("strong", null, d.claim_b?.value_raw || "")),
          el("div", null, `"${d.claim_b?.quote || ""}"`),
        ]),
      ]),
      el("div", { className: "row", style: { marginTop: "10px" } }, [
        el("button", { className: "secondary", onClick: async () => { await submitReview(d.discrepancy_id, "confirmed"); } }, "Confirm"),
        el("button", { className: "secondary", onClick: async () => { await submitReview(d.discrepancy_id, "dismissed"); } }, "Dismiss"),
        el("button", { className: "secondary", onClick: async () => { await submitReview(d.discrepancy_id, "needs_evidence"); } }, "Needs evidence"),
      ]),
    ])
  );
  listEl.replaceChildren(...nodes);
}

async function submitReview(discrepancyId, status) {
  await fetch(wsPath(`/discrepancies/${encodeURIComponent(discrepancyId)}/reviews`), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ status }),
  });
  await loadDiscrepancies();
}

document.getElementById("ws-select").addEventListener("change", async (e) => {
  if (jobPollTimer) {
    clearTimeout(jobPollTimer);
    jobPollTimer = null;
  }
  activeJobId = null;
  currentWsId = e.target.value;
  setWsHash(currentWsId);
  const activeWs = workspacesList.find(w => w.workspace_id === currentWsId);
  if (activeWs) updateBanner(activeWs);
  await loadWorkspaceScope();
});

window.addEventListener("hashchange", () => {
  const hId = wsFromHash();
  if (hId && hId !== currentWsId) refreshWorkspaces(hId);
});

document.getElementById("export-ws-btn").addEventListener("click", () => {
  if (currentWsId) window.location.href = wsPath("/export");
});

document.getElementById("archive-ws-btn").addEventListener("click", async () => {
  if (!currentWsId) return;
  if (workspacesList.length <= 1) {
    alert("Create another active case before archiving the only active case.");
    return;
  }
  await fetch(wsPath("/archive"), { method: "POST" });
  await refreshWorkspaces(null);
});

const modal = document.getElementById("new-ws-modal");
document.getElementById("new-ws-btn").addEventListener("click", () => {
  document.getElementById("new-ws-name").value = "";
  document.getElementById("new-ws-desc").value = "";
  document.getElementById("new-ws-err").textContent = "";
  modal.classList.remove("hidden");
});
document.getElementById("new-ws-cancel").addEventListener("click", () => modal.classList.add("hidden"));
document.getElementById("new-ws-submit").addEventListener("click", async () => {
  const name = document.getElementById("new-ws-name").value.trim();
  const description = document.getElementById("new-ws-desc").value.trim();
  const errEl = document.getElementById("new-ws-err");
  if (!name) {
    errEl.textContent = "Case name is required.";
    return;
  }
  const res = await fetch("/workspaces", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ name, description }),
  });
  const body = await res.json();
  if (!res.ok) {
    errEl.textContent = body.detail || "Failed to create workspace.";
    return;
  }
  modal.classList.add("hidden");
  await refreshWorkspaces(body.workspace_id);
});

// --- Add Articles Modal, Preview/Estimate, & Job Polling (Phase 2A) ---

function invalidatePreview() {
  lastPreviewPayload = null;
  document.getElementById("ingest-confirm-btn").disabled = true;
  document.getElementById("ingest-preview-box").classList.add("hidden");
  document.getElementById("ingest-err").textContent = "";
}

function addPasteRow(prefill) {
  const list = document.getElementById("paste-items-list");
  const idx = list.children.length + 1;
  const inTitle = el("input", { className: "p-title", type: "text", placeholder: "Article headline", value: prefill?.title || "" });
  const inPub = el("input", { className: "p-publisher", type: "text", placeholder: "News outlet / bulletin", value: prefill?.publisher || "" });
  const inPubAt = el("input", { className: "p-published", type: "text", placeholder: "2026-04-02 or 2026-04-02T14:30:00Z", value: prefill?.published_at || "" });
  const inUrl = el("input", { className: "p-url", type: "text", placeholder: "https://example.org/story", value: prefill?.canonical_url || "" });
  const inAuthor = el("input", { className: "p-author", type: "text", placeholder: "Optional author", value: prefill?.author || "" });
  const inBody = el("textarea", { className: "p-body", rows: 4, placeholder: "Paste full article text...", value: prefill?.body || "" });

  let div;
  const rmBtn = el("button", {
    type: "button",
    className: "secondary rm-paste-btn",
    onClick: () => {
      if (list.children.length > 1) {
        div.remove();
        invalidatePreview();
      }
    },
  }, "Remove");

  div = el("div", { className: "paste-item" }, [
    el("div", { className: "row", style: { justifyContent: "space-between", marginBottom: "8px" } }, [
      el("strong", null, `Article #${idx}`),
      rmBtn,
    ]),
    el("div", { className: "side" }, [
      el("div", { className: "field" }, [el("label", null, "Title *"), inTitle]),
      el("div", { className: "field" }, [el("label", null, "Publisher *"), inPub]),
    ]),
    el("div", { className: "side" }, [
      el("div", { className: "field" }, [el("label", null, "Published date (ISO) *"), inPubAt]),
      el("div", { className: "field" }, [el("label", null, "Canonical URL (optional)"), inUrl]),
    ]),
    el("div", { className: "field" }, [el("label", null, "Author (optional)"), inAuthor]),
    el("div", { className: "field" }, [el("label", null, "Body text *"), inBody]),
  ]);
  div.dataset.retrievedAt = prefill?.retrieved_at || "";
  [inTitle, inPub, inPubAt, inUrl, inAuthor, inBody].forEach(inp => inp.addEventListener("input", invalidatePreview));
  list.appendChild(div);
}

function setIngestMode(mode) {
  ingestMode = mode;
  document.getElementById("mode-paste-btn").classList.toggle("active", mode === "paste");
  document.getElementById("mode-upload-btn").classList.toggle("active", mode === "upload");
  document.getElementById("mode-fetch-btn").classList.toggle("active", mode === "fetch");
  document.getElementById("ingest-paste-pane").classList.toggle("hidden", mode !== "paste");
  document.getElementById("ingest-upload-pane").classList.toggle("hidden", mode !== "upload");
  document.getElementById("ingest-fetch-pane").classList.toggle("hidden", mode !== "fetch");
  invalidatePreview();
}

function openIngestModal(mode) {
  if (!ingestIsEnabled) {
    alert("Ingest is disabled on this server (set CASEGRAPH_INGEST_ENABLED=true).");
    return;
  }
  const list = document.getElementById("paste-items-list");
  if (!list.children.length) addPasteRow();
  setIngestMode(mode || "paste");
  document.getElementById("ingest-modal").classList.remove("hidden");
}

function buildIngestRequestInit() {
  if (ingestMode === "paste") {
    const rows = Array.from(document.querySelectorAll("#paste-items-list .paste-item"));
    const articles = rows.map(r => ({
      title: r.querySelector(".p-title").value.trim(),
      publisher: r.querySelector(".p-publisher").value.trim(),
      published_at: r.querySelector(".p-published").value.trim(),
      canonical_url: r.querySelector(".p-url").value.trim() || null,
      author: r.querySelector(".p-author").value.trim() || null,
      retrieved_at: r.dataset.retrievedAt || null,
      body: r.querySelector(".p-body").value,
    }));
    return {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ articles }),
    };
  }
  const filesInput = document.getElementById("upload-files-input");
  const fd = new FormData();
  Array.from(filesInput.files || []).forEach(f => fd.append("files", f));
  const titleOverride = document.getElementById("upload-title").value.trim();
  const pub = document.getElementById("upload-publisher").value.trim();
  const pubAt = document.getElementById("upload-published-at").value.trim();
  const author = document.getElementById("upload-author").value.trim();
  if (titleOverride) fd.append("title", titleOverride);
  if (pub) fd.append("publisher", pub);
  if (pubAt) fd.append("published_at", pubAt);
  if (author) fd.append("author", author);
  return { method: "POST", body: fd };
}

async function runPreview() {
  const errEl = document.getElementById("ingest-err");
  const box = document.getElementById("ingest-preview-box");
  errEl.textContent = "";
  box.classList.add("hidden");
  document.getElementById("ingest-confirm-btn").disabled = true;

  if (ingestMode === "upload" && !(document.getElementById("upload-files-input").files || []).length) {
    errEl.textContent = "Choose at least one .txt, .md, .json, or .html file.";
    return;
  }
  const reqInit = buildIngestRequestInit();
  const res = await fetch(wsPath("/ingest/preview"), reqInit);
  const data = await res.json();
  if (!res.ok) {
    const msg = typeof data.detail === "string" ? data.detail : (data.detail?.message || "Preview failed.");
    errEl.textContent = msg;
    return;
  }

  const costText = data.estimated_cost_usd === null || data.estimated_cost_usd === undefined
    ? "unknown pricing"
    : `$${Number(data.estimated_cost_usd).toFixed(5)}`;
  const itemNodes = (data.items || []).map(it => {
    const stCls = it.status === "ok" ? "ok" : it.status === "duplicate" ? "dup" : "err";
    return el("div", { className: "quote-box", style: { marginTop: "6px" } }, [
      el("div", { className: "row", style: { justifyContent: "space-between" } }, [
        el("strong", null, it.title || it.item_ref || ""),
        el("span", { className: `badge ${stCls}` }, it.status || ""),
      ]),
      el("div", { className: "meta" }, `${it.publisher || ""}${it.published_at ? " · " + it.published_at : ""}`),
      it.error ? el("div", { style: { color: "var(--bad)", fontSize: "0.86rem" } }, it.error) : null,
    ]);
  });

  box.replaceChildren(
    el("div", { className: "signal" }, [
      el("strong", null, "Estimate before submit"),
      `${data.article_count} article(s) (${data.new_articles} new, ${data.duplicate_articles} duplicate, ${data.error_articles} error) · ~${data.approx_tokens} tokens · ~${data.estimated_llm_calls} LLM calls (${data.model || ""}) · est. ${costText}`,
    ]),
    ...itemNodes
  );
  box.classList.remove("hidden");

  if (data.can_submit) {
    lastPreviewPayload = true;
    document.getElementById("ingest-confirm-btn").disabled = false;
  } else {
    errEl.textContent = "Fix validation errors above before submitting.";
  }
}

async function confirmIngest() {
  if (!lastPreviewPayload || !currentWsId) return;
  const errEl = document.getElementById("ingest-err");
  errEl.textContent = "";
  const res = await fetch(wsPath("/ingest"), buildIngestRequestInit());
  const data = await res.json();
  if (!res.ok) {
    const msg = typeof data.detail === "string" ? data.detail : (data.detail?.message || "Submit failed.");
    errEl.textContent = msg;
    return;
  }
  document.getElementById("ingest-modal").classList.add("hidden");
  document.getElementById("paste-items-list").replaceChildren();
  addPasteRow();
  invalidatePreview();
  startJobPolling(currentWsId, data.job_id);
}

function renderJobPanel(job) {
  const panel = document.getElementById("active-job-panel");
  if (!job) {
    panel.classList.add("hidden");
    return;
  }
  const pct = job.total > 0 ? Math.round((job.done / job.total) * 100) : 0;
  const stCls = job.status === "committed" ? "supported" : (job.status === "failed" || job.status === "cancelled") ? "insufficient" : "partially_supported";

  const actionButtons = [];
  if (job.status === "queued" || job.status === "running") {
    actionButtons.push(el("button", {
      className: "danger",
      onClick: async () => {
        await fetch(`/workspaces/${encodeURIComponent(currentWsId)}/jobs/${encodeURIComponent(job.job_id)}/cancel`, { method: "POST" });
        await pollJobOnce(currentWsId, job.job_id);
      },
    }, "Cancel job"));
  }
  if (job.status === "failed" || job.status === "cancelled") {
    actionButtons.push(el("button", {
      className: "secondary",
      onClick: async () => {
        await fetch(`/workspaces/${encodeURIComponent(currentWsId)}/jobs/${encodeURIComponent(job.job_id)}/retry`, { method: "POST" });
        startJobPolling(currentWsId, job.job_id);
      },
    }, "Retry failed items"));
  }

  const itemRows = (job.items || []).map(it =>
    el("div", {
      className: "row",
      style: { justifyContent: "space-between", fontSize: "0.86rem", padding: "4px 0", borderBottom: "1px solid var(--border)" },
    }, [
      el("span", null, [
        it.title || it.item_ref || "",
        it.error ? el("span", { style: { color: "var(--bad)" } }, ` — ${it.error}`) : null,
      ]),
      el("span", { className: "badge" }, it.status || ""),
    ])
  );

  panel.replaceChildren(
    el("div", { className: "row", style: { justifyContent: "space-between" } }, [
      el("div", null, [
        el("strong", null, `Ingestion job ${String(job.job_id || "").slice(0, 10)}`),
        el("span", { className: `badge ${stCls}`, style: { marginLeft: "8px" } }, job.status || ""),
      ]),
      el("div", { className: "row" }, [
        el(
          "span",
          { className: "meta" },
          `${job.done} / ${job.total} done · LLM calls: ${job.llm_calls_used}${job.max_llm_calls ? " / " + job.max_llm_calls : ""} · Cost: ${job.cost_unknown ? "unknown" : "$" + Number(job.cost_usd || 0).toFixed(5)}`
        ),
        ...actionButtons,
      ]),
    ]),
    el("div", { className: "progress-track" }, el("div", { className: "progress-fill", style: { width: `${pct}%` } })),
    ...(job.error ? [el("div", { style: { color: "var(--bad)", fontSize: "0.9rem", marginBottom: "6px" } }, `Error: ${job.error}`)] : []),
    el("div", null, itemRows)
  );
  panel.classList.remove("hidden");
}

async function pollJobOnce(wsId, jobId) {
  if (!wsId || !jobId || wsId !== currentWsId) return false;
  const res = await fetch(`/workspaces/${encodeURIComponent(wsId)}/jobs/${encodeURIComponent(jobId)}`);
  if (!res.ok) return false;
  const job = await res.json();
  activeJobId = job.job_id;
  renderJobPanel(job);
  if (job.status === "queued" || job.status === "running") {
    return true;
  }
  return false;
}

function startJobPolling(wsId, jobId) {
  if (jobPollTimer) {
    clearTimeout(jobPollTimer);
    jobPollTimer = null;
  }
  activeJobId = jobId;
  const tick = async () => {
    if (wsId !== currentWsId) return;
    const stillRunning = await pollJobOnce(wsId, jobId);
    if (stillRunning) {
      jobPollTimer = setTimeout(tick, 1500);
    } else {
      jobPollTimer = null;
      await loadWorkspaceScope();
    }
  };
  tick();
}

async function loadSampleCase() {
  if (!ingestIsEnabled) {
    alert("Ingest is disabled on this server (set CASEGRAPH_INGEST_ENABLED=true).");
    return;
  }
  const res = await fetch("/workspaces/sample", { method: "POST" });
  const data = await res.json();
  if (!res.ok) {
    alert(data.detail || "Failed to load sample case.");
    return;
  }
  await refreshWorkspaces(data.workspace.workspace_id);
  startJobPolling(data.workspace.workspace_id, data.job_id);
}

async function fetchUrlDraftIntoEditor() {
  if (!currentWsId) return;
  const errEl = document.getElementById("ingest-err");
  const urlVal = document.getElementById("fetch-url-input").value.trim();
  errEl.textContent = "";
  if (!urlVal) {
    errEl.textContent = "Enter an http/https URL to fetch.";
    return;
  }
  const res = await fetch(wsPath("/ingest/fetch"), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ url: urlVal }),
  });
  const data = await res.json();
  if (!res.ok) {
    errEl.textContent = typeof data.detail === "string" ? data.detail : "URL fetch failed.";
    return;
  }
  const list = document.getElementById("paste-items-list");
  const firstEmpty = list.children.length === 1 && !list.querySelector(".p-body").value.trim();
  if (firstEmpty) list.replaceChildren();
  addPasteRow(data);
  setIngestMode("paste");
  if (!data.published_at) {
    errEl.textContent = "Fetched draft has no detected publish date — please fill in Published date (ISO) before previewing.";
  }
}

document.getElementById("open-ingest-btn").addEventListener("click", () => openIngestModal("paste"));
document.getElementById("docs-add-btn").addEventListener("click", () => openIngestModal("paste"));
document.getElementById("cta-paste-btn").addEventListener("click", () => openIngestModal("paste"));
document.getElementById("cta-upload-btn").addEventListener("click", () => openIngestModal("upload"));
document.getElementById("load-sample-btn").addEventListener("click", loadSampleCase);
document.getElementById("cta-sample-btn").addEventListener("click", loadSampleCase);
document.getElementById("mode-paste-btn").addEventListener("click", () => setIngestMode("paste"));
document.getElementById("mode-upload-btn").addEventListener("click", () => setIngestMode("upload"));
document.getElementById("mode-fetch-btn").addEventListener("click", () => setIngestMode("fetch"));
document.getElementById("fetch-url-btn").addEventListener("click", fetchUrlDraftIntoEditor);
document.getElementById("add-paste-row-btn").addEventListener("click", () => { addPasteRow(); invalidatePreview(); });
document.getElementById("ingest-close-btn").addEventListener("click", () => document.getElementById("ingest-modal").classList.add("hidden"));
document.getElementById("ingest-preview-btn").addEventListener("click", runPreview);
document.getElementById("ingest-confirm-btn").addEventListener("click", confirmIngest);
["upload-files-input", "upload-title", "upload-publisher", "upload-published-at", "upload-author"].forEach(id => {
  document.getElementById(id).addEventListener("change", invalidatePreview);
  document.getElementById(id).addEventListener("input", invalidatePreview);
});

document.getElementById("ask-btn").addEventListener("click", runAsk);
document.getElementById("diff-btn").addEventListener("click", runDiff);
refreshWorkspaces();
