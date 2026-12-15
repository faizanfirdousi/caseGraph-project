# Video scripts

The organizers asked for two videos: a **technical walkthrough** (Loom, your face + screen, no AI
voice) and a **launch video** for social media. Everything below is something that really happened
or really works on the live site. Speak it in your own words; don't read it out.

---

## 1. Technical walkthrough (6–8 min, Loom with camera on)

### 0:00 — Who it's for (30 s)
*Screen: live site, the "serbia blast" case.*
- Analysts following a developing story (newsroom verification desks, OSINT and risk teams,
  investigators) have to show *why* they believe a claim, not just state it.
- RAG gives a plausible passage. CaseGraph gives the connected facts, the verbatim quotes, which
  outlets independently agree, and what was known at any point in time.

### 0:30 — Live product (2 min), from `docs/DEMO.md`
1. "Who runs the factory that exploded and where is it located?": answer + **graph path from
   HydraDB** (`Stanoje Biocanin —LEADS→ Prva Iskra`, `Prva Iskra —LOCATED_IN→ Baric`), each edge with
   publisher, date, quote; click "Open source".
2. Connections tab: the case graph.
3. "How many people died in the blast?": 13 vs 14 across outlets; Contradictions tab.
4. Snapshot = first batch → "at least 11". Time travel without leakage.
5. "Annual revenue in 2022?" → refuses, names the ungrounded words.
6. Add documents → a visitor can start their own case (paste, upload PDF, or URL).

### 2:30 — Architecture (1 min)
*Screen: README "How it works" table.*
- **L1 SQLite** = source of truth: documents, passages, claims with character spans.
- **L2 HydraDB via SelfGraph**: typed entities and relations with evidence, one namespace per case,
  `as_of` / `known_at` reads, BFS traversal.
- Ask = BM25 ⊕ HydraDB traversal (RRF) → LLM on Bedrock → a verifier that rejects any quote not found
  verbatim in the sources.
- L2 can be rebuilt from L1 with zero LLM calls (`workspaces/reindex.py`). Remember this; it matters
  in the challenges.

### 3:30 — Challenges and how we fixed them (2–3 min): the heart of the video
*Screen: `git log`, `docs/HYDRADB_ISSUES.md`.*
1. **"Our benchmark graph was fake."** Midway, we found the benchmark graph had been built by regex:
   every entity was type `Thing`, every edge `RELATED_TO`, yet the report said "llm". We rebuilt it
   with LLM extraction into HydraDB, and changed reports to state how the graph was *built*.
2. **HydraDB rejected our reads.** Every graph query failed: our cache asked for 150k rows and HydraDB
   caps results at 100k rows / 64 MB. We switched to keyset paging; graph retrieval went from
   **46 s to about 1.5 s** per question.
3. **HydraDB bricked itself on redeploy.** Recreating the container on the same volume made every
   write fail (`PutMode::Update not yet implemented`). We made HydraDB disposable: on boot the app
   rebuilds every case from SQLite. Documented as an upstream issue.
4. **Concurrency.** Parallel evaluation made cold graph-cache fills hit HydraDB's 30 s timeout. We
   serialize traversals and only parallelize the LLM calls.
5. **Free-tier walls.** Gemini embeddings hit the 1,000/day cap; Bedrock embeddings had a 0 quota on
   the account (verified in Service Quotas). We moved the vector baseline to an open-source model
   run locally: free, and now anyone can rerun it.
6. **The graph facts made answers worse.** Feeding the traversed facts to the model made it refuse
   more on dev. We measured it (ablation H) and removed it from the prompt, while still showing the
   path to the user. Decided on dev, before touching the test set.
7. **Deploy bugs.** "Static UI missing" and "no such table" both came from the packaged install
   missing data files; fixed and covered by tests.

### 6:00 — Benchmark (2 min)
Use the segment in [`VIDEO_SCRIPT_BENCHMARKS.md`](VIDEO_SCRIPT_BENCHMARKS.md). Key line: on 400
held-out questions CaseGraph **73.0% vs vector RAG 64.5%** (+8.5, significant), ties BM25, and
anyone can rerun the baselines for $0 from the published cache.

### 8:00 — Close (20 s)
"Live link, open-source repo, and `benchmark/` to rerun every number: all in the description."

---

## 2. Launch video (45–60 s, vertical or square, captions on)

| Time | On screen | Say / caption |
| --- | --- | --- |
| 0–4 s | Headline collage of 4 outlets with different death tolls | "Four outlets. Four different numbers. Which one do you trust?" |
| 4–10 s | CaseGraph case overview | "CaseGraph turns a pile of articles into a graph of who, what, where, and who said it." |
| 10–20 s | Ask the factory question; graph path appears | "Every answer shows its path through the evidence…" |
| 20–27 s | Click "Open source" → highlighted quote | "…and every quote is checked word for word against the source." |
| 27–35 s | Contradictions tab, 13 vs 14 | "When sources disagree, it tells you, instead of picking one." |
| 35–42 s | Snapshot slider back to batch 1 → "11 dead" | "Rewind to see what was known, and when." |
| 42–50 s | Benchmark table, G vs B highlighted | "On 400 held-out questions, it beats vector RAG by 8.5 points." |
| 50–60 s | URL + "Built on HydraDB + SelfGraph" | "Try it: 13-203-196-213.sslip.io · open source." |

Recording tips: zoom the browser to 125%, use the dark UI, pre-warm the questions once (cached
answers return in ~2 s instead of 5–15 s).
