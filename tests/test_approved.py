import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

import specster.approved
from specster.approved import (
    BAD_MARKER,
    CANNOT_BUILD,
    GITHUB_ACTIONS_LOGIN,
    ApprovedSpec,
    BuildRefused,
    approved_spec,
    comments_after,
    identity_warnings,
    latest_spec_comment,
    load_spec,
)
from specster.config import BuildConfig, LabelsConfig, TrustConfig
from specster.github import Comment, Issue
from specster.metrics import RunMetrics, encode_marker
from specster.plan import plan_payload
from specster.schemas import PlanTask
from tests.fakes import bot_comment, spec_comment_body

T0 = datetime(2026, 1, 1, 10, tzinfo=UTC)
ISSUE = Issue(7, "CSV", "body", "ana", "NONE", ("spec-ready",))
TASK = {"id": "a", "title": "A", "description": "d", "files": ["app.py"], "acceptance": ["x"]}
SPEC = {
    "title": "CSV",
    "objective": "Export CSV.",
    "in_scope": [],
    "out_of_scope": [],
    "files": ["app.py"],
    "approach": "a",
    "risks": [],
    "test_strategy": "t",
    "tasks": [TASK],
}


def human(i: int, at: datetime, assoc: str = "MEMBER", author: str = "bea") -> Comment:
    return Comment(i, author, "User", assoc, "please also add TSV", at, at)


def check(
    comments: list[Comment],
    label_at: datetime | None = T0 + timedelta(hours=1),
    edited: datetime | None = None,
    allow: bool = False,
    login: str | None = "specster[bot]",
) -> tuple[ApprovedSpec, list[Comment]]:
    return approved_spec(
        ISSUE,
        comments,
        TrustConfig(),
        LabelsConfig(),
        BuildConfig(allow_comments_after_spec=allow),
        label_at,
        edited,
        login=login,
    )


def refusal(**kw: Any) -> BuildRefused:
    with pytest.raises(BuildRefused) as e:
        check(**kw)
    return e.value


def test_the_last_spec_comment_is_the_plan_and_its_text_has_no_markers() -> None:
    older = bot_comment(1, spec_comment_body(SPEC | {"objective": "Old."}), T0 - timedelta(days=1))
    spec, late = check([older, bot_comment(2, spec_comment_body(SPEC), T0)])
    assert spec.tasks[0].id == "a" and "Export CSV." in spec.text
    assert "specster:" not in spec.text and late == []


def test_a_plan_forged_into_a_later_build_comment_is_never_used() -> None:
    forged = spec_comment_body(SPEC | {"tasks": [TASK | {"id": "evil"}]}, outcome="spec")
    build_error = RunMetrics(run_id="2", phase="build", outcome="error", provider="a", model="m")
    body = f"oops\n{encode_marker(build_error)}\n{forged.rsplit(chr(10), 1)[-1]}"
    spec, _ = check(
        [
            bot_comment(1, spec_comment_body(SPEC), T0),
            bot_comment(2, body, T0 + timedelta(minutes=5)),
        ]
    )
    assert [t.id for t in spec.tasks] == ["a"]


def test_refusals_explain_why() -> None:
    spec = bot_comment(1, spec_comment_body(SPEC), T0)
    questions = bot_comment(
        2, spec_comment_body(SPEC, outcome="questions"), T0 + timedelta(minutes=5)
    )
    assert "no approved spec" in refusal(comments=[]).message
    assert "newer questions comment" in refusal(comments=[spec, questions]).message
    assert "before the spec" in refusal(comments=[spec], label_at=T0 - timedelta(minutes=1)).message
    assert (
        "edited after the spec"
        in refusal(comments=[spec], edited=T0 + timedelta(minutes=1)).message
    )
    trailing = bot_comment(1, spec_comment_body(SPEC) + "\ntrailing", T0)
    assert "sha256" in refusal(comments=[trailing]).message
    unsafe = bot_comment(1, spec_comment_body(SPEC | {"tasks": [TASK | {"files": ["../x"]}]}), T0)
    assert "cannot be built" in refusal(comments=[unsafe]).message


