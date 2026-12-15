"""Build the 'Theranos (2015-2022)' demo workspace from fetched news articles.

Each batch is ingested with known_at set to the real date it became public, so the
time replay shows the case as it was known in 2015, 2016, 2018 and 2022.

Usage: python scripts/build_theranos_case.py <fetched_articles.json>
Needs CASEGRAPH_WORKSPACES_DIR / CASEGRAPH_REGISTRY_PATH and the live LLM env (.env).
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from collections import defaultdict
from pathlib import Path

import litellm

from casegraph.ingestion.extract import ingest_batch
from casegraph.reasoning.discrepancy import detect_and_store_discrepancies
from casegraph.workspaces.jobs import build_live_llm_client
from casegraph.workspaces.manager import WorkspaceManager

# Batch -> the moment that set of reports was public (end of the period).
BATCH_KNOWN_AT = {
    1: "2015-10-23T00:00:00+00:00",  # WSJ exposé and Theranos rebuttals
    2: "2016-07-09T00:00:00+00:00",  # voided results, CMS sanctions
    3: "2018-06-16T00:00:00+00:00",  # SEC fraud charges, criminal indictment
    4: "2022-11-19T00:00:00+00:00",  # verdicts and sentencing
}


async def main(path: str) -> None:
    articles = json.loads(Path(path).read_text())
    by_batch: dict[int, list[dict]] = defaultdict(list)
    for i, a in enumerate(articles):
        by_batch[int(a["batch"])].append(
            {
                "item_ref": f"theranos-{i:02d}",
                "canonical_url": a["url"],
                "publisher": a["publisher"],
                "title": a["title"],
                "body": a["body"],
                "published_at": a["published_at"],
            }
        )

    mgr = WorkspaceManager(
        registry_path=os.environ["CASEGRAPH_REGISTRY_PATH"],
        workspaces_root=os.environ["CASEGRAPH_WORKSPACES_DIR"],
    )
    litellm.request_timeout = 240  # long articles need minutes; a hung call should still fail
    existing = [m for m in mgr.list_workspaces() if m.slug == "theranos"]
    meta = existing[0] if existing else mgr.create_workspace(
        name="Theranos (2015–2022)",
        slug="theranos",
        description=(
            "Real public reporting on Theranos, from the 2015 Wall Street Journal exposé "
            "through the 2022 verdicts. 14 articles from 8 outlets, in 4 dated batches."
        ),
        fictional=False,
        notice="REAL PUBLIC REPORTING — CLAIMS ARE ATTRIBUTED TO THEIR SOURCES",
    )
    print("workspace", meta.workspace_id)
    llm = build_live_llm_client()
    async with mgr.lease(meta.workspace_id) as ws:
        for batch in sorted(by_batch):
            res = await ingest_batch(
                store=ws.store,
                gateway=ws.gateway,
                articles=by_batch[batch],
                known_at=BATCH_KNOWN_AT[batch],
                profile=meta.profile,
                llm=llm,
                incident_title=meta.name,
                graph_lock=ws.graph_lock,
                extract_concurrency=1,
            )
            print(flush=True)
            print(f"batch {batch}: committed={res['committed']} failed={res['failed']} "
                  f"llm_calls={res['llm_calls_used']} errors={res.get('errors')}")
        for attempt in range(1, 4):
            try:
                recs = await asyncio.to_thread(detect_and_store_discrepancies, ws.store, llm=llm)
                print(f"discrepancies: {len(recs)}")
                break
            except Exception as exc:  # noqa: BLE001 - cached verdicts survive, so a retry resumes
                print(f"discrepancy pass {attempt} failed: {exc!s:.120}")
    await mgr.close_all()


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1]))
