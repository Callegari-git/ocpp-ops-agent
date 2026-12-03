PYTHON ?= python3

.PHONY: test lint demo e2e

test:
	$(PYTHON) -m pytest

lint:
	$(PYTHON) -m ruff check .
	$(PYTHON) -m ruff format --check .

# Embedded CSMS + the default fleet, with the live status table. Logs go to logs/.
demo:
	$(PYTHON) -m ocpp_ops.fleet --fleet fleet.yaml --log-dir logs

# First end-to-end runs with a real model: A1, B1, B5 and N2 in parallel, about 8 minutes.
# They call the API (cents with Haiku, about a dollar with Sonnet) and need the key in
# OCPP_OPS_ANTHROPIC_KEY. Results: e2e/<model>/<time>/, with a summary table at the end
# and, under it, the isolation check of each run's transcript (a leak fails the command).
#   make e2e MODEL=claude-haiku-5-5
#   make e2e MODEL=claude-sonnet-5-5
MODEL ?= claude-haiku-5-5
e2e:
	$(PYTHON) -m ocpp_ops.eval.e2e --model $(MODEL)
