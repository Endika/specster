import base64
import contextlib
import os
import re
import shutil
import signal
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO
from urllib.parse import urlsplit

BOT_EMAIL = "specster@users.noreply.github.com"


def noreply_email(login: str | None, user_id: int | None) -> str:
    """GitHub shows a commit's avatar by its author email; the account's noreply one links it."""
    if login is None or user_id is None:
        return BOT_EMAIL
    return f"{user_id}+{login}@users.noreply.github.com"


_TAIL = 2000
DEFAULT_TIMEOUT_S = 300.0
PUSH_TIMEOUT_S = 600.0
_BASE = (
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "commit.gpgSign=false",
    "-c",
    "protocol.ext.allow=never",
    "-c",
    "maintenance.auto=false",
    "-c",
    "gc.auto=0",
)
_CREDENTIAL_KEYS = re.compile(
    r"^(http\..*extraheader|credential\..*|include\.path|includeif\..*\.path)$", re.IGNORECASE
)
_INCLUDE_KEYS = re.compile(r"^(include\.path|includeif\..*\.path)$", re.IGNORECASE)
_URL_VALUE_KEYS = re.compile(
    r"^(remote\..*\.(url|pushurl|proxy)|submodule\..*\.url|http\.(.*\.)?proxy"
    r"|url\..*\.(insteadof|pushinsteadof))$",
    re.IGNORECASE,
)
_REWRITE_KEYS = re.compile(r"^url\.(.*)\.(insteadof|pushinsteadof)$", re.IGNORECASE)
_URL = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*://)?([^/?#]*)(.*)$", re.DOTALL)


_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


class GitError(Exception):
    pass


def _subcommand(args: Sequence[str]) -> str:
    i = 0
    while i + 1 < len(args) and args[i] == "-c":
        i += 2
    return args[i] if i < len(args) else "?"


@dataclass(frozen=True)
class Author:
    name: str
    email: str


def _without_userinfo(value: str, bare_host: bool = False) -> str:
    """A scheme-less value is stripped only when it is a bare host (a proxy)."""
    m = _URL.match(value)
    if not m or not (m.group(1) or bare_host):
        return value
    return f"{m.group(1) or ''}{m.group(2).rpartition('@')[2]}{m.group(3)}"


def _auth_env(url: str, token: str) -> dict[str, str]:
    """The env that hands the token to git as an http extraheader, never through argv."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        return {}
    header = "AUTHORIZATION: basic " + base64.b64encode(f"x-access-token:{token}".encode()).decode()
    host = parts.netloc.rpartition("@")[2]
    key = f"http.{parts.scheme}://{host}/.extraheader"
    # An empty value first clears any header the checkout kept, such as actions/checkout's token.
    return {
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": key,
        "GIT_CONFIG_VALUE_0": "",
        "GIT_CONFIG_KEY_1": key,
        "GIT_CONFIG_VALUE_1": header,
    }


def _auth_secrets(token: str, env: Mapping[str, str]) -> tuple[str, ...]:
    header = env.get("GIT_CONFIG_VALUE_1", "")
    return (token, header, header.rpartition(" ")[2])


_REMOTE_OPTS = (
    "-c",
    "credential.helper=",
    "-c",
    "http.lowSpeedLimit=1000",
    "-c",
    "http.lowSpeedTime=60",
)


def push_invocation(
    url: str,
    branch: str,
    token: str,
    *,
    source: str | None = None,
    expect: str = "",
    delete: bool = False,
) -> tuple[list[str], dict[str, str]]:
    """The push's argv (after `git` and the base options) and the env that carries the token."""
    ref = f"refs/heads/{branch}"
    refspec = f":{ref}" if delete else f"{source or ref}:{ref}"
    # An empty expected value makes the lease "the ref must not exist": create, never update.
    args = [
        *_REMOTE_OPTS,
        "push",
        "--porcelain",
        f"--force-with-lease={ref}:{expect}",
        url,
        refspec,
    ]
    return args, _auth_env(url, token)


def _lease_lost(porcelain: str, ref: str) -> bool:
    """Whether the push's only failure is the ref moving away from the expected value."""
    for line in porcelain.splitlines():
        flag, _, rest = line.partition("\t")
        # `rest` holds exactly one tab, so partition and rpartition agree.
        target, _, status = rest.partition("\t")  # pragma: no mutate
        if flag == "!" and target.endswith(f":{ref}"):
            return "(stale info)" in status or (
                "[remote rejected]" in status
                and ("cannot lock ref" in status or "incorrect old value" in status)
            )
    return False


