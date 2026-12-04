import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from specster import github
from specster.github import (
    Comment,
    GitHubError,
    GitHubRest,
    Issue,
    PullFile,
    PullInfo,
    PullRequest,
    ReviewComment,
)


class FakeGitHubServer:
    def __init__(self) -> None:
        self.labels_on_issue = {"ai-spec"}
        self.repo_labels = {"ai-spec"}
        self.comments: list[str] = []
        self.branches = {"specster/issue-3"}
        self.pulls: list[dict[str, object]] = []
        self.pull_refused: set[str] = set()
        self.rules: dict[str, object] = {
            "ruled/pr": [{"type": "deletion"}, {"type": "pull_request"}],
            "ruled/update": [{"type": "update"}],
            "ruled/other": [{"type": "creation"}, {"type": "non_fast_forward"}],
            "ruled/odd": {"message": "not a list"},
        }
        self.patched: dict[int, dict[str, object]] = {}

    def handle(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        if path == "/repos/o/r/issues/7" and method == "GET":
            return httpx.Response(
                200,
                json={
                    "number": 7,
                    "title": "T",
                    "body": None,
                    "user": {"login": "ana"},
                    "author_association": "NONE",
                    "labels": [{"name": n} for n in self.labels_on_issue],
                },
            )
        if path == "/repos/o/r/issues/7/comments" and method == "GET":
            page = request.url.params.get("page", "1")
            if page == "1":
                return httpx.Response(
                    200,
                    json=[self._c(1)],
                    headers={
                        "Link": (
                            "<https://api.github.com/repos/o/r/issues/7/comments"
                            '?per_page=100&page=2>; rel="next"'
                        )
                    },
                )
            return httpx.Response(200, json=[self._c(2)])
        if path == "/repos/o/r/issues/7/events" and method == "GET":
            return httpx.Response(
                200,
                json=[
                    {
                        "event": "labeled",
                        "label": {"name": "ai-spec"},
                        "created_at": "2026-01-01T10:00:00Z",
                    },
                    {
                        "event": "labeled",
                        "label": {"name": "bug"},
                        "created_at": "2026-01-03T10:00:00Z",
                    },
                    {
                        "event": "labeled",
                        "label": {"name": "ai-spec"},
                        "created_at": "2026-01-02T10:00:00Z",
                    },
                ],
            )
        if path == "/graphql":
            return httpx.Response(
                200, json={"data": {"repository": {"issue": {"lastEditedAt": None}}}}
            )
        if path == "/repos/o/r/labels" and method == "POST":
            self.repo_labels.add(json.loads(request.content)["name"])
            return httpx.Response(201, json={})
        if path.startswith("/repos/o/r/labels/") and method == "GET":
            name = path.rsplit("/", 1)[-1]
            return httpx.Response(200 if name in self.repo_labels else 404, json={})
        if path == "/repos/o/r/issues/7/labels" and method == "POST":
            self.labels_on_issue |= set(json.loads(request.content)["labels"])
            return httpx.Response(200, json=[])
        if path.startswith("/repos/o/r/issues/7/labels/") and method == "DELETE":
            name = path.rsplit("/", 1)[-1]
            if name not in self.labels_on_issue:
                return httpx.Response(404, json={"message": "Label does not exist"})
            self.labels_on_issue.discard(name)
            return httpx.Response(200, json=[])
        if path == "/repos/o/r/issues/7/comments" and method == "POST":
            self.comments.append(json.loads(request.content)["body"])
            return httpx.Response(201, json={})
        if path == "/repos/o/r" and method == "GET":
            return httpx.Response(200, json={"default_branch": "trunk"})
        if path.startswith("/repos/o/r/rules/branches/") and method == "GET":
            name = path.removeprefix("/repos/o/r/rules/branches/")
            if name == "secret":
                return httpx.Response(403, json={"message": "Resource not accessible"})
            if name in ("ruled/late", "ruled/endless"):
                page = int(request.url.params.get("page", "1"))
                late = name == "ruled/late" and page >= 2
                link = (
                    f"<https://api.github.com/repos/o/r/rules/branches/{name}"
                    f'?page={page + 1}>; rel="next"'
                )
                return httpx.Response(
                    200,
                    json=[{"type": "pull_request" if late else "creation"}],
                    headers={} if late else {"Link": link},
                )
            if name not in self.rules:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(200, json=self.rules[name])
        if path.startswith("/repos/o/r/branches/") and method == "GET":
            name = path.removeprefix("/repos/o/r/branches/")
            if name == "secret":
                return httpx.Response(403, json={"message": "Resource not accessible"})
            if name == "bare":
                return httpx.Response(200, json={"name": name})
            if name not in self.branches | {"trunk"}:
                return httpx.Response(404, json={"message": "Branch not found"})
            return httpx.Response(200, json={"name": name, "protected": name == "trunk"})
        if path.startswith("/repos/o/r/git/ref/heads/") and method == "GET":
            name = path.removeprefix("/repos/o/r/git/ref/heads/")
            return httpx.Response(200 if name in self.branches else 404, json={})
        if path == "/repos/o/r/pulls" and method == "POST":
            sent = json.loads(request.content)
            if sent["head"] in self.pull_refused:
                return httpx.Response(
                    403,
                    json={
                        "message": (
                            "GitHub Actions is not permitted to create or approve pull requests."
                        )
                    },
                )
            self.pulls.append(sent)
            return httpx.Response(
                201, json={"number": 12, "html_url": "https://github.com/o/r/pull/12"}
            )
        if path.startswith("/repos/o/r/pulls/") and method == "PATCH":
            self.patched[int(path.rsplit("/", 1)[-1])] = json.loads(request.content)
            return httpx.Response(200, json={})
        return httpx.Response(500, json={"message": f"unexpected {method} {path}"})

    @staticmethod
    def _c(i: int) -> dict[str, object]:
        return {
            "id": i,
            "user": {"login": f"u{i}", "type": "User"},
            "author_association": "MEMBER",
            "body": f"c{i}",
            "created_at": "2026-01-01T09:00:00Z",
            "updated_at": "2026-01-01T09:00:00Z",
        }


def client(server: FakeGitHubServer) -> GitHubRest:
    return GitHubRest("o/r", "tok", transport=httpx.MockTransport(server.handle))


def test_reads_issue_and_all_comment_pages() -> None:
    server = FakeGitHubServer()
    gh = client(server)
    assert gh.get_issue(7).body == ""
    assert [c.body for c in gh.list_comments(7)] == ["c1", "c2"]


def test_label_time_is_the_latest_application_of_that_label() -> None:
    assert client(FakeGitHubServer()).label_applied_at(7, "ai-spec") == datetime(
        2026, 1, 2, 10, tzinfo=UTC
    )


def test_label_swap_and_comment_change_server_state() -> None:
    server = FakeGitHubServer()
    gh = client(server)
    gh.ensure_labels({"ai-spec": "5319e7", "spec-ready": "0e8a16"})
    gh.remove_label(7, "ai-spec")
    gh.remove_label(7, "ai-spec")  # already gone: no error
    gh.add_labels(7, ["spec-ready"])
    gh.post_comment(7, "hello")
    assert server.repo_labels == {"ai-spec", "spec-ready"}
    assert server.labels_on_issue == {"spec-ready"}
    assert server.comments == ["hello"]


def viewer_client(response: httpx.Response) -> GitHubRest:
    def handle(request: httpx.Request) -> httpx.Response:
        assert "viewer" in json.loads(request.content)["query"]
        return response

    return GitHubRest("o/r", "tok", transport=httpx.MockTransport(handle))


def test_own_login_reads_the_viewer_and_names_a_bot_like_its_comments() -> None:
    bot = {"data": {"viewer": {"login": "specster-endika", "__typename": "Bot"}}}
    user = {"data": {"viewer": {"login": "endika", "__typename": "User"}}}
    spelled = {"data": {"viewer": {"login": "specster-endika[bot]", "__typename": "Bot"}}}
    assert viewer_client(httpx.Response(200, json=bot)).own_login() == "specster-endika[bot]"
    assert viewer_client(httpx.Response(200, json=spelled)).own_login() == "specster-endika[bot]"
    assert viewer_client(httpx.Response(200, json=user)).own_login() == "endika"


def test_own_login_asks_graphql_for_the_viewer_login_and_type() -> None:
    sent: list[object] = []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"data": {"viewer": {"login": "a"}}})

    GitHubRest("o/r", "tok", transport=httpx.MockTransport(handle)).own_login()
    assert sent == [{"query": "query { viewer { login __typename } }"}]


