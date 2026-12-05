import hashlib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx
import pytest

from specster.config import ALL_PHASES, SkillsConfig, SkillSource
from specster.skills import SkillIntegrityError, http_fetch, load_skills


class FakeWeb:
    def __init__(self, pages: dict[str, bytes]) -> None:
        self.pages = pages
        self.seen_headers: dict[str, dict[str, str]] = {}

    def __call__(self, url: str, headers: Mapping[str, str]) -> bytes:
        self.seen_headers[url] = dict(headers)
        return self.pages[url]


def test_autodiscovers_agent_files_and_reads_frontmatter(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text("Use uv.\n")
    (tmp_path / ".github" / "specster" / "skills").mkdir(parents=True)
    (tmp_path / ".github" / "specster" / "skills" / "style.md").write_text(
        "---\nname: style\ndescription: Python style\nphases: [build]\n---\nUse ruff.\n"
    )
    book = load_skills(tmp_path, SkillsConfig(load="always"), "spec", FakeWeb({}), None)
    assert [s.name for s in book.skills] == ["AGENTS", "style"]
    assert [s.name for s in book.inline] == ["AGENTS"]  # style is build-only


def test_config_phases_override_frontmatter(tmp_path: Path) -> None:
    (tmp_path / "rules.md").write_text("---\nphases: [build]\n---\nRule.\n")
    cfg = SkillsConfig(
        autodiscover=False, load="always", sources=[SkillSource(path="rules.md", phases=["spec"])]
    )
    book = load_skills(tmp_path, cfg, "spec", FakeWeb({}), None)
    assert [s.name for s in book.inline] == ["rules"]


def test_url_sha_mismatch_fails_the_run(tmp_path: Path) -> None:
    cfg = SkillsConfig(
        autodiscover=False, sources=[SkillSource(url="https://x.example/a.md", sha256="0" * 64)]
    )
    with pytest.raises(SkillIntegrityError, match="sha256 mismatch"):
        load_skills(tmp_path, cfg, "spec", FakeWeb({"https://x.example/a.md": b"body"}), None)


def test_url_with_matching_sha_is_verified(tmp_path: Path) -> None:
    body = b"# Security\nNo secrets.\n"
    url = "https://raw.githubusercontent.com/o/r/main/sec.md"
    cfg = SkillsConfig(
        autodiscover=False,
        sources=[SkillSource(url=url, sha256=hashlib.sha256(body).hexdigest())],
    )
    book = load_skills(tmp_path, cfg, "spec", FakeWeb({url: body}), "tok")
    assert book.skills[0].verified is True
    assert book.skills[0].description == "# Security"


def test_token_is_only_sent_to_github_hosts(tmp_path: Path) -> None:
    gh, other = "https://raw.githubusercontent.com/o/r/main/a.md", "https://evil.example/a.md"
    web = FakeWeb({gh: b"a", other: b"b"})
    cfg = SkillsConfig(autodiscover=False, sources=[SkillSource(url=gh), SkillSource(url=other)])
    book = load_skills(tmp_path, cfg, "spec", web, "tok")
    assert web.seen_headers[gh] == {"Authorization": "Bearer tok"}
    assert web.seen_headers[other] == {}
    assert f"{other}: no sha256 pinned" in book.warnings


def test_always_mode_over_budget_moves_rest_on_demand_and_warns(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text("a" * 400)
    (tmp_path / "CLAUDE.md").write_text("b" * 400)
    book = load_skills(
        tmp_path, SkillsConfig(load="always", max_tokens=150), "spec", FakeWeb({}), None
    )
    assert [s.name for s in book.inline] == ["AGENTS"]
    assert [s.name for s in book.on_demand] == ["CLAUDE"]
    assert any("loaded on demand" in w for w in book.warnings)


def test_get_records_reads(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text("x")
    book = load_skills(tmp_path, SkillsConfig(), "spec", FakeWeb({}), None)
    assert book.get("AGENTS").body == "x"
    assert book.read == {"AGENTS"}


def test_configured_path_traversal_raises(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (tmp_path / "outside.txt").write_text("data")
    cfg = SkillsConfig(autodiscover=False, sources=[SkillSource(path="../outside.txt")])
    with pytest.raises(SkillIntegrityError, match="outside the repository"):
        load_skills(root, cfg, "spec", FakeWeb({}), None)


def test_configured_absolute_path_raises(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "a.md").write_text("A")
    cfg = SkillsConfig(autodiscover=False, sources=[SkillSource(path=str(root / "a.md"))])
    with pytest.raises(SkillIntegrityError, match="outside the repository"):
        load_skills(root, cfg, "spec", FakeWeb({}), None)


def test_autodiscovered_symlink_outside_repo_is_skipped(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("secret")
    (root / "AGENTS.md").symlink_to(outside)
    book = load_skills(root, SkillsConfig(), "spec", FakeWeb({}), None)
    assert book.skills == []
    assert any("AGENTS.md" in w for w in book.warnings)


def test_invalid_frontmatter_yaml_is_ignored_with_warning(tmp_path: Path) -> None:
    (tmp_path / "bad.md").write_text("---\nname: [unterminated\n---\nBody text.\n")
    cfg = SkillsConfig(autodiscover=False, sources=[SkillSource(path="bad.md")])
    book = load_skills(tmp_path, cfg, "spec", FakeWeb({}), None)
    assert book.skills[0].name == "bad"
    assert "bad.md: invalid frontmatter ignored" in book.warnings


def test_scalar_phases_string_becomes_one_item_list(tmp_path: Path) -> None:
    (tmp_path / "solo.md").write_text("---\nphases: spec\n---\nBody.\n")
    cfg = SkillsConfig(autodiscover=False, sources=[SkillSource(path="solo.md")])
    book = load_skills(tmp_path, cfg, "spec", FakeWeb({}), None)
    assert book.skills[0].phases == frozenset({"spec"})


def test_get_ignores_skills_inactive_in_current_phase(tmp_path: Path) -> None:
    (tmp_path / "buildonly.md").write_text("---\nphases: [build]\n---\nBody.\n")
    cfg = SkillsConfig(autodiscover=False, sources=[SkillSource(path="buildonly.md")])
    book = load_skills(tmp_path, cfg, "spec", FakeWeb({}), None)
    with pytest.raises(KeyError):
        book.get("buildonly")


def test_default_loads_every_skill_of_the_phase(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text("Use uv.")
    book = load_skills(tmp_path, SkillsConfig(), "spec", FakeWeb({}), None)
    assert [s.name for s in book.inline] == ["AGENTS"]
    assert book.on_demand == []


def test_model_decides_and_on_demand_both_leave_reading_to_the_model(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text("Use uv.")
    for mode in ("model_decides", "on_demand"):
        book = load_skills(tmp_path, SkillsConfig(load=mode), "spec", FakeWeb({}), None)
        assert book.inline == [] and [s.name for s in book.on_demand] == ["AGENTS"]


def _one_file(tmp_path: Path, text: str, name: str = "skill.md") -> Any:
    (tmp_path / name).write_text(text)
    cfg = SkillsConfig(autodiscover=False, sources=[SkillSource(path=name)])
    return load_skills(tmp_path, cfg, "spec", FakeWeb({}), None)


@pytest.mark.parametrize(
    ("text", "body"),
    [
        ("---\n\n---\nBody\n", "Body\n"),
        ("---\nname: a\n---\n\n\nBody\n", "Body\n"),
        ("---\nname: a\n---\n\n  indented\n", "  indented\n"),
        ("---\nname: a\n---\n\nXXbody\n", "XXbody\n"),
        ("---\nname: a\n---Body", "Body"),
        ("---\nname: a\n---\nBody\n\n---\nmore\n", "Body\n\n---\nmore\n"),
    ],
)
def test_frontmatter_is_stripped_from_the_body(tmp_path: Path, text: str, body: str) -> None:
    book = _one_file(tmp_path, text)
    assert book.skills[0].body == body
    assert book.warnings == []


def test_empty_frontmatter_block_keeps_the_stem_as_name(tmp_path: Path) -> None:
    book = _one_file(tmp_path, "---\n\n---\nBody\n")
    assert book.skills[0].name == "skill"


def test_frontmatter_without_closing_marker_is_not_parsed(tmp_path: Path) -> None:
    text = "---\nname: other\n"
    book = _one_file(tmp_path, text)
    assert book.skills[0].name == "skill"
    assert book.skills[0].body == text
    assert book.warnings == []


def test_a_closing_marker_right_after_the_opening_one_is_not_a_frontmatter(
    tmp_path: Path,
) -> None:
    text = "---\n---\nBody\n"
    book = _one_file(tmp_path, text)
    assert book.skills[0].body == text
    assert book.warnings == []


def test_frontmatter_that_is_not_a_mapping_is_ignored_with_warning(tmp_path: Path) -> None:
    text = "---\n- a\n- b\n---\nBody\n"
    book = _one_file(tmp_path, text)
    assert book.skills[0].body == text
    assert book.warnings == ["skill.md: invalid frontmatter ignored"]


def test_frontmatter_name_and_description_win_over_the_body(tmp_path: Path) -> None:
    book = _one_file(tmp_path, "---\nname: custom\ndescription: Does things\n---\nFirst line\n")
    skill = book.skills[0]
    assert (skill.name, skill.description) == ("custom", "Does things")
    assert skill.origin == "skill.md"


def test_description_falls_back_to_the_first_120_chars_of_the_first_line(tmp_path: Path) -> None:
    book = _one_file(tmp_path, "\n\n  " + "z" * 130 + "\nsecond\n")
    assert book.skills[0].description == "z" * 120


def test_empty_file_has_an_empty_description(tmp_path: Path) -> None:
    assert _one_file(tmp_path, "").skills[0].description == ""


def test_missing_or_explicit_all_phases_means_every_phase_without_warnings(
    tmp_path: Path,
) -> None:
    (tmp_path / "none.md").write_text("Body\n")
    (tmp_path / "all.md").write_text("---\nphases: all\n---\nBody\n")
    cfg = SkillsConfig(
        autodiscover=False, sources=[SkillSource(path="none.md"), SkillSource(path="all.md")]
    )
    book = load_skills(tmp_path, cfg, "spec", FakeWeb({}), None)
    assert [s.phases for s in book.skills] == [ALL_PHASES, ALL_PHASES]
    assert book.warnings == []


def test_phases_of_the_wrong_type_default_to_all_with_warning(tmp_path: Path) -> None:
    book = _one_file(tmp_path, "---\nphases: 3\n---\nBody\n")
    assert book.skills[0].phases == ALL_PHASES
    assert book.warnings == [
        "skill.md: invalid phases ignored, defaulting to all phases",
    ]


def test_unknown_phases_are_dropped_with_a_warning_naming_them(tmp_path: Path) -> None:
    book = _one_file(tmp_path, "---\nphases: [build, nope, 7]\n---\nBody\n")
    assert book.skills[0].phases == frozenset({"build"})
    assert book.warnings == ["skill.md: unknown phases ignored: nope, 7"]


def test_only_unknown_phases_default_to_all_with_both_warnings(tmp_path: Path) -> None:
    book = _one_file(tmp_path, "---\nphases: [nope]\n---\nBody\n")
    assert book.skills[0].phases == ALL_PHASES
    assert book.warnings == [
        "skill.md: unknown phases ignored: nope",
        "skill.md: no valid phases, defaulting to all phases",
    ]


def test_get_raises_key_error_naming_the_skill(tmp_path: Path) -> None:
    book = load_skills(tmp_path, SkillsConfig(), "spec", FakeWeb({}), None)
    with pytest.raises(KeyError) as err:
        book.get("ghost")
    assert err.value.args == ("ghost",)


def test_http_fetch_follows_redirects_with_a_20_second_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, dict[str, str], float, bool]] = []

    def fake_get(
        url: str, *, headers: dict[str, str], timeout: float, follow_redirects: bool
    ) -> httpx.Response:
        calls.append((url, headers, timeout, follow_redirects))
        return httpx.Response(200, content=b"page", request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "get", fake_get)
    assert http_fetch("https://x.example/a.md", {"Authorization": "Bearer t"}) == b"page"
    assert calls == [("https://x.example/a.md", {"Authorization": "Bearer t"}, 20, True)]


def test_http_fetch_raises_on_error_status(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_get(url: str, **_: object) -> httpx.Response:
        return httpx.Response(404, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "get", fake_get)
    with pytest.raises(httpx.HTTPStatusError):
        http_fetch("https://x.example/a.md", {})


def test_autodiscovery_skips_an_escaping_file_and_keeps_the_next(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("secret")
    (root / "AGENTS.md").symlink_to(outside)
    (root / "CLAUDE.md").write_text("Claude rules.")
    book = load_skills(root, SkillsConfig(), "spec", FakeWeb({}), None)
    assert [s.name for s in book.skills] == ["CLAUDE"]
    assert book.warnings == ["AGENTS.md: skipped (symlink or outside the repository)"]


def test_autodiscovered_skill_keeps_its_origin_and_reports_frontmatter_warnings(
    tmp_path: Path,
) -> None:
    (tmp_path / "AGENTS.md").write_text("---\nname: [oops\n---\nBody\n")
    book = load_skills(tmp_path, SkillsConfig(), "spec", FakeWeb({}), None)
    assert book.skills[0].origin == "AGENTS.md"
    assert book.warnings == ["AGENTS.md: invalid frontmatter ignored"]


def test_invalid_utf8_in_local_files_is_replaced_not_fatal(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_bytes(b"a\xffb")
    (tmp_path / "extra.md").write_bytes(b"c\xffd")
    cfg = SkillsConfig(sources=[SkillSource(path="extra.md")])
    book = load_skills(tmp_path, cfg, "spec", FakeWeb({}), None)
    assert [s.body for s in book.skills] == ["a\ufffdb", "c\ufffdd"]


def test_invalid_utf8_in_a_fetched_skill_is_replaced_not_fatal(tmp_path: Path) -> None:
    url = "https://x.example/a.md"
    cfg = SkillsConfig(autodiscover=False, sources=[SkillSource(url=url)])
    book = load_skills(tmp_path, cfg, "spec", FakeWeb({url: b"a\xffb"}), None)
    assert book.skills[0].body == "a\ufffdb"


def test_unpinned_url_skill_is_unverified_and_keeps_url_identity(tmp_path: Path) -> None:
    url = "https://x.example/dir/guide.md"
    cfg = SkillsConfig(autodiscover=False, sources=[SkillSource(url=url, phases=["build"])])
    body = b"---\nphases: [spec]\nname: [oops\n---\nText\n"
    book = load_skills(tmp_path, cfg, "build", FakeWeb({url: body}), None)
    skill = book.skills[0]
    assert skill.verified is False
    assert (skill.origin, skill.name) == (url, "guide")
    assert skill.phases == frozenset({"build"})
    assert book.warnings == [f"{url}: no sha256 pinned", f"{url}: invalid frontmatter ignored"]


def _three_files(tmp_path: Path) -> None:
    for name in ("AGENTS.md", "CLAUDE.md", "CONTRIBUTING.md"):
        (tmp_path / name).write_text("a" * 400)


def test_a_skill_exactly_filling_the_budget_stays_inline(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text("a" * 400)
    book = load_skills(
        tmp_path, SkillsConfig(load="always", max_tokens=101), "spec", FakeWeb({}), None
    )
    assert [s.name for s in book.inline] == ["AGENTS"]
    assert book.warnings == []


def test_budget_accumulates_across_inline_skills(tmp_path: Path) -> None:
    _three_files(tmp_path)
    book = load_skills(
        tmp_path, SkillsConfig(load="always", max_tokens=202), "spec", FakeWeb({}), None
    )
    assert [s.name for s in book.inline] == ["AGENTS", "CLAUDE"]
    assert [s.name for s in book.on_demand] == ["CONTRIBUTING"]


def test_over_budget_warning_lists_every_on_demand_skill(tmp_path: Path) -> None:
    _three_files(tmp_path)
    book = load_skills(
        tmp_path, SkillsConfig(load="always", max_tokens=150), "spec", FakeWeb({}), None
    )
    assert book.warnings == ["skills over max_tokens (150): CLAUDE, CONTRIBUTING loaded on demand"]
