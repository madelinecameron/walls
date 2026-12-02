# `make verify` answers "is this change shippable": exit 0 means yes. It never
# prompts, and writes .verify/summary.md (one row per step) with each step's log
# beside it, on a failing run too.
#
# Tests and the smoke server use WALLS_TEST_DATABASE_URL, which the tests wipe,
# so point it at a disposable Postgres. When it is unset, verify starts a
# throwaway pgvector container and removes it on exit. The smoke server listens
# on PORT.

PORT ?= 8797

VERIFY_DIR ?= .verify
VERIFY_SUMMARY := $(VERIFY_DIR)/summary.md

.PHONY: verify verify-full _verify _verify-full

# Run the rest of the line with WALLS_TEST_DATABASE_URL set, starting a pgvector
# container for it when it is unset. `make -n` skips the container.
ifneq (,$(findstring n,$(firstword -$(MAKEFLAGS))))
WITH_TEST_DB =
else
WITH_TEST_DB = if [ -z "$$WALLS_TEST_DATABASE_URL" ]; then \
		name=walls-verify-$$$$; \
		docker run -d --rm --name $$name -e POSTGRES_PASSWORD=test -p 127.0.0.1::5432 \
			pgvector/pgvector:0.8.1-pg17 >/dev/null || exit 1; \
		trap "docker rm -f $$name >/dev/null" EXIT; \
		deadline=$$(( $$(date +%s) + 300 )); \
		until docker exec $$name pg_isready -q -U postgres -h 127.0.0.1; do \
			[ $$(date +%s) -lt $$deadline ] || { echo "verify: test Postgres not ready after 300s"; exit 1; }; \
			sleep 1; \
		done; \
		export WALLS_TEST_DATABASE_URL="postgresql://postgres:test@$$(docker port $$name 5432/tcp | head -n1)/postgres"; \
	fi;
endif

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

# Start the server against WALLS_TEST_DATABASE_URL, wait for /healthz to answer, then stop it.
# Nothing calls the LLM during startup, so llm_url only has to be set.
SMOKE = WALLS_DATABASE_URL="$$WALLS_TEST_DATABASE_URL" WALLS_PORT=$(PORT) WALLS_LLM_URL=http://127.0.0.1:9 \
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
	@$(WITH_TEST_DB) $(MAKE) --no-print-directory _verify

_verify:
	$(verify_fast)
	@echo "verify passed; summary in $(VERIFY_SUMMARY)"

## verify-full: verify plus the Docker image CI publishes
verify-full:
	$(verify_reset)
	@$(WITH_TEST_DB) $(MAKE) --no-print-directory _verify-full

_verify-full:
	$(verify_fast)
	$(call verify_step,image,docker build -f deploy/Dockerfile .)
	@echo "verify-full passed; summary in $(VERIFY_SUMMARY)"