def test_own_login_is_none_when_the_token_cannot_say() -> None:
    denied = {"errors": [{"message": "Resource not accessible by integration"}]}
    assert viewer_client(httpx.Response(200, json=denied)).own_login() is None
    assert viewer_client(httpx.Response(403, json={})).own_login() is None
    assert viewer_client(httpx.Response(200, text="not json")).own_login() is None


def test_user_id_reads_the_account_and_is_none_when_github_cannot_say() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/users/specster-endika[bot]":
            return httpx.Response(200, json={"login": "specster-endika[bot]", "id": 333103899})
        return httpx.Response(404, json={"message": "Not Found"})

    gh = GitHubRest("o/r", "tok", transport=httpx.MockTransport(handle))
    assert gh.user_id("specster-endika[bot]") == 333103899
    assert gh.user_id("nobody") is None


def test_default_branch_and_branch_existence() -> None:
    gh = client(FakeGitHubServer())
    assert gh.default_branch() == "trunk"
    assert gh.branch_exists("specster/issue-3") and not gh.branch_exists("specster/issue-7")


def test_branch_protection_is_read_and_a_missing_branch_is_not_protected() -> None:
    gh = client(FakeGitHubServer())
    assert gh.branch_protected("trunk") and not gh.branch_protected("specster/issue-3")
    assert not gh.branch_protected("specster/issue-7")
    with pytest.raises(httpx.HTTPStatusError):
        gh.branch_protected("secret")


