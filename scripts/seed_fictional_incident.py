"""Generate and save real-LLM extractions for the FICTIONAL incident fixture.

Requires OPENAI_API_KEY or OPENROUTER_API_KEY in `.env` or the environment.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from casegraph.config import load_env, require_api_key
from casegraph.ingestion.extract import (
    EXTRACT_SYSTEM_PROMPT,
    LitellmJSONClient,
    build_extraction_prompt,
)


def main(argv: list[str] | None = None) -> None:
    load_env()
    default_model = (
        "openrouter/openai/gpt-4o-mini"
        if os.environ.get("OPENROUTER_API_KEY", "").strip()
        and not os.environ.get("OPENAI_API_KEY", "").strip()
        else "gpt-4o-mini"
    )
    parser = argparse.ArgumentParser(prog="seed_fictional_incident")
    parser.add_argument("--model", default=default_model)
    args = parser.parse_args(argv)

    require_api_key(f"seed_fictional_incident ({args.model})", model=args.model)
    manifest_path = Path("data/incident/manifest.json")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    client = LitellmJSONClient(model=args.model, max_tokens=1024)

    out: dict[str, dict] = {}
    for art in manifest["articles"]:
        prompt = build_extraction_prompt(
            title=art["title"],
            publisher=art["publisher"],
            published_at=art.get("published_at"),
            body=art["body"],
            incident_title=manifest.get("title"),
        )
        out[art["canonical_url"]] = client.complete_json(
            system=EXTRACT_SYSTEM_PROMPT, user=prompt
        )
        print(f"extracted: {art['canonical_url']}")

    dest = Path("data/incident/seed_extractions.json")
    dest.write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {len(out)} extractions (model={args.model}) -> {dest}")


if __name__ == "__main__":
    main()