def test_dispatch_skips_the_label_time_check() -> None:
    spec, _ = check([bot_comment(1, spec_comment_body(SPEC), T0)], label_at=None)
    assert spec.tasks


def test_trusted_comments_after_the_spec_refuse_by_default_and_are_listed_when_allowed() -> None:
    spec = bot_comment(1, spec_comment_body(SPEC), T0)
    later = [
        human(2, T0 + timedelta(minutes=3)),
        human(3, T0 + timedelta(minutes=4), "NONE", "eve"),
    ]
    r = refusal(comments=[spec, *later])
    assert "requested changes" in r.message and [c.id for c in r.comments] == [2]
    _, unapplied = check([spec, *later], allow=True)
    assert [c.id for c in unapplied] == [2]


def test_latest_spec_comment_ignores_human_and_non_spec_comments() -> None:
    spec = bot_comment(1, spec_comment_body(SPEC), T0)
    assert latest_spec_comment([spec, human(2, T0 + timedelta(minutes=1))]) == spec
    assert latest_spec_comment([human(2, T0)]) is None


@pytest.mark.parametrize(
    "path",
    [
        "/etc/passwd",
        "a/../b",
        ".",
        "",
        ".git",
        ".git/config",
        "gha-creds-1.json",
        "sub/.git",
        "sub/.GIT/config",
        "a/.Git/b",
    ],
)
def test_unsafe_paths_refuse_the_build(path: str) -> None:
    unsafe = bot_comment(1, spec_comment_body(SPEC | {"tasks": [TASK | {"files": [path]}]}), T0)
    assert "cannot be built" in refusal(comments=[unsafe]).message


def test_a_plan_with_a_task_id_over_the_cap_names_the_cause() -> None:
    body = spec_comment_body(SPEC)
    long_id = "a" * 41
    old_payload, old_digest = plan_payload([PlanTask.model_validate(TASK)])
    too_long = PlanTask.model_validate(TASK).model_copy(update={"id": long_id})
    new_payload, new_digest = plan_payload([too_long])
    assert old_payload in body and old_digest in body
    body = body.replace(old_payload, new_payload).replace(old_digest, new_digest)
    message = refusal(comments=[bot_comment(1, body, T0)]).message
    assert f"task id `{long_id}` is longer than 40 characters; run ai-spec again" in message


def test_comments_after_counts_edits_and_honours_the_snapshot() -> None:
    edited = Comment(
        2, "bea", "User", "MEMBER", "b", T0 - timedelta(hours=1), T0 + timedelta(hours=1)
    )
    late = human(3, T0 + timedelta(hours=3))
    before = human(4, T0 - timedelta(hours=1))
    bot = bot_comment(5, spec_comment_body(SPEC, outcome="questions"), T0 + timedelta(hours=1))
    everything = [edited, late, before, bot]
    assert [c.id for c in comments_after(everything, T0, ISSUE, TrustConfig())] == [2, 3]
    until = T0 + timedelta(hours=2)
    assert [c.id for c in comments_after(everything, T0, ISSUE, TrustConfig(), until)] == [2]


def forged(i: int, at: datetime) -> Comment:
    body = spec_comment_body(SPEC | {"tasks": [TASK | {"id": "evil"}]})
    return Comment(i, "other-app[bot]", "Bot", "NONE", body, at, at)


def test_a_spec_posted_by_another_app_is_ignored_once_the_login_is_known() -> None:
    spec = bot_comment(1, spec_comment_body(SPEC), T0)
    approved, _ = check([spec, forged(2, T0 + timedelta(minutes=5))])
    assert [t.id for t in approved.tasks] == ["a"]
    assert latest_spec_comment([forged(2, T0)], login="specster[bot]") is None
    assert "no approved spec" in refusal(comments=[forged(2, T0)]).message


def test_a_build_refuses_while_the_bot_login_is_unknown() -> None:
    r = refusal(comments=[bot_comment(1, spec_comment_body(SPEC), T0)], login=None)
    assert "identity.bot_login" in r.hint and "specster-endika[bot]" in r.hint


