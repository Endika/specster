from pathlib import Path

import pytest
from pydantic import ValidationError

from specster.config import Config, ConfigError, load_config


def write(tmp_path: Path, text: str) -> Path:
    p = tmp_path / "config.yml"
    p.write_text(text)
    return p


def test_missing_file_gives_defaults(tmp_path: Path) -> None:
    cfg = load_config(tmp_path / "nope.yml")
    assert cfg.models.planner.provider == "anthropic"
    assert cfg.models.planner.model == "claude-opus-5-5"
    assert cfg.trust.comments == "collaborators"
    assert cfg.labels.spec == "ai-spec"
    assert cfg.persona.language == "en"


def test_unknown_key_names_the_key(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"persona\.humour"):
        load_config(write(tmp_path, "persona:\n  humour: light\n"))


def test_invalid_value_names_key_and_reason(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"trust\.comments"):
        load_config(write(tmp_path, "trust:\n  comments: everyone\n"))


def test_every_invalid_key_is_listed_on_its_own_line(tmp_path: Path) -> None:
    path = write(tmp_path, "trust:\n  comments: everyone\npersona:\n  humour: light\n")
    with pytest.raises(ConfigError) as e:
        load_config(path)
    lines = str(e.value).split("\n")
    assert lines[0] == f"{path}:"
    assert [line.split(":")[0] for line in lines[1:]] == ["trust.comments", "persona.humour"]


def test_fixed_closing_line_requires_text(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="closing_text"):
        load_config(write(tmp_path, "persona:\n  closing_line: fixed\n"))


def test_skill_source_needs_exactly_one_of_path_or_url(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="exactly one of path or url"):
        load_config(write(tmp_path, "skills:\n  sources:\n    - phases: all\n"))


def test_phases_all_expands(tmp_path: Path) -> None:
    cfg = load_config(write(tmp_path, "skills:\n  sources:\n    - path: a.md\n      phases: all\n"))
    assert cfg.skills.sources[0].phase_set() == frozenset({"spec", "build", "review"})


def test_not_a_mapping_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="mapping"):
        load_config(write(tmp_path, "- a\n- b\n"))


def test_question_cap_is_bounded(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"persona\.max_questions"):
        load_config(write(tmp_path, "persona:\n  max_questions: 9\n"))


def test_build_defaults_match_the_spec() -> None:
    cfg = Config()
    assert cfg.models.worker.model == "claude-opus-5-5" and cfg.models.worker.effort is None
    assert (cfg.models.reviewer.model, cfg.models.reviewer.effort) == ("claude-opus-5-5", "medium")
    assert (cfg.labels.build, cfg.labels.built) == ("ai-build", "ai-pr")
    b = cfg.build
    assert (b.max_parallel, b.max_review_rounds, b.test_timeout_s) == (2, 2, 600)
    assert b.close_issue is True and b.allow_comments_after_spec is False
    assert b.setup_command is None and b.test_command is None and b.test_env == {}
    assert b.test_output_max_file_mb == 1024
    assert cfg.budget.max_usd_per_build == 5.0
    assert cfg.budget.max_usd_per_issue == 8.0


def test_a_config_with_null_worker_and_reviewer_still_loads(tmp_path: Path) -> None:
    cfg = load_config(write(tmp_path, "models:\n  worker: null\n  reviewer: null\n"))
    assert cfg.models.worker.model == "claude-opus-5-5"
    assert cfg.models.reviewer.effort == "medium"


def test_commands_are_argument_lists(tmp_path: Path) -> None:
    cfg = load_config(write(tmp_path, "build:\n  test_command: [uv, run, pytest, -q]\n"))
    assert cfg.build.test_command == ["uv", "run", "pytest", "-q"]


