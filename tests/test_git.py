import base64
import os
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from specster.git import (
    BOT_EMAIL,
    DEFAULT_TIMEOUT_S,
    PUSH_TIMEOUT_S,
    Author,
    Git,
    GitError,
    _auth_env,
    _auth_secrets,
    _lease_lost,
    noreply_email,
    push_invocation,
)
from tests.fakes import make_remote, make_repo

TOKEN = "ghs_SECRETTOKEN"


def test_commits_never_run_the_repo_hooks_and_only_touch_the_given_paths(tmp_path: Path) -> None:
    git = make_repo(tmp_path / "repo", {"app.py": "x = 1\n", "other.py": "y = 1\n"})
    tree = tmp_path / "wt"
    git.add_worktree(tree, git.head(), branch="specster/issue-7")
    (tree / "app.py").write_text("x = 2\n")
    (tree / "other.py").write_text("y = 2\n")
    sha = git.commit_paths(tree, ["app.py"], "feat(a): bump x")
    assert (
        sha and not (tmp_path / "repo" / "HOOK_RAN").exists() and not (tree / "HOOK_RAN").exists()
    )
    assert "app.py" in git.diff(git.head(), sha) and "other.py" not in git.diff(git.head(), sha)
    assert git.commit_paths(tree, ["app.py"], "feat(a): again") is None


def test_a_dropped_worktree_is_pruned_from_the_main_repo(tmp_path: Path) -> None:
    git = make_repo(tmp_path / "repo", {"app.py": "x = 1\n"})
    tree = tmp_path / "w1"
    git.add_worktree(tree, git.head())
    git.drop_worktree(tree)
    assert not tree.exists() and str(tree) not in git.run("worktree", "list")


def test_credentials_are_stripped_and_the_config_locked(tmp_path: Path) -> None:
    git = make_repo(tmp_path / "repo", {"app.py": "x = 1\n"})
    creds = tmp_path / "creds.config"
    creds.write_text(f"[http]\n\textraheader = AUTHORIZATION: basic {TOKEN}\n")
    creds.chmod(0o644)
    git.run("config", "http.https://github.com/.extraheader", f"AUTHORIZATION: basic {TOKEN}")
    git.run("config", "credential.helper", "store")
    git.run("config", f"includeIf.gitdir:{tmp_path}/repo/.git.path", str(creds))
    git.run("remote", "add", "origin", f"https://x-access-token:{TOKEN}@github.com/o/r.git")
    removed = git.strip_credentials()
    config = tmp_path / "repo" / ".git" / "config"
    assert TOKEN not in config.read_text() and "credential.helper" in removed
    assert stat.S_IMODE(config.stat().st_mode) == 0o600
    assert stat.S_IMODE(creds.stat().st_mode) == 0o600
    assert git.run("remote", "get-url", "origin").strip() == "https://github.com/o/r.git"


def test_push_creates_the_branch_and_the_token_is_never_in_argv(tmp_path: Path) -> None:
    git = make_repo(tmp_path / "repo", {"app.py": "x = 1\n"})
    remote = make_remote(tmp_path / "remote.git")
    git.run("branch", "specster/issue-7")
    git.push(str(remote), "specster/issue-7", TOKEN)
    assert git.run("ls-remote", str(remote)).count("refs/heads/specster/issue-7") == 1
    assert all(TOKEN not in arg for argv in git.argv_log for arg in argv)


def test_a_failed_push_does_not_show_the_token(tmp_path: Path) -> None:
    git = make_repo(tmp_path / "repo", {"app.py": "x = 1\n"})
    git.run("branch", "b")
    header = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
    # An out-of-range port fails inside curl, with the header env set, before any socket.
    with pytest.raises(GitError, match="push failed") as e:
        git.push("http://127.0.0.1:99999/o/r.git", "b", TOKEN)
    assert TOKEN not in str(e.value) and header not in str(e.value)


def test_push_never_overwrites_an_existing_remote_branch(tmp_path: Path) -> None:
    remote = make_remote(tmp_path / "remote.git")
    other = make_repo(tmp_path / "other", {"z.py": "z = 1\n"})
    other.run("branch", "b")
    other.push(str(remote), "b", TOKEN)
    git = make_repo(tmp_path / "repo", {"app.py": "x = 1\n"})
    git.run("branch", "b")
    with pytest.raises(GitError, match="push failed"):
        git.push(str(remote), "b", TOKEN)


def test_push_does_not_even_fast_forward_an_existing_remote_branch(tmp_path: Path) -> None:
    git = make_repo(tmp_path / "repo", {"app.py": "x = 1\n"})
    remote = make_remote(tmp_path / "remote.git")
    git.run("branch", "b")
    git.push(str(remote), "b", TOKEN)
    before = git.run("ls-remote", str(remote), "refs/heads/b")
    tree = tmp_path / "wt"
    git.add_worktree(tree, "b")
    (tree / "app.py").write_text("x = 2\n")
    git.run("update-ref", "refs/heads/b", str(git.commit_paths(tree, ["app.py"], "feat(a): x")))
    with pytest.raises(GitError, match="push failed"):
        git.push(str(remote), "b", TOKEN)
    assert git.run("ls-remote", str(remote), "refs/heads/b") == before


