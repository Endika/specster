RUN := uv run --locked

.PHONY: install lint format format-check types test test-cov mutation check

install:
	uv sync --locked

lint:
	$(RUN) ruff check .

format:
	$(RUN) ruff check --fix .
	$(RUN) ruff format .

format-check:
	$(RUN) ruff format --check .

types:
	$(RUN) mypy

test:
	$(RUN) pytest -q

test-cov:
	$(RUN) pytest --cov --cov-report=term-missing

# MUTANTS narrows the run to some mutmut name globs; the mutants left out are "not checked".
# A timeout counts as caught, as in mutmut's own score. mutation/equivalents.txt lists the
# survivors no test can tell from the original code, one per line with its reason.
mutation:
	$(RUN) mutmut run $(MUTANTS)
	test -z "$$($(RUN) mutmut results | grep -v -e ': not checked$$' -e ': timeout$$' \
		| awk 'NR == FNR { if (NF && $$1 !~ /^#/) ok[$$1 ":"]; next } !($$1 in ok)' \
		mutation/equivalents.txt -)"

check: lint format-check types test
