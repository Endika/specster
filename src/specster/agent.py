import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from specster.approved import safe_path
from specster.ledger import Meter
from specster.llm.base import ChatModel, ChatSession, ToolResult, ToolSpec, Turn, Usage
from specster.plan import PlanError, normalize_plan
from specster.schemas import (
    SUBMIT_EVIDENCE,
    SUBMIT_FIX,
    SUBMIT_QUESTIONS,
    SUBMIT_SPEC,
    EvidencePage,
    EvidencePlan,
    EvidenceRequest,
    FixPlan,
    NotApplied,
    PlanTask,
    QuestionsResult,
    SpecResult,
    json_schema,
)
from specster.skills import SkillBook
from specster.telemetry import span
from specster.workspace import ToolError, Workspace, is_config_path, is_workflow_path

NUDGE = "Call submit_questions or submit_spec now."
EVIDENCE_NUDGE = "Call submit_evidence now."
FIX_NUDGE = "Call submit_fix now."
LAST = "Last turn: submit now."


TIME_UP = "the build reached its time limit (build.max_minutes)"
# How run_loop says the model itself never gave a usable submission, as opposed to a provider error.
NO_SUBMISSION = (
    "model stopped without submitting",
    "invalid submission twice",
    "no submission after",
)
# The spec comment shows each body twice and must stay under GitHub's 65,536 characters.
EVIDENCE_BODY_MAX_CHARS = 2_000


class TimeUp(Exception):
    """The build's wall-clock limit passed: the model stops before another paid turn."""


class _DeadlineSession:
    def __init__(self, session: ChatSession, time_left: Callable[[], float]) -> None:
        self._session = session
        self._time_left = time_left

    def send(self, results: Sequence[ToolResult] = (), user_text: str | None = None) -> Turn:
        if self._time_left() <= 0:
            raise TimeUp(TIME_UP)
        return self._session.send(results, user_text)


class Deadline:
    """A model whose sessions stop before any turn that starts after the time limit."""

    def __init__(self, model: ChatModel, time_left: Callable[[], float]) -> None:
        self.provider = model.provider
        self.model = model.model
        self._inner = model
        self._time_left = time_left

    def start(self, system: str, context: str, user: str, tools: Sequence[ToolSpec]) -> ChatSession:
        return _DeadlineSession(self._inner.start(system, context, user, tools), self._time_left)


class BudgetSpent(Exception):
    """The build or issue budget is spent: the model stops before another paid turn."""


class _MeteredSession:
    def __init__(self, session: ChatSession, meter: Meter, spent: Callable[[], str | None]) -> None:
        self._session = session
        self._meter = meter
        self._spent = spent

    def send(self, results: Sequence[ToolResult] = (), user_text: str | None = None) -> Turn:
        if (why := self._spent()) is not None:
            raise BudgetSpent(why)
        turn = self._session.send(results, user_text)
        self._meter.turn(turn.usage)
        return turn


class Metered:
    """A model whose sessions count each turn's spend and stop before any turn once it is spent."""

    def __init__(self, model: ChatModel, meter: Meter, spent: Callable[[], str | None]) -> None:
        self.provider = model.provider
        self.model = model.model
        self._inner = model
        self._meter = meter
        self._spent = spent

    def start(self, system: str, context: str, user: str, tools: Sequence[ToolSpec]) -> ChatSession:
        session = self._inner.start(system, context, user, tools)
        return _MeteredSession(session, self._meter, self._spent)


class AgentError(Exception):
    def __init__(self, message: str, usage: Usage | None = None, turns: int = 0) -> None:
        super().__init__(message)
        self.usage = usage or Usage()
        self.turns = turns


type Handler = Callable[[dict[str, Any]], str]
type Submit[T] = Callable[[dict[str, Any]], T]
type _Accepted = tuple[QuestionsResult | SpecResult, list[PlanTask], list[str]]


class SubmissionError(Exception):
    pass


class NotYet(Exception):
    pass


@dataclass(frozen=True)
class LoopResult[T]:
    value: T
    usage: Usage
    turns: int