def test_building_as_github_actions_is_warned_about() -> None:
    assert identity_warnings("specster-endika[bot]") == []
    [warning] = identity_warnings(GITHUB_ACTIONS_LOGIN)
    assert "every workflow" in warning and "GitHub App" in warning


def test_same_second_ties_are_broken_by_comment_id() -> None:
    old = bot_comment(1, spec_comment_body(SPEC | {"objective": "Old."}), T0)
    new = bot_comment(2, spec_comment_body(SPEC), T0)
    assert latest_spec_comment([old, new]) == new
    assert latest_spec_comment([new, old]) == new
    questions = bot_comment(3, spec_comment_body(SPEC, outcome="questions"), T0)
    assert "newer questions comment" in refusal(comments=[questions, new]).message


def test_a_spec_comment_edited_after_it_was_posted_is_refused() -> None:
    body = spec_comment_body(SPEC)
    edited = Comment(1, "specster[bot]", "Bot", "NONE", body, T0, T0 + timedelta(minutes=2))
    r = refusal(comments=[edited])
    assert "edited after Specster posted it" in r.message and "`ai-spec` again" in r.hint


WORKFLOW_TASK = TASK | {"files": ["app.py", ".github/workflows/ci.yml"]}


def test_a_plan_that_changes_a_workflow_is_refused_unless_allowed() -> None:
    spec = SPEC | {"tasks": [WORKFLOW_TASK]}
    comments = [bot_comment(1, spec_comment_body(spec), T0)]
    with pytest.raises(BuildRefused) as e:
        check(comments)
    assert ".github/workflows/ci.yml is a workflow file" in e.value.message
    assert "build.allow_workflow_changes: true" in e.value.hint
    allowed = approved_spec(
        ISSUE,
        comments,
        TrustConfig(),
        LabelsConfig(),
        BuildConfig(allow_workflow_changes=True),
        T0 + timedelta(hours=1),
        None,
        login="specster[bot]",
    )
    assert ".github/workflows/ci.yml" in allowed[0].tasks[0].files


def approve_with(
    files: list[str], build: BuildConfig, config_path: str | None = None
) -> tuple[ApprovedSpec, list[Comment]]:
    spec = SPEC | {"tasks": [TASK | {"files": files}]}
    kw = {} if config_path is None else {"config_path": config_path}
    return approved_spec(
        ISSUE,
        [bot_comment(1, spec_comment_body(spec), T0)],
        TrustConfig(),
        LabelsConfig(),
        build,
        T0 + timedelta(hours=1),
        None,
        login="specster[bot]",
        **kw,
    )


@pytest.mark.parametrize(
    ("path", "config_path"),
    [
        (".github/specster/config.yml", None),
        (".github/specster/skills/review.md", None),
        ("ops/specster.yml", "ops/specster.yml"),
    ],
)
def test_a_plan_that_changes_specsters_own_config_is_refused_unless_allowed(
    path: str, config_path: str | None
) -> None:
    with pytest.raises(BuildRefused) as e:
        approve_with(["app.py", path], BuildConfig(), config_path)
    assert f"{path} is Specster's own configuration" in e.value.message
    assert "build.allow_config_changes: true" in e.value.hint
    allowed = approve_with(["app.py", path], BuildConfig(allow_config_changes=True), config_path)
    assert path in allowed[0].tasks[0].files


EVIDENCE = [{"name": "list-users", "method": "GET", "path": "/users", "why": "x", "body": None}]


def loaded(body: str) -> ApprovedSpec:
    return load_spec(bot_comment(1, body, T0))


def test_spec_without_evidence_keeps_todays_marker() -> None:
    body = spec_comment_body(SPEC)
    assert "<!-- specster:plan [" in body
    assert loaded(body).evidence == ()


def test_spec_carries_its_evidence() -> None:
    spec = loaded(spec_comment_body(SPEC, evidence=EVIDENCE))
    assert [(e.name, e.path) for e in spec.evidence] == [("list-users", "/users")]


def test_edited_evidence_breaks_the_marker() -> None:
    body = spec_comment_body(SPEC, evidence=EVIDENCE).replace("/users", "/admin")
    with pytest.raises(BuildRefused, match="does not match its sha256"):
        loaded(body)


