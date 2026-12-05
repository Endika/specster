RUN := uv run --locked

.PHONY: install lint format format-check types test mutation check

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

# MUTANTS narrows the run to some mutmut name globs; the mutants left out are "not checked".
mutation:
	$(RUN) mutmut run $(MUTANTS)
	test -z "$$($(RUN) mutmut results | grep -v ': not checked$$')"

check: lint format-check types test