def test_a_branch_response_without_the_protected_flag_is_an_error() -> None:
    with pytest.raises(GitHubError, match="no `protected` flag"):
        client(FakeGitHubServer()).branch_protected("bare")


def test_rulesets_that_require_pull_requests_or_restrict_updates_block_pushes() -> None:
    gh = client(FakeGitHubServer())
    assert gh.branch_ruleset_blocks_pushes("ruled/pr")
    assert gh.branch_ruleset_blocks_pushes("ruled/update")


def test_other_rules_and_a_branch_without_rules_do_not_block_pushes() -> None:
    gh = client(FakeGitHubServer())
    assert not gh.branch_ruleset_blocks_pushes("ruled/other")
    assert not gh.branch_ruleset_blocks_pushes("feature/free")


def test_a_blocking_rule_on_a_later_page_is_found() -> None:
    assert client(FakeGitHubServer()).branch_ruleset_blocks_pushes("ruled/late")


def test_rules_that_never_stop_paging_are_an_error_not_a_pass() -> None:
    with pytest.raises(GitHubError) as e:
        client(FakeGitHubServer()).branch_ruleset_blocks_pushes("ruled/endless")
    assert str(e.value) == "rules of ruled/endless: more than 10 pages"


def test_unreadable_or_malformed_rules_are_errors() -> None:
    gh = client(FakeGitHubServer())
    with pytest.raises(httpx.HTTPStatusError):
        gh.branch_ruleset_blocks_pushes("secret")
    with pytest.raises(GitHubError) as e:
        gh.branch_ruleset_blocks_pushes("ruled/odd")
    assert str(e.value) == "rules of ruled/odd: unexpected response"


def test_create_pull_returns_its_url_and_explains_a_refusal() -> None:
    server = FakeGitHubServer()
    gh = client(server)
    pr = gh.create_pull("CSV", "Closes #7", "specster/issue-7", "trunk")
    assert pr == PullRequest(12, "https://github.com/o/r/pull/12")
    assert server.pulls == [
        {
            "title": "CSV",
            "body": "Closes #7",
            "head": "specster/issue-7",
            "base": "trunk",
            "maintainer_can_modify": False,
        }
    ]
    server.pull_refused.add("specster/issue-8")
    with pytest.raises(GitHubError) as e:
        gh.create_pull("CSV", "b", "specster/issue-8", "trunk")
    assert str(e.value) == (
        "create pull request: HTTP 403: "
        "GitHub Actions is not permitted to create or approve pull requests."
    )
    assert e.value.status == 403


def test_a_renamed_repo_redirect_is_followed() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/o/r":
            return httpx.Response(
                301, headers={"Location": "https://api.github.com/repositories/1"}
            )
        if request.url.path == "/repositories/1":
            return httpx.Response(200, json={"default_branch": "trunk"})
        return httpx.Response(404, json={})

    gh = GitHubRest("o/r", "tok", transport=httpx.MockTransport(handle))
    assert gh.default_branch() == "trunk"


def test_a_created_pull_without_its_url_is_an_error() -> None:
    gh = GitHubRest(
        "o/r", "tok", transport=httpx.MockTransport(lambda _: httpx.Response(201, json={}))
    )
    with pytest.raises(GitHubError, match="HTTP 201 without a number and url"):
        gh.create_pull("t", "b", "h", "main")


def test_update_pull_patches_only_its_body() -> None:
    server = FakeGitHubServer()
    client(server).update_pull(5, "new body")
    assert server.patched == {5: {"body": "new body"}}


def test_a_refused_pull_update_raises() -> None:
    gh = GitHubRest(
        "o/r",
        "tok",
        transport=httpx.MockTransport(lambda _: httpx.Response(502, json={"message": "Bad"})),
    )
    with pytest.raises(GitHubError) as e:
        gh.update_pull(5, "b")
    assert str(e.value) == "update pull request: HTTP 502: Bad"
    assert e.value.status == 502


def test_a_pull_update_that_never_reaches_github_raises() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection reset", request=request)

    gh = GitHubRest("o/r", "tok", transport=httpx.MockTransport(handle))
    with pytest.raises(GitHubError) as e:
        gh.update_pull(5, "b")
    assert str(e.value) == "update pull request: ConnectError: connection reset"