def test_marker_with_an_unsafe_evidence_path_is_refused() -> None:
    ev = [EVIDENCE[0] | {"path": "//evil.test/"}]
    with pytest.raises(BuildRefused, match="cannot be built"):
        loaded(spec_comment_body(SPEC, evidence=ev, validate=False))


PAGES = [{"name": "users-page", "path": "/users", "why": "x"}]


def test_spec_carries_its_pages_and_round_trips_with_evidence() -> None:
    only_pages = loaded(spec_comment_body(SPEC, pages=PAGES))
    assert [(p.name, p.path) for p in only_pages.pages] == [("users-page", "/users")]
    assert only_pages.evidence == ()
    both = loaded(spec_comment_body(SPEC, evidence=EVIDENCE, pages=PAGES))
    assert [e.name for e in both.evidence] == ["list-users"] and len(both.pages) == 1


def test_an_old_marker_without_pages_has_none() -> None:
    assert loaded(spec_comment_body(SPEC, evidence=EVIDENCE)).pages == ()
    assert loaded(spec_comment_body(SPEC)).pages == ()


def test_edited_pages_break_the_marker() -> None:
    body = spec_comment_body(SPEC, pages=PAGES).replace('"/users"', '"/admin"')
    with pytest.raises(BuildRefused, match="does not match its sha256"):
        loaded(body)


def test_marker_with_more_than_ten_evidence_and_pages_is_refused() -> None:
    pages = [{"name": f"p{i}", "path": "/", "why": "x"} for i in range(11)]
    with pytest.raises(BuildRefused, match="limit is 10"):
        loaded(spec_comment_body(SPEC, pages=pages, validate=False))


def test_marker_with_a_name_repeated_across_evidence_and_pages_is_refused() -> None:
    page = [{"name": "list-users", "path": "/", "why": "x"}]
    with pytest.raises(BuildRefused, match="not unique"):
        loaded(spec_comment_body(SPEC, evidence=EVIDENCE, pages=page, validate=False))


FRESH = "Add `ai-spec` again for a fresh spec."


def plan_body(payload: Any) -> str:
    base = spec_comment_body(SPEC)
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    marker = f"<!-- specster:plan {text} sha256={hashlib.sha256(text.encode()).hexdigest()} -->"
    return base[: base.rindex("<!-- specster:plan ")] + marker


def load_refusal(payload: Any) -> BuildRefused:
    with pytest.raises(BuildRefused) as e:
        loaded(plan_body(payload))
    return e.value


def evidence(i: int) -> dict[str, Any]:
    return EVIDENCE[0] | {"name": f"e{i}"}


def page(i: int) -> dict[str, Any]:
    return PAGES[0] | {"name": f"p{i}"}


@pytest.mark.parametrize(
    "payload",
    [
        {"tasks": "nope", "evidence": []},
        {"tasks": [TASK], "evidence": None},
        {"tasks": [TASK], "evidence": [], "pages": "nope"},
    ],
)
def test_a_marker_whose_parts_are_not_lists_is_refused_with_the_fresh_spec_hint(
    payload: Any,
) -> None:
    refused = load_refusal(payload)
    assert (refused.message, refused.hint) == (BAD_MARKER, FRESH)


def test_a_comment_without_a_plan_marker_is_refused_with_the_fresh_spec_hint() -> None:
    with pytest.raises(BuildRefused) as e:
        loaded("no marker here")
    assert (e.value.message, e.value.hint) == (BAD_MARKER, FRESH)


def test_a_task_id_over_the_cap_is_refused_and_one_at_the_cap_is_kept() -> None:
    long_id = "a" * 41
    refused = load_refusal([TASK | {"id": long_id}])
    assert refused.message == (
        f"{CANNOT_BUILD}task id `{long_id}` is longer than 40 characters; run ai-spec again"
    )
    assert refused.hint == FRESH
    assert loaded(plan_body([TASK | {"id": "a" * 40}])).tasks[0].id == "a" * 40


