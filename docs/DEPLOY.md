# CaseGraph Deployment Guide (`docs/DEPLOY.md`)

Single-container FastAPI + prebuilt static web UI (`app/static/index.html`) serving the **small per-workspace fictional incident graph** (10–15 articles). The 609-document MultiHop-RAG benchmark graph (`data/graphs/*.kuzu`) is **never** deployed in the product image.

---

## 1. Measured Latency & Memory (10-Document FICTIONAL Workspace)

Measured locally on 13 December 2026 over the 10-article FICTIONAL Port Meridian workspace (5 queries; retrieval + packing + deterministic verification, excluding external OpenAI API network round-trip):

| Backend | Deployment topology | Workspace boot | `/ask` p50 | `/ask` max | App RSS | DB container RAM | Total RAM |
| --- | --- | --- | --- | --- | --- | --- | --- |
| **Embedded Kuzu** (`kuzu_buffer_mb=256`) | **1 container** (FastAPI + Kuzu) | `346 ms` | **`52.0 ms`** | `76.8 ms` | `340.9 MB` | `0 MB` | **`~341 MB`** |
| **HydraDB 0.5.0** (Docker `ghcr.io/hydra-db/hydradb:0.5.0`) | **2 containers** (FastAPI + HydraDB) | `692 ms` | **`27.2 ms`** | `79.8 ms` | `222.0 MB` | `1,612 MB` (`1.612 GiB`) | **`~1,834 MB`** |

### Takeaways
- Both backends serve `/ask` in **< 80 ms** locally on a 10–15 document workspace (compared to ~11.2 s p50 on the 609-document benchmark graph). Adding `gpt-4o-mini` answering adds ~400–900 ms per uncached query (cached queries remain < 80 ms).
- **Embedded Kuzu** fits comfortably inside a **512 MB–1 GB** single-container instance (`341 MB` RSS) with zero external DB hosting cost.
- **HydraDB** requires a **2 GB+** host or separate DB container (`1.612 GiB` baseline container RAM) and is only warranted if explicitly required or shared across multiple remote clients.

---

## 2. Hosting Options (Embedded Kuzu Single-Container)

| Option | Instance Size | Approx. Monthly Cost | Pros | Tradeoffs |
| --- | --- | --- | --- | --- |
| **Fly.io** (`shared-cpu-1x`, `1 GB` RAM + 1 GB volume) | 1 GB RAM | **~$5–$8 / mo** | Tiny persistent volume for SQLite + Kuzu + `llm_cache`; easy `fly launch` with `Dockerfile`; instant wake or always-on. | Volume attached to one machine/region; vertical scale only for embedded Kuzu. |
| **Render** (Starter Web Service + 1 GB Disk) | 512 MB–2 GB RAM | **~$7–$15 / mo** (`512 MB` Starter is $7/mo + disk ~$0.25/GB; `2 GB` Standard $25/mo) | Zero-ops Git auto-deploy from `Dockerfile`; built-in HTTPS. | 512 MB tier is tight once Kuzu + uvicorn + numpy peak simultaneously; 1 GB+ recommended. Free tier sleeps and loses ephemeral disk unless re-seeded at boot. |
| **Railway** (Hobby plan, container + volume) | 512 MB–2 GB RAM (usage-billed) | **~$5–$10 / mo** | Simple `Dockerfile` deploy; pay-per-MB RAM usage fits ~341 MB RSS cheaply; easy env-var management for `OPENAI_API_KEY`. | No built-in multi-region HA for embedded SQLite/Kuzu; requires volume mount to persist analyst reviews across restarts. |

**Recommendation for deadline (embedded Kuzu):** **Fly.io (1 GB RAM + volume)** or **Railway** — single `Dockerfile`, ~$5–$8/mo, `~341 MB` steady RSS, re-seeds the FICTIONAL workspace idempotently on boot if empty.

---

## 3. Running Locally (Docker or Bare Metal)

```bash
# 1. Local bare-metal smoke test (FICTIONAL stub demo mode when no API key is set)
./scripts/smoke_test.sh

# 2. Docker Compose (set OPENAI_API_KEY in .env for live LLM mode; omit for stub mode)
docker compose up --build
# Open http://127.0.0.1:8000/
```

