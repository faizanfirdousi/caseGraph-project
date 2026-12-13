"""Generate and save real-LLM extractions for the FICTIONAL incident fixture.

Requires OPENAI_API_KEY in `.env` or the environment. Never runs automatically
in unit tests; run once to produce `data/incident/seed_extractions.json`.
"""

from __future__ import annotations

import json
from pathlib import Path

from casegraph.config import load_env, require_openai_api_key
from casegraph.ingestion.extract import (
    EXTRACT_SYSTEM_PROMPT,
    LitellmJSONClient,
    build_extraction_prompt,
)


def main() -> None:
    load_env()
    require_openai_api_key("seed_fictional_incident")
    manifest_path = Path("data/incident/manifest.json")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    client = LitellmJSONClient(model="gpt-4o-mini")

    out: dict[str, dict] = {}
    for art in manifest["articles"]:
        prompt = build_extraction_prompt(
            title=art["title"],
            publisher=art["publisher"],
            published_at=art.get("published_at"),
            body=art["body"],
        )
        out[art["canonical_url"]] = client.complete_json(
            system=EXTRACT_SYSTEM_PROMPT, user=prompt
        )
        print(f"extracted: {art['canonical_url']}")

    dest = Path("data/incident/seed_extractions.json")
    dest.write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {len(out)} extractions -> {dest}")


if __name__ == "__main__":
    main()