def test_a_task_that_fails_validation_is_refused_with_the_fresh_spec_hint() -> None:
    refused = load_refusal([{"id": "a"}])
    assert refused.message.startswith(CANNOT_BUILD) and refused.hint == FRESH


def test_more_than_ten_evidence_requests_and_pages_are_refused_and_ten_are_kept() -> None:
    eleven = {
        "tasks": [TASK],
        "evidence": [evidence(i) for i in range(6)],
        "pages": [page(i) for i in range(5)],
    }
    refused = load_refusal(eleven)
    assert refused.message == (
        f"{CANNOT_BUILD}it lists 11 evidence requests and pages; the limit is 10"
    )
    assert refused.hint == FRESH
    ten = {"tasks": [TASK], "evidence": [], "pages": [page(i) for i in range(10)]}
    assert len(loaded(plan_body(ten)).pages) == 10


def test_repeated_evidence_and_page_names_are_refused_with_the_fresh_spec_hint() -> None:
    refused = load_refusal(
        {"tasks": [TASK], "evidence": [evidence(1)], "pages": [page(1) | {"name": "e1"}]}
    )
    assert refused.message == f"{CANNOT_BUILD}evidence and page names are not unique"
    assert refused.hint == FRESH


def test_an_unsafe_task_path_is_named_in_the_refusal() -> None:
    refused = load_refusal([TASK | {"files": ["app.py", "../x"]}])
    assert refused.message == f"{CANNOT_BUILD}unsafe path ../x"
    assert refused.hint == FRESH


def test_a_plan_whose_order_is_not_normalized_is_refused() -> None:
    refused = load_refusal([TASK, TASK | {"id": "b"}])
    assert refused.message == f"{CANNOT_BUILD}its order is not normalized"
    assert refused.hint == FRESH


def test_two_tasks_running_at_once_on_one_file_are_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(specster.approved, "normalize_plan", lambda tasks: (list(tasks), []))
    refused = load_refusal([TASK, TASK | {"id": "b"}])
    assert refused.message == (f"{CANNOT_BUILD}tasks a and b run at once and both touch app.py")
    assert refused.hint == FRESH


def test_the_loaded_spec_carries_the_digest_of_its_marker() -> None:
    payload = [TASK]
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    assert loaded(plan_body(payload)).sha256 == hashlib.sha256(text.encode()).hexdigest()


def test_comments_after_ignores_only_specsters_own_comments_when_the_login_is_known() -> None:
    marker = "<!-- specster:note -->"
    other_app = Comment(2, "other[bot]", "Bot", "MEMBER", marker, T0 + timedelta(1), T0)
    own = bot_comment(3, marker, T0 + timedelta(2))
    got = comments_after([other_app, own], T0, ISSUE, TrustConfig(), login="specster[bot]")
    assert [c.id for c in got] == [2]


def test_comments_after_needs_a_change_strictly_after_the_snapshot() -> None:
    created_at = human(2, T0)
    edited_at = Comment(3, "bea", "User", "MEMBER", "b", T0 - timedelta(1), T0)
    assert comments_after([created_at, edited_at], T0, ISSUE, TrustConfig()) == []


def test_comments_after_until_is_inclusive_and_covers_late_edits() -> None:
    until = T0 + timedelta(hours=2)
    at_until = human(2, until)
    edited_at_until = Comment(3, "bea", "User", "MEMBER", "b", T0 + timedelta(hours=1), until)
    got = comments_after([at_until, edited_at_until], T0, ISSUE, TrustConfig(), until)
    assert [c.id for c in got] == [3, 2]
    late_edit = Comment(
        4, "bea", "User", "MEMBER", "b", T0 + timedelta(hours=1), T0 + timedelta(hours=5)
    )
    later = human(5, T0 + timedelta(hours=1, minutes=30))
    got = comments_after([late_edit, later], T0, ISSUE, TrustConfig(), until)
    assert [c.id for c in got] == [5]


def test_the_github_actions_warning_is_exact() -> None:
    assert identity_warnings(GITHUB_ACTIONS_LOGIN) == [
        "Specster posts as github-actions[bot], and so does every workflow in this repository, "
        "so any of them could post a spec; use a GitHub App for builds"
    ]