@dataclass(frozen=True)
class AgentOutcome:
    result: QuestionsResult | SpecResult
    tasks: list[PlanTask]
    plan_fixes: list[str]
    usage: Usage
    turns: int


def _obj(props: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": props,
        "required": required,
        "additionalProperties": False,
    }


def read_tool_specs() -> list[ToolSpec]:
    return [
        ToolSpec(
            "list_dir",
            "List a repository directory.",
            _obj({"path": {"type": "string", "description": "Repo-relative, default '.'"}}, []),
        ),
        ToolSpec(
            "read_file",
            "Read numbered lines of a repository file (max 400 per call).",
            _obj(
                {
                    "path": {"type": "string"},
                    "start": {"type": "integer"},
                    "end": {"type": "integer"},
                },
                ["path"],
            ),
        ),
        ToolSpec(
            "grep",
            "Search repository files with a Python regex.",
            _obj(
                {
                    "pattern": {"type": "string"},
                    "path_glob": {"type": "string", "description": "gitignore-style glob"},
                },
                ["pattern"],
            ),
        ),
    ]


def read_handlers(ws: Workspace) -> dict[str, Handler]:
    return {
        "list_dir": lambda a: ws.list_dir(str(a.get("path", "."))),
        "read_file": lambda a: ws.read_file(
            str(a["path"]),
            int(a.get("start") or 1),
            int(a["end"]) if a.get("end") is not None else None,
        ),
        "grep": lambda a: ws.grep(str(a["pattern"]), str(a.get("path_glob", "**/*"))),
    }


def skill_spec() -> ToolSpec:
    return ToolSpec(
        "read_skill",
        "Read a project skill by name.",
        _obj({"name": {"type": "string"}}, ["name"]),
    )


def skill_handler(skills: SkillBook) -> Handler:
    return lambda a: skills.get(str(a["name"])).body


def tool_specs(has_on_demand_skills: bool) -> list[ToolSpec]:
    return [
        *read_tool_specs(),
        *([skill_spec()] if has_on_demand_skills else []),
        ToolSpec(
            SUBMIT_QUESTIONS,
            "Submit clarifying questions. Ends the run.",
            json_schema(QuestionsResult),
        ),
        ToolSpec(
            SUBMIT_SPEC,
            "Submit the technical spec and task plan. Ends the run.",
            json_schema(SpecResult),
        ),
    ]


_USAGE_ATTR = "specster_usage"


def attach_usage(e: BaseException, usage: Usage, turns: int) -> None:
    """Carry the spend so far on a fatal error, so the caller can still bill it."""
    setattr(e, _USAGE_ATTR, (usage, turns))


def attached_usage(e: BaseException) -> tuple[Usage, int] | None:
    found = getattr(e, _USAGE_ATTR, None)
    return found if isinstance(found, tuple) else None


