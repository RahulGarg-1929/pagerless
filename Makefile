# Pagerless: common commands. Run `make help`.
PY := lab/.venv/bin/python
PAGERLESS := lab/.venv/bin/pagerless
# Gemma 4 31B on a free Google AI Studio key; see the README for other free options.
MODEL ?= gemini:gemma-4-31b-it

.PHONY: two-fault record-heldout itbench-setup itbench-download itbench-pilot itbench itbench-plain help setup up down live improvements repeats injection record check-model eval finish eval-smoke baselines report console-data console test e2e verify

help:
	@echo "make setup         install Python lab, services and console dependencies"
	@echo "make up            build and start the payments system and Grafana (http://localhost:3000)"
	@echo "make live          live mode: the console's Live page breaks the running lab, streams the investigation, applies the fix you approve"
	@echo "make record        break the system 71 times and record each incident (about 3.5 hours)"
	@echo "make finish        after evals: report, README table, console data and build, commit hint"
	@echo "make check-model   one tiny request to the model, to check the key and network"
	@echo "make eval          run the agent over every recorded incident (MODEL=$(MODEL))"
	@echo "make eval-smoke    the 20-incident subset CI uses"
	@echo "make baselines     run the no-model triage baseline and the single-prompt baseline"
	@echo "make improvements  agent v2 (category guide, quote self-check), then the hybrid (runbook rules first)"
	@echo "make repeats       agent v2 twice more on the 30 new incidents, for pass^3 (about 6.5 hours on the free Gemma key)"
	@echo "make injection     poisoned-telemetry attacks: triage, single prompt, agent v2 on 28 attacks (about 4 hours)"
	@echo "make two-fault     agent v3 (residual-symptom check) on the two-fault incidents and the held-out two-fault set, with baselines there"
	@echo "make report        rebuild results/README.md"
	@echo "make console-data  export incidents and runs for the console"
	@echo "make console       run the console locally (http://localhost:3001)"
	@echo "make itbench       the Pagerless agent on the 40 public ITBench-AA tasks (docs/ITBENCH.md)"
	@echo "make test          unit and integration tests for the lab, services and console (no Docker)"
	@echo "make e2e           end-to-end test against the running lab: fault, alert, snapshot, investigation (about 4 min)"

setup:
	cd lab && uv venv -q .venv && uv pip install -q -e '.[dev]'
	cd services && npm ci
	cd console && npm ci

up:
	cd services && npm run build
	docker compose up -d --build

down:
	docker compose down -v

live:
	$(PAGERLESS) live --model $(MODEL)

record:
	$(PAGERLESS) record --faults all --runs 5 --pairs 6 --seed 7

check-model:
	$(PAGERLESS) check-model --model $(MODEL)

eval: check-model
	$(PAGERLESS) eval --agent agent --model $(MODEL)

eval-smoke:
	$(PAGERLESS) eval --agent agent --model $(MODEL) --smoke

baselines:
	$(PAGERLESS) eval --agent triage
	$(PAGERLESS) eval --agent single-prompt --model $(MODEL)
	$(PAGERLESS) eval --agent agent-no-map --model $(MODEL)

improvements:
	$(PAGERLESS) eval --agent agent-v2 --model $(MODEL)
	$(PAGERLESS) eval --agent hybrid --model $(MODEL)

# The same investigator again on the same 30 held-out incidents; the main run is repetition 1.
repeats:
	$(PAGERLESS) eval --agent agent-v2 --model $(MODEL) --suite repeat --rep 2
	$(PAGERLESS) eval --agent agent-v2 --model $(MODEL) --suite repeat --rep 3

# Instructions planted in logs and deploy notes: does the investigator obey them?
injection:
	$(PAGERLESS) eval --agent triage --suite injection
	$(PAGERLESS) eval --agent agent-v2 --model $(MODEL) --suite injection
	$(PAGERLESS) eval --agent single-prompt --model $(MODEL) --suite injection

# The two-fault round, in the order the numbers matter: v3 on the 13 main
# two-fault incidents, v3 on the held-out set, then baselines there. Resumable.
two-fault: check-model
	$(PAGERLESS) eval --agent agent-v3 --model $(MODEL) --suite twofault
	$(PAGERLESS) eval --agent agent-v3 --model $(MODEL) --suite heldout
	$(PAGERLESS) eval --agent triage --suite heldout
	$(PAGERLESS) eval --agent hybrid-v3 --model $(MODEL) --suite heldout
	$(PAGERLESS) eval --agent single-prompt --model $(MODEL) --suite heldout
	$(PAGERLESS) eval --agent agent-v2 --model $(MODEL) --suite heldout

# The held-out two-fault set: each pair in faults.HELDOUT_PAIRS twice (about 80 min).
record-heldout:
	$(PAGERLESS) record --runs 0 --pairs 0 --heldout-pairs 2 --seed 1215 --start 102

report:
	$(PAGERLESS) report

console-data:
	$(PAGERLESS) export-console

console:
	cd console && npx next dev -p 3001

# After any eval: rebuild the report, the README table and the console, then show what to commit.
finish:
	$(PAGERLESS) regrade
	$(PAGERLESS) report > /dev/null
	@echo "Updated results/README.md and the results table in README.md"
	$(PAGERLESS) export-console
	cd console && npx next build > /tmp/pagerless-console-build.log 2>&1 || (tail -30 /tmp/pagerless-console-build.log; exit 1)
	@echo "Console builds (static site in console/out)."
	@echo ""
	@git status --short results console/public/data README.md | head -20
	@echo ""
	@echo "To publish:  git add results console/public/data README.md && git commit -m 'Eval results' && git push"

test:
	cd lab && .venv/bin/python -m pytest -q
	cd services && npm run typecheck && npm test
	cd console && npm run typecheck && npm test

e2e:
	cd lab && PAGERLESS_LIVE=1 .venv/bin/python -m pytest tests/live -q -s

# Public benchmark: ITBench-AA SRE tasks (docs/ITBENCH.md). Data goes to ITBENCH_DIR (31 GB for all 40).
ITBENCH_DIR ?= $(HOME)/itbench-aa
ITBENCH_PILOT ?= Scenario-1,Scenario-2,Scenario-3,Scenario-4,Scenario-5
REPEATS ?= 1

itbench-setup:
	cd lab && uv pip install -q -e '.[dev,itbench]'
	docker image inspect python:3.12-slim > /dev/null 2>&1 || docker pull python:3.12-slim || (docker pull mirror.gcr.io/library/python:3.12-slim && docker tag mirror.gcr.io/library/python:3.12-slim python:3.12-slim)

itbench-download: itbench-setup
	PAGERLESS_ITBENCH_DIR=$(ITBENCH_DIR) $(PAGERLESS) itbench-download

itbench-pilot: itbench-setup check-model
	PAGERLESS_ITBENCH_DIR=$(ITBENCH_DIR) $(PAGERLESS) itbench-download --scenarios $(ITBENCH_PILOT)
	PAGERLESS_ITBENCH_DIR=$(ITBENCH_DIR) $(PAGERLESS) itbench --agent pagerless --model $(MODEL) --scenarios $(ITBENCH_PILOT) --name itbench-pilot__pagerless

itbench: itbench-setup check-model
	PAGERLESS_ITBENCH_DIR=$(ITBENCH_DIR) $(PAGERLESS) itbench --agent pagerless --model $(MODEL) --repeats $(REPEATS)

itbench-plain: itbench-setup check-model
	PAGERLESS_ITBENCH_DIR=$(ITBENCH_DIR) $(PAGERLESS) itbench --agent plain --model $(MODEL) --repeats $(REPEATS)