class Git:
    def __init__(self, repo: Path, author: Author, home: Path, *, log_argv: bool = False) -> None:
        self.repo, self.author, self.home = repo, author, home
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Every argv run, for tests only: a build runs thousands of git commands.
        self.argv_log: list[list[str]] = []
        self._log_argv = log_argv
        self._trusted: dict[Path, None] = {repo.resolve(): None}

    def trust(self, path: Path) -> None:
        # The dict is an ordered set: its values are never read.
        self._trusted[path.resolve()] = None  # pragma: no mutate

    def argv(self, *args: str) -> list[str]:
        safe = [a for p in self._trusted for a in ("-c", f"safe.directory={p}")]
        return ["git", *_BASE, *safe, *args]

    def _env(self, extra: Mapping[str, str] | None) -> dict[str, str]:
        env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": str(self.home),
            "LANG": "C.UTF-8",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            # Paths are file names chosen by the model, never globs or pathspec magic.
            "GIT_LITERAL_PATHSPECS": "1",
            "GIT_AUTHOR_NAME": self.author.name,
            "GIT_AUTHOR_EMAIL": self.author.email,
            "GIT_COMMITTER_NAME": self.author.name,
            "GIT_COMMITTER_EMAIL": self.author.email,
        }
        return env | dict(extra or {})

    def _exec(
        self,
        args: Sequence[str],
        cwd: Path | None,
        extra_env: Mapping[str, str] | None,
        secrets: Sequence[str],
        timeout: float = DEFAULT_TIMEOUT_S,
        stdin: IO[bytes] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        argv = self.argv(*args)
        if any(s and s in a for s in secrets for a in argv):
            raise GitError(f"git {_subcommand(args)} refused: a secret in argv")
        if self._log_argv:
            self.argv_log.append(argv)
        # A session of its own, so a timeout kills git's children too (remote helpers, editors).
        with subprocess.Popen(
            argv,
            cwd=cwd or self.repo,
            env=self._env(extra_env),
            stdin=subprocess.DEVNULL if stdin is None else stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
        ) as proc:
            try:
                out, err = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                # The group may have exited on its own since the timeout fired.
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.communicate()
                raise GitError(f"git {_subcommand(args)} timed out after {timeout} s") from None
        return subprocess.CompletedProcess(argv, proc.returncode, out, err)

    def _fail(
        self, args: Sequence[str], proc: subprocess.CompletedProcess[str], secrets: Sequence[str]
    ) -> GitError:
        text = (proc.stderr or proc.stdout).strip()
        for secret in secrets:
            if secret:
                text = text.replace(secret, "***")
        if len(text) > _TAIL:
            text = f"[{len(text) - _TAIL} earlier chars cut] {text[-_TAIL:]}"
        return GitError(f"git {_subcommand(args)} failed ({proc.returncode}): {text}")

    def run(
        self,
        *args: str,
        cwd: Path | None = None,
        extra_env: Mapping[str, str] | None = None,
        secrets: Sequence[str] = (),
        timeout: float = DEFAULT_TIMEOUT_S,
        stdin: IO[bytes] | None = None,
    ) -> str:
        proc = self._exec(args, cwd, extra_env, secrets, timeout, stdin)
        if proc.returncode != 0:
            raise self._fail(args, proc, secrets)
        return proc.stdout

    def head(self, tree: Path | None = None) -> str:
        return self.run("rev-parse", "HEAD", cwd=tree).strip()

    def add_worktree(self, path: Path, commit: str, branch: str | None = None) -> None:
        mode = ["-b", branch] if branch else ["--detach"]
        self.trust(path)
        self.run("worktree", "add", "-q", *mode, "--end-of-options", str(path), commit)

    def drop_worktree(self, path: Path) -> None:
        shutil.rmtree(path, ignore_errors=True)
        self._trusted.pop(path.resolve(), None)
        self.run("worktree", "prune")

    def commit_paths(self, tree: Path, paths: Sequence[str], subject: str) -> str | None:
        self.run("add", "--", *paths, cwd=tree)
        args = ("diff", "--cached", "--quiet")
        proc = self._exec(args, tree, None, ())
        if proc.returncode == 0:
            return None
        if proc.returncode != 1:
            raise self._fail(args, proc, ())
        self.run("commit", "-q", "--no-verify", "-m", subject, cwd=tree)
        return self.head(tree)

    def export_tree(self, commit: str, into: Path, index: Path) -> None:
        """Write the commit's files into `into` through a throwaway index, with no worktree."""
        env = {"GIT_INDEX_FILE": str(index)}
        self.run("read-tree", "--end-of-options", commit, extra_env=env)
        self.run("checkout-index", "-a", "-q", extra_env=env | {"GIT_WORK_TREE": str(into)})
        index.unlink()

    def seed(self, message: str) -> None:
        """Make this tree a repository of its own, with one commit of everything in it."""
        self.run("init", "-q", "--template=", "--initial-branch=specster")
        self.run("add", "-A", "-f", "--", ".")
        self.run("commit", "-q", "--no-verify", "--allow-empty", "-m", message)

    def present(self, commit: str, paths: Sequence[str]) -> list[str]:
        """Which of these repository paths exist in the commit."""
        listing = self.run("ls-tree", "-r", "--name-only", "-z", commit, "--", *paths)
        return [p for p in listing.split("\0") if p]

    def files_in(self, sha: str, tree: Path | None = None) -> set[str]:
        """The paths a commit changed."""
        listing = self.run("diff-tree", "--no-commit-id", "--name-only", "-r", "-z", sha, cwd=tree)
        return set(listing.split("\0")) - {""}

    def diff(self, base: str, head: str) -> str:
        return self.run(
            "diff",
            "--no-color",
            "--no-ext-diff",
            "--no-textconv",
            "--find-renames",
            "--end-of-options",
            base,
            head,
        )

    def strip_credentials(self) -> list[str]:
        git_dir = self.repo / ".git"
        report: list[str] = []
        seen: set[Path] = set()
        configs = [git_dir / "config", git_dir / "config.worktree"]
        for cfg in [*configs, *sorted(git_dir.glob("worktrees/*/config.worktree"))]:
            if cfg.is_file():
                self._strip_config(cfg, "" if cfg == configs[0] else f" in {cfg}", report, seen)
        return report

    def _strip_config(self, cfg: Path, where: str, report: list[str], seen: set[Path]) -> None:
        seen.add(cfg.resolve())
        cfg.chmod(0o600)
        base = ("config", "--file", str(cfg), "--no-includes")
        listing = self._exec((*base, "--name-only", "--list"), None, None, ())
        if listing.returncode != 0:
            report.append(f"skipped config {cfg}: {listing.stderr.strip()[:200]}")
            return

        def values(key: str) -> list[str]:
            out = self._exec((*base, "--get-all", key), None, None, ())
            # A failed --get-all prints nothing, so both branches give [].
            return out.stdout.splitlines() if out.returncode == 0 else []  # pragma: no mutate

        for key in dict.fromkeys(listing.stdout.splitlines()):
            if _INCLUDE_KEYS.match(key):
                for value in values(key):
                    self._strip_include(cfg, f"{key}{where}", value, report, seen)
            rewrite = _REWRITE_KEYS.match(key)
            named = rewrite is not None and _without_userinfo(rewrite.group(1)) != rewrite.group(1)
            if _CREDENTIAL_KEYS.match(key) or named:
                self.run("config", "--file", str(cfg), "--unset-all", key)
                report.append(f"{key}{where}")
            elif _URL_VALUE_KEYS.match(key):
                old = values(key)
                new = [_without_userinfo(v, key.lower().endswith(".proxy")) for v in old]
                if new != old:
                    self.run("config", "--file", str(cfg), "--unset-all", key)
                    for value in new:
                        self.run("config", "--file", str(cfg), "--add", key, value)
                    report.append(f"{key}: userinfo removed{where}")
        cfg.chmod(0o600)

    def _strip_include(
        self, owner: Path, key: str, value: str, report: list[str], seen: set[Path]
    ) -> None:
        skipped = f"skipped include {value} ({key})"
        if value.startswith("~"):
            report.append(f"{skipped}: home-relative, not resolved")
            return
        # An absolute value replaces the parent in the join.
        target = owner.parent / value
        if target.is_symlink():
            report.append(f"{skipped}: a symlink, not followed")
        elif not target.is_file():
            report.append(f"{skipped}: no such file")
        elif target.resolve() not in seen:
            report.append(f"locked {target}")
            self._strip_config(target, f" in {target}", report, seen)

    def push(self, url: str, branch: str, token: str) -> None:
        args, extra = push_invocation(url, branch, token)
        self.run(
            *args, extra_env=extra, secrets=_auth_secrets(token, extra), timeout=PUSH_TIMEOUT_S
        )

    def remote_head(self, url: str, branch: str, token: str) -> str | None:
        env = _auth_env(url, token)
        ref = f"refs/heads/{branch}"
        out = self.run(
            *_REMOTE_OPTS,
            "ls-remote",
            "--heads",
            url,
            ref,
            extra_env=env,
            secrets=_auth_secrets(token, env),
        )
        for line in out.splitlines():
            sha, _, name = line.partition("\t")
            if name == ref:
                return sha
        return None

    def fetch_ref(self, url: str, branch: str, token: str, into: str) -> None:
        env = _auth_env(url, token)
        self.run(
            *_REMOTE_OPTS,
            "fetch",
            "-q",
            "--no-tags",
            "--no-write-fetch-head",
            url,
            f"+refs/heads/{branch}:{into}",
            extra_env=env,
            secrets=_auth_secrets(token, env),
            timeout=PUSH_TIMEOUT_S,
        )

    def has_commit(self, sha: str) -> bool:
        proc = self._exec(("cat-file", "-e", f"{sha}^{{commit}}"), None, None, ())
        return proc.returncode == 0

    def fetch_commits(self, url: str, token: str, shas: Sequence[str]) -> None:
        """Bring in the commits not here yet, with their history, and write no ref."""
        bad = [sha for sha in shas if not _SHA.fullmatch(sha)]
        if bad:
            raise GitError(f"not a commit id: {bad[0]!r}")
        missing = [sha for sha in shas if not self.has_commit(sha)]
        if not missing:
            return
        env = _auth_env(url, token)
        self.run(
            *_REMOTE_OPTS,
            "fetch",
            "-q",
            "--no-tags",
            "--no-write-fetch-head",
            url,
            *missing,
            extra_env=env,
            secrets=_auth_secrets(token, env),
            timeout=PUSH_TIMEOUT_S,
        )

    def commit_tree_files(
        self,
        parent: str | None,
        files: Mapping[str, bytes],
        drop_prefix: str | None,
        message: str,
        index: Path,
    ) -> str:
        """Commit `files` over the parent's tree, minus `drop_prefix`, through a throwaway index."""
        env = {"GIT_INDEX_FILE": str(index)}
        blob = index.with_name(f"{index.name}.blob")
        index.unlink(missing_ok=True)
        try:
            if parent is None:
                self.run("read-tree", "--empty", extra_env=env)
            else:
                self.run("read-tree", "--end-of-options", parent, extra_env=env)
            if drop_prefix:
                listed = self.run("ls-files", "-z", extra_env=env).split("\0")
                gone = [p for p in listed if p.startswith(drop_prefix)]
                if gone:
                    self.run("update-index", "--force-remove", "--", *gone, extra_env=env)
            for path, data in files.items():
                blob.write_bytes(data)
                with blob.open("rb") as source:
                    sha = self.run("hash-object", "-w", "--stdin", stdin=source).strip()
                info = f"100644,{sha},{path}"
                self.run("update-index", "--add", "--cacheinfo", info, extra_env=env)
            tree = self.run("write-tree", extra_env=env).strip()
        finally:
            index.unlink(missing_ok=True)
            blob.unlink(missing_ok=True)
        lineage = ["-p", parent] if parent else []
        return self.run("commit-tree", *lineage, "-m", message, tree).strip()

    def push_update(
        self, url: str, sha: str | None, branch: str, token: str, expect: str | None
    ) -> bool:
        """Point the remote branch at `sha` (None: delete it) while at `expect` (None: absent)."""
        args, extra = push_invocation(
            url, branch, token, source=sha, expect=expect or "", delete=sha is None
        )
        secrets = _auth_secrets(token, extra)
        proc = self._exec(args, None, extra, secrets, PUSH_TIMEOUT_S)
        if proc.returncode == 0:
            return True
        if _lease_lost(proc.stdout, f"refs/heads/{branch}"):
            return False
        raise self._fail(args, proc, secrets)