def run_loop[T](
    model: ChatModel,
    system: str,
    context: str,
    user: str,
    tools: Sequence[ToolSpec],
    handlers: Mapping[str, Handler],
    submits: Mapping[str, Submit[T]],
    max_turns: int,
    nudge: str,
) -> LoopResult[T]:
    usage = Usage()
    try:
        session = model.start(system, context, user, tools)
    except Exception as e:
        raise AgentError(f"{type(e).__name__}: {e}") from e
    results: Sequence[ToolResult] = ()
    note: str | None = None
    text_only = bad = 0
    for turn_no in range(1, max_turns + 1):
        if turn_no == max_turns and note is None and turn_no > 1:
            note = LAST
        try:
            turn = session.send(results, note)
        except Exception as e:
            raise AgentError(f"{type(e).__name__}: {e}", usage, turn_no - 1) from e
        usage = usage + turn.usage
        note = None
        if not turn.tool_calls:
            text_only += 1
            if text_only >= 2:
                raise AgentError("model stopped without submitting", usage, turn_no)
            results, note = (), nudge
            continue
        text_only = 0
        out: list[ToolResult] = []
        try:
            for call in turn.tool_calls:
                if call.raw_arguments is not None:
                    out.append(ToolResult(call.id, "arguments were not valid JSON", True))
                    continue
                if call.name in submits:
                    try:
                        return LoopResult(submits[call.name](call.arguments), usage, turn_no)
                    except NotYet as e:
                        out.append(ToolResult(call.id, str(e), True))
                    except (ValidationError, PlanError, SubmissionError) as e:
                        bad += 1
                        if bad >= 2:
                            raise AgentError(
                                f"invalid submission twice: {e}", usage, turn_no
                            ) from e
                        message = f"Invalid submission: {e}. Fix it and submit again."
                        out.append(ToolResult(call.id, message, True))
                    continue
                handler = handlers.get(call.name)
                if handler is None:
                    out.append(ToolResult(call.id, f"unknown tool {call.name}", True))
                    continue
                with span(f"tool {call.name}") as current:
                    try:
                        result = ToolResult(call.id, handler(call.arguments))
                    except (ToolError, KeyError, ValueError, TypeError, OSError) as e:
                        result = ToolResult(call.id, str(e), True)
                    current.set_attribute("specster.tool.error", result.is_error)
                out.append(result)
        except AgentError:
            raise
        except BaseException as e:
            attach_usage(e, usage, turn_no)
            raise
        results = out
    raise AgentError(f"no submission after {max_turns} turns", usage, max_turns)


def check_evidence(
    evidence: Sequence[EvidenceRequest], pages: Sequence[EvidencePage], preview: bool
) -> None:
    """The rules a spec's evidence and a pull request's share, past what the schema checks."""
    if (evidence or pages) and not preview:
        raise SubmissionError(
            "evidence and pages need build.preview in the repository's config, which is "
            "not set; leave both empty"
        )
    names = [e.name for e in evidence] + [p.name for p in pages]
    if len(set(names)) != len(names):
        raise SubmissionError("names of evidence and pages must be unique")
    for e in evidence:
        size = len(json.dumps(e.body, sort_keys=True, separators=(",", ":")))
        if size > EVIDENCE_BODY_MAX_CHARS:
            raise SubmissionError(
                f"the body of evidence {e.name} is {size:,} characters as JSON; keep each "
                f"under {EVIDENCE_BODY_MAX_CHARS:,} with only the fields the change needs"
            )


def run_agent(
    model: ChatModel,
    system: str,
    context: str,
    thread_text: str,
    ws: Workspace,
    skills: SkillBook,
    max_turns: int,
    # QuestionsResult already caps questions at 5, so a higher default could never be reached.
    max_questions: int = 5,  # pragma: no mutate
    *,
    revision: bool = False,
    preview: bool = False,
) -> AgentOutcome:
    def questions(args: dict[str, Any]) -> _Accepted:
        result = QuestionsResult.model_validate(args)
        if len(result.questions) > max_questions:
            raise SubmissionError(
                f"{len(result.questions)} questions; ask at most {max_questions}, the ones "
                "that change the spec most"
            )
        return result, [], []

    def spec(args: dict[str, Any]) -> _Accepted:
        result = SpecResult.model_validate(args)
        if result.changes and not revision:
            raise SubmissionError("changes is only for revising a previous spec; leave it empty")
        check_evidence(result.evidence, result.pages, preview)
        tasks, fixes = normalize_plan(result.tasks)
        return result, tasks, fixes

    handlers = read_handlers(ws) | {"read_skill": skill_handler(skills)}
    submits: dict[str, Submit[_Accepted]] = {SUBMIT_QUESTIONS: questions, SUBMIT_SPEC: spec}
    tools = tool_specs(bool(skills.on_demand))
    out = run_loop(model, system, context, thread_text, tools, handlers, submits, max_turns, NUDGE)
    result, tasks, fixes = out.value
    return AgentOutcome(result, tasks, fixes, out.usage, out.turns)