@pytest.mark.parametrize(
    "line",
    [
        "test_command: uv run pytest",
        "test_command: []",
        "setup_command: ['']",
        "test_env: {HOME: /root}",
        "test_env: {TMPDIR: /tmp}",
        "tools: {'npm:left-pad': '1'}",
        "tools: {'asdf:x': '1'}",
        "tools: {node: '22 && rm -rf /'}",
        "test_env: {'BAD-NAME': x}",
        "max_parallel: 0",
    ],
)
def test_invalid_build_settings_name_the_key(tmp_path: Path, line: str) -> None:
    with pytest.raises(ConfigError, match=r"build\."):
        load_config(write(tmp_path, f"build:\n  {line}\n"))


def test_two_labels_with_the_same_name_are_rejected(tmp_path: Path) -> None:
    path = tmp_path / "c.yml"
    path.write_text("labels:\n  build: ai-spec\n")
    with pytest.raises(ConfigError, match=r"labels\.spec and labels\.build are both 'ai-spec'"):
        load_config(path)


def test_the_pull_request_labels_default_and_stay_distinct(tmp_path: Path) -> None:
    assert (Config().labels.evidence, Config().labels.fix) == ("ai-evidence", "ai-fix")
    path = tmp_path / "c.yml"
    path.write_text("labels:\n  fix: ai-evidence\n")
    with pytest.raises(ConfigError, match=r"labels\.evidence and labels\.fix are both"):
        load_config(path)


def test_the_escalation_model_is_off_unless_set(tmp_path: Path) -> None:
    assert load_config(write(tmp_path, "")).models.escalation is None
    cfg = load_config(write(tmp_path, "models:\n  escalation: {model: claude-opus-5-5}\n"))
    assert cfg.models.escalation is not None and cfg.models.escalation.model == "claude-opus-5-5"


def test_preview_is_off_by_default() -> None:
    assert Config().build.preview is None


def test_preview_reads_its_keys(tmp_path: Path) -> None:
    path = write(
        tmp_path,
        "build:\n  preview:\n    serve_command: [python, -m, app]\n"
        "    ready_url: http://127.0.0.1:8000/health\n    seed_command: [python, seed.py]\n",
    )
    preview = load_config(path).build.preview
    assert preview is not None
    assert preview.serve_command == ["python", "-m", "app"]
    assert preview.origin == "http://127.0.0.1:8000"
    assert preview.ready_timeout_s == 60


@pytest.mark.parametrize(
    "url",
    [
        "https://127.0.0.1:8000/",  # http only: the app runs locally
        "http://example.com:8000/",
        "http://127.0.0.1/",  # the port must be explicit
        "http://user:pw@127.0.0.1:8000/",
        "127.0.0.1:8000",
    ],
)
def test_preview_refuses_a_ready_url_off_loopback(tmp_path: Path, url: str) -> None:
    path = write(tmp_path, f"build:\n  preview:\n    serve_command: [x]\n    ready_url: '{url}'\n")
    with pytest.raises(ConfigError, match=r"build\.preview\.ready_url"):
        load_config(path)


def test_preview_timeout_is_capped(tmp_path: Path) -> None:
    path = write(
        tmp_path,
        "build:\n  preview:\n    serve_command: [x]\n"
        "    ready_url: http://localhost:3000/\n    ready_timeout_s: 301\n",
    )
    with pytest.raises(ConfigError, match=r"build\.preview\.ready_timeout_s"):
        load_config(path)


def test_invalid_yaml_is_reported_with_its_path(tmp_path: Path) -> None:
    path = write(tmp_path, "models: [unclosed\n")
    with pytest.raises(ConfigError) as err:
        load_config(path)
    assert str(err.value).startswith(f"{path}: invalid YAML: ")


def test_an_error_without_a_location_is_reported_at_the_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(_raw: object) -> Config:
        raise ValidationError.from_exception_data(
            "Config", [{"type": "value_error", "loc": (), "input": {}, "ctx": {"error": "boom"}}]
        )

    monkeypatch.setattr(Config, "model_validate", fail)
    path = write(tmp_path, "persona: {}\n")
    with pytest.raises(ConfigError) as err:
        load_config(path)
    assert str(err.value) == f"{path}:\n(root): Value error, boom"