def spec_at(at: datetime = T0) -> Comment:
    return bot_comment(1, spec_comment_body(SPEC), at)


def test_refusal_texts_are_exact() -> None:
    spec = spec_at()
    questions = bot_comment(
        2, spec_comment_body(SPEC, outcome="questions"), T0 + timedelta(minutes=5)
    )
    edited = Comment(1, "specster[bot]", "Bot", "NONE", spec.body, T0, T0 + timedelta(minutes=2))
    cases = [
        (
            refusal(comments=[spec], login=None),
            "Specster's bot login is unknown, so its own spec cannot be told from a forged one",
            "Set identity.bot_login to your Specster bot's login, e.g. specster-endika[bot].",
        ),
        (
            refusal(comments=[]),
            "There is no approved spec on this issue",
            "Add `ai-spec` and wait for a spec before adding `ai-build`.",
        ),
        (
            refusal(comments=[spec, questions]),
            "Specster posted a newer questions comment after the spec",
            "Answer it and add `ai-spec` again; add `ai-build` once a new spec is posted.",
        ),
        (
            refusal(comments=[spec], label_at=T0 - timedelta(minutes=1)),
            "The `ai-build` label was added before the spec was posted",
            "Review the spec, then add `ai-build` again.",
        ),
        (
            refusal(comments=[spec], edited=T0 + timedelta(minutes=1)),
            "The issue body was edited after the spec",
            "Add `ai-spec` again so the spec covers the edit.",
        ),
        (
            refusal(comments=[edited]),
            "The spec comment was edited after Specster posted it",
            "Add `ai-spec` again for a fresh spec.",
        ),
        (
            refusal(comments=[spec, human(3, T0 + timedelta(minutes=3))]),
            "There are requested changes the spec does not include",
            "Add `ai-spec` again to fold them into the spec, then `ai-build`.",
        ),
    ]
    for got, message, hint in cases:
        assert (got.message, got.hint) == (message, hint)


def test_label_and_body_edit_times_equal_to_the_spec_time_are_accepted() -> None:
    spec, _ = check([spec_at()], label_at=T0, edited=T0)
    assert spec.tasks[0].id == "a"


def test_a_spec_that_fails_to_load_gets_the_hint_with_the_configured_label() -> None:
    trailing = bot_comment(1, spec_comment_body(SPEC) + "\ntrailing", T0)
    with pytest.raises(BuildRefused) as e:
        approved_spec(
            ISSUE,
            [trailing],
            TrustConfig(),
            LabelsConfig(spec="my-spec"),
            BuildConfig(),
            None,
            None,
            login="specster[bot]",
        )
    assert (e.value.message, e.value.hint) == (BAD_MARKER, "Add `my-spec` again for a fresh spec.")


def test_workflow_and_config_refusals_are_exact() -> None:
    with pytest.raises(BuildRefused) as e:
        approve_with([".github/workflows/ci.yml"], BuildConfig())
    assert e.value.message == (
        f"{CANNOT_BUILD}.github/workflows/ci.yml is a workflow file, and a pushed workflow "
        "runs with the repository's secrets"
    )
    assert e.value.hint == (
        "Set build.allow_workflow_changes: true to build it anyway, or add `ai-spec` again "
        "for a plan that leaves workflows alone."
    )
    with pytest.raises(BuildRefused) as e:
        approve_with([".github/specster/config.yml"], BuildConfig())
    assert e.value.message == (
        f"{CANNOT_BUILD}.github/specster/config.yml is Specster's own configuration, and a "
        "merged change there reconfigures every later run"
    )
    assert e.value.hint == (
        "Set build.allow_config_changes: true to build it anyway, or add `ai-spec` again "
        "for a plan that leaves it alone."
    )


def test_a_trusted_comment_from_another_app_after_the_spec_still_refuses() -> None:
    other = Comment(
        3, "other[bot]", "Bot", "MEMBER", "<!-- specster:note -->", T0 + timedelta(minutes=3), T0
    )
    r = refusal(comments=[spec_at(), other])
    assert [c.id for c in r.comments] == [3]