def run_evidence_planner(
    model: ChatModel,
    system: str,
    context: str,
    user: str,
    ws: Workspace,
    max_turns: int,
) -> LoopResult[EvidencePlan]:
    """What to request and shoot at a pull request's base and head, read from its head."""

    def submit(args: dict[str, Any]) -> EvidencePlan:
        plan = EvidencePlan.model_validate(args)
        check_evidence(plan.evidence, plan.pages, preview=True)
        return plan

    tools = [
        *read_tool_specs(),
        ToolSpec(
            SUBMIT_EVIDENCE,
            "Submit the requests and pages to capture, or none, with why. Ends the run.",
            json_schema(EvidencePlan),
        ),
    ]
    return run_loop(
        model,
        system,
        context,
        user,
        tools,
        read_handlers(ws),
        {SUBMIT_EVIDENCE: submit},
        max_turns,
        EVIDENCE_NUDGE,
    )


@dataclass(frozen=True)
class FixOutcome:
    tasks: list[PlanTask]
    plan_fixes: list[str]
    not_applied: list[NotApplied]
    # Review item -> the ids of the tasks that apply it.
    addressed: dict[str, list[str]]


def check_fix(
    plan: FixPlan,
    keys: Sequence[str],
    *,
    allow_workflows: bool,
    allow_config: bool,
    config_path: str,
) -> FixOutcome:
    """A fix plan that accounts for every review item once and that the build may run."""
    known = set(keys)
    addressed: dict[str, list[str]] = {}
    for task in plan.tasks:
        for key in dict.fromkeys(task.addresses):
            addressed.setdefault(key, []).append(task.id)
    declined = [n.id for n in plan.not_applied]
    unknown = sorted((set(addressed) | set(declined)) - known)
    if unknown:
        raise SubmissionError(f"unknown review item ids: {', '.join(unknown)}")
    twice = sorted(
        {k for k in declined if declined.count(k) > 1} | (set(declined) & set(addressed))
    )
    if twice:
        raise SubmissionError(
            f"{', '.join(twice)} must be either in a task's addresses or once in not_applied"
        )
    missing = [k for k in keys if k not in addressed and k not in declined]
    if missing:
        raise SubmissionError(
            f"review items not accounted for: {', '.join(missing)}; list each in a task's "
            "addresses or in not_applied with a reason"
        )
    files = sorted({f for t in plan.tasks for f in t.files})
    unsafe = [f for f in files if not safe_path(f)]
    if unsafe:
        raise SubmissionError(f"{unsafe[0]} is not a path a task can write")
    if not allow_workflows and (wf := [f for f in files if is_workflow_path(f)]):
        raise SubmissionError(
            f"{wf[0]} is a workflow file, which this repository does not let Specster change; "
            "put the items that ask for it in not_applied"
        )
    if not allow_config and (own := [f for f in files if is_config_path(f, config_path)]):
        raise SubmissionError(
            f"{own[0]} is Specster's configuration, which this repository does not let "
            "Specster change; put the items that ask for it in not_applied"
        )
    tasks, fixes = normalize_plan(plan.tasks)
    order = {k: i for i, k in enumerate(keys)}
    return FixOutcome(
        tasks,
        fixes,
        sorted(plan.not_applied, key=lambda n: order[n.id]),
        {k: addressed[k] for k in keys if k in addressed},
    )


def run_fix_planner(
    model: ChatModel,
    system: str,
    context: str,
    user: str,
    ws: Workspace,
    max_turns: int,
    check: Callable[[FixPlan], FixOutcome],
) -> LoopResult[FixOutcome]:
    """The tasks that apply a pull request's review, read from its head."""

    def submit(args: dict[str, Any]) -> FixOutcome:
        return check(FixPlan.model_validate(args))

    tools = [
        *read_tool_specs(),
        ToolSpec(
            SUBMIT_FIX,
            "Submit the tasks that apply the review and the items left as they are. Ends the run.",
            json_schema(FixPlan),
        ),
    ]
    return run_loop(
        model,
        system,
        context,
        user,
        tools,
        read_handlers(ws),
        {SUBMIT_FIX: submit},
        max_turns,
        FIX_NUDGE,
    )
