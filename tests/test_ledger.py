import threading

import pytest

from specster.config import ModelConfig, PriceEntry
from specster.ledger import Ledger
from specster.llm.base import Usage

MTOK = Usage(1_000_000, 0, 0, 0)


def test_costs_are_summed_per_role_from_many_threads() -> None:
    led = Ledger({})
    worker = ModelConfig(model="claude-sonnet-5")
    threads = [threading.Thread(target=led.add, args=("worker", worker, MTOK, 1)) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    led.add("reviewer", ModelConfig(model="claude-opus-5-5"), MTOK, 2)
    roles = led.roles()
    assert roles["worker"].cost_usd == 16.0 and roles["worker"].turns == 8
    assert led.cost() == 20.0 and led.turns() == 10 and led.usage().input_tokens == 9_000_000


def test_an_unpriced_role_makes_the_total_unknown_but_keeps_the_known_part() -> None:
    led = Ledger({})
    led.add("worker", ModelConfig(provider="openai", model="gpt-x"), MTOK, 1)
    led.add("reviewer", ModelConfig(model="claude-opus-5-5"), MTOK, 1)
    assert led.cost() is None and led.known_cost() == 4.0 and led.unpriced() == ["worker"]


def test_a_role_with_unknown_usage_makes_the_total_unknown() -> None:
    led = Ledger({})
    led.add("reviewer", ModelConfig(model="claude-opus-5-5"), MTOK, 1)
    led.mark_unknown("worker", ModelConfig(model="claude-sonnet-5"))
    assert led.cost() is None and led.known_cost() == 4.0
    assert led.roles()["worker"].cost_usd is None and led.unpriced() == []


def test_a_meter_counts_toward_the_known_cost_until_it_is_closed() -> None:
    led = Ledger({})
    worker = ModelConfig(model="claude-sonnet-5")
    meter = led.meter(worker)
    meter.turn(MTOK)
    meter.turn(MTOK)
    assert led.known_cost() == 4.0 and led.roles() == {} and led.turns() == 0
    led.add("worker", worker, MTOK + MTOK, 2)
    meter.close()
    meter.close()
    assert led.known_cost() == led.cost() == 4.0 and led.roles()["worker"].turns == 2


def test_a_meter_counts_the_turns_it_has_seen() -> None:
    meter = Ledger({}).meter(ModelConfig(model="claude-sonnet-5"))
    meter.turn(Usage(100, 50, 0, 0))
    meter.turn(Usage(1, 1, 0, 0))
    assert meter.turns == 2 and meter.usage.input_tokens == 101


def test_a_role_reports_every_kind_of_token_it_used() -> None:
    led = Ledger({})
    led.add("worker", ModelConfig(model="claude-opus-5-5"), Usage(1, 2, 3, 4), 1)
    role = led.roles()["worker"]
    assert (role.input_tokens, role.cache_read_tokens) == (1, 2)
    assert (role.cache_write_tokens, role.output_tokens) == (3, 4)


def test_the_known_cost_is_rounded_to_six_decimals() -> None:
    led = Ledger({"m": PriceEntry(input=0.5, output=0, cache_read=0, cache_write=0)})
    led.add("worker", ModelConfig(model="m"), Usage(3, 0, 0, 0), 1)
    assert led.known_cost() == 0.000002


def test_the_known_cost_drops_what_the_sum_carries_beyond_six_decimals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("specster.ledger.cost_usd", lambda *_: 1.0000004)
    led = Ledger({})
    led.add("worker", ModelConfig(model="m"), Usage(1, 0, 0, 0), 1)
    assert led.known_cost() == 1.0
