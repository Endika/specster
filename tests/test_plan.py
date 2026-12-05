import pytest

from specster.plan import (
    PlanError,
    _reaches,
    levels,
    max_parallel,
    mermaid,
    norm_path,
    normalize_plan,
    plan_payload,
)
from specster.schemas import PlanTask


def t(id: str, files: list[str], deps: list[str] | None = None) -> PlanTask:
    return PlanTask(
        id=id, title=id, description=id, files=files, depends_on=deps or [], acceptance=["ok"]
    )


def test_independent_tasks_on_the_same_file_are_chained_in_listed_order() -> None:
    tasks, fixes = normalize_plan([t("a", ["x.py"]), t("b", ["x.py", "y.py"]), t("c", ["z.py"])])
    by_id = {task.id: task for task in tasks}
    assert by_id["b"].depends_on == ["a"]
    assert by_id["c"].depends_on == []
    assert fixes == ["b now runs after a: both touch x.py"]


def test_already_ordered_tasks_are_left_alone() -> None:
    tasks, fixes = normalize_plan(
        [t("a", ["x.py"]), t("b", ["y.py"], ["a"]), t("c", ["x.py"], ["b"])]
    )
    assert fixes == []
    assert [task.depends_on for task in tasks] == [[], ["a"], ["b"]]


def test_a_task_listed_before_the_one_it_waits_for_is_already_ordered() -> None:
    tasks, fixes = normalize_plan([t("a", ["x.py"], ["b"]), t("b", ["x.py"])])
    assert fixes == []
    assert [task.depends_on for task in tasks] == [["b"], []]


def test_a_pair_without_shared_files_does_not_stop_the_pairs_after_it() -> None:
    tasks, fixes = normalize_plan([t("a", ["x.py"]), t("b", ["y.py"]), t("c", ["x.py"])])
    assert fixes == ["c now runs after a: both touch x.py"]
    assert [task.depends_on for task in tasks] == [[], [], ["a"]]


class _CountingDeps(dict[str, list[str]]):
    def __init__(self, *args: dict[str, list[str]]) -> None:
        super().__init__(*args)
        self.expanded: list[str] = []

    def __getitem__(self, key: str) -> list[str]:
        self.expanded.append(key)
        return super().__getitem__(key)


def test_reaches_expands_a_node_reachable_by_two_paths_once() -> None:
    deps = _CountingDeps({"a": ["b", "c"], "b": ["d"], "c": ["d"], "d": []})
    assert _reaches(deps, "a", "missing") is False
    assert sorted(deps.expanded) == ["a", "b", "c", "d"]


def test_cycle_is_an_error() -> None:
    with pytest.raises(PlanError, match="cycle"):
        normalize_plan([t("a", ["x"], ["b"]), t("b", ["y"], ["a"])])


def test_unknown_dependency_is_an_error() -> None:
    with pytest.raises(PlanError, match="unknown task 'zzz'"):
        normalize_plan([t("a", ["x"], ["zzz"])])


def test_duplicate_id_is_an_error() -> None:
    with pytest.raises(PlanError, match="duplicate"):
        normalize_plan([t("a", ["x"]), t("a", ["y"])])


def test_every_duplicate_id_is_listed_in_order() -> None:
    plan = [t("b", ["1"]), t("a", ["2"]), t("b", ["3"]), t("a", ["4"]), t("c", ["5"])]
    with pytest.raises(PlanError) as err:
        normalize_plan(plan)
    assert str(err.value) == "duplicate task ids: a, b"


def test_levels_and_parallelism() -> None:
    tasks = [t("a", ["1"]), t("b", ["2"]), t("c", ["3"], ["a", "b"]), t("d", ["4"])]
    assert levels(tasks) == {"a": 0, "b": 0, "c": 1, "d": 0}
    assert max_parallel(tasks) == 3


def test_an_empty_plan_has_no_parallelism() -> None:
    assert max_parallel([]) == 0


def test_fully_sequential_plan_has_parallelism_one() -> None:
    assert max_parallel([t("a", ["1"]), t("b", ["2"], ["a"]), t("c", ["3"], ["b"])]) == 1


def test_mermaid_lists_every_edge() -> None:
    out = mermaid([t("a", ["1"]), t("b", ["2"], ["a"])])
    assert out.splitlines()[0] == "graph TD"
    assert "  t_a --> t_b" in out


def test_mermaid_swaps_double_quotes_in_titles_for_single_ones() -> None:
    task = t("a", ["1"]).model_copy(update={"title": 'say "hi"'})
    assert mermaid([task]).splitlines()[1] == "  t_a[\"say 'hi'\"]"


def test_mermaid_node_ids_cannot_collide_with_keywords() -> None:
    out = mermaid([t("end", ["1"]), t("graph", ["2"], ["end"]), t("a--b", ["3"], ["graph"])])
    assert out.splitlines()[1:] == [
        '  t_end["end"]',
        '  t_graph["graph"]',
        '  t_a__b["a--b"]',
        "  t_end --> t_graph",
        "  t_graph --> t_a__b",
    ]


def test_payload_hash_is_stable_across_calls() -> None:
    tasks = [t("a", ["1"])]
    assert plan_payload(tasks) == plan_payload(list(tasks))


@pytest.mark.parametrize("other", ["./app.py", "app.py/", ".//app.py", "src/../app.py"])
def test_spellings_of_one_path_are_the_same_file(other: str) -> None:
    tasks, fixes = normalize_plan([t("a", ["app.py"]), t("b", [other])])
    assert tasks[1].depends_on == ["a"] and fixes == ["b now runs after a: both touch app.py"]
    assert norm_path(other) == "app.py"