def _pull_json() -> dict[str, object]:
    return {
        "number": 9,
        "state": "open",
        "draft": False,
        "title": "T",
        "body": None,
        "user": {"login": "ana"},
        "author_association": "MEMBER",
        "head": {"sha": "h1", "ref": "feat", "repo": {"full_name": "o/r"}},
        "base": {"sha": "b1", "ref": "main", "repo": {"full_name": "o/r"}},
    }


def test_get_pull_reads_both_sides_and_survives_a_deleted_fork() -> None:
    pull = _pull_json()
    pull["head"] = {"sha": "h1", "ref": "feat", "repo": None}
    pull["user"] = None

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/repos/o/r/pulls/9"
        return httpx.Response(200, json=pull)

    info = GitHubRest("o/r", "tok", transport=httpx.MockTransport(handle)).get_pull(9)
    assert (info.head_sha, info.head_repo, info.base_repo, info.base_ref) == (
        "h1",
        "",
        "o/r",
        "main",
    )
    assert (info.author, info.body, info.draft, info.state) == ("ghost", "", False, "open")


def _file(i: int, patch: str | None = "+x") -> dict[str, object]:
    return {
        "filename": f"f{i}.py",
        "status": "modified",
        "additions": 1,
        "deletions": 0,
        "patch": patch,
    }


def _files_client(pages: list[list[dict[str, object]]]) -> GitHubRest:
    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/repos/o/r/pulls/9/files"
        page = int(request.url.params.get("page", "1"))
        headers = {}
        if page < len(pages):
            headers["Link"] = (
                f'<https://api.github.com/repos/o/r/pulls/9/files?page={page + 1}>; rel="next"'
            )
        return httpx.Response(200, json=pages[page - 1], headers=headers)

    return GitHubRest("o/r", "tok", transport=httpx.MockTransport(handle))


def test_pull_files_follows_pages_and_keeps_binary_files_without_a_patch() -> None:
    result = _files_client([[_file(1)], [_file(2, None)]]).pull_files(9)
    assert [(f.path, f.patch) for f in result.files] == [("f1.py", "+x"), ("f2.py", "")]
    assert result.truncated is False


def test_pull_files_stops_at_the_file_cap_and_says_so() -> None:
    pages = [[_file(i) for i in range(100)] for _ in range(4)]
    result = _files_client(pages).pull_files(9)
    assert len(result.files) == github.MAX_PULL_FILES
    assert result.truncated is True


def test_pull_files_exactly_at_the_file_cap_is_not_truncated() -> None:
    pages = [[_file(i) for i in range(100)] for _ in range(3)]
    result = _files_client(pages).pull_files(9)
    assert len(result.files) == github.MAX_PULL_FILES
    assert result.truncated is False


