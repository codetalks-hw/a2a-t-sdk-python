"""Server-side pre-task A2A-T negotiation handler of the RAN energy-saving sample.

The handler is the single protocol entry point of the server executor. It handles every request
that arrives **before a Task exists** (``context.current_task is None``; ``context.task_id`` is not
a reliable signal because ``RequestContext`` generates one in its constructor):

* initial Task-T validation, mapped to an information/target/feasibility negotiation on failure;
* client ``Accept``: validate the negotiation answer and the agreed Task-T prompt, then hand the
  request to the deterministic executor so a Task is created and executed;
* client ``Reject``/``Abort``: terminal; answer with a plain ``Message("协商已结束")`` and create no
  Task;
* client counter-``Propose``: validate it, let the deterministic policy decide the next proposal or
  the abort, then emit the standalone Negotiation-T message and create no Task.

It also handles follow-ups on an existing Task: a Modify Task-T is validated and applied in place,
and a Task-T that still needs a negotiation opens the same negotiation on the Task
(``INPUT_REQUIRED`` + Negotiation-T), never as a standalone ``Message``.

The handler owns protocol flow only. Two deployment hooks keep business rules out of it:
:class:`TaskTPrecheck` decides whether a validated Task-T still needs a negotiation, and the
injected policy decides the next negotiation step. Every SDK call is synchronous (it may call the
LLM), so the handler runs it in a worker thread with ``asyncio.to_thread`` to keep the server event
loop responsive.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Final, Protocol, TypeVar

from a2a.server.agent_execution.context import RequestContext
from a2a.types import Message, Task, TaskState, TaskStatus
from a2a_t.core.errors.exceptions import A2ATError, ContentValidationError, SlotValidationError
from a2a_t.core.metadata import (
    TASK_T_EXTENSION_URI,
    TEMPLATE_URI_METADATA_KEY,
    MetadataContent,
    NegotiationContext,
    NegotiationPerformative,
)
from a2a_t.core.validation_pipeline import FilledParamData
from ossagent.business.served_areas import SERVED_AREAS
from protocol.messages import (
    ABORT_MESSAGE_TEXT,
    PROPOSE_MESSAGE_TEXT,
    SAMPLE_NEGOTIATION_OPTIONS_METADATA_KEY,
    SAMPLE_PHASE_MODIFY,
    SAMPLE_PROPOSAL_METADATA_KEY,
    STRUCTURED_ERRORS_METADATA_KEY,
    TASK_TEMPLATE_URI,
    build_agent_message,
    build_end_message,
    build_error_message,
    build_negotiation_message,
    is_negotiation_message,
    metadata_to_dict,
    missing_extensions,
    negotiation_prompt_from_metadata,
    parse_negotiation_context,
    task_prompt_from_metadata,
)
from protocol.negotiation_kind import (
    ABORT_TEMPLATE_URI,
    NegotiationKind,
    negotiation_kind_for_errors,
    negotiation_kind_for_template_uri,
)
from protocol.target_grammar import TargetSegment, find_segments, find_windows, parse_rates
from shared.logging_setup import log_context
from shared.run_constants import MAX_ROUNDS
from shared.run_source import now_iso
from shared.task_schema import TASK_PARAM_SCHEMA
from shared.trace import (
    PHASE_NEGOTIATION,
    Span,
    current_trace,
    emit_span,
    producer_span_id,
    trace_stage,
)

from testing.mock_ran_agent.negotiation_policy import (
    AbortContent,
    InboundDecision,
    NegotiationState,
    PolicyDecision,
    ProposalContent,
    SampleProposal,
    decide,
)
from testing.mock_ran_agent.request_trace import (
    emit_validation_span,
    stage_span,
)
from testing.mock_ran_agent.request_trace import (
    now as trace_now,
)

#: Caller parameter schema of the Negotiation-T validation steps.
#:
#: The SDK merges this schema into its semantic-validation output contract; the sample validates the
#: message and does not need extra extracted parameters, so the schema stays empty.
NEGOTIATION_PARAM_SCHEMA: Final[dict[str, object]] = {"type": "object", "properties": {}}

_LOGGER = logging.getLogger("ran_energy_saving.pre_task_negotiation")

#: When the current request started being understood (acceptance-report ``AT``). Set per request in
#: :meth:`PreTaskNegotiationHandler.handle`; a proposal span uses it as its start so the server's
#: own thinking time is included in the negotiation latency.
_NEGOTIATION_STARTED_AT: ContextVar[str | None] = ContextVar(
    "a2at_pre_task_negotiation_started_at", default=None
)

_ResultT = TypeVar("_ResultT")


class NegotiationContentServer(Protocol):
    """The subset of ``A2ATServer`` the handler depends on (also implemented by test fakes)."""

    def validate_task_prompt_and_data_filling(
        self, prompt: str, schema: Mapping[str, object], template_uri: str
    ) -> FilledParamData: ...

    def validate_propose_prompt_and_data_filling(
        self,
        prompt: str | None,
        context: NegotiationContext | None,
        schema: Mapping[str, object],
        template_uri: str,
    ) -> FilledParamData: ...

    def validate_accept_prompt_and_data_filling(
        self,
        prompt: str | None,
        context: NegotiationContext | None,
        schema: Mapping[str, object],
        template_uri: str,
    ) -> FilledParamData: ...

    def validate_reject_prompt_and_data_filling(
        self,
        prompt: str | None,
        context: NegotiationContext | None,
        schema: Mapping[str, object],
        template_uri: str,
    ) -> FilledParamData: ...

    def validate_abort_prompt_and_data_filling(
        self,
        prompt: str | None,
        context: NegotiationContext | None,
        schema: Mapping[str, object],
        template_uri: str,
    ) -> FilledParamData: ...

    def generate_negotiation_propose_prompt_from_text(
        self, text: str | None, context: NegotiationContext, template_uri: str
    ) -> MetadataContent: ...

    def generate_negotiation_abort_prompt_from_text(
        self, text: str | None, context: NegotiationContext, template_uri: str
    ) -> MetadataContent: ...


@dataclass(frozen=True)
class _AcceptedTask:
    """Validated Task-T an ``Accept`` hands to the executor."""

    prompt: str
    params: dict[str, object]


@dataclass(frozen=True)
class TaskUpdate:
    """One Task-scoped status update of a follow-up request.

    A request that continues an existing Task may not answer with a standalone ``Message``: the
    A2A server only accepts ``Task`` / ``TaskStatusUpdateEvent`` / ``TaskArtifactUpdateEvent`` in
    task mode. ``message`` carries the human-readable status (for example a Negotiation-T proposal
    or a plain error).
    """

    state: TaskState
    message: Message | None = None


@dataclass(frozen=True)
class NegotiationOutcome:
    """Result of one pre-task negotiation invocation.

    Attributes:
        short_circuit: ``True`` when the handler produced a response that must be published
            without running the agent.
        message: short-circuit message (plain end/error or negotiation message); ``None`` when
            execution continues, a Task is returned, or the response is Task-scoped.
        task_request: request context to hand to the deterministic executor; ``None`` on short circuit.
        terminal_task: terminal ``REJECTED`` Task for an unmapped Task-T validation failure; it is
            enqueued as-is, so no agent runs and no Task lifecycle beyond REJECTED is produced.
        input_required_task: non-terminal ``INPUT_REQUIRED`` Task of the pure A2A mode. The outer
            executor enqueues the Task and then a status update carrying its message, so a standard
            A2A client can read the question and continue the Task.
        task_updates: status updates published on an **existing** Task (a follow-up request). This
            is the only legal way to answer in task mode; ``message`` must stay ``None``.
        resume_prompt: prompt the pure A2A mode negotiated; the outer executor resumes the existing
            ``INPUT_REQUIRED`` Task with this prompt instead of creating a new Task.
        modify_prompt: validated Task-T prompt of a Modify follow-up; the outer executor updates the
            existing Task in place instead of creating a new one.
        modify_params: parameters extracted from the Modify Task-T.
    """

    short_circuit: bool
    message: Message | None = None
    task_request: RequestContext | None = None
    terminal_task: Task | None = None
    input_required_task: Task | None = None
    task_updates: tuple[TaskUpdate, ...] = ()
    resume_prompt: str | None = None
    modify_prompt: str | None = None
    modify_params: Mapping[str, object] | None = None

    @classmethod
    def execution(cls, context: RequestContext) -> NegotiationOutcome:
        """Return an outcome that lets the deterministic executor create and run the Task."""
        return cls(short_circuit=False, task_request=context)

    @classmethod
    def short(cls, message: Message) -> NegotiationOutcome:
        """Return an outcome that only enqueues the given message."""
        return cls(short_circuit=True, message=message)

    @classmethod
    def task_status(
        cls,
        message: Message | None,
        *,
        state: TaskState = TaskState.TASK_STATE_WORKING,
    ) -> NegotiationOutcome:
        """Return a status update on the existing Task (task mode)."""
        return cls(short_circuit=True, task_updates=(TaskUpdate(state, message),))

    @classmethod
    def task_input_required(cls, message: Message) -> NegotiationOutcome:
        """Return an ``INPUT_REQUIRED`` status on the existing Task (task-scoped negotiation)."""
        return cls(
            short_circuit=True,
            task_updates=(TaskUpdate(TaskState.TASK_STATE_INPUT_REQUIRED, message),),
        )

    @classmethod
    def task_negotiation_end(cls, negotiation_message: Message, end_message: Message) -> NegotiationOutcome:
        """Publish a terminal negotiation message, then return the Task to ``WORKING``.

        The client ends its negotiation on the ``ABORT`` performative; the second update keeps the
        existing Task alive instead of leaving it parked at ``INPUT_REQUIRED`` forever.
        """
        return cls(
            short_circuit=True,
            task_updates=(
                TaskUpdate(TaskState.TASK_STATE_INPUT_REQUIRED, negotiation_message),
                TaskUpdate(TaskState.TASK_STATE_WORKING, end_message),
            ),
        )

    @classmethod
    def rejected(cls, task: Task) -> NegotiationOutcome:
        """Return an outcome that enqueues a terminal ``REJECTED`` Task without running the agent."""
        return cls(short_circuit=True, terminal_task=task)

    @classmethod
    def input_required(cls, task: Task) -> NegotiationOutcome:
        """Return an outcome that enqueues a non-terminal ``INPUT_REQUIRED`` Task."""
        return cls(short_circuit=True, input_required_task=task)

    @classmethod
    def resume(cls, context: RequestContext, prompt: str) -> NegotiationOutcome:
        """Return an outcome that resumes the existing Task with a negotiated prompt."""
        return cls(short_circuit=False, task_request=context, resume_prompt=prompt)

    @classmethod
    def modify(
        cls,
        context: RequestContext,
        prompt: str,
        params: Mapping[str, object],
    ) -> NegotiationOutcome:
        """Return an outcome that updates the existing Task with a validated Modify Task-T."""
        return cls(
            short_circuit=False,
            task_request=context,
            modify_prompt=prompt,
            modify_params=dict(params),
        )


@dataclass(frozen=True)
class PrecheckFinding:
    """Initial Task-T signal that a negotiation must open before the task is executed.

    Attributes:
        kind: negotiation kind the finding maps to.
        missing_items: caller-schema fields the Task-T left empty, when the finding is an
            information negotiation.
        detail: short human-readable reason used in the log record.
        proposal_text: optional business text for the server's first proposal; when empty the
            policy uses its generic information message.
        options: sample-only choices the client may select (for example served areas).
    """

    kind: NegotiationKind
    missing_items: tuple[str, ...] = ()
    detail: str = ""
    proposal_text: str = ""
    options: Mapping[str, object] | None = None


class TaskTPrecheck(Protocol):
    """Deployment hook deciding whether a validated Task-T still needs a negotiation.

    A model-driven semantic validator may accept a Task-T that the deployment considers
    incomplete or infeasible. The composition root injects a checker for those signals; without
    one the handler trusts the SDK verdict.
    """

    def __call__(
        self,
        filled: FilledParamData,
        schema: Mapping[str, object],
        *,
        prompt: str | None = None,
    ) -> PrecheckFinding | None:
        """Return a finding when the Task-T must open a negotiation, else ``None``.

        Args:
            filled: parameters of the validated Task-T (partial when validation failed).
            schema: caller parameter schema of the Task-T validation.
            prompt: rendered Task-T prompt, when the caller has it; a failed validation nulls the
                rejected slot in ``filled``, so the prompt is the only place that value survives.
        """
        ...


@dataclass(frozen=True)
class _PendingTaskPrompt:
    """Task-T the server is negotiating on, kept for an accept that omits Task-T.

    The real EMS receives one ``-T`` extension key per message, so an ACCEPT carries only
    Negotiation-T. The vendor remembers the Task-T under negotiation and applies the accepted
    values; the mock keeps the same state for the lifetime of one context.

    Attributes:
        prompt: rendered Task-T the negotiation is about.
        params: parameters extracted from that Task-T (best effort when validation failed).
        kind: negotiation family, which selects the accepted-value extraction.
        options: sample-only choices of an information proposal, when the server offered any.
    """

    prompt: str
    params: Mapping[str, object]
    kind: NegotiationKind
    options: Mapping[str, object] | None = None


#: ``## Task Object`` section of a rendered Task-T prompt (localized headers included).
_TASK_OBJECT_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"(##\s+(?:Task Object|任务对象)\s*\n)([^\n]*)", re.IGNORECASE
)

#: A clock window the accept reports as the shortened outage alternative.
_SHORTENED_WINDOW_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"(?:shorten|shortened|shortening|reduc(?:e|ed|es|tion)|at most|down from|缩短|减至|减少)"
    r"[^()\n]{0,100}?[\(（]?\s*"
    r"(?P<start>\d{1,2}:\d{2})\s*(?:~|～|-|–|—|至|到|\bto\b)\s*(?P<end>\d{1,2}:\d{2})",
    re.IGNORECASE,
)

#: Background-event line of a rendered Task-T prompt (localized header included).
_BACKGROUND_EVENT_LINE_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"(?:Background event|背景事件)[^\n]*", re.IGNORECASE
)


def _clock_minutes(value: str) -> int:
    """Return one ``HH:MM`` clock as minutes from midnight."""
    hours, _, minutes = value.partition(":")
    return int(hours) * 60 + int(minutes)


def _render_clock(minutes: int) -> str:
    """Return ``HH:MM`` for one minute offset (``24:00`` at the end of the day)."""
    hours, rest = divmod(minutes, 60)
    return f"{hours:02d}:{rest:02d}"


def _resegment(
    segment: TargetSegment,
    windows: Sequence[tuple[str, str]],
    rate: float,
) -> list[str]:
    """Return one target segment split around the outage windows, in canonical form.

    The agreed rate replaces the segment's rate only inside a window; the normal rate is kept
    outside it, exactly as the client's own agreement states.
    """
    start, end, baseline_rate = segment.start_minutes, segment.end_minutes, segment.rate_mbps
    bounds = [(_clock_minutes(left), _clock_minutes(right)) for left, right in windows]
    if not bounds or end <= start:
        return [f"{{{_render_clock(start)}-{_render_clock(end)},{rate:g}Mbps}}"]
    if not any(left < end and right > start for left, right in bounds):
        return [f"{{{_render_clock(start)}-{_render_clock(end)},{baseline_rate:g}Mbps}}"]
    if any(left <= start and right >= end for left, right in bounds):
        return [f"{{{_render_clock(start)}-{_render_clock(end)},{rate:g}Mbps}}"]
    cuts = {start, end}
    for left, right in bounds:
        if right <= start or left >= end:
            continue
        cuts.add(max(start, left))
        cuts.add(min(end, right))
    ordered = sorted(cuts)
    rendered: list[str] = []
    for left, right in zip(ordered, ordered[1:]):
        inside = any(window_left < right and window_right > left for window_left, window_right in bounds)
        applied = rate if inside else baseline_rate
        rendered.append(f"{{{_render_clock(left)}-{_render_clock(right)},{applied:g}Mbps}}")
    return rendered


def _accepted_rate(accept_text: str) -> float | None:
    """Return the rate the client agreed to in the accept prose.

    The accept names the previous and the new rate ("from 10Mbps to 5Mbps"); the lowest one is
    the concession. A canonical segment in the text is more precise and is preferred by the
    caller.
    """
    segments = find_segments(accept_text)
    if segments:
        return min(segment.rate_mbps for segment in segments)
    rates = parse_rates(accept_text)
    return min(rates) if rates else None


def _replace_target_text(prompt: str, params: Mapping[str, object], new_target: str) -> str:
    """Replace the target parameter of a Task-T prompt with ``new_target``."""
    old_target = params.get("guaranteedThroughputTarget")
    if isinstance(old_target, str) and old_target.strip() and old_target in prompt:
        return prompt.replace(old_target, new_target)
    segments = find_segments(prompt)
    if not segments:
        return ""
    if len(segments) == 1:
        return prompt.replace(segments[0].raw, new_target)
    # Multiple rendered segments: replace the first and drop the rest so the prompt keeps one
    # coherent target expression instead of duplicating the agreed one.
    rebuilt = prompt.replace(segments[0].raw, new_target)
    for segment in segments[1:]:
        rebuilt = rebuilt.replace(segment.raw, "")
    return rebuilt


def _replace_first_window(
    text: str,
    old_window: tuple[str, str],
    new_window: tuple[str, str],
) -> str:
    """Replace the first written occurrence of one clock window, keeping its separator."""
    pattern = re.compile(
        rf"(?P<start>{re.escape(old_window[0])})"
        r"(?P<between>\s*(?:~|～|-|–|—|至|到|\bto\b)\s*)"
        rf"(?P<end>{re.escape(old_window[1])})",
        re.IGNORECASE,
    )

    def repl(match: re.Match[str]) -> str:
        return f"{new_window[0]}{match.group('between')}{new_window[1]}"

    return pattern.sub(repl, text, count=1)


def _apply_shortened_outage(
    prompt: str,
    params: Mapping[str, object],
    accept_text: str,
) -> tuple[str, tuple[tuple[str, str], ...]]:
    """Apply a shortened-outage accept and return the prompt with its effective windows.

    The proposal offers two alternatives; the client may take the non-rate one and shorten the
    declared outage instead of lowering the rate. The rebuilt Task-T must carry that choice, or
    the vendor keeps seeing the original ten-hour outage and asks again on the next round.
    """
    event = params.get("backgroundEvent")
    old_windows = find_windows(event) if isinstance(event, str) else ()
    if not old_windows:
        return prompt, ()
    match = _SHORTENED_WINDOW_PATTERN.search(accept_text)
    if match is None:
        return prompt, old_windows
    new_window = (
        _render_clock(_clock_minutes(match.group("start"))),
        _render_clock(_clock_minutes(match.group("end"))),
    )
    if new_window == old_windows[0]:
        return prompt, old_windows
    updated = prompt
    if isinstance(event, str) and event and event in prompt:
        updated = prompt.replace(event, _replace_first_window(event, old_windows[0], new_window))
    if updated == prompt:
        # The rendered prompt may format the event differently from the extracted parameter; only
        # edit the background-event line so a target segment with the same clocks is untouched.
        def repl(line: re.Match[str]) -> str:
            return _replace_first_window(line.group(0), old_windows[0], new_window)

        updated = _BACKGROUND_EVENT_LINE_PATTERN.sub(repl, prompt, count=1)
    if updated == prompt:
        return prompt, old_windows
    return updated, (new_window,)


def _apply_target_answer(pending: _PendingTaskPrompt, accept_text: str) -> str:
    """Return the pending Task-T with the value the client accepted."""
    prompt, active_windows = _apply_shortened_outage(pending.prompt, pending.params, accept_text)
    agreed_segments = find_segments(accept_text)
    if agreed_segments:
        new_target = ", ".join(segment.canonical() for segment in agreed_segments)
        return _replace_target_text(prompt, pending.params, new_target)
    rate = _accepted_rate(accept_text)
    if rate is None:
        return prompt if prompt != pending.prompt else ""
    baseline = find_segments(pending.params.get("guaranteedThroughputTarget"))
    if not baseline:
        baseline = find_segments(prompt)
    if not baseline:
        return prompt if prompt != pending.prompt else ""
    if all(abs(segment.rate_mbps - rate) < 1e-9 for segment in baseline):
        # The accepted rate is already the task's rate; only the outage may have changed.
        return prompt
    windows = active_windows or find_windows(pending.params.get("backgroundEvent")) or find_windows(prompt)
    target = ", ".join(
        rendered for segment in baseline for rendered in _resegment(segment, windows, rate)
    )
    return _replace_target_text(prompt, pending.params, target)


def _accepted_region(pending: _PendingTaskPrompt, accept_text: str) -> str:
    """Return the served area the client named in an information accept, else ``""``."""
    folded = accept_text.casefold()
    candidates: list[tuple[str, str]] = []
    options = pending.options
    if isinstance(options, Mapping):
        raw_options = options.get("options")
        if isinstance(raw_options, list):
            for option in raw_options:
                if not isinstance(option, Mapping):
                    continue
                value = option.get("value")
                if not isinstance(value, str) or not value.strip():
                    continue
                candidates.append((value, value))
                labels = option.get("labels")
                if isinstance(labels, Mapping):
                    candidates.extend(
                        (label, value) for label in labels.values() if isinstance(label, str)
                    )
                aliases = option.get("aliases")
                if isinstance(aliases, list):
                    candidates.extend(
                        (alias, value) for alias in aliases if isinstance(alias, str)
                    )
    for area in SERVED_AREAS:
        label = area.labels.get("en-US", area.area_id)
        candidates.extend((name, label) for name in area.names)
    for spelling, value in sorted(candidates, key=lambda item: len(item[0]), reverse=True):
        if spelling and _named_in_text(spelling.casefold(), folded):
            return value
    return ""


def _named_in_text(spelling: str, folded_text: str) -> bool:
    """Return whether one folded name appears in one folded text as a whole token."""
    if not spelling:
        return False
    return re.search(rf"(?<![0-9a-z]){re.escape(spelling)}(?![0-9a-z])", folded_text) is not None


def _apply_information_answer(pending: _PendingTaskPrompt, accept_text: str) -> str:
    """Return the pending Task-T with the served area the client accepted."""
    region = _accepted_region(pending, accept_text)
    if not region:
        return ""
    old_region = pending.params.get("region")
    if isinstance(old_region, str) and old_region.strip() and old_region in pending.prompt:
        return pending.prompt.replace(old_region, region)
    match = _TASK_OBJECT_PATTERN.search(pending.prompt)
    if match is None:
        return ""
    return pending.prompt[: match.start(2)] + region + pending.prompt[match.end(2) :]


def _rebuild_accepted_prompt(pending: _PendingTaskPrompt, accept_text: str) -> str:
    """Return the Task-T agreed by an accept that carries only Negotiation-T."""
    if pending.kind is NegotiationKind.INFORMATION:
        return _apply_information_answer(pending, accept_text)
    return _apply_target_answer(pending, accept_text)


class PreTaskNegotiationHandler:
    """Deterministic pre-task negotiation handler over the A2A-T SDK server facade."""

    def __init__(
        self,
        prompt_server: NegotiationContentServer,
        *,
        max_rounds: int = MAX_ROUNDS,
        task_template_uri: str = TASK_TEMPLATE_URI,
        task_schema: Mapping[str, object] | None = None,
        logger: logging.Logger | None = None,
        policy: Callable[[NegotiationState], PolicyDecision] | None = None,
        precheck: TaskTPrecheck | None = None,
    ) -> None:
        """Create one handler.

        Args:
            prompt_server: A2A-T SDK server facade (or a test double).
            max_rounds: round budget of every negotiation.
            task_template_uri: Task-T template the accepted prompt must address.
            task_schema: caller parameter schema of the Task-T validation.
            logger: optional logger; defaults to the module logger.
            policy: decision function of the negotiation state machine; a deployment injects one
                bound to its plan evaluator.
            precheck: optional deployment check of a semantically valid Task-T; without one the
                handler trusts the SDK verdict.
        """
        self._prompt_server = prompt_server
        self._max_rounds = max_rounds
        self._task_template_uri = task_template_uri
        self._task_schema: Mapping[str, object] = task_schema if task_schema is not None else TASK_PARAM_SCHEMA
        self._logger = logger or _LOGGER
        self._policy = policy or decide
        self._precheck = precheck
        #: Task-T of the negotiation in flight, per context. The real EMS keeps the same state so
        #: an accept that carries only Negotiation-T can still be applied.
        self._pending: dict[str, _PendingTaskPrompt] = {}

    def _remember_pending(
        self,
        context_id: str | None,
        prompt: str,
        params: Mapping[str, object] | None,
        kind: NegotiationKind,
        options: Mapping[str, object] | None = None,
    ) -> None:
        """Keep the Task-T being negotiated so an EMS accept can be applied."""
        key = context_id or ""
        if not key or not prompt.strip():
            return
        self._pending[key] = _PendingTaskPrompt(
            prompt=prompt,
            params=dict(params or {}),
            kind=kind,
            options=options,
        )

    def _forget_pending(self, context_id: str | None) -> None:
        """Drop the Task-T of a context whose negotiation finished."""
        self._pending.pop(context_id or "", None)

    async def handle(self, context: RequestContext) -> NegotiationOutcome:
        """Classify one inbound request and return the pre-task outcome.

        Args:
            context: inbound A2A request context.

        Returns:
            Either a short-circuit message (no Task) or the request to hand to the deterministic executor.
        """
        started = _NEGOTIATION_STARTED_AT.set(now_iso())
        try:
            with log_context(
                task_id=context.task_id,
                context_id=context.context_id,
                role="server",
            ):
                if context.current_task is not None:
                    return await self._handle_follow_up(context)

                message = context.message
                if message is None:
                    return NegotiationOutcome.short(
                        build_error_message(context.context_id, "The request carries no A2A message.")
                    )
                metadata = metadata_to_dict(message.metadata)
                if is_negotiation_message(metadata):
                    return await self._handle_negotiation(context, metadata)
                return await self._handle_initial_task(context, metadata)
        finally:
            _NEGOTIATION_STARTED_AT.reset(started)

    # ------------------------------------------------------------------
    # Initial Task-T
    # ------------------------------------------------------------------

    async def _handle_follow_up(self, context: RequestContext) -> NegotiationOutcome:
        """Validate a Modify Task-T sent on an existing Task, or keep the legacy no-op.

        A plain follow-up (no ``Modify`` operation type in the Task-T) keeps the previous
        behaviour: the executor re-enqueues the Task and starts no second plan. A real A2A
        continuation whose Task-T renders ``Modify`` is validated and handed to the modification
        path; the client never sends the sample-only ``samplePhase`` marker.

        Every answer to a follow-up is Task-scoped. A bare ``Message`` is only legal while no Task
        exists, so negotiation triggers, validation failures and state conflicts become
        ``TaskStatusUpdateEvent`` updates (``INPUT_REQUIRED`` for a negotiation) instead of a
        standalone message.
        """
        current = context.current_task
        message = context.message
        if current is None:
            return NegotiationOutcome.execution(context)
        metadata = metadata_to_dict(message.metadata) if message is not None else {}
        if is_negotiation_message(metadata):
            return await self._handle_task_negotiation(context, metadata)
        prompt = task_prompt_from_metadata(metadata)
        if not prompt.strip():
            # A negotiation/accept follow-up carries Negotiation-T, not Task-T; keep the legacy
            # no-op so the existing flows are unchanged.
            return NegotiationOutcome.execution(context)
        if not _MODIFY_OPERATION_PATTERN.search(prompt):
            # The operation type is the semantic signal. A non-Modify Task-T on an existing Task
            # is not a modification; do not spend a validation call on it and keep the no-op.
            return NegotiationOutcome.execution(context)
        missing = missing_extensions(context.requested_extensions, (TASK_T_EXTENSION_URI,))
        if missing:
            return NegotiationOutcome.task_status(
                build_error_message(
                    context.context_id,
                    f"The request does not declare the required A2A extension(s): {', '.join(missing)}.",
                )
            )
        try:
            filled = await self._validate(
                self._prompt_server.validate_task_prompt_and_data_filling,
                prompt,
                self._task_schema,
                self._task_template_uri,
                stage="task_t_modify_validation",
            )
        except ContentValidationError as exc:
            return NegotiationOutcome.task_status(
                build_error_message(context.context_id, f"Modify Task-T validation failed: {exc}")
            )
        except (A2ATError, ValueError) as exc:
            return NegotiationOutcome.task_status(
                build_error_message(context.context_id, f"Modify Task-T validation failed: {exc}")
            )
        params = filled.data if isinstance(filled.data, dict) else {}
        operation = str(params.get("operationType") or params.get("operation_type") or "")
        if operation.strip().lower() != SAMPLE_PHASE_MODIFY:
            # The Task-T operation type is the semantic signal; a non-Modify Task-T on an existing
            # Task is not a modification and keeps the legacy no-op.
            return NegotiationOutcome.execution(context)
        if current.status.state != TaskState.TASK_STATE_WORKING:
            return NegotiationOutcome.task_status(
                build_error_message(
                    context.context_id,
                    "The Task is not in a modifiable state; a Modify needs a WORKING Task.",
                )
            )
        finding = self._precheck(filled, self._task_schema, prompt=prompt) if self._precheck is not None else None
        if finding is not None:
            return await self._task_negotiation_from_finding(context, finding, prompt=prompt, params=params)
        self._rewrite_task_prompt(context, prompt)
        self._logger.info("Modify Task-T validated; handing the existing Task to the executor")
        return NegotiationOutcome.modify(context, prompt, params)

    async def _task_negotiation_from_finding(
        self,
        context: RequestContext,
        finding: PrecheckFinding,
        *,
        prompt: str,
        params: Mapping[str, object],
    ) -> NegotiationOutcome:
        """Open a negotiation on the existing Task instead of rejecting the Modify.

        A Modify Task-T can be as incomplete or infeasible as an initial one. The A2A-T
        negotiation model is the same; only the carrier changes: the proposal travels in the
        existing Task's ``INPUT_REQUIRED`` status, and the client's accept/counter-propose is a
        follow-up on that Task. The Modify Task-T is kept because the real EMS accept carries only
        Negotiation-T.
        """
        self._logger.info(
            "Modify Task-T precheck opened a %s negotiation: %s",
            finding.kind.value,
            finding.detail or "no detail",
        )
        self._remember_pending(
            context.context_id,
            prompt,
            params,
            finding.kind,
            finding.options,
        )
        state = NegotiationState(
            kind=finding.kind,
            round=1,
            max_rounds=self._max_rounds,
            missing_items=finding.missing_items,
            proposal_text=finding.proposal_text,
            options=finding.options,
        )
        outcome = await self._emit_policy_decision(context.context_id, self._policy(state))
        return self._task_outcome(outcome, context.context_id)

    async def _handle_task_negotiation(
        self,
        context: RequestContext,
        metadata: Mapping[str, object],
    ) -> NegotiationOutcome:
        """Handle a Negotiation-T follow-up on an existing Task.

        This is the task-scoped mirror of :meth:`_handle_negotiation`: the same validation and
        policy, but every answer is a Task status update. An ``Accept`` whose refilled Task-T is a
        Modify continues the task; any other outcome keeps the Task alive.
        """
        context_id = context.context_id
        session = parse_negotiation_context(metadata)
        if session is None:
            return NegotiationOutcome.task_status(
                build_error_message(context_id, "The negotiation message carries no valid negotiationContext.")
            )
        with log_context(negotiation_id=session.id, round=session.round):
            self._logger.info("task negotiation message received: %s", session.performative.value)
            if session.performative is NegotiationPerformative.ACCEPT:
                accepted = await self._accept_task_prompt(context, metadata, session)
                if isinstance(accepted, NegotiationOutcome):
                    return self._task_outcome(accepted, context_id)
                operation = str(
                    accepted.params.get("operationType")
                    or accepted.params.get("operation_type")
                    or ""
                )
                if operation.strip().lower() != SAMPLE_PHASE_MODIFY:
                    return NegotiationOutcome.task_status(
                        build_error_message(
                            context_id,
                            "The accepted Task-T is not a Modify; the existing Task is unchanged.",
                        )
                    )
                self._rewrite_task_prompt(context, accepted.prompt)
                self._logger.info(
                    "task negotiation accepted at round %s; updating the existing Task",
                    session.round,
                )
                return NegotiationOutcome.modify(context, accepted.prompt, accepted.params)
            if session.performative in (
                NegotiationPerformative.REJECT,
                NegotiationPerformative.ABORT,
            ):
                result = await self._handle_terminal(context, metadata, session)
                return self._task_outcome(result, context_id)
            result = await self._handle_counter_propose(context, metadata, session)
            return self._task_outcome(result, context_id)

    def _task_outcome(
        self,
        outcome: NegotiationOutcome,
        context_id: str | None,
    ) -> NegotiationOutcome:
        """Convert one pre-task outcome into a Task-scoped status update."""
        if outcome.task_updates:
            return outcome
        message = outcome.message
        if message is None:
            return NegotiationOutcome.task_status(
                build_error_message(context_id, "The server could not answer the negotiation.")
            )
        normalized = metadata_to_dict(message.metadata)
        if not is_negotiation_message(normalized):
            return NegotiationOutcome.task_status(message)
        session = parse_negotiation_context(normalized)
        if session is not None and session.performative is NegotiationPerformative.ABORT:
            return NegotiationOutcome.task_negotiation_end(message, build_end_message(context_id))
        return NegotiationOutcome.task_input_required(message)

    async def _handle_initial_task(self, context: RequestContext, metadata: Mapping[str, object]) -> NegotiationOutcome:
        """Validate the initial Task-T prompt and open a negotiation when it maps to one."""
        context_id = context.context_id
        missing = missing_extensions(context.requested_extensions, (TASK_T_EXTENSION_URI,))
        if missing:
            return NegotiationOutcome.short(
                build_error_message(
                    context_id,
                    f"The request does not declare the required A2A extension(s): {', '.join(missing)}.",
                )
            )
        prompt = task_prompt_from_metadata(metadata)
        if not prompt.strip():
            return NegotiationOutcome.short(build_error_message(context_id, "The request carries no Task-T prompt."))
        verified = False
        try:
            filled = await self._validate(
                self._prompt_server.validate_task_prompt_and_data_filling,
                prompt,
                self._task_schema,
                self._task_template_uri,
                stage="task_t_server_validation",
            )
        except ContentValidationError as exc:
            kind = negotiation_kind_for_errors(exc.errors)
            if kind is None:
                return NegotiationOutcome.rejected(self._build_rejected_task(context, exc))
            # The live validator may reject an unknown area as a generic value conflict. The
            # sample precheck has the business text for that case; let it win before the generic
            # conflict heuristic treats the verdict as a false overlap.
            if self._precheck is not None:
                partial = _filled_from_error(exc)
                finding = self._precheck(partial, self._task_schema, prompt=prompt)
                if finding is not None and finding.proposal_text:
                    state = NegotiationState(
                        kind=finding.kind,
                        round=1,
                        max_rounds=self._max_rounds,
                        missing_items=finding.missing_items,
                        proposal_text=finding.proposal_text,
                        options=finding.options,
                    )
                    self._remember_pending(
                        context_id,
                        prompt,
                        partial.data if isinstance(partial.data, dict) else {},
                        finding.kind,
                        finding.options,
                    )
                    return await self._emit_policy_decision(context_id, self._policy(state))
            verified = False
            if kind is not NegotiationKind.INFORMATION and find_segments(prompt):
                # A conflict verdict is model-judged. When the sample's own check of the Task-T
                # finds no conflict, the request is valid and must run: a live model sometimes
                # reports an overlap that the prompt does not contain. A prompt without a target
                # leaves nothing to check against, so the verdict stands.
                confirmed = self._verified_conflict_kind(exc, prompt)
                if confirmed is not None:
                    kind = confirmed
                else:
                    self._logger.warning(
                        "Task-T validation reported a %s conflict (%s) that the sample data does "
                        "not confirm; continuing with the request",
                        kind.value,
                        ", ".join(str(error.code) for error in exc.errors),
                    )
                    filled = _filled_from_error(exc)
                    verified = True
            if not verified:
                state = NegotiationState(
                    kind=kind,
                    round=1,
                    max_rounds=self._max_rounds,
                    missing_items=_missing_slot_names(exc.errors),
                )
                partial = _filled_from_error(exc)
                self._remember_pending(
                    context_id,
                    prompt,
                    partial.data if isinstance(partial.data, dict) else {},
                    kind,
                )
                return await self._emit_policy_decision(context_id, self._policy(state))
        except (A2ATError, ValueError) as exc:
            return NegotiationOutcome.short(build_error_message(context_id, f"Task-T validation failed: {exc}"))

        # The SDK's semantic verdict is model-dependent. The deployment may still know signals
        # (missing required fields, an infeasible plan) that must open a negotiation.
        finding = (
            None
            if verified
            else (self._precheck(filled, self._task_schema, prompt=prompt) if self._precheck is not None else None)
        )
        if finding is not None:
            self._logger.info(
                "Task-T precheck opened a %s negotiation: %s",
                finding.kind.value,
                finding.detail or "no detail",
            )
            state = NegotiationState(
                kind=finding.kind,
                round=1,
                max_rounds=self._max_rounds,
                missing_items=finding.missing_items,
                proposal_text=finding.proposal_text,
                options=finding.options,
            )
            self._remember_pending(
                context_id,
                prompt,
                filled.data if isinstance(filled.data, dict) else {},
                finding.kind,
                finding.options,
            )
            return await self._emit_policy_decision(context_id, self._policy(state))

        params = filled.data if isinstance(filled.data, dict) else {}
        operation = str(params.get("operationType") or params.get("operation_type") or "")
        if operation.strip().lower() == SAMPLE_PHASE_MODIFY:
            # This sample implements Modify as a real continuation of an existing Task. A Modify
            # Task-T without a loaded Task has no baseline plan to update, so reject it instead of
            # silently creating a new Task that would execute like a Create.
            return NegotiationOutcome.short(
                build_error_message(
                    context_id,
                    "A Modify Task-T must continue an existing WORKING Task; no Task was loaded.",
                )
            )

        self._rewrite_task_prompt(context, prompt)
        self._logger.info("initial Task-T validated; handing the request to the deterministic executor")
        return NegotiationOutcome.execution(context)

    # ------------------------------------------------------------------
    # Negotiation messages
    # ------------------------------------------------------------------

    async def _handle_negotiation(self, context: RequestContext, metadata: Mapping[str, object]) -> NegotiationOutcome:
        """Dispatch one inbound negotiation message by performative."""
        context_id = context.context_id
        session = parse_negotiation_context(metadata)
        if session is None:
            return NegotiationOutcome.short(
                build_error_message(context_id, "The negotiation message carries no valid negotiationContext.")
            )
        performative = session.performative
        with log_context(negotiation_id=session.id, round=session.round):
            self._logger.info("negotiation message received: %s", performative.value)
            if performative is NegotiationPerformative.ACCEPT:
                return await self._handle_accept(context, metadata, session)
            if performative is NegotiationPerformative.REJECT:
                return await self._handle_terminal(context, metadata, session)
            if performative is NegotiationPerformative.ABORT:
                return await self._handle_terminal(context, metadata, session)
            return await self._handle_counter_propose(context, metadata, session)

    async def _handle_accept(
        self,
        context: RequestContext,
        metadata: Mapping[str, object],
        session: NegotiationContext,
    ) -> NegotiationOutcome:
        """Validate the accept and hand the agreed Task-T prompt to the deterministic executor."""
        accepted = await self._accept_task_prompt(context, metadata, session)
        if isinstance(accepted, NegotiationOutcome):
            return accepted
        self._rewrite_task_prompt(context, accepted.prompt)
        self._logger.info("negotiation accepted at round %s; creating the task", session.round)
        return NegotiationOutcome.execution(context)

    async def _accept_task_prompt(
        self,
        context: RequestContext,
        metadata: Mapping[str, object],
        session: NegotiationContext,
    ) -> _AcceptedTask | NegotiationOutcome:
        """Validate an ``Accept`` and return the agreed Task-T, or the failure response.

        Shared by the pre-task flow (which creates a Task) and the task-scoped flow (which
        continues an existing one). The caller decides how the accepted Task-T is dispatched.
        """
        context_id = context.context_id
        prompt = negotiation_prompt_from_metadata(metadata)
        template_uri = metadata.get(TEMPLATE_URI_METADATA_KEY)
        if not prompt.strip() or not isinstance(template_uri, str):
            return NegotiationOutcome.short(
                build_error_message(context_id, "The accept message carries no Negotiation-T content.")
            )
        try:
            await self._validate_accept(prompt, session, template_uri)
        except (A2ATError, ValueError) as exc:
            if not _is_semantic_rejection(exc):
                return await self._negotiation_failure(
                    context_id, session, f"Accept validation failed: {exc}"
                )
            # The SDK's semantic gate is an LLM call: identical accept content has produced
            # verdict=False in one round and verdict=True in the next. One retry removes that
            # false negative; a genuinely invalid accept is rejected again below.
            self._logger.warning(
                "accept semantic validation rejected (%s); retrying once",
                ", ".join(_validation_error_codes(exc)),
            )
            try:
                await self._validate_accept(prompt, session, template_uri)
            except (A2ATError, ValueError) as retry_exc:
                if _is_semantic_rejection(retry_exc) and self._accept_agreement_is_deterministic(
                    context_id, template_uri, prompt
                ):
                    # The reference EMS is the deployment, not the model: when the accept states
                    # an agreement the sample can rebuild deterministically, a second identical
                    # LLM verdict is a false negative and must not end the negotiation.
                    self._logger.warning(
                        "accept semantic validation rejected twice (%s); the deterministic "
                        "agreement matches, continuing",
                        ", ".join(_validation_error_codes(retry_exc)),
                    )
                else:
                    return await self._negotiation_failure(
                        context_id,
                        session,
                        f"Accept validation failed after one retry: {retry_exc}",
                    )

        task_prompt = task_prompt_from_metadata(metadata)
        if not task_prompt.strip():
            # The real EMS receives one ``-T`` key per message: an accept carries only
            # Negotiation-T. Rebuild the agreed Task-T from the one under negotiation and the
            # values the accept states.
            pending = self._pending.get(context_id or "")
            if pending is not None:
                task_prompt = _rebuild_accepted_prompt(
                    pending, negotiation_prompt_from_metadata(metadata)
                )
                if task_prompt.strip():
                    self._logger.info(
                        "accept carried no Task-T; rebuilt it from the pending %s negotiation",
                        pending.kind.value,
                    )
        if not task_prompt.strip():
            return NegotiationOutcome.short(
                build_error_message(context_id, "The accept message carries no agreed Task-T prompt.")
            )
        try:
            filled = await self._validate(
                self._prompt_server.validate_task_prompt_and_data_filling,
                task_prompt,
                self._task_schema,
                self._task_template_uri,
                stage="task_t_accept_validation",
            )
        except ContentValidationError as exc:
            kind = negotiation_kind_for_errors(exc.errors)
            confirmable = (
                kind is not None
                and kind is not NegotiationKind.INFORMATION
                and bool(find_segments(task_prompt))
            )
            if not confirmable:
                return await self._negotiation_failure(context_id, session, f"Accepted Task-T validation failed: {exc}")
            verified_kind = self._verified_conflict_kind(exc, task_prompt)
            if verified_kind is not None:
                return await self._continue_after_accepted_conflict(
                    context_id, session, verified_kind, exc
                )
            self._logger.warning(
                "accepted Task-T validation reported a %s conflict (%s) that the sample data does "
                "not confirm; creating the task",
                kind.value,
                ", ".join(str(error.code) for error in exc.errors),
            )
            filled = _filled_from_error(exc)
        except (A2ATError, ValueError) as exc:
            return await self._negotiation_failure(context_id, session, f"Accepted Task-T validation failed: {exc}")

        if self._precheck is not None:
            finding = self._precheck(filled, self._task_schema, prompt=task_prompt)
            if finding is not None:
                # The schema accepts the refilled value, but the sample's business rules do not.
                # A client must not be able to smuggle an unserved area (or another business
                # violation) into a Task by accepting a negotiation: the deterministic precheck
                # owns that verdict, not the accepted form. An agreed target that is still
                # infeasible is a negotiation state, though: the vendor asks for another round
                # (the client can still concede) instead of ending the request.
                if finding.kind in (NegotiationKind.FEASIBILITY, NegotiationKind.TARGET):
                    self._logger.info(
                        "accepted Task-T still fails the precheck (%s: %s); continuing the "
                        "negotiation at round %s",
                        finding.kind.value,
                        finding.detail or "no detail",
                        session.round,
                    )
                    state = NegotiationState(
                        kind=finding.kind,
                        round=session.round,
                        max_rounds=session.max_rounds,
                        inbound=InboundDecision(
                            performative=NegotiationPerformative.ACCEPT,
                            accepted=False,
                        ),
                    )
                    return await self._emit_policy_decision(context_id, self._policy(state))
                return await self._negotiation_failure(
                    context_id,
                    session,
                    "Accepted Task-T still fails the precheck: "
                    f"{finding.detail or finding.kind.value}",
                )

        params = filled.data if isinstance(filled.data, dict) else {}
        self._forget_pending(context_id)
        return _AcceptedTask(prompt=task_prompt, params=dict(params))

    async def _handle_terminal(
        self,
        context: RequestContext,
        metadata: Mapping[str, object],
        session: NegotiationContext,
    ) -> NegotiationOutcome:
        """End a rejected/aborted negotiation with a plain message and no Task."""
        is_reject = session.performative is NegotiationPerformative.REJECT
        validator = (
            self._prompt_server.validate_reject_prompt_and_data_filling
            if is_reject
            else self._prompt_server.validate_abort_prompt_and_data_filling
        )
        stage = "negotiation_reject_validation" if is_reject else "negotiation_abort_validation"
        template_uri = metadata.get(TEMPLATE_URI_METADATA_KEY)
        prompt = negotiation_prompt_from_metadata(metadata)
        if isinstance(template_uri, str) and prompt.strip():
            try:
                await self._validate(validator, prompt, session, NEGOTIATION_PARAM_SCHEMA, template_uri, stage=stage)
            except (A2ATError, ValueError) as exc:
                self._logger.warning("terminal negotiation message failed validation: %s", exc)
        self._logger.info(
            "negotiation ended by client %s at round %s; no task is created",
            session.performative.value,
            session.round,
        )
        self._forget_pending(context.context_id)
        return NegotiationOutcome.short(build_end_message(context.context_id))

    async def _handle_counter_propose(
        self,
        context: RequestContext,
        metadata: Mapping[str, object],
        session: NegotiationContext,
    ) -> NegotiationOutcome:
        """Validate a client counter proposal and let the policy answer it."""
        context_id = context.context_id
        prompt = negotiation_prompt_from_metadata(metadata)
        template_uri = metadata.get(TEMPLATE_URI_METADATA_KEY)
        if not prompt.strip() or not isinstance(template_uri, str):
            return NegotiationOutcome.short(
                build_error_message(context_id, "The counter proposal carries no Negotiation-T content.")
            )
        try:
            await self._validate(
                self._prompt_server.validate_propose_prompt_and_data_filling,
                prompt,
                session,
                NEGOTIATION_PARAM_SCHEMA,
                template_uri,
                stage="negotiation_propose_validation",
            )
        except (A2ATError, ValueError) as exc:
            return await self._negotiation_failure(context_id, session, f"Counter proposal validation failed: {exc}")

        kind = negotiation_kind_for_template_uri(template_uri)
        if kind is None:
            return NegotiationOutcome.short(
                build_error_message(context_id, f"Unsupported negotiation template URI: {template_uri}")
            )
        sample = SampleProposal.try_parse(metadata.get(SAMPLE_PROPOSAL_METADATA_KEY))
        state = NegotiationState(
            kind=kind,
            round=session.round,
            max_rounds=session.max_rounds,
            inbound=InboundDecision(performative=NegotiationPerformative.PROPOSE, sample_proposal=sample),
        )
        return await self._emit_policy_decision(context_id, self._policy(state))

    # ------------------------------------------------------------------
    # Shared helpers
    # ------------------------------------------------------------------

    def _build_rejected_task(self, context: RequestContext, error: ContentValidationError) -> Task:
        """Build the terminal ``REJECTED`` Task of an unmapped Task-T validation failure.

        The task is enqueued as-is: the agent never runs, so the pre-task negotiation model is kept.
        The status message carries the readable error text plus the machine-readable structured
        errors (the SDK's ``SlotValidationError`` entries) in its metadata.
        """
        context_id = context.context_id or ""
        task_id = context.task_id or ""
        status_message = build_agent_message(
            context_id=context_id,
            text=_validation_error_text(error),
        )
        status_message.metadata[STRUCTURED_ERRORS_METADATA_KEY] = {  # ty: ignore[invalid-assignment]
            "code": error.code_str,
            "errors": _structured_errors(error.errors),
        }
        message = context.message
        return Task(
            id=task_id,
            context_id=context_id,
            status=TaskStatus(
                state=TaskState.TASK_STATE_REJECTED,
                message=status_message,
            ),
            history=[message] if message is not None else [],
        )

    def _emit_negotiation_started(self, context_id: str | None, content: ProposalContent) -> None:
        """Record the server-side moment the model starts negotiating (acceptance-report ``AT``).

        The client can only see the proposal arrive; without this span the negotiation latency
        would miss the server's own understanding time. It is a no-op when no sink is attached.
        """
        trace = current_trace()
        emit_span(
            Span(
                run_id=trace.run_id or "",
                span_id=producer_span_id("negsrv"),
                parent_span_id=stage_span("negotiation"),
                context_id=context_id or trace.context_id,
                task_id=trace.task_id,
                phase=PHASE_NEGOTIATION,
                actor="server",
                side="server",
                kind="negotiation_started",
                round=content.round,
                title="Negotiation started",
                purpose="The server understood the request and decided to negotiate.",
                started_at=_NEGOTIATION_STARTED_AT.get() or now_iso(),
                ended_at=now_iso(),
                detail={
                    "negotiationKind": content.kind.value,
                    "round": content.round,
                    "templateUri": content.template_uri,
                    "source": "server",
                },
            )
        )

    async def _emit_policy_decision(self, context_id: str | None, decision: PolicyDecision) -> NegotiationOutcome:
        """Turn one policy decision into a standalone negotiation message or an execution request."""
        content = decision.content
        if decision.action == "end":
            self._forget_pending(context_id)
            return NegotiationOutcome.short(build_end_message(context_id))
        if decision.action == "propose" and isinstance(content, ProposalContent):
            session = NegotiationContext(
                id=context_id or "",
                round=content.round,
                max_rounds=self._max_rounds,
                performative=NegotiationPerformative.PROPOSE,
            )
            self._emit_negotiation_started(context_id, content)
            try:
                generated = await self._call(
                    self._prompt_server.generate_negotiation_propose_prompt_from_text,
                    content.text,
                    session,
                    content.template_uri,
                    stage="negotiation_propose_extraction",
                )
            except (A2ATError, ValueError) as exc:
                # A failed (e.g. timed-out) proposal generation must reach the client as a plain
                # protocol message, not as a transport error: the client is still waiting for an
                # event, and an unhandled exception would only surface as a connection failure.
                return NegotiationOutcome.short(
                    build_error_message(context_id, f"Negotiation proposal generation failed: {exc}")
                )
            self._logger.info("server propose generated: kind=%s round=%s", content.kind.value, content.round)
            extra_metadata = (
                {SAMPLE_NEGOTIATION_OPTIONS_METADATA_KEY: dict(content.options)} if content.options else None
            )
            return NegotiationOutcome.short(
                build_negotiation_message(
                    generated,
                    context_id=session.id,
                    text=PROPOSE_MESSAGE_TEXT,
                    extra_metadata=extra_metadata,
                )
            )
        if decision.action == "abort" and isinstance(content, AbortContent):
            session = NegotiationContext(
                id=context_id or "",
                round=content.round,
                max_rounds=self._max_rounds,
                performative=NegotiationPerformative.ABORT,
            )
            try:
                generated = await self._call(
                    self._prompt_server.generate_negotiation_abort_prompt_from_text,
                    content.text,
                    session,
                    content.template_uri,
                    stage="negotiation_abort_extraction",
                )
            except (A2ATError, ValueError) as exc:
                return NegotiationOutcome.short(
                    build_error_message(context_id, f"Negotiation abort generation failed: {exc}")
                )
            self._logger.info("server abort generated at round %s", content.round)
            self._forget_pending(context_id)
            return NegotiationOutcome.short(
                build_negotiation_message(generated, context_id=session.id, text=ABORT_MESSAGE_TEXT)
            )
        raise AssertionError(f"Unsupported policy decision: {decision.action}")

    def _verified_conflict_kind(
        self,
        exc: ContentValidationError,
        prompt: str,
    ) -> NegotiationKind | None:
        """Return the conflict the sample's own Task-T check confirms, or ``None``.

        The failed validation's parameters are not trustworthy for this check: the validator nulls
        the slot it rejected, so the prompt is the only source that still carries the target and
        the background event. A ``None`` answer means the model reported a conflict the sample's
        data does not have.
        """
        if self._precheck is None:
            return None
        finding = self._precheck(_filled_from_error(exc), self._task_schema, prompt=prompt)
        if finding is None or finding.kind is NegotiationKind.INFORMATION:
            return None
        return finding.kind

    async def _continue_after_accepted_conflict(
        self,
        context_id: str | None,
        session: NegotiationContext,
        kind: NegotiationKind,
        exc: ContentValidationError,
    ) -> NegotiationOutcome:
        """Answer an accept whose agreed Task-T still conflicts with the next round.

        A confirmable conflict in the accepted target is a negotiation state, not an invalid
        message: the client can still concede (for example 5Mbps -> 2Mbps) or shorten the outage.
        The policy emits the next PROPOSE, or aborts when the round budget is exhausted. The vendor
        EMS behaves the same way; only a message the sample cannot confirm is a terminal error.
        """
        self._logger.info(
            "accepted Task-T still conflicts (%s: %s); continuing the negotiation at round %s",
            kind.value,
            ", ".join(str(error.code) for error in exc.errors),
            session.round,
        )
        state = NegotiationState(
            kind=kind,
            round=session.round,
            max_rounds=session.max_rounds,
            inbound=InboundDecision(
                performative=NegotiationPerformative.ACCEPT,
                accepted=False,
            ),
        )
        return await self._emit_policy_decision(context_id, self._policy(state))

    async def _negotiation_failure(
        self, context_id: str | None, session: NegotiationContext, text: str
    ) -> NegotiationOutcome:
        """Answer an invalid negotiation message with an abort beyond the round budget, else an error."""
        self._logger.warning("negotiation message rejected: %s", text)
        if session.round <= session.max_rounds:
            return NegotiationOutcome.short(build_error_message(context_id, text))
        self._logger.warning(
            "abort requested after an invalid answer beyond the round budget (round=%s)", session.round
        )
        decision = PolicyDecision(
            "abort",
            AbortContent(
                round=session.round,
                template_uri=ABORT_TEMPLATE_URI,
                text="The negotiation exceeded its round budget without a valid answer.",
                reason="invalid-answer-beyond-budget",
            ),
            "The negotiation exceeded its round budget with an invalid answer.",
        )
        return await self._emit_policy_decision(context_id, decision)

    @staticmethod
    async def _call(function: Callable[..., _ResultT], *args: object, stage: str | None = None) -> _ResultT:
        """Run one synchronous SDK call in a worker thread under its capture stage.

        ``asyncio.to_thread`` copies the current context, so the ``trace_stage`` label reaches the
        traced SDK provider running in the worker thread.
        """
        if stage is None:
            return await asyncio.to_thread(function, *args)
        with trace_stage(stage):
            return await asyncio.to_thread(function, *args)

    def _accept_agreement_is_deterministic(
        self,
        context_id: str | None,
        template_uri: str,
        accept_text: str,
    ) -> bool:
        """Return whether the accept states an agreement the sample can apply without the model.

        The SDK's accept semantic validation is an LLM call and has produced verdict=False twice
        on content identical to an earlier accepted round. For the reference EMS the pending
        Task-T plus a deterministically rebuilt agreement is the stronger signal: if the accept
        names values the sample can apply, the model's second verdict must not end the exchange.
        """
        kind = negotiation_kind_for_template_uri(template_uri)
        pending = self._pending.get(context_id or "")
        if kind is None or pending is None or kind is not pending.kind:
            return False
        return bool(_rebuild_accepted_prompt(pending, accept_text).strip())

    async def _validate_accept(
        self, prompt: str, session: NegotiationContext, template_uri: str
    ) -> None:
        """Run the SDK's Negotiation-T accept validation once."""
        await self._validate(
            self._prompt_server.validate_accept_prompt_and_data_filling,
            prompt,
            session,
            NEGOTIATION_PARAM_SCHEMA,
            template_uri,
            stage="negotiation_accept_validation",
        )

    async def _validate(
        self,
        function: Callable[..., _ResultT],
        *args: object,
        stage: str,
    ) -> _ResultT:
        """Run one validation call and record its result under the Validation stage."""
        title = "Task-T validation" if stage.startswith("task_t") else "Negotiation-T validation"
        started = trace_now()
        try:
            result = await self._call(function, *args, stage=stage)
        except Exception as exc:  # noqa: BLE001 - record the failure and re-raise unchanged
            emit_validation_span(
                stage=stage,
                title=title,
                status="error",
                duration_ms=(trace_now() - started) * 1000.0,
                error_codes=_validation_error_codes(exc),
                error=f"{type(exc).__name__}: {exc}",
            )
            raise
        emit_validation_span(
            stage=stage,
            title=title,
            status="ok",
            duration_ms=(trace_now() - started) * 1000.0,
        )
        return result

    def _rewrite_task_prompt(self, context: RequestContext, prompt: str) -> None:
        """Replace the request body with the agreed Task-T prompt.

        The A2A-T prompt itself stays in ``metadata[Task-T/v1]`` for audit; the message part is the
        agreed prompt so transports and logs that only read the text part see the negotiated task.
        """
        message = context.message
        if message is None:
            return
        message.ClearField("parts")
        message.parts.add(text=prompt)
        message.metadata[TASK_T_EXTENSION_URI] = prompt


#: SDK catalog code of an LLM semantic rejection of a negotiation message.
SEMANTIC_REJECTION_CODE: Final[str] = "negotiation.semantic_rejected"


def _is_semantic_rejection(exc: BaseException) -> bool:
    """Return whether one validation failure is the SDK's (LLM) semantic rejection."""
    return SEMANTIC_REJECTION_CODE in _validation_error_codes(exc)


def _validation_error_codes(exc: BaseException) -> list[str]:
    """Return the structured error codes carried by one validation failure."""
    codes: list[str] = []
    errors = getattr(exc, "errors", None)
    if isinstance(errors, (list, tuple)):
        for error in errors:
            code = getattr(error, "code_str", "") or getattr(error, "code", "")
            if code:
                codes.append(str(code))
    code = getattr(exc, "code_str", "") or getattr(exc, "code", "")
    if code:
        codes.append(str(code))
    return codes


def _missing_slot_names(errors: Sequence[SlotValidationError]) -> tuple[str, ...]:
    """Return the distinct business labels of a structured validation failure.

    ``content.entry_field_missing`` carries the missing field in ``facts.field_label`` (for example
    "Rate"), which is what the operator must supply; the raw slot name would leak an internal
    camelCase identifier into the negotiation proposal. ``content.param_missing`` carries the
    section label instead. Fall back to the slot name only when neither fact is present.
    """
    names: list[str] = []
    for error in errors:
        facts = error.facts or {}
        label = ""
        for key in ("field_label", "section_label"):
            value = facts.get(key)
            if isinstance(value, str) and value.strip():
                label = value.strip()
                break
        if not label:
            label = error.slot_name.strip()
        if label and label not in names:
            names.append(label)
    return tuple(names)


# Target segments are parsed by :mod:`protocol.target_grammar`, which reads every notation the
# sample and the vendor write (the local copy used to accept only ``HH:MM~HH:MM,<rate>Mbps``).

#: The rendered Task-T's ``Operation Type: Modify`` section, in either template language.
_MODIFY_OPERATION_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"(?:^|\n)\s*##\s*(?:Operation Type|操作类型)[^\n]*\n+\s*(?:Modify|修改)\s*(?:\n|$)",
    re.IGNORECASE,
)


def _filled_from_error(exc: ContentValidationError) -> FilledParamData:
    """Return the parameters a failed validation extracted (empty when it carries none)."""
    params = exc.params if isinstance(exc.params, Mapping) else {}
    return FilledParamData(dict(params))


def _structured_errors(errors: Sequence[SlotValidationError]) -> list[dict[str, object]]:
    """Render ``SlotValidationError`` entries as machine-readable mappings."""
    return [
        {
            "slotName": item.slot_name,
            "code": item.code,
            "message": item.message,
            "facts": dict(item.facts or {}),
        }
        for item in errors
    ]


def _validation_error_text(error: ContentValidationError) -> str:
    """Render one unmapped content-validation failure with its structured codes."""
    codes = ", ".join(f"{item.slot_name}:{item.code}" for item in error.errors) or "no structured errors"
    return f"Task-T validation failed and cannot open a negotiation ({codes}): {error}"
