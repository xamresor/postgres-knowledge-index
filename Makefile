.PHONY: install check build graph docs update label status open vendor demo demo-build qmd-backend serve test test-all smoke mutation release-catalogs help
.DEFAULT_GOAL := help

install: ## First-run setup: check requirements, create config, print the MCP snippet
	@bin/install

check:  ## Report what is missing without writing anything
	@bin/install --check

build:  ## Full build: cross-repo graph + qmd KI
	@bin/ki build

graph:  ## Rebuild the merged code graph only
	@bin/ki graph

docs:     ## Reindex docs into the qmd collection only
	@bin/ki docs

update: ## Refresh graph + KI (AST + embeddings, no API cost)
	@bin/ki update

label:  ## (Re)name communities by namespace/domain (deterministic, no API cost)
	@bin/ki label

status: ## Graph diagnostics + qmd index health
	@bin/ki status

open:   ## Open the dashboard (graph + status) in a browser
	@bin/ki open

vendor: ## Download the renderer once for offline use (git-ignored; works installed too)
	@bin/ki vendor

demo:   ## Open the bundled demo dashboard (a fictional shop) — no build, no config needed
	@KI_HOME="$(CURDIR)/examples/demo" python3 -c "import sys; sys.path.insert(0,'bin'); import paths; paths.stage_web()"
	@if [ -f web/vendor/vis-network.min.js ]; then mkdir -p examples/demo/web/vendor && \
		cp web/vendor/vis-network.min.js examples/demo/web/vendor/; fi
	@xdg-open examples/demo/web/index.html 2>/dev/null || echo "open examples/demo/web/index.html"

demo-build: ## Rebuild the demo graph from examples/demo/src (needs graphify + php)
	@examples/demo/build.sh

qmd-backend: ## Re-pick the qmd embedding backend (none|llama|other)
	@bin/ki qmd-backend

serve:  ## HTTP API on 127.0.0.1:8899 (same core as MCP; PORT=… TOKEN=… to override)
	@bin/ki-api --port $${PORT:-8899} $${TOKEN:+--token $$TOKEN}

test:   ## Run the unit tests (stdlib unittest, no deps)
	@python3 -m unittest discover -s tests

test-all:   ## Run every test in both modes (files, Postgres); fails when a test ran in no mode
	@.venv/bin/python tests/run_all.py

backup-test:   ## Dump a test schema with pg_dump, restore it, check the tools answer the same (docs/backup.md; needs .env.pg loaded)
	@[ -n "$${KI_DATABASE_URL:-}" ] || { echo "backup-test: KI_DATABASE_URL is not set (set -a; . ./.env.pg; set +a)"; exit 2; }
	@out="$$(cd tests && ../.venv/bin/python -m unittest -v test_pg_backup 2>&1)"; rc=$$?; echo "$$out"; \
	  if [ $$rc -ne 0 ] || echo "$$out" | grep -q skipped; then echo "backup-test: failed or skipped (see above)"; exit 1; fi

smoke:  ## The new user's path against a real image: compose up, demo build, MCP calls, update, down (IMAGE=... for a local build)
	@KI_SMOKE_IMAGE="$${IMAGE:-$${KI_SMOKE_IMAGE:-ghcr.io/xamresor/postgres-knowledge-index:latest}}" tests/smoke/user_path.sh

mutation: ## Break the link_http matcher on purpose; every mutant must fail the tests
	@python3 bench/mutation.py

release-catalogs: ## After a release tag: LobeHub listing from lhm.plugin.json, then wait until the MCP Registry (CI) has VERSION
	@v="$$(tr -d '[:space:]' < VERSION)"; \
	echo "LobeHub: lhm.plugin.json, version $$v"; \
	npx -y @lobehub/market-cli plugin update || { echo "LobeHub failed: sign in with 'npx -y @lobehub/market-cli login', then run this again"; exit 1; }; \
	echo "MCP Registry: waiting for $$v (the CI job 'registry' publishes it after the image, up to 15 min)"; \
	for i in $$(seq 1 30); do \
	  if curl -fsS "https://registry.modelcontextprotocol.io/v0.1/servers?search=io.github.xamresor/postgres-knowledge-index" \
	     | python3 -c 'import json,sys; v=sys.argv[1]; d=json.load(sys.stdin); sys.exit(0 if any(s["server"].get("version")==v for s in d.get("servers",[])) else 1)' "$$v"; then \
	    echo "MCP Registry: $$v is listed"; exit 0; fi; \
	  sleep 30; \
	done; \
	echo "MCP Registry: $$v is not listed after 15 min: look at the job 'registry' in GitHub Actions (workflow Image, the tag v$$v)"; exit 1

help:
	@grep -E '^[a-z-]+:.*##' $(MAKEFILE_LIST) | sed -E 's/:.*## /\t/' | sort