def test_pull_files_stops_before_the_file_that_overflows_the_patch_budget() -> None:
    big = "+" * (github.MAX_PULL_PATCH_CHARS // 2 + 1)
    result = _files_client([[_file(1, big), _file(2, big), _file(3)]]).pull_files(9)
    assert [f.path for f in result.files] == ["f1.py"]
    assert result.truncated is True


def _thread(i: int, resolved: bool = False, total: int = 1) -> dict[str, object]:
    return {
        "isResolved": resolved,
        "comments": {
            "totalCount": total,
            "nodes": [
                {
                    "databaseId": i,
                    "author": None if i == 2 else {"login": "rev"},
                    "authorAssociation": "MEMBER",
                    "body": f"b{i}",
                    "path": "a.py",
                    "line": None,
                    "originalLine": 4,
                    "diffHunk": "@@",
                    "createdAt": "2026-01-01T09:00:00Z",
                    "lastEditedAt": "2026-01-02T09:00:00Z" if i == 1 else None,
                }
            ],
        },
    }


def _threads_client(
    pages: list[list[dict[str, object]]], seen: list[object] | None = None
) -> GitHubRest:
    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        variables = body["variables"]
        if seen is not None:
            seen.append(body)
        index = 0 if variables["c"] is None else int(variables["c"])
        more = index + 1 < len(pages)
        page = {
            "pageInfo": {"hasNextPage": more, "endCursor": str(index + 1)},
            "nodes": pages[index],
        }
        return httpx.Response(
            200, json={"data": {"repository": {"pullRequest": {"reviewThreads": page}}}}
        )

    return GitHubRest("o/r", "tok", transport=httpx.MockTransport(handle))


THREADS_QUERY = (
    "query($o:String!,$r:String!,$n:Int!,$c:String)"
    "{repository(owner:$o,name:$r){pullRequest(number:$n){"
    "reviewThreads(first:100,after:$c)"
    "{pageInfo{hasNextPage endCursor} nodes{isResolved "
    "comments(first:100)"
    "{totalCount nodes{databaseId author{__typename login} authorAssociation body path "
    "line originalLine diffHunk createdAt lastEditedAt}}}}}}}"
)

REVIEWS_QUERY = (
    "query($o:String!,$r:String!,$n:Int!,$c:String)"
    "{repository(owner:$o,name:$r){pullRequest(number:$n){"
    "reviews(first:100,after:$c)"
    "{pageInfo{hasNextPage endCursor} nodes{databaseId author{__typename login} "
    "authorAssociation state body submittedAt lastEditedAt}}}}}"
)


def test_review_threads_follow_the_cursor_and_map_every_field() -> None:
    seen: list[object] = []
    threads = _threads_client([[_thread(1)], [_thread(2, resolved=True)]], seen).review_threads(9)
    assert seen == [
        {
            "query": THREADS_QUERY,
            "variables": {"o": "o", "r": "r", "n": 9, "c": cursor},
        }
        for cursor in (None, "1")
    ]
    assert [t.is_resolved for t in threads] == [False, True]
    assert threads[0].comments == (
        ReviewComment(
            id=1,
            author="rev",
            association="MEMBER",
            body="b1",
            path="a.py",
            line=None,
            original_line=4,
            diff_hunk="@@",
            created_at=datetime(2026, 1, 1, 9, tzinfo=UTC),
            edited_at=datetime(2026, 1, 2, 9, tzinfo=UTC),
        ),
    )
    assert threads[1].comments[0].author == "ghost"
    assert threads[1].comments[0].edited_at is None


def test_a_review_comment_keeps_its_line_and_defaults_what_github_omits() -> None:
    thread = _thread(3)
    bare = {
        "databaseId": 8,
        "author": {"login": "rev"},
        "body": None,
        "path": None,
        "line": 12,
        "diffHunk": None,
        "createdAt": "2026-01-01T09:00:00Z",
    }
    thread["comments"]["nodes"] = [bare]  # type: ignore[index]
    (comment,) = _threads_client([[thread]]).review_threads(9)[0].comments
    assert comment == ReviewComment(
        id=8,
        author="rev",
        association="NONE",
        body="",
        path="",
        line=12,
        original_line=None,
        diff_hunk="",
        created_at=datetime(2026, 1, 1, 9, tzinfo=UTC),
        edited_at=None,
    )


def test_review_threads_accept_a_thread_with_exactly_the_comment_bound() -> None:
    full = _thread(1, total=github.COMMENTS_PER_THREAD)
    assert len(_threads_client([[full]]).review_threads(9)) == 1


def test_review_threads_refuse_to_drop_threads_past_the_page_bound() -> None:
    endless = [[_thread(1)]] * (github.MAX_THREAD_PAGES + 1)
    with pytest.raises(GitHubError) as e:
        _threads_client(endless).review_threads(9)
    assert str(e.value) == "review threads: more than 1000 threads"


def test_review_threads_refuse_to_drop_comments_past_the_per_thread_bound() -> None:
    too_many = _thread(1, total=github.COMMENTS_PER_THREAD + 1)
    with pytest.raises(GitHubError) as e:
        _threads_client([[too_many]]).review_threads(9)
    assert str(e.value) == "review threads: a thread has more than 100 comments"


def _graphql_client(payload: dict[str, Any]) -> GitHubRest:
    return GitHubRest(
        "o/r", "tok", transport=httpx.MockTransport(lambda _: httpx.Response(200, json=payload))
    )


@pytest.mark.parametrize(
    ("method", "what"), [("review_threads", "review threads"), ("reviews", "reviews")]
)
@pytest.mark.parametrize(
    ("errors", "message"),
    [
        ([{"message": "Could not resolve"}, {"message": "later"}], "Could not resolve"),
        ([{}], ""),
    ],
)
def test_graphql_errors_are_surfaced_with_their_first_message(
    method: str, what: str, errors: list[dict[str, str]], message: str
) -> None:
    gh = _graphql_client({"errors": errors})
    with pytest.raises(GitHubError) as e:
        getattr(gh, method)(9)
    assert str(e.value) == f"{what}: {message}"
    assert e.value.status is None


@pytest.mark.parametrize(
    ("method", "what"), [("review_threads", "review threads"), ("reviews", "reviews")]
)
@pytest.mark.parametrize(
    "payload",
    [
        {"data": {"repository": {"pullRequest": None}}},
        {"data": {"repository": None}},
        {"data": None},
        {},
    ],
)
def test_an_unknown_pull_request_raises_a_not_found_github_error(
    method: str, what: str, payload: dict[str, Any]
) -> None:
    with pytest.raises(GitHubError) as e:
        getattr(_graphql_client(payload), method)(9)
    assert str(e.value) == f"{what}: no pull request #9"
    assert e.value.status == 404


def _reviews_client(pages: list[list[dict[str, Any]]], seen: list[object]) -> GitHubRest:
    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/graphql"
        body = json.loads(request.content)
        seen.append(body)
        index = len(seen) - 1
        more = index + 1 < len(pages)
        page = {
            "pageInfo": {"hasNextPage": more, "endCursor": str(index + 1)},
            "nodes": pages[index],
        }
        return httpx.Response(
            200, json={"data": {"repository": {"pullRequest": {"reviews": page}}}}
        )

    return GitHubRest(
        "o/r",
        "tok",
        graphql_url="https://api.github.com/graphql",
        transport=httpx.MockTransport(handle),
    )


def test_reviews_follow_the_cursor_and_say_when_their_text_was_edited() -> None:
    review = {
        "databaseId": 5,
        "author": {"login": "rev"},
        "authorAssociation": "OWNER",
        "state": "CHANGES_REQUESTED",
        "body": None,
        "submittedAt": "2026-01-01T09:00:00Z",
        "lastEditedAt": "2026-01-02T09:00:00Z",
    }
    pending = {**review, "databaseId": 6, "author": None, "state": "PENDING", "submittedAt": None}
    seen: list[object] = []
    bare = {"databaseId": 7, "author": {"login": "rev"}, "state": "APPROVED", "body": "ok"}
    reviews = _reviews_client([[review], [{**pending, "lastEditedAt": None}, bare]], seen).reviews(
        9
    )
    assert seen == [
        {
            "query": REVIEWS_QUERY,
            "variables": {"o": "o", "r": "r", "n": 9, "c": cursor},
        }
        for cursor in (None, "1")
    ]
    assert [(r.id, r.author, r.association, r.state, r.body) for r in reviews] == [
        (5, "rev", "OWNER", "CHANGES_REQUESTED", ""),
        (6, "ghost", "OWNER", "PENDING", ""),
        (7, "rev", "NONE", "APPROVED", "ok"),
    ]
    assert reviews[0].submitted_at == datetime(2026, 1, 1, 9, tzinfo=UTC)
    assert reviews[0].edited_at == datetime(2026, 1, 2, 9, tzinfo=UTC)
    assert reviews[1].submitted_at is None and reviews[1].edited_at is None


def test_reviews_refuse_to_drop_reviews_past_the_page_bound() -> None:
    endless: list[list[dict[str, Any]]] = [[]] * (github.MAX_THREAD_PAGES + 1)
    with pytest.raises(GitHubError) as e:
        _reviews_client(endless, []).reviews(9)
    assert str(e.value) == "reviews: more than 1000 reviews"


def test_a_reply_posts_to_the_comment_and_a_refusal_raises() -> None:
    sent: list[tuple[str, object]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append((request.url.path, json.loads(request.content)))
        if request.url.path.endswith("/99/replies"):
            return httpx.Response(404, json={"message": "Not Found"})
        return httpx.Response(201, json={})

    gh = GitHubRest("o/r", "tok", transport=httpx.MockTransport(handle))
    gh.reply_to_review_comment(9, 5, "done")
    assert sent == [("/repos/o/r/pulls/9/comments/5/replies", {"body": "done"})]
    with pytest.raises(GitHubError) as raised:
        gh.reply_to_review_comment(9, 99, "x")
    assert str(raised.value) == "reply to review comment: HTTP 404: Not Found"
    assert raised.value.status == 404


def test_a_reply_that_never_reaches_github_raises() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection reset", request=request)

    gh = GitHubRest("o/r", "tok", transport=httpx.MockTransport(handle))
    with pytest.raises(GitHubError) as raised:
        gh.reply_to_review_comment(9, 5, "x")
    assert str(raised.value) == "reply to review comment: ConnectError: connection reset"


def test_a_pull_label_time_comes_from_the_same_issue_events() -> None:
    assert client(FakeGitHubServer()).label_applied_at(7, "ai-spec") is not None


def test_a_graphql_bot_login_is_spelled_as_rest_spells_it() -> None:
    thread = _thread(1)
    nodes: Any = thread["comments"]
    app = {"__typename": "Bot", "login": "specster-endika"}
    person = {"__typename": "User", "login": "specster-endika"}
    spelled = {"__typename": "Bot", "login": "specster-endika[bot]"}
    nodes["nodes"] = [nodes["nodes"][0] | {"author": a} for a in (app, person, spelled)]
    nodes["totalCount"] = 3
    comments = _threads_client([[thread]]).review_threads(9)[0].comments
    assert [c.author for c in comments] == [
        "specster-endika[bot]",
        "specster-endika",
        "specster-endika[bot]",
    ]
    review = {
        "databaseId": 5,
        "author": app,
        "authorAssociation": "NONE",
        "state": "COMMENTED",
        "body": "b",
        "submittedAt": None,
        "lastEditedAt": None,
    }
    assert _reviews_client([[review]], []).reviews(9)[0].author == "specster-endika[bot]"


def recording_client(
    respond: httpx.Response | Callable[[httpx.Request], httpx.Response], **kwargs: Any
) -> tuple[GitHubRest, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return respond(request) if callable(respond) else respond

    gh = GitHubRest("o/r", "tok", transport=httpx.MockTransport(handle), **kwargs)
    return gh, seen


def test_requests_go_to_the_github_api_with_the_token_and_a_thirty_second_timeout() -> None:
    gh, seen = recording_client(
        httpx.Response(
            200,
            json={
                "default_branch": "trunk",
                "data": {"viewer": {"login": "a", "__typename": "User"}},
            },
        )
    )
    gh.default_branch()
    gh.own_login()
    assert [str(r.url) for r in seen] == [
        "https://api.github.com/repos/o/r",
        "https://api.github.com/graphql",
    ]
    assert seen[0].headers["Authorization"] == "Bearer tok"
    assert seen[0].headers["Accept"] == "application/vnd.github+json"
    assert seen[0].headers["X-GitHub-Api-Version"] == "2022-11-28"
    assert seen[0].extensions["timeout"] == {"connect": 30, "read": 30, "write": 30, "pool": 30}


def test_an_issue_is_read_field_by_field_and_defaults_what_github_omits() -> None:
    full = {
        "number": 7,
        "title": "T",
        "body": "text",
        "user": {"login": "ana"},
        "author_association": "OWNER",
        "labels": [{"name": "a"}, {"name": "b"}],
    }
    bare = {"number": 8, "title": "U", "user": {"login": "bo"}}
    assert recording_client(httpx.Response(200, json=full))[0].get_issue(7) == Issue(
        7, "T", "text", "ana", "OWNER", ("a", "b")
    )
    assert recording_client(httpx.Response(200, json=bare))[0].get_issue(8) == Issue(
        8, "U", "", "bo", "NONE", ()
    )


def test_comments_are_read_field_by_field_and_default_what_github_omits() -> None:
    full = {
        "id": 5,
        "user": {"login": "bot-x", "type": "Bot"},
        "author_association": "OWNER",
        "body": "hi",
        "created_at": "2026-01-01T09:00:00Z",
        "updated_at": "2026-01-02T09:00:00Z",
    }
    bare = {
        "id": 6,
        "user": {"login": "u"},
        "body": None,
        "created_at": "2026-01-03T09:00:00Z",
        "updated_at": "2026-01-03T09:00:00Z",
    }
    gh, _ = recording_client(httpx.Response(200, json=[full, bare]))
    assert gh.list_comments(7) == [
        Comment(
            5,
            "bot-x",
            "Bot",
            "OWNER",
            "hi",
            datetime(2026, 1, 1, 9, tzinfo=UTC),
            datetime(2026, 1, 2, 9, tzinfo=UTC),
        ),
        Comment(
            6,
            "u",
            "User",
            "NONE",
            "",
            datetime(2026, 1, 3, 9, tzinfo=UTC),
            datetime(2026, 1, 3, 9, tzinfo=UTC),
        ),
    ]


def test_label_time_ignores_events_without_that_label_and_is_none_without_any() -> None:
    events = [
        {"event": "labeled", "created_at": "2026-01-01T10:00:00Z"},
        {"event": "unlabeled", "label": {"name": "ai-spec"}, "created_at": "2026-01-02T10:00:00Z"},
        {"event": "labeled", "label": {"name": "bug"}, "created_at": "2026-01-03T10:00:00Z"},
    ]
    gh, _ = recording_client(httpx.Response(200, json=events))
    assert gh.label_applied_at(7, "ai-spec") is None


def test_the_body_edit_time_is_asked_of_graphql_for_the_issue() -> None:
    edited = {"data": {"repository": {"issue": {"lastEditedAt": "2026-01-02T09:00:00Z"}}}}
    never = {"data": {"repository": {"issue": {"lastEditedAt": None}}}}
    gh, seen = recording_client(httpx.Response(200, json=edited), graphql_url="https://g.test/q")
    assert gh.body_edited_at(7) == datetime(2026, 1, 2, 9, tzinfo=UTC)
    assert recording_client(httpx.Response(200, json=never))[0].body_edited_at(7) is None
    assert str(seen[0].url) == "https://g.test/q"
    assert seen[0].method == "POST"
    assert json.loads(seen[0].content) == {
        "query": (
            "query($o:String!,$r:String!,$n:Int!)"
            "{repository(owner:$o,name:$r){issue(number:$n){lastEditedAt}}}"
        ),
        "variables": {"o": "o", "r": "r", "n": 7},
    }


def test_the_repo_is_split_into_owner_and_name_at_the_first_slash_only() -> None:
    gh = GitHubRest("a/b/c", "tok", transport=httpx.MockTransport(lambda _: httpx.Response(500)))
    assert gh._owner_and_name() == ("a", "b/c")


def test_label_names_and_logins_are_encoded_as_one_path_segment() -> None:
    gh, seen = recording_client(
        lambda r: httpx.Response(201 if r.method == "POST" else 404, json={})
    )
    gh.ensure_labels({"needs triage/x": "ff0000"})
    gh.remove_label(7, "a/b c")
    gh.user_id("specster[bot]")
    assert [(r.method, r.url.raw_path) for r in seen] == [
        ("GET", b"/repos/o/r/labels/needs%20triage%2Fx"),
        ("POST", b"/repos/o/r/labels"),
        ("DELETE", b"/repos/o/r/issues/7/labels/a%2Fb%20c"),
        ("GET", b"/users/specster%5Bbot%5D"),
    ]
    assert json.loads(seen[1].content) == {"name": "needs triage/x", "color": "ff0000"}


def test_an_unexpected_branch_status_is_an_error_naming_it() -> None:
    gh, _ = recording_client(httpx.Response(204))
    with pytest.raises(GitHubError) as e:
        gh.branch_exists("feat")
    assert str(e.value) == "check branch feat: HTTP 204"


def test_get_pull_reads_every_field_and_a_draft() -> None:
    pull = _pull_json() | {"draft": True, "body": "text"}
    pull["head"] = {"sha": "h1", "ref": "feat", "repo": {"full_name": "fork/r"}}
    assert recording_client(httpx.Response(200, json=pull))[0].get_pull(9) == PullInfo(
        number=9,
        state="open",
        draft=True,
        title="T",
        body="text",
        author="ana",
        author_association="MEMBER",
        head_sha="h1",
        head_ref="feat",
        head_repo="fork/r",
        base_sha="b1",
        base_ref="main",
        base_repo="o/r",
    )


def test_get_pull_defaults_what_github_omits() -> None:
    pull = {
        "number": 9,
        "state": "closed",
        "title": "T",
        "head": {"sha": "h1", "ref": "feat"},
        "base": {"sha": "b1", "ref": "main", "repo": None},
    }
    info = recording_client(httpx.Response(200, json=pull))[0].get_pull(9)
    assert (info.author, info.author_association, info.body, info.draft) == (
        "ghost",
        "NONE",
        "",
        False,
    )
    assert (info.head_repo, info.base_repo) == ("", "")


def test_pull_files_keep_every_field_of_each_file() -> None:
    changed = {"filename": "x.py", "status": "added", "additions": 3, "deletions": 2, "patch": "+"}
    assert _files_client([[changed]]).pull_files(9).files == (PullFile("x.py", "added", 3, 2, "+"),)


def test_pull_files_fill_the_patch_budget_exactly_without_truncating() -> None:
    half = "+" * (github.MAX_PULL_PATCH_CHARS // 2)
    result = _files_client([[_file(1, half), _file(2, half)]]).pull_files(9)
    assert len(result.files) == 2
    assert result.truncated is False


def test_pull_files_count_every_patch_against_the_budget() -> None:
    budget = github.MAX_PULL_PATCH_CHARS
    sizes = (budget // 2, budget // 4, budget // 2)
    result = _files_client([[_file(i, "+" * n) for i, n in enumerate(sizes)]]).pull_files(9)
    assert len(result.files) == 2
    assert result.truncated is True


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (httpx.Response(422, json={"message": "Invalid"}), "Invalid"),
        (httpx.Response(422, json={}), ""),
        (httpx.Response(422, json={"message": "Invalid", "errors": []}), "Invalid"),
        (httpx.Response(422, json={"message": "Invalid", "errors": [{}]}), "Invalid"),
        (httpx.Response(422, json={"message": "Invalid", "errors": ["odd"]}), "Invalid"),
        (
            httpx.Response(
                422,
                json={"message": "Invalid", "errors": [{"message": "one"}, {"message": "two"}]},
            ),
            "Invalid (one)",
        ),
        (httpx.Response(422, json={"errors": [{"message": "one"}]}), " (one)"),
        (httpx.Response(502, text="<html>gateway</html>"), "<html>gateway</html>"),
        (httpx.Response(502, json=["not", "a", "dict"]), '["not","a","dict"]'),
        (httpx.Response(502, text="x" * 600), "x" * 500),
    ],
)
def test_a_refusal_carries_the_message_github_gave(response: httpx.Response, message: str) -> None:
    gh, _ = recording_client(response)
    with pytest.raises(GitHubError) as e:
        gh.update_pull(5, "b")
    assert str(e.value) == f"update pull request: HTTP {response.status_code}: {message}"
