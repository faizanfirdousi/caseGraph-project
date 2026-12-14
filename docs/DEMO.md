# CaseGraph — 3-minute demo script

Live: **https://13-203-196-213.sslip.io** (AWS EC2 ap-south-1 · HydraDB 0.5.0 · Bedrock Qwen3-Next-80B ·
read-only public mode). Case: **"serbia blast"** — five real news articles (BBC, CBS, Guardian,
Al Jazeera) about the Prva Iskra explosives-factory blast, ingested in five batches.

Every answer below was checked against the live site on 15 Dec 2026, 04:55 IST.

## 0. The pitch (15 s)

> RAG finds the passage that looks right. An analyst needs to know how the facts connect, which
> sources actually agree, and what was known *when*. CaseGraph keeps every statement tied to a quote,
> stores the connections in HydraDB, and shows its work.

## 1. Connected facts with a graph path (45 s)

Ask: **"Who runs the factory that exploded and where is it located?"**

Expect: `supported` — Stanoje Biocanin, general manager of Prva Iskra, in Barič near Belgrade.

Point at:
* **Graph path (HydraDB · SelfGraph):** `Stanoje Biocanin —LEADS→ Prva Iskra`, `Prva Iskra —LOCATED_IN→ Baric`,
  each with publisher, date and the verbatim quote; "Open source" jumps to the highlighted span.
* The answer joins facts from different articles (manager from one, location from another).
* Honest wart worth saying out loud: entity resolution kept "Prva Iskra", "Prva Iskra Baric factory" and
  "Prva Iskra munitions factory" as separate nodes.

## 2. Sources that disagree (40 s)

Ask: **"How many people died in the blast?"**

Expect: `supported` — "at least 14 … authorities confirming 13 deaths initially and reporting an
additional body found on Sunday, bringing the total to 14"; 3 verified quotes from different outlets;
the toll rose over time (11 → 13 → 14).

Point at: the **Contradictions** tab lists the discrepancies the ingest pipeline found automatically
(deaths/injured/evacuated counts, event time).

Honest wart worth saying out loud: asking *"…and do the sources agree?"* makes the answerability gate
abstain — the question words *agree* / *died* read as ungrounded terms. Ask the plain counting
question instead.

## 3. What was known when (40 s)

Switch the snapshot to the **first batch** and ask: **"How many people died in the blast?"**

Expect: `supported` — "at least 11 people were killed" (that was the first report).
Switch back to latest → 13–14. The graph and the passages are both filtered to what had been ingested
by that point; nothing from later articles leaks in.

## 4. Knowing what it doesn't know (20 s)

Ask: **"What was the factory annual revenue in 2022?"**

Expect: `insufficient` — "Insufficient information.", unknowns: `ungrounded terms: annual, revenue`.
No invented number.

## 5. Proof (20 s)

* Held-out **test split — 400 questions** (100/type), **8 systems**, one answer model (Bedrock
  Qwen3-Next-80B), same token budget: run `20261214T213812-test` (tag `freeze-v1`).
* Headline (strict exact-match accuracy): **CaseGraph product (G) 0.730** · BM25 (A) 0.730 · vector
  RAG (B) 0.645 · hybrid A+B (E) 0.705 · hybrid B+D (F) 0.682 · graph-only (D) 0.642.
  **G beats vector RAG significantly** (Δ +0.085, 95% CI [+0.040, +0.128]) and has the best Recall@5
  (0.673) and the best comparison-question accuracy (0.560 vs B 0.400) — but it **ties BM25**, and I
  say so. ORACLE (gold passages) is 0.823, the ceiling this answer model imposes.
* Paired CIs, per-type table, dev table and caveats: README. Raw records: `benchmark/results/`.
* HydraDB issues found and worked around: `docs/HYDRADB_ISSUES.md`.

## If something goes wrong

* First request after a restart takes ~20 s (HydraDB rebuilds the cases from SQLite).
* Ask latency is 5–15 s (Bedrock). Cached repeat questions return in ~2 s.