def test_the_token_reaches_the_push_only_as_an_env_header() -> None:
    args, env = push_invocation("https://github.com/o/r.git", "specster/issue-7", TOKEN)
    header = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
    assert all(TOKEN not in a and header not in a for a in args)
    assert env == {
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
        "GIT_CONFIG_VALUE_0": "",
        "GIT_CONFIG_KEY_1": "http.https://github.com/.extraheader",
        "GIT_CONFIG_VALUE_1": f"AUTHORIZATION: basic {header}",
    }


def test_a_secret_is_refused_in_argv_and_scrubbed_from_errors(tmp_path: Path) -> None:
    git = make_repo(tmp_path / "repo", {"app.py": "x = 1\n"})
    with pytest.raises(GitError, match="secret in argv"):
        git.push(f"https://x-access-token:{TOKEN}@github.com/o/r.git", "main", TOKEN)
    with pytest.raises(GitError) as e:
        git.run("status", extra_env={"GIT_DIR": f"/nonexistent/{TOKEN}"}, secrets=(TOKEN,))
    assert "/nonexistent/***" in str(e.value) and TOKEN not in str(e.value)
    assert not any(TOKEN in a for argv in git.argv_log for a in argv)


@pytest.mark.parametrize("name", ["*.py", ":a.py"])
def test_commit_paths_are_literal_names_not_pathspecs(tmp_path: Path, name: str) -> None:
    git = make_repo(tmp_path / "repo", {"a.py": "a\n", "b.py": "b\n", name: "n\n"})
    tree = tmp_path / "wt"
    git.add_worktree(tree, git.head())
    for f in ("a.py", "b.py", name):
        (tree / f).write_text("changed\n")
    sha = git.commit_paths(tree, [name], "feat(a): one file")
    assert git.run("diff", "--name-only", git.head(), str(sha)).splitlines() == [name]


def test_only_the_repo_and_trusted_trees_are_safe_directories(tmp_path: Path) -> None:
    git = make_repo(tmp_path / "repo", {"a.py": "a\n"})
    argv = git.argv("status")
    assert "safe.directory=*" not in argv
    assert [a for a in argv if a.startswith("safe.directory=")] == [
        f"safe.directory={(tmp_path / 'repo').resolve()}"
    ]
    git.trust(tmp_path / "wt")
    assert f"safe.directory={(tmp_path / 'wt').resolve()}" in git.argv("status")


def test_a_repo_owned_by_someone_else_fails_closed_unless_trusted(tmp_path: Path) -> None:
    git = make_repo(tmp_path / "repo", {"a.py": "a\n"})
    stranger = make_repo(tmp_path / "stranger", {"s.py": "s\n"})
    # git's own switch that makes every directory look owned by another uid.
    other_owner = {"GIT_TEST_ASSUME_DIFFERENT_OWNER": "1"}
    assert git.run("status", "--porcelain", extra_env=other_owner) == ""
    with pytest.raises(GitError, match="dubious ownership"):
        git.run("status", cwd=stranger.repo, extra_env=other_owner)


def test_a_hung_git_times_out_as_a_git_error_and_takes_its_children_down(tmp_path: Path) -> None:
    git = make_repo(tmp_path / "repo", {"a.py": "a\n"})
    started = time.monotonic()
    with pytest.raises(GitError, match=r"git commit timed out after 0\.5 s"):
        git.run("commit", "--allow-empty", extra_env={"GIT_EDITOR": "sleep 30 #"}, timeout=0.5)
    assert time.monotonic() - started < 5


def test_a_stalled_push_is_abandoned() -> None:
    args, _ = push_invocation("https://github.com/o/r.git", "b", TOKEN)
    assert "http.lowSpeedLimit=1000" in args and "http.lowSpeedTime=60" in args


def test_every_call_carries_the_hardening_options(tmp_path: Path) -> None:
    git = make_repo(tmp_path / "repo", {"a.py": "a\n"})
    argv = git.argv("status")
    for option in (
        "core.hooksPath=/dev/null",
        "core.fsmonitor=false",
        "commit.gpgSign=false",
        "protocol.ext.allow=never",
        "maintenance.auto=false",
        "gc.auto=0",
    ):
        assert argv[argv.index(option) - 1] == "-c"


def test_a_revision_that_looks_like_an_option_is_only_a_bad_revision(tmp_path: Path) -> None:
    git = make_repo(tmp_path / "repo", {"a.py": "a\n"})
    planted = tmp_path / "planted"
    with pytest.raises(GitError):
        git.diff(f"--output={planted}", git.head())
    assert not planted.exists()
    with pytest.raises(GitError):
        git.add_worktree(tmp_path / "wt", "--no-checkout")


def test_credentials_in_rewrites_submodules_and_proxies_are_removed(tmp_path: Path) -> None:
    git = make_repo(tmp_path / "repo", {"a.py": "a\n"})
    userinfo = f"x-access-token:{TOKEN}@"
    git.run("config", "url.https://github.com/.insteadOf", f"https://{userinfo}github.com/")
    git.run("config", "url.https://github.com/.pushInsteadOf", "git@github.com:")
    git.run("config", "submodule.lib.url", f"https://{userinfo}github.com/o/lib.git")
    git.run("config", "http.proxy", f"http://{userinfo}proxy:3128")
    git.run("config", "http.https://github.com/.proxy", f"{userinfo}proxy:3128")
    removed = git.strip_credentials()
    assert TOKEN not in (tmp_path / "repo" / ".git" / "config").read_text()
    assert git.run("config", "url.https://github.com/.insteadOf").strip() == "https://github.com/"
    assert git.run("config", "url.https://github.com/.pushInsteadOf").strip() == "git@github.com:"
    assert git.run("config", "submodule.lib.url").strip() == "https://github.com/o/lib.git"
    assert git.run("config", "http.proxy").strip() == "http://proxy:3128"
    assert git.run("config", "http.https://github.com/.proxy").strip() == "proxy:3128"
    assert "submodule.lib.url: userinfo removed" in removed


