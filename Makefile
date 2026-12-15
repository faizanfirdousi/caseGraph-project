PYTHON ?= .venv/bin/python
PIP ?= .venv/bin/pip
SPLIT ?= dev
SYSTEMS ?= A,B,C,D,E,F,G

.PHONY: data replay-cache install hydradb-up hydradb-down gate0 ingest build-graph graph eval eval-fast test lint verify check-frozen product-eval

# MultiHop-RAG from Hugging Face, SHA-256 verified against the files all numbers used.
data:
	./benchmark/scripts/fetch_data.sh

# Cached Bedrock answers of the frozen test run (freeze-v1): replay with no API spend.
replay-cache:
	mkdir -p data/cache/llm
	tar xzf benchmark/llm_cache/freeze-v1-test-answers.tar.gz -C data/cache/llm

install:
	$(PIP) install -e ".[dev]"
	$(PIP) freeze > requirements.lock.txt

hydradb-up:
	./scripts/hydradb_up.sh

hydradb-down:
	docker rm -f hydradb || true

gate0:
	$(PYTHON) scripts/gate0_probe.py --backend hydradb

ingest:
	$(PYTHON) -m casegraph.ingestion.register --config eval.yaml

build-graph:
	$(PYTHON) -m casegraph.graph.build --config eval.yaml --concurrency 8

graph: ingest build-graph
	@echo "L1 corpus registered and L2 graph built."

eval:
	$(PYTHON) -m casegraph.evaluation.runner --split $(SPLIT) --systems $(SYSTEMS)

eval-fast:
	$(PYTHON) -m casegraph.evaluation.runner --split fast --systems $(SYSTEMS) --limit 20

test:
	$(PYTHON) -m pytest -q

lint:
	$(PYTHON) -m ruff check src tests scripts

check-frozen:
	./scripts/check_frozen.sh

verify: lint test check-frozen
	@echo "verify: lint + tests + freeze tripwire all green."

# Opt-in live head-to-head eval (requires an LLM key; writes results/product_eval/).
product-eval:
	$(PYTHON) scripts/product_eval.py --golden tests/golden_product/head_to_head.json
