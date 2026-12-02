# `make verify` answers "is this change shippable": exit 0 means yes. It never
# prompts, and writes .verify/summary.md (one row per step) with each step's log
# beside it, on a failing run too. `make verify-full` is what CI runs.
#
# The database comes from DATABASE_URL and the smoke server listens on PORT.

DATABASE_URL ?=
PORT ?= 8797
WALLS_TEST_DATABASE_URL ?= $(DATABASE_URL)
export WALLS_TEST_DATABASE_URL

VERIFY_DIR ?= .verify
VERIFY_SUMMARY := $(VERIFY_DIR)/summary.md

.PHONY: verify verify-full

# $(call verify_step,name,command): run command with its output in
# .verify/<name>.log, add a summary row, and stop on failure.
define verify_step
	@start=$$(date +%s); \
	if ( $(2) ) >$(VERIFY_DIR)/$(1).log 2>&1 </dev/null; then res=pass; else res=fail; fi; \
	printf '| %s | %s | %ss |\n' '$(1)' "$$res" "$$(( $$(date +%s) - start ))" >>$(VERIFY_SUMMARY); \
	echo "$$res  $(1)"; \
	if [ "$$res" = fail ]; then \
		tail -n 60 $(VERIFY_DIR)/$(1).log; \
		echo "verify: step '$(1)' failed; log in $(VERIFY_DIR)/$(1).log, summary in $(VERIFY_SUMMARY)"; \
		exit 1; \
	fi
endef

define verify_reset
	@rm -rf $(VERIFY_DIR) && mkdir -p $(VERIFY_DIR)
	@printf '| step | result | time |\n| --- | --- | --- |\n' >$(VERIFY_SUMMARY)
endef

# Start the server against DATABASE_URL, wait for /healthz to answer, then stop it.
# Nothing calls the LLM during startup, so llm_url only has to be set.
SMOKE = WALLS_DATABASE_URL='$(DATABASE_URL)' WALLS_PORT=$(PORT) WALLS_LLM_URL=http://127.0.0.1:9 \
	uv run --frozen walls serve & pid=$$!; \
	for i in $$(seq 30); do \
		curl -fsS http://127.0.0.1:$(PORT)/healthz && ok=1 && break; sleep 1; \
	done; \
	kill $$pid; wait $$pid; [ -n "$$ok" ]

define verify_fast
	$(call verify_step,sync,uv sync --frozen)
	$(call verify_step,format,uv run --frozen ruff format --check .)
	$(call verify_step,lint,uv run --frozen ruff check .)
	$(call verify_step,test,uv run --frozen pytest -q)
	$(call verify_step,build,uv build)
	$(call verify_step,smoke,$(SMOKE))
endef

## verify: format, lint, tests, build, then start the server and smoke it once
verify:
	$(verify_reset)
	$(verify_fast)
	@echo "verify passed; summary in $(VERIFY_SUMMARY)"

## verify-full: verify plus the Docker image CI publishes
verify-full:
	$(verify_reset)
	$(verify_fast)
	$(call verify_step,image,docker build -f deploy/Dockerfile .)
	@echo "verify-full passed; summary in $(VERIFY_SUMMARY)"