def test_worktree_configs_lose_their_extraheader(tmp_path: Path) -> None:
    git = make_repo(tmp_path / "repo", {"a.py": "a\n"})
    git.add_worktree(tmp_path / "wt", git.head())
    git_dir = tmp_path / "repo" / ".git"
    configs = [git_dir / "config.worktree", git_dir / "worktrees" / "wt" / "config.worktree"]
    for cfg in configs:
        git.run("config", "--file", str(cfg), "http.https://github.com/.extraheader", TOKEN)
    git.strip_credentials()
    for cfg in configs:
        assert TOKEN not in cfg.read_text() and stat.S_IMODE(cfg.stat().st_mode) == 0o600


def test_readable_include_targets_are_stripped_too(tmp_path: Path) -> None:
    git = make_repo(tmp_path / "repo", {"a.py": "a\n"})
    inner = tmp_path / "inner.config"
    inner.write_text(f"[credential]\n\thelper = store --file {TOKEN}\n")
    outer = tmp_path / "outer.config"
    outer.write_text(f"[http]\n\textraheader = {TOKEN}\n[include]\n\tpath = inner.config\n")
    git.run("config", "include.path", str(outer))
    removed = git.strip_credentials()
    assert TOKEN not in outer.read_text() and TOKEN not in inner.read_text()
    assert f"locked {outer}" in removed and f"locked {inner}" in removed
    assert stat.S_IMODE(inner.stat().st_mode) == 0o600


def test_includes_it_cannot_strip_are_reported_not_dropped_silently(tmp_path: Path) -> None:
    git = make_repo(tmp_path / "repo", {"a.py": "a\n"})
    (tmp_path / "real.config").write_text(f"[http]\n\textraheader = {TOKEN}\n")
    (tmp_path / "link.config").symlink_to(tmp_path / "real.config")
    for value in (
        "~/creds.config",
        str(tmp_path / "missing.config"),
        str(tmp_path / "link.config"),
    ):
        git.run("config", "--add", "include.path", value)
    removed = git.strip_credentials()
    skipped = [r for r in removed if r.startswith("skipped include")]
    assert len(skipped) == 3
    assert all(
        any(v in r for r in skipped) for v in ("~/creds.config", "missing.config", "link.config")
    )
    assert "include.path" in removed


def test_argv_is_only_logged_when_asked(tmp_path: Path) -> None:
    git = Git(tmp_path, Author("t", BOT_EMAIL), tmp_path / "home")
    git.run("--version")
    assert git.argv_log == []


def test_a_timed_out_git_whose_group_is_already_gone_still_reports_the_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "git").write_text("#!/bin/sh\nexec sleep 30\n")
    (bin_dir / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    real = os.killpg

    def already_gone(pid: int, sig: int) -> None:
        real(pid, sig)
        raise ProcessLookupError

    monkeypatch.setattr(os, "killpg", already_gone)
    git = Git(tmp_path, Author("t", BOT_EMAIL), tmp_path / "home")
    with pytest.raises(GitError, match=r"timed out after 0\.2 s"):
        git.run("status", timeout=0.2)


def test_the_noreply_email_links_commits_to_the_account_so_github_shows_its_avatar() -> None:
    email = noreply_email("specster-endika[bot]", 333103899)
    assert email == "333103899+specster-endika[bot]@users.noreply.github.com"
    assert noreply_email(None, 333103899) == noreply_email("x[bot]", None) == BOT_EMAIL


def test_a_tree_exported_from_a_commit_becomes_a_repo_of_its_own(tmp_path: Path) -> None:
    git = make_repo(tmp_path / "repo", {"app.py": "A = 0\n", "pkg/util.py": "B = 0\n"})
    tree = tmp_path / "tree"
    tree.mkdir()
    git.export_tree(git.head(), tree, tmp_path / "index")
    assert (tree / "pkg" / "util.py").read_text() == "B = 0\n" and not (tree / ".git").exists()
    assert not (tmp_path / "index").exists()
    local = Git(tree, Author("t", BOT_EMAIL), tmp_path / "local-home")
    local.seed("specster: base")
    assert local.run("log", "--format=%s").strip() == "specster: base"
    assert local.run("status", "--porcelain") == ""


def test_files_in_names_only_what_a_commit_changed(tmp_path: Path) -> None:
    git = make_repo(tmp_path / "repo", {"app.py": "A = 0\n", "util.py": "B = 0\n"})
    (tmp_path / "repo" / "util.py").write_text("B = 1\n")
    sha = git.commit_paths(tmp_path / "repo", ["util.py"], "feat: b")
    assert sha is not None and git.files_in(sha) == {"util.py"}


def test_push_invocation_default_is_unchanged() -> None:
    args, _ = push_invocation("https://github.com/o/r.git", "b", "t")
    assert "--force-with-lease=refs/heads/b:" in args and "refs/heads/b:refs/heads/b" in args


def test_push_invocation_can_push_a_sha_under_a_lease() -> None:
    args, _ = push_invocation("https://github.com/o/r.git", "b", TOKEN, source="abc", expect="def")
    assert args[-3:] == [
        "--force-with-lease=refs/heads/b:def",
        "https://github.com/o/r.git",
        "abc:refs/heads/b",
    ]


def test_a_tree_of_files_is_committed_without_a_worktree(tmp_path: Path) -> None:
    git = make_repo(tmp_path / "repo", {"app.py": "x = 1\n"})
    index = tmp_path / "index"
    first = git.commit_tree_files(None, {"d/a": b"1", "e/b": b"\x00\xff"}, None, "m1", index)
    assert git.run("log", "-1", "--format=%P%x00%s", first) == "\x00m1\n"
    second = git.commit_tree_files(first, {"d/c": b"3"}, "d/", "m2", index)
    assert git.present(second, ["d", "e"]) == ["d/c", "e/b"]
    assert git.run("log", "-1", "--format=%P", second).strip() == first
    assert git.run("cat-file", "blob", f"{first}:d/a") == "1"
    assert not index.exists() and git.run("status", "--porcelain") == ""
    assert git.run("rev-parse", "HEAD").strip() == git.head()


def test_remote_head_fetch_and_a_leased_update(tmp_path: Path) -> None:
    git = make_repo(tmp_path / "repo", {"app.py": "x = 1\n"})
    remote = make_remote(tmp_path / "remote.git")
    url, index = str(remote), tmp_path / "index"
    assert git.remote_head(url, "ev", TOKEN) is None
    one = git.commit_tree_files(None, {"a": b"1"}, None, "one", index)
    assert git.push_update(url, one, "ev", TOKEN, None) is True
    assert git.remote_head(url, "ev", TOKEN) == one
    assert git.remote_head(url, "e", TOKEN) is None
    git.fetch_ref(url, "ev", TOKEN, "refs/specster/x")
    assert git.run("rev-parse", "refs/specster/x").strip() == one
    two = git.commit_tree_files(one, {"b": b"2"}, None, "two", index)
    assert git.push_update(url, two, "ev", TOKEN, None) is False
    assert git.push_update(url, two, "ev", TOKEN, two) is False
    assert git.remote_head(url, "ev", TOKEN) == one
    assert git.push_update(url, two, "ev", TOKEN, one) is True
    assert git.remote_head(url, "ev", TOKEN) == two
    assert all(TOKEN not in a for argv in git.argv_log for a in argv)


def test_a_push_update_that_fails_for_another_reason_is_a_git_error(tmp_path: Path) -> None:
    git = make_repo(tmp_path / "repo", {"app.py": "x = 1\n"})
    with pytest.raises(GitError, match="push failed"):
        git.push_update(str(tmp_path / "missing.git"), git.head(), "ev", TOKEN, None)


def test_remote_reads_carry_the_token_only_in_the_env(tmp_path: Path) -> None:
    git = make_repo(tmp_path / "repo", {"app.py": "x = 1\n"})
    header = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
    url = "http://127.0.0.1:99999/o/r.git"
    with pytest.raises(GitError, match="ls-remote failed") as e:
        git.remote_head(url, "b", TOKEN)
    with pytest.raises(GitError, match="fetch failed") as f:
        git.fetch_ref(url, "b", TOKEN, "refs/specster/x")
    for err in (e, f):
        assert TOKEN not in str(err.value) and header not in str(err.value)
    assert not any(TOKEN in a or header in a for argv in git.argv_log for a in argv)


def test_fetch_commits_brings_in_only_the_missing_ids_with_the_token_in_the_env(
    tmp_path: Path,
) -> None:
    other = make_repo(tmp_path / "other", {"app.py": "x = 2\n"})
    remote = make_remote(tmp_path / "remote.git")
    other.run("push", "-q", str(remote), "main")
    wanted = other.head()
    git = make_repo(tmp_path / "repo", {"app.py": "x = 1\n"})
    assert not git.has_commit(wanted)
    git.fetch_commits(str(remote), TOKEN, [git.head(), wanted])
    assert git.has_commit(wanted) and git.run("cat-file", "blob", f"{wanted}:app.py") == "x = 2\n"
    fetches = [argv for argv in git.argv_log if "fetch" in argv]
    assert len(fetches) == 1 and fetches[0][-1] == wanted
    git.fetch_commits(str(remote), TOKEN, [wanted])
    assert len([argv for argv in git.argv_log if "fetch" in argv]) == 1
    assert all(TOKEN not in a for argv in git.argv_log for a in argv)


@pytest.mark.parametrize("bad", ["main", "-uhttps://evil", "a" * 39, "A" * 40])
def test_fetch_commits_takes_only_commit_ids(tmp_path: Path, bad: str) -> None:
    git = make_repo(tmp_path / "repo", {"app.py": "x = 1\n"})
    with pytest.raises(GitError, match="not a commit id"):
        git.fetch_commits(str(tmp_path / "remote.git"), TOKEN, [bad])


@pytest.mark.block_network(allowed_hosts=["127.0.0.1"])
def test_the_token_header_replaces_one_the_checkout_kept(tmp_path: Path) -> None:
    # actions/checkout keeps its own token as an extraheader; two Authorization headers get a 400.
    seen: list[list[str]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen.append(self.headers.get_all("Authorization") or [])
            self.send_response(404)
            self.end_headers()

        def log_message(self, *_: object) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/o/r.git"
        git = make_repo(tmp_path / "repo", {"a.txt": "a\n"})
        key = f"http.http://127.0.0.1:{server.server_port}/.extraheader"
        git.run("config", "--add", key, "AUTHORIZATION: basic checkout-token")
        with pytest.raises(GitError):
            git.remote_head(url, "main", TOKEN)
    finally:
        server.shutdown()
        server.server_close()
    header = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
    assert seen and all(h == [f"basic {header}"] for h in seen)


_FIXED_OPTIONS = ("core.", "commit.", "protocol.", "maintenance.", "gc.", "safe.directory=")


def ran(git: Git) -> list[list[str]]:
    calls = []
    for argv in git.argv_log:
        i = 1
        while argv[i] == "-c" and argv[i + 1].startswith(_FIXED_OPTIONS):
            i += 2
        calls.append(argv[i:])
    return calls


REMOTE_OPTS = ["-c", "credential.helper=", "-c", "http.lowSpeedLimit=1000", "-c"]
REMOTE_OPTS += ["http.lowSpeedTime=60"]


def test_the_home_is_made_private_with_its_parents(tmp_path: Path) -> None:
    home = tmp_path / "a" / "b" / "home"
    old = os.umask(0)
    try:
        Git(tmp_path, Author("t", BOT_EMAIL), home)
    finally:
        os.umask(old)
    assert stat.S_IMODE(home.stat().st_mode) == 0o700


def test_every_remote_read_is_hardened_and_asks_only_for_what_it_needs(tmp_path: Path) -> None:
    git = make_repo(tmp_path / "repo", {"app.py": "x = 1\n"})
    remote = make_remote(tmp_path / "remote.git")
    url = str(remote)
    git.run("push", "-q", url, "main")
    git.remote_head(url, "main", TOKEN)
    git.fetch_ref(url, "main", TOKEN, "refs/specster/x")
    other = make_repo(tmp_path / "other", {"z.py": "z = 1\n"})
    other.run("push", "-q", url, "main:wanted")
    git.fetch_commits(url, TOKEN, [other.head()])
    calls = ran(git)
    assert [*REMOTE_OPTS, "ls-remote", "--heads", url, "refs/heads/main"] in calls
    fetch = [*REMOTE_OPTS, "fetch", "-q", "--no-tags", "--no-write-fetch-head", url]
    assert [*fetch, "+refs/heads/main:refs/specster/x"] in calls
    assert [*fetch, other.head()] in calls


@pytest.fixture
def auth_server() -> Iterator[tuple[str, list[list[str]]]]:
    seen: list[list[str]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen.append(self.headers.get_all("Authorization") or [])
            self.send_response(404)
            self.end_headers()

        def log_message(self, *_: object) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/o/r.git", seen
    server.shutdown()
    server.server_close()


REMOTE_CALLS: dict[str, Callable[[Git, str], object]] = {
    "push": lambda git, url: git.push(url, "main", TOKEN),
    "remote_head": lambda git, url: git.remote_head(url, "main", TOKEN),
    "fetch_ref": lambda git, url: git.fetch_ref(url, "main", TOKEN, "refs/specster/x"),
    "fetch_commits": lambda git, url: git.fetch_commits(url, TOKEN, ["a" * 40]),
    "push_update": lambda git, url: git.push_update(url, git.head(), "main", TOKEN, None),
}


@pytest.mark.block_network(allowed_hosts=["127.0.0.1"])
@pytest.mark.parametrize("call", REMOTE_CALLS)
def test_a_remote_call_sends_the_token_header_and_waits_for_a_slow_remote(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    auth_server: tuple[str, list[list[str]]],
    call: str,
) -> None:
    url, seen = auth_server
    git = make_repo(tmp_path / "repo", {"a.txt": "a\n"})
    waits: list[float | None] = []
    communicate = subprocess.Popen.communicate

    def record(
        self: subprocess.Popen[str], input: str | None = None, timeout: float | None = None
    ) -> tuple[str, str]:
        waits.append(timeout)
        return communicate(self, input, timeout)

    monkeypatch.setattr(subprocess.Popen, "communicate", record)
    with pytest.raises(GitError):
        REMOTE_CALLS[call](git, url)
    header = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
    assert seen and all(h == [f"basic {header}"] for h in seen)
    assert waits[-1] == (DEFAULT_TIMEOUT_S if call == "remote_head" else PUSH_TIMEOUT_S)


@pytest.mark.parametrize("call", REMOTE_CALLS)
def test_a_remote_call_refuses_a_token_that_is_already_in_its_url(
    tmp_path: Path, call: str
) -> None:
    git = make_repo(tmp_path / "repo", {"a.txt": "a\n"})
    with pytest.raises(GitError, match="secret in argv"):
        REMOTE_CALLS[call](git, f"http://x-access-token:{TOKEN}@127.0.0.1:1/o/r.git")


def test_the_auth_env_keys_the_header_by_the_host_without_its_userinfo() -> None:
    _, env = push_invocation("https://user:pw@github.com/o/r.git", "b", TOKEN)
    assert (
        env["GIT_CONFIG_KEY_0"] == env["GIT_CONFIG_KEY_1"] == "http.https://github.com/.extraheader"
    )


def test_the_secrets_are_the_token_the_header_and_its_encoded_part() -> None:
    encoded = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
    env = _auth_env("https://github.com/o/r.git", TOKEN)
    assert _auth_secrets(TOKEN, env) == (TOKEN, f"AUTHORIZATION: basic {encoded}", encoded)
    assert _auth_secrets(TOKEN, _auth_env("/srv/remote.git", TOKEN)) == (TOKEN, "", "")


def test_an_error_from_a_local_remote_keeps_its_text(tmp_path: Path) -> None:
    git = make_repo(tmp_path / "repo", {"a.txt": "a\n"})
    with pytest.raises(GitError) as e:
        git.remote_head(str(tmp_path / "XXXX.git"), "main", TOKEN)
    assert "XXXX.git" in str(e.value)


def test_a_dropped_worktree_is_no_longer_trusted(tmp_path: Path) -> None:
    git = make_repo(tmp_path / "repo", {"a.txt": "a\n"})
    tree = tmp_path / "wt"
    git.add_worktree(tree, git.head())
    assert f"safe.directory={tree.resolve()}" in git.argv("status")
    git.drop_worktree(tree)
    assert f"safe.directory={tree.resolve()}" not in git.argv("status")


def test_dropping_a_worktree_that_was_never_added_is_harmless(tmp_path: Path) -> None:
    git = make_repo(tmp_path / "repo", {"a.txt": "a\n"})
    git.drop_worktree(tmp_path / "never")


def test_the_arguments_that_keep_a_revision_from_being_an_option_are_always_there(
    tmp_path: Path,
) -> None:
    git = make_repo(tmp_path / "repo", {"app.py": "A = 0\n", "d/b.py": "B = 0\n"})
    head = git.head()
    tree = tmp_path / "wt"
    git.add_worktree(tree, head)
    git.add_worktree(tmp_path / "wt2", head, branch="b")
    git.diff(head, head)
    git.present(head, ["d", "app.py"])
    out = tmp_path / "out"
    out.mkdir()
    git.export_tree(head, out, tmp_path / "index")
    first = git.commit_tree_files(None, {"d/a": b"1"}, None, "m1", tmp_path / "index")
    git.commit_tree_files(first, {"e/c": b"3"}, "d/", "m2", tmp_path / "index")
    calls = ran(git)
    assert ["read-tree", "--empty"] in calls
    wanted = [
        ["worktree", "add", "-q", "--detach", "--end-of-options", str(tree), head],
        ["worktree", "add", "-q", "-b", "b", "--end-of-options", str(tmp_path / "wt2"), head],
        [
            *("diff", "--no-color", "--no-ext-diff", "--no-textconv", "--find-renames"),
            *("--end-of-options", head, head),
        ],
        ["ls-tree", "-r", "--name-only", "-z", head, "--", "d", "app.py"],
        ["read-tree", "--end-of-options", head],
        ["checkout-index", "-a", "-q"],
        ["read-tree", "--end-of-options", first],
        ["update-index", "--force-remove", "--", "d/a"],
    ]
    for argv in wanted:
        assert argv in calls


def test_seeding_and_committing_use_quiet_literal_hook_free_commands(tmp_path: Path) -> None:
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "a.txt").write_text("a\n")
    git = Git(tree, Author("t", BOT_EMAIL), tmp_path / "home", log_argv=True)
    git.seed("specster: base")
    (tree / "-A").write_text("dash\n")
    (tree / "a.txt").write_text("changed\n")
    sha = git.commit_paths(tree, ["-A"], "feat: dash")
    assert sha is not None and git.files_in(sha) == {"-A"}
    calls = ran(git)
    assert ["init", "-q", "--template=", "--initial-branch=specster"] in calls
    assert ["add", "-A", "-f", "--", "."] in calls
    assert ["commit", "-q", "--no-verify", "--allow-empty", "-m", "specster: base"] in calls
    assert ["add", "--", "-A"] in calls
    assert ["commit", "-q", "--no-verify", "-m", "feat: dash"] in calls


def test_a_failing_staged_diff_check_is_a_git_error(tmp_path: Path) -> None:
    git = make_repo(tmp_path / "repo", {"a.txt": "a\n"})
    git.run("config", "diff.context", "not-a-number")
    (tmp_path / "repo" / "a.txt").write_text("b\n")
    with pytest.raises(GitError, match=r"^git diff failed \(128\): "):
        git.commit_paths(tmp_path / "repo", ["a.txt"], "feat: x")


def test_files_in_looks_in_the_tree_it_is_given(tmp_path: Path) -> None:
    git = make_repo(tmp_path / "repo", {"app.py": "A = 0\n", "util.py": "B = 0\n"})
    tree = tmp_path / "tree"
    tree.mkdir()
    git.export_tree(git.head(), tree, tmp_path / "index")
    local = Git(tree, Author("t", BOT_EMAIL), tmp_path / "local-home")
    local.seed("specster: base")
    (tree / "util.py").write_text("B = 1\n")
    sha = local.commit_paths(tree, ["util.py"], "feat: b")
    assert sha is not None and git.files_in(sha, tree) == {"util.py"}


@pytest.mark.parametrize(
    ("args", "named"),
    [
        (("-c", "a=b"), "?"),
        (("-c",), "-c"),
        (("-c", "a=b", "-c", "c=d", "nosuchcmd"), "nosuchcmd"),
    ],
)
def test_a_failure_names_the_subcommand_after_the_config_options(
    tmp_path: Path, args: tuple[str, ...], named: str
) -> None:
    git = make_repo(tmp_path / "repo", {"a.txt": "a\n"})
    with pytest.raises(GitError, match=rf"^git {named.replace('?', r'\?')} failed \("):
        git.run(*args)


def test_a_long_failure_keeps_only_its_last_2000_characters(tmp_path: Path) -> None:
    git = make_repo(tmp_path / "repo", {"a.txt": "a\n"})

    def failure(n: int) -> str:
        with pytest.raises(GitError) as e:
            git.run("cat-file", "-t", "x" * n)
        return str(e.value).partition("): ")[2]

    lead = failure(1)[:-1]
    fits = failure(2000 - len(lead))
    assert fits == lead + "x" * (2000 - len(lead))
    cut = failure(2001 - len(lead))
    assert cut == "[1 earlier chars cut] " + (lead + "x" * (2001 - len(lead)))[-2000:]
    far = failure(3000)
    assert far == f"[{len(lead) + 3000 - 2000} earlier chars cut] " + "x" * 2000


@pytest.mark.parametrize(
    ("status", "lost"),
    [
        ("[rejected] (stale info)", True),
        ("[rejected] (fetch first)", False),
        ("[remote rejected] (cannot lock ref 'refs/heads/b': is at X but expected Y)", True),
        ("[remote rejected] (incorrect old value provided)", True),
        ("[remote rejected] (pre-receive hook declined)", False),
        ("[rejected] (cannot lock ref 'refs/heads/b')", False),
    ],
)
def test_only_a_moved_ref_counts_as_a_lost_lease(status: str, lost: bool) -> None:
    assert _lease_lost(f"!\trefs/heads/b:refs/heads/b\t{status}\n", "refs/heads/b") is lost


@pytest.mark.parametrize(
    "porcelain",
    [
        "!\trefs/heads/other:refs/heads/other\t[rejected] (stale info)\n",
        " \trefs/heads/b:refs/heads/b\t[rejected] (stale info)\n",
    ],
)
def test_a_lease_is_lost_only_by_a_rejected_update_of_the_ref_itself(porcelain: str) -> None:
    assert _lease_lost(porcelain, "refs/heads/b") is False


def test_git_sees_the_fixed_environment_it_is_given(tmp_path: Path) -> None:
    git = make_repo(tmp_path / "repo", {"a.txt": "a\n"})
    lines = git.run("-c", "alias.show-env=!env", "show-env").splitlines()
    seen = dict(line.partition("=")[::2] for line in lines)
    assert seen["LANG"] == "C.UTF-8" and seen["GIT_TERMINAL_PROMPT"] == "0"
    assert seen["GIT_LITERAL_PATHSPECS"] == "1" and seen["HOME"] == str(git.home)
    assert seen["GIT_CONFIG_NOSYSTEM"] == "1" and seen["GIT_CONFIG_GLOBAL"] == os.devnull
    assert seen["GIT_COMMITTER_NAME"] == git.author.name
    assert seen["GIT_COMMITTER_EMAIL"] == git.author.email


def test_git_falls_back_to_the_default_path_when_the_caller_has_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git = make_repo(tmp_path / "repo", {"a.txt": "a\n"})
    monkeypatch.delenv("PATH")
    assert git._env(None)["PATH"] == os.defpath


def test_git_output_is_read_as_utf8_with_replacements(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git = make_repo(tmp_path / "repo", {"a.txt": "a\n"})
    seen: list[dict[str, object]] = []
    popen = subprocess.Popen

    def spy(*args: object, **kwargs: object) -> subprocess.Popen[str]:
        seen.append(kwargs)
        return popen(*args, **kwargs)  # type: ignore[call-overload,no-any-return]

    monkeypatch.setattr(subprocess, "Popen", spy)
    git.run("status")
    assert (seen[0]["encoding"], seen[0]["errors"]) == ("utf-8", "replace")


def test_git_output_with_bytes_that_are_not_utf8_is_decoded_with_replacements(
    tmp_path: Path,
) -> None:
    git = make_repo(tmp_path / "repo", {"a.txt": "a\n"})
    before = git.head()
    (tmp_path / "repo" / "a.txt").write_bytes(b"caf\xe9\n")
    sha = git.commit_paths(tmp_path / "repo", ["a.txt"], "feat: latin")
    assert sha is not None and "+caf\ufffd" in git.diff(before, sha)


def test_git_output_is_utf8_whatever_the_locale_of_the_caller(tmp_path: Path) -> None:
    code = (
        "import sys\nfrom pathlib import Path\n"
        "from specster.git import Author, Git\n"
        "root = Path(sys.argv[1])\n"
        "git = Git(root, Author('t', 'a@b.c'), root.parent / 'home')\n"
        "git.seed('first')\n"
        "print(ascii(git.run('cat-file', 'blob', 'HEAD:a.txt')))\n"
    )
    root = tmp_path / "repo"
    root.mkdir()
    (root / "a.txt").write_text("caf\u00e9\n", encoding="utf-8")
    env = {
        "PATH": os.environ["PATH"],
        "PYTHONPATH": os.pathsep.join(sys.path),
        "LC_ALL": "C",
        "PYTHONUTF8": "0",
        "PYTHONCOERCECLOCALE": "0",
    }
    out = subprocess.run(
        [sys.executable, "-c", code, str(root)], env=env, capture_output=True, text=True, check=True
    ).stdout
    assert out.strip() == "'caf\\xe9\\n'"


def test_git_never_inherits_the_callers_stdin(tmp_path: Path) -> None:
    git = make_repo(tmp_path / "repo", {"a.txt": "a\n"})
    reader, writer = os.pipe()
    saved = os.dup(0)
    os.dup2(reader, 0)
    try:
        empty_blob = git.run("hash-object", "--stdin", timeout=5).strip()
    finally:
        os.dup2(saved, 0)
        for fd in (saved, reader, writer):
            os.close(fd)
    assert empty_blob == "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"


def test_the_process_keeps_the_argv_it_ran(tmp_path: Path) -> None:
    git = make_repo(tmp_path / "repo", {"a.txt": "a\n"})
    assert git._exec(("--version",), None, None, ()).args == git.argv("--version")


def test_a_failed_tree_commit_reports_git_not_the_missing_index(tmp_path: Path) -> None:
    git = make_repo(tmp_path / "repo", {"a.txt": "a\n"})
    index = tmp_path / "index"
    with pytest.raises(GitError, match="read-tree failed"):
        git.commit_tree_files("f" * 40, {"a": b"1"}, None, "m", index)
    commit = git.commit_tree_files(git.head(), {}, None, "m", index)
    assert git.run("log", "-1", "--format=%s", commit).strip() == "m"


def test_each_stripped_key_is_reported_with_the_file_it_was_in(tmp_path: Path) -> None:
    git = make_repo(tmp_path / "repo", {"a.py": "a\n"})
    git.add_worktree(tmp_path / "wt", git.head())
    git_dir = tmp_path / "repo" / ".git"
    worktree_cfg = git_dir / "worktrees" / "wt" / "config.worktree"
    inner = tmp_path / "inner.config"
    inner.write_text("[credential]\n\thelper = store\n")
    outer = tmp_path / "outer.config"
    outer.write_text(f"[http]\n\textraheader = {TOKEN}\n[include]\n\tpath = inner.config\n")
    git.run("config", "include.path", str(outer))
    git.run("config", "--file", str(worktree_cfg), "http.https://github.com/.extraheader", TOKEN)
    removed = git.strip_credentials()
    assert f"http.extraheader in {outer}" in removed
    assert f"credential.helper in {inner}" in removed
    assert f"http.https://github.com/.extraheader in {worktree_cfg}" in removed
    assert "include.path" in removed and not any(r.endswith(" in None") for r in removed)


def test_an_include_that_includes_itself_is_stripped_once(tmp_path: Path) -> None:
    git = make_repo(tmp_path / "repo", {"a.py": "a\n"})
    loop = tmp_path / "loop.config"
    loop.write_text(f"[http]\n\textraheader = {TOKEN}\n[include]\n\tpath = loop.config\n")
    git.run("config", "includeIf.gitdir:/nowhere/.path", str(loop))
    removed = git.strip_credentials()
    assert removed.count(f"locked {loop}") == 1 and TOKEN not in loop.read_text()
    assert f"http.extraheader in {loop}" in removed


def test_a_config_git_cannot_list_is_reported_and_still_locked_down(tmp_path: Path) -> None:
    git = make_repo(tmp_path / "repo", {"a.py": "a\n"})
    broken = tmp_path / f"{'b' * 200}.config"
    broken.write_text("[unclosed\n")
    broken.chmod(0o644)
    git.run("config", "includeIf.gitdir:/nowhere/.path", str(broken))
    removed = git.strip_credentials()
    note = next(r for r in removed if r.startswith("skipped config "))
    assert note.startswith(f"skipped config {broken}: ")
    assert note[len(f"skipped config {broken}: ") :].startswith("fatal: bad config line 1")
    assert len(note) == len(f"skipped config {broken}: ") + 200
    assert stat.S_IMODE(broken.stat().st_mode) == 0o600


def test_a_key_that_embeds_credentials_in_its_name_is_removed_and_reported(tmp_path: Path) -> None:
    git = make_repo(tmp_path / "repo", {"a.py": "a\n"})
    key = f"url.https://x-access-token:{TOKEN}@github.com/.insteadOf"
    git.run("config", key, "https://github.com/")
    git.run("config", "url.git@github.com:.insteadOf", "https://github.com/")
    removed = git.strip_credentials()
    assert f"url.https://x-access-token:{TOKEN}@github.com/.insteadof" in removed
    assert TOKEN not in (tmp_path / "repo" / ".git" / "config").read_text()
    assert "url.git@github.com:.insteadof" not in removed
    assert git.run("config", "url.git@github.com:.insteadOf").strip() == "https://github.com/"


def test_every_value_of_a_multi_valued_url_key_is_cleaned(tmp_path: Path) -> None:
    git = make_repo(tmp_path / "repo", {"a.py": "a\n"})
    for n in (1, 2):
        git.run("config", "--add", "remote.origin.pushurl", f"https://u:{TOKEN}@h.example/{n}")
    removed = git.strip_credentials()
    values = git.run("config", "--get-all", "remote.origin.pushurl").splitlines()
    assert values == ["https://h.example/1", "https://h.example/2"]
    assert "remote.origin.pushurl: userinfo removed" in removed


def test_every_skipped_include_is_reported_with_its_key(tmp_path: Path) -> None:
    git = make_repo(tmp_path / "repo", {"a.py": "a\n"})
    (tmp_path / "real.config").write_text("[a]\n\tb = c\n")
    (tmp_path / "link.config").symlink_to(tmp_path / "real.config")
    missing = tmp_path / "missing.config"
    for value in ("~/creds.config", str(missing), str(tmp_path / "link.config")):
        git.run("config", "--add", "include.path", value)
    skipped = [r for r in git.strip_credentials() if r.startswith("skipped include")]
    assert sorted(skipped) == sorted(
        [
            "skipped include ~/creds.config (include.path): home-relative, not resolved",
            f"skipped include {missing} (include.path): no such file",
            f"skipped include {tmp_path / 'link.config'} (include.path): a symlink, not followed",
        ]
    )
