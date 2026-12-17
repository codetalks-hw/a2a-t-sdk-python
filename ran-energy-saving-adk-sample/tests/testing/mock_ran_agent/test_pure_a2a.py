"""Tests of the extension-free pure A2A negotiation handler."""

from __future__ import annotations

from a2a.server.agent_execution.context import RequestContext
from a2a.server.context import ServerCallContext, UnauthenticatedUser
from a2a.types import Message, Role, SendMessageRequest, Task, TaskState
from a2a_t.core.metadata import TASK_T_EXTENSION_URI
from ossagent.business.scenario import (
    EXAMPLE_REQUESTS,
    KIND_TARGET,
    SCENARIO_INFORMATION,
    SCENARIO_NIGHT,
    SCENARIO_TARGET,
)
from ossagent.decision.pure.policy import (
    pure_answer_for,
    pure_base_target,
    pure_corrected_target,
    render_pure_answer,
)
from shared.models import NegotiationDecision
from shared.run_constants import LANGUAGE_EN
from testing.mock_ran_agent.pure_a2a import (
    MISSING_REGION_QUESTION,
    MISSING_SITE_QUESTION,
    MULTI_REGION_QUESTION,
    RAT_QUESTION,
    PureTaskHandler,
    pure_metadata,
)
from testing.mock_ran_agent.pure_agent import PureAgentPolicy
from testing.mock_ran_agent.pure_policy import build_demo_pure_policy
from testing.mock_ran_agent.pure_target_policy import parse_target_segments
from testing.mock_ran_agent.server_executor import _report_metadata


def _context(
    text: str,
    *,
    task: Task | None = None,
    task_id: str | None = None,
    context_id: str | None = None,
) -> RequestContext:
    """Build one inbound pure A2A request context."""
    message = Message(
        message_id="pure-1",
        role=Role.ROLE_USER,
        context_id=context_id or "ctx-pure",
    )
    if task is not None:
        message.task_id = task.id
    message.parts.add(text=text)
    call_context = ServerCallContext(
        state={},
        user=UnauthenticatedUser(),
        requested_extensions=set(),
    )
    return RequestContext(
        call_context=call_context,
        request=SendMessageRequest(message=message),
        task_id=task_id or (task.id if task is not None else None),
        context_id=context_id or (task.context_id if task is not None else None),
        task=task,
    )


def _handler(served_region: str = "") -> PureTaskHandler:
    return PureTaskHandler(
        policy=build_demo_pure_policy(LANGUAGE_EN),
        language=LANGUAGE_EN,
        max_rounds=3,
        served_region=served_region,
    )


def _agent_handler(
    served_region: str = "A2ATestRegion",
    *,
    empty_input_enabled: bool = False,
    empty_input_after: int = 0,
    extra_served_regions: tuple[str, ...] = (),
) -> PureTaskHandler:
    """Build a handler with the deterministic (model-free) variant of the live policy."""
    return PureTaskHandler(
        policy=PureAgentPolicy(
            model=None,
            served_region=served_region,
            language=LANGUAGE_EN,
            extra_served_regions=extra_served_regions,
        ),
        language=LANGUAGE_EN,
        max_rounds=3,
        served_region=served_region,
        empty_input_enabled=empty_input_enabled,
        empty_input_after=empty_input_after,
        extra_served_regions=extra_served_regions,
    )


def _settled_task() -> Task:
    """Build the accepted Task one pure Modify continues."""
    task = Task(id="task-settled", context_id="ctx-pure")
    task.status.state = TaskState.TASK_STATE_WORKING
    return task


async def test_a_complete_request_is_handed_to_the_executor() -> None:
    handler = _handler()
    context = _context(EXAMPLE_REQUESTS[SCENARIO_NIGHT]["en-US"])

    outcome = await handler.handle(context)

    assert outcome.short_circuit is False
    assert outcome.task_request is context
    assert outcome.input_required_task is None


async def test_a_missing_target_opens_an_input_required_task() -> None:
    handler = _handler()

    outcome = await handler.handle(_context(EXAMPLE_REQUESTS[SCENARIO_INFORMATION]["en-US"]))

    task = outcome.input_required_task
    assert task is not None
    assert task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
    assert task.status.message.parts[0].text.startswith(
        "The request does not define the time-segmented guaranteed throughput target"
    )
    pure = handler.state_for(task.id)
    assert pure is not None
    assert pure.kind == "information"
    assert pure.round == 1


async def test_an_information_answer_resumes_with_the_negotiated_target() -> None:
    handler = _handler()
    first = await handler.handle(_context(EXAMPLE_REQUESTS[SCENARIO_INFORMATION]["en-US"]))
    task = first.input_required_task
    assert task is not None

    outcome = await handler.handle(
        _context(
            pure_base_target(LANGUAGE_EN),
            task=task,
            task_id=task.id,
            context_id=task.context_id,
        )
    )

    assert outcome.short_circuit is False
    assert outcome.resume_prompt is not None
    assert "Negotiated guaranteed throughput target" in outcome.resume_prompt
    assert pure_base_target(LANGUAGE_EN) in outcome.resume_prompt
    assert handler.state_for(task.id) is None


async def test_an_overlapping_target_opens_a_target_negotiation() -> None:
    handler = _handler()

    outcome = await handler.handle(_context(EXAMPLE_REQUESTS[SCENARIO_TARGET]["en-US"]))

    task = outcome.input_required_task
    assert task is not None
    assert task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
    pure = handler.state_for(task.id)
    assert pure is not None
    assert pure.kind == "target"
    assert pure.proposed_target == pure_corrected_target(LANGUAGE_EN)


async def test_a_pure_modify_is_inspected_like_a_create() -> None:
    """A follow-up is a new business request: an overlap in it must still be negotiated."""
    handler = _handler()
    task = _settled_task()

    outcome = await handler.handle(
        _context(
            "Overlapping guarantee windows: {08:00-12:00,10Mbps}, {11:00-18:00,5Mbps}.",
            task=task,
            task_id=task.id,
            context_id=task.context_id,
        )
    )

    assert outcome.input_required_task is not None
    assert outcome.input_required_task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
    state = handler.state_for(task.id)
    assert state is not None
    assert state.kind == "target"


async def test_a_complete_pure_modify_is_executed_on_the_existing_task() -> None:
    """A Modify that needs no negotiation must run, not answer with the Task's current snapshot."""
    handler = _handler()
    task = _settled_task()
    text = "Modify Region A: guarantee {08:00-12:00,10Mbps} and {12:00-18:00,5Mbps}."

    outcome = await handler.handle(
        _context(text, task=task, task_id=task.id, context_id=task.context_id)
    )

    assert outcome.input_required_task is None
    assert outcome.task_request is not None
    assert outcome.resume_prompt is None
    assert outcome.modify_prompt == text


async def test_an_unserved_region_opens_an_information_question() -> None:
    handler = _handler(served_region="A2ATestRegion")

    outcome = await handler.handle(
        _context(
            "Enable energy saving in Region Z. Guarantee {00:00-07:00,2Mbps}."
        )
    )

    task = outcome.input_required_task
    assert task is not None
    assert task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
    state = handler.state_for(task.id)
    assert state is not None
    assert state.kind == "region"


async def test_the_configured_region_is_served_on_the_pure_hop() -> None:
    handler = _handler(served_region="A2ATestRegion")

    outcome = await handler.handle(
        _context(
            "Enable energy saving in A2ATestRegion. The guaranteed rate is "
            "{00:00-07:00,2Mbps}, {07:00-18:00,10Mbps}, {18:00-24:00,2Mbps}."
        )
    )

    assert outcome.input_required_task is None
    assert outcome.task_request is not None


async def test_a_variant_of_the_configured_region_is_not_served() -> None:
    """A variant of the configured region is a different region, not an alias."""
    handler = _handler(served_region="A2ATestRegion")

    outcome = await handler.handle(
        _context(
            "Enable energy saving in A2ATestRegion3. "
            "The guaranteed rate is {00:00-07:00,2Mbps}."
        )
    )

    task = outcome.input_required_task
    assert task is not None
    state = handler.state_for(task.id)
    assert state is not None
    assert state.kind == "region"
    question = task.status.message.parts[0].text
    assert "A2ATestRegion3" in question
    assert "Served areas: A2ATestRegion;" in question


async def test_a_pure_modify_naming_an_unserved_region_opens_the_question() -> None:
    handler = _handler(served_region="A2ATestRegion")
    task = _settled_task()

    outcome = await handler.handle(
        _context(
            "Modify Region Z: guarantee {08:00-12:00,10Mbps}.",
            task=task,
            task_id=task.id,
            context_id=task.context_id,
        )
    )

    assert outcome.input_required_task is not None
    state = handler.state_for(task.id)
    assert state is not None
    assert state.kind == "region"


async def test_a_region_answer_naming_a_served_area_resumes() -> None:
    handler = _handler(served_region="A2ATestRegion")
    first = await handler.handle(
        _context("Enable energy saving in Region Z. Guarantee {00:00-07:00,2Mbps}.")
    )
    task = first.input_required_task
    assert task is not None

    outcome = await handler.handle(
        _context(
            "The region is Region A.",
            task=task,
            task_id=task.id,
            context_id=task.context_id,
        )
    )

    assert outcome.short_circuit is False
    assert outcome.resume_prompt is not None
    assert "Negotiated region (authoritative): The region is Region A." in outcome.resume_prompt
    assert handler.state_for(task.id) is None


async def test_a_region_answer_naming_an_unserved_area_asks_again() -> None:
    """The client's answer is checked against the served catalog, exactly like A2A-T."""
    handler = _handler(served_region="A2ATestRegion")
    first = await handler.handle(
        _context("Enable energy saving in Region Z. Guarantee {00:00-07:00,2Mbps}.")
    )
    task = first.input_required_task
    assert task is not None

    outcome = await handler.handle(
        _context(
            "The region is Region Z.",
            task=task,
            task_id=task.id,
            context_id=task.context_id,
        )
    )

    retried = outcome.input_required_task
    assert retried is not None
    state = handler.state_for(task.id)
    assert state is not None
    assert state.round == 2
    question = retried.status.message.parts[0].text
    assert "Region Z" in question
    assert "Served areas: A2ATestRegion;" in question


async def test_a_region_answer_that_names_no_area_asks_again() -> None:
    handler = _handler(served_region="A2ATestRegion")
    first = await handler.handle(
        _context("Enable energy saving in Region Z. Guarantee {00:00-07:00,2Mbps}.")
    )
    task = first.input_required_task
    assert task is not None

    outcome = await handler.handle(
        _context(
            "Please provide the available value.",
            task=task,
            task_id=task.id,
            context_id=task.context_id,
        )
    )

    assert outcome.input_required_task is not None


async def test_a_region_negotiation_rejects_after_the_round_budget() -> None:
    handler = _handler(served_region="A2ATestRegion")
    first = await handler.handle(
        _context("Enable energy saving in Region Z. Guarantee {00:00-07:00,2Mbps}.")
    )
    task = first.input_required_task
    assert task is not None

    outcome = first
    for _ in range(3):
        outcome = await handler.handle(
            _context(
                "The region is Region Z.",
                task=task,
                task_id=task.id,
                context_id=task.context_id,
            )
        )
        if outcome.input_required_task is not None:
            task = outcome.input_required_task

    assert outcome.terminal_task is not None
    assert outcome.terminal_task.status.state == TaskState.TASK_STATE_REJECTED
    assert handler.state_for(task.id) is None


async def test_a_prose_target_with_overlapping_windows_opens_a_target_negotiation() -> None:
    """The corpus writes its target in prose ("10 Mbit/s from 08:00 to 12:00")."""
    handler = _handler()
    task = _settled_task()

    outcome = await handler.handle(
        _context(
            "The guaranteed bandwidth needs to be modified to 10 Mbit/s from 08:00 to 12:00 "
            "and 5 Mbit/s from 11:00 to 18:00.",
            task=task,
            task_id=task.id,
            context_id=task.context_id,
        )
    )

    task = outcome.input_required_task
    assert task is not None
    state = handler.state_for(task.id)
    assert state is not None
    assert state.kind == "target"


async def test_a_prose_long_outage_opens_a_feasibility_question() -> None:
    handler = _handler()
    task = _settled_task()

    outcome = await handler.handle(
        _context(
            "Due to a power outage from 08:00 to 18:00 on Day 2, modify the guaranteed "
            "throughput to 10 Mbps.",
            task=task,
            task_id=task.id,
            context_id=task.context_id,
        )
    )

    task = outcome.input_required_task
    assert task is not None
    state = handler.state_for(task.id)
    assert state is not None
    assert state.kind == "feasibility"


async def test_a_feasibility_answer_above_the_floor_asks_again_and_the_floor_resolves() -> None:
    handler = _handler()
    settled = _settled_task()
    first = await handler.handle(
        _context(
            "Due to a power outage from 08:00 to 18:00 on Day 2, modify the guaranteed "
            "throughput to 10 Mbps.",
            task=settled,
            task_id=settled.id,
            context_id=settled.context_id,
        )
    )
    task = first.input_required_task
    assert task is not None

    still_high = await handler.handle(
        _context(
            "OK, lower the guaranteed throughput to 5Mbps during the outage.",
            task=task,
            task_id=task.id,
            context_id=task.context_id,
        )
    )
    assert still_high.input_required_task is task

    resolved = await handler.handle(
        _context(
            "Lower the guaranteed throughput to 2Mbps during the outage.",
            task=task,
            task_id=task.id,
            context_id=task.context_id,
        )
    )
    assert resolved.modify_prompt is not None
    assert "2Mbps" in resolved.modify_prompt


async def test_a_counter_proposal_gets_a_second_proposal_then_resolves() -> None:
    handler = _handler()
    first = await handler.handle(_context(EXAMPLE_REQUESTS[SCENARIO_TARGET]["en-US"]))
    task = first.input_required_task
    assert task is not None

    counter = await handler.handle(
        _context(
            pure_answer_for(KIND_TARGET, 1, LANGUAGE_EN),
            task=task,
            task_id=task.id,
            context_id=task.context_id,
        )
    )
    assert counter.input_required_task is task
    state = handler.state_for(task.id)
    assert state is not None
    assert state.round == 2

    resolved = await handler.handle(
        _context(
            pure_answer_for(KIND_TARGET, 2, LANGUAGE_EN),
            task=task,
            task_id=task.id,
            context_id=task.context_id,
        )
    )
    assert resolved.resume_prompt is not None
    assert pure_corrected_target(LANGUAGE_EN) in resolved.resume_prompt


async def test_the_round_budget_rejects_a_non_converging_negotiation() -> None:
    handler = _handler()
    first = await handler.handle(_context(EXAMPLE_REQUESTS[SCENARIO_TARGET]["en-US"]))
    task = first.input_required_task
    assert task is not None

    outcome = first
    for _ in range(3):
        outcome = await handler.handle(
            _context(
                "{00:00~06:00,10Mbps}, {05:00~12:00,20Mbps}",
                task=task,
                task_id=task.id,
                context_id=task.context_id,
            )
        )

    assert outcome.terminal_task is not None
    assert outcome.terminal_task.status.state == TaskState.TASK_STATE_REJECTED


def test_pure_report_metadata_carries_no_a2a_t_keys() -> None:
    metadata = _report_metadata(
        _context(EXAMPLE_REQUESTS[SCENARIO_NIGHT]["en-US"]),
        "summary",
        None,
        pure=True,
    )

    assert TASK_T_EXTENSION_URI not in metadata
    assert "templateUri" not in metadata
    assert "negotiationContext" not in metadata


def test_a_counter_decision_renders_its_counter_proposal() -> None:
    decision = NegotiationDecision(action="counter", rationale="Use a non-overlapping target.")

    assert render_pure_answer(decision) == "Use a non-overlapping target."


def test_an_accept_decision_renders_the_negotiated_target() -> None:
    decision = NegotiationDecision(
        action="accept",
        rationale="Accepted.",
        filled_params={"guaranteedThroughputTarget": "{00:00~06:00,30Mbps}"},
    )

    assert render_pure_answer(decision) == "Set the guaranteed throughput targets: {00:00~06:00,30Mbps}."


def test_a_reject_decision_renders_its_rationale() -> None:
    decision = NegotiationDecision(action="reject", rationale="The target is not feasible.")

    assert render_pure_answer(decision) == "The target is not feasible."


def test_the_vendor_target_notation_parses_for_the_overlap_check() -> None:
    """``{08:00-18:00: 2Mbps}`` is the notation the vendor Task-T carries; it must parse here."""
    segments = parse_target_segments("Time-segmented rate guarantee target: {08:00-18:00: 2Mbps}.")

    assert [(segment.start, segment.end, f"{segment.rate_mbps:g}") for segment in segments] == [
        ("08:00", "18:00", "2")
    ]


async def test_a_request_naming_no_region_opens_the_missing_region_question() -> None:
    """The vendor asks for the region; the answer from the client conditions is authoritative."""
    handler = _agent_handler()

    outcome = await handler.handle(
        _context(
            "Implement energy-saving and set the guaranteed throughput targets: "
            "00:00-08:00→2Mbps, 08:00-24:00→10Mbps."
        )
    )

    task = outcome.input_required_task
    assert task is not None
    assert task.status.message.parts[0].text == MISSING_REGION_QUESTION
    state = handler.state_for(task.id)
    assert state is not None
    assert state.kind == "region"
    assert state.accept_any_region is True

    resolved = await handler.handle(
        _context(
            "The region is A2ATestRegion1.",
            task=task,
            task_id=task.id,
            context_id=task.context_id,
        )
    )

    assert resolved.resume_prompt is not None
    assert "A2ATestRegion1" in resolved.resume_prompt
    assert handler.state_for(task.id) is None


async def test_an_unsupported_rat_asks_until_the_answer_names_a_supported_one() -> None:
    handler = _agent_handler()
    first = await handler.handle(
        _context(
            "Implement energy-saving in A2ATestRegion region for 2G. Set the guaranteed "
            "throughput targets: 00:00-08:00→2Mbps, 08:00-24:00→10Mbps."
        )
    )
    task = first.input_required_task
    assert task is not None
    assert task.status.message.parts[0].text == RAT_QUESTION
    state = handler.state_for(task.id)
    assert state is not None
    assert state.kind == "rat"

    again = await handler.handle(
        _context("Use the default.", task=task, task_id=task.id, context_id=task.context_id)
    )
    retried = again.input_required_task
    assert retried is not None
    assert retried.status.message.parts[0].text == RAT_QUESTION

    resolved = await handler.handle(
        _context(
            "The RAT of the energy saving cell is NR.",
            task=task,
            task_id=task.id,
            context_id=task.context_id,
        )
    )
    assert resolved.resume_prompt is not None
    assert "RAT is NR" in resolved.resume_prompt
    assert handler.state_for(task.id) is None


async def test_the_feasibility_question_is_the_vendor_sentence() -> None:
    handler = _agent_handler()
    settled = _settled_task()

    outcome = await handler.handle(
        _context(
            "Due to a power outage from 08:00 to 18:00 on Day 2, modify the guaranteed "
            "throughput to 10 Mbps.",
            task=settled,
            task_id=settled.id,
            context_id=settled.context_id,
        )
    )

    task = outcome.input_required_task
    assert task is not None
    assert task.status.message.parts[0].text == (
        "Not feasible, please confirm.\n"
        "The current rate target is 10 Mbps during 08:00-18:00.\n"
        "Please provide the rate and time range in HH:MM-HH:MM format that you would like to use."
    )
    assert pure_metadata(task).get("phase") == "feasibility"


async def test_a_target_negotiation_that_turns_infeasible_tags_the_feasibility_phase() -> None:
    """The retry question must be tagged feasibility; otherwise the client corrects a target."""
    handler = _agent_handler()
    settled = _settled_task()
    first = await handler.handle(
        _context(
            "Because LTE_RF_1039 and NRDT_Peru_102_63_21_15 in the A2ATestRegion zone "
            "experienced a power outage from 08:00 to 18:00 on the second day, the guaranteed "
            "bandwidth needs to be modified to 10 Mbit/s from 08:00 to 12:00 and 5 Mbit/s "
            "from 10:00 to 18:00.",
            task=settled,
            task_id=settled.id,
            context_id=settled.context_id,
        )
    )
    task = first.input_required_task
    assert task is not None
    state = handler.state_for(task.id)
    assert state is not None
    assert state.kind == "target"
    assert state.overlap_origin is True

    corrected = await handler.handle(
        _context(
            "Set the guaranteed throughput targets: 08:00-12:00→10Mbps,12:00-18:00→5Mbps.",
            task=task,
            task_id=task.id,
            context_id=task.context_id,
        )
    )
    retried = corrected.input_required_task
    assert retried is not None
    assert retried.status.message.parts[0].text == (
        "Not feasible, please confirm.\n"
        "Current targets:\n"
        "- 10 Mbps from 08:00 to 12:00\n"
        "- 5 Mbps from 12:00 to 18:00\n"
        "Please confirm whether you still want to proceed with these targets, or provide "
        "adjusted rates/time ranges that are feasible."
    )
    assert pure_metadata(retried).get("phase") == "feasibility"


async def test_the_empty_input_quirk_keeps_the_task_input_required() -> None:
    handler = _agent_handler(empty_input_enabled=True)
    settled = _settled_task()
    first = await handler.handle(
        _context(
            "Because LTE_RF_1039 and NRDT_Peru_102_63_21_15 in the A2ATestRegion zone "
            "experienced a power outage from 08:00 to 18:00 on the second day, the guaranteed "
            "bandwidth needs to be modified to 10 Mbit/s from 08:00 to 12:00 and 5 Mbit/s "
            "from 10:00 to 18:00.",
            task=settled,
            task_id=settled.id,
            context_id=settled.context_id,
        )
    )
    task = first.input_required_task
    assert task is not None

    answers = (
        "Set the guaranteed throughput targets: 08:00-12:00→10Mbps,12:00-18:00→5Mbps.",
        "Set the guaranteed throughput targets: 08:00-12:00→5Mbps,12:00-18:00→5Mbps.",
        "Set the guaranteed throughput targets: 08:00-12:00→2Mbps,12:00-18:00→2Mbps.",
    )
    outcome = first
    for answer in answers:
        outcome = await handler.handle(
            _context(answer, task=task, task_id=task.id, context_id=task.context_id)
        )
        if outcome.input_required_task is not None:
            task = outcome.input_required_task

    final = outcome.input_required_task
    assert final is not None
    assert final.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
    assert final.status.message.parts[0].text == ""
    assert handler.state_for(task.id) is not None


async def test_the_empty_input_quirk_can_fire_after_a_configured_answer_count() -> None:
    handler = _agent_handler(empty_input_enabled=True, empty_input_after=1)
    settled = _settled_task()
    first = await handler.handle(
        _context(
            "Because LTE_RF_1039 and NRDT_Peru_102_63_21_15 in the A2ATestRegion zone "
            "experienced a power outage from 08:00 to 18:00 on the second day, the guaranteed "
            "bandwidth needs to be modified to 10 Mbit/s from 08:00 to 12:00 and 5 Mbit/s "
            "from 10:00 to 18:00.",
            task=settled,
            task_id=settled.id,
            context_id=settled.context_id,
        )
    )
    task = first.input_required_task
    assert task is not None

    outcome = await handler.handle(
        _context(
            "Set the guaranteed throughput targets: 08:00-12:00→10Mbps,12:00-18:00→5Mbps.",
            task=task,
            task_id=task.id,
            context_id=task.context_id,
        )
    )

    final = outcome.input_required_task
    assert final is not None
    assert final.status.message.parts[0].text == ""


async def test_an_aggressiveness_objective_asks_for_the_value_and_resolves() -> None:
    handler = _agent_handler()

    outcome = await handler.handle(
        _context(
            "Implement energy saving in the A2ATestRegion region during the 19:00 to 22:00 "
            "time window, with the objective to maximize kpi assurance."
        )
    )

    task = outcome.input_required_task
    assert task is not None
    assert task.status.message.parts[0].text == (
        "The request does not state the energy saving aggressiveness. "
        "Please provide it (Aggressive or Conservative)."
    )
    assert pure_metadata(task).get("phase") == "information"

    resolved = await handler.handle(
        _context(
            "The energy saving aggressiveness is Conservative.",
            task=task,
            task_id=task.id,
            context_id=task.context_id,
        )
    )

    assert resolved.resume_prompt is not None
    assert "aggressiveness is Conservative" in resolved.resume_prompt
    assert handler.state_for(task.id) is None


async def test_an_extra_served_region_skips_the_confirmation_question() -> None:
    """The verification run can declare a variant of the configured region as served (case 68)."""
    handler = _agent_handler(extra_served_regions=("A2ATestRegion1",))
    settled = _settled_task()
    first = await handler.handle(
        _context(
            "A power outage will occur from 08:00 to 12:00 tomorrow, affecting "
            "Chengdu_BTS5900_NE1654 in the A2ATestRegion1 area. The guaranteed rate targets "
            "need to be adjusted from 08:00 to 12:00.",
            task=settled,
            task_id=settled.id,
            context_id=settled.context_id,
        )
    )
    task = first.input_required_task
    assert task is not None
    assert pure_metadata(task).get("phase") == "information"

    resolved = await handler.handle(
        _context(
            "Set the guaranteed throughput targets: {08:00-12:00,10Mbps}.",
            task=task,
            task_id=task.id,
            context_id=task.context_id,
        )
    )

    assert resolved.resume_prompt is not None or resolved.modify_prompt is not None
    assert handler.state_for(task.id) is None


async def test_a_vague_site_reference_asks_for_the_list_then_checks_feasibility() -> None:
    handler = _agent_handler()
    settled = _settled_task()

    first = await handler.handle(
        _context(
            "Modify the energy-saving plan for LTE_81255_Lampsite, BTS59005G101_246_11_8, "
            "and a few others in A2ATestRegion region. There will be a power outage from "
            "00:00 to 05:00 tomorrow. Set the throughput rate guarantee to 5Mbps during the "
            "outage.",
            task=settled,
            task_id=settled.id,
            context_id=settled.context_id,
        )
    )

    task = first.input_required_task
    assert task is not None
    assert task.status.message.parts[0].text == MISSING_SITE_QUESTION.format(
        reference="a few others"
    )
    assert pure_metadata(task).get("phase") == "information"

    second = await handler.handle(
        _context(
            "The sites are LTE_81255_Lampsite、BTS59005G101_246_11_8 and LTE_RF_1039 in "
            "A2ATestRegion area.",
            task=task,
            task_id=task.id,
            context_id=task.context_id,
        )
    )

    feasibility = second.input_required_task
    assert feasibility is not None
    assert feasibility.status.message.parts[0].text.startswith(
        "Not feasible, please confirm.\nThe current rate target is 5 Mbps during 00:00-05:00."
    )
    assert pure_metadata(feasibility).get("phase") == "feasibility"

    resolved = await handler.handle(
        _context(
            "LTE_81255_Lampsite、BTS59005G101_246_11_8 and LTE_RF_1039 needs 2Mbps.",
            task=feasibility,
            task_id=feasibility.id,
            context_id=feasibility.context_id,
        )
    )

    assert resolved.modify_prompt is not None
    assert "LTE_RF_1039" in resolved.modify_prompt
    assert handler.state_for(task.id) is None


async def test_a_multi_region_request_asks_for_one_region_and_accepts_the_answer() -> None:
    handler = _agent_handler()

    outcome = await handler.handle(
        _context(
            "Enable energy saving in A2ATestRegion, A2ATestRegion2, and A2ATestRegion3. The "
            "guaranteed rates in each time segment are as follows: 00:00-07:00: 2 Mbit/s; "
            "07:00-18:00: 10 Mbit/s; 18:00-24:00: 2 Mbit/s."
        )
    )

    task = outcome.input_required_task
    assert task is not None
    assert task.status.message.parts[0].text == MULTI_REGION_QUESTION.format(
        regions="A2ATestRegion,A2ATestRegion2,A2ATestRegion3"
    )
    state = handler.state_for(task.id)
    assert state is not None
    assert state.kind == "region"
    assert state.accept_any_region is True

    resolved = await handler.handle(
        _context(
            "The region is A2ATestRegion1.",
            task=task,
            task_id=task.id,
            context_id=task.context_id,
        )
    )

    assert resolved.resume_prompt is not None
    assert "A2ATestRegion1" in resolved.resume_prompt
    assert handler.state_for(task.id) is None


async def test_compact_catalogue_region_names_count_as_several_regions() -> None:
    """``RegionA``/``RegionB`` are catalogue names, not ignored aliases (case 92)."""
    handler = _agent_handler()

    outcome = await handler.handle(
        _context(
            "Enable energy saving in A2ATestRegion, RegionA, and RegionB. The guaranteed "
            "rates in each time segment are as follows: 00:00-07:00: 2 Mbit/s; 07:00-18:00: "
            "10 Mbit/s; 18:00-24:00: 2 Mbit/s."
        )
    )

    task = outcome.input_required_task
    assert task is not None
    assert task.status.message.parts[0].text == MULTI_REGION_QUESTION.format(
        regions="A2ATestRegion,RegionA,RegionB"
    )

    resolved = await handler.handle(
        _context(
            "The region is A2ATestRegion.",
            task=task,
            task_id=task.id,
            context_id=task.context_id,
        )
    )

    assert resolved.resume_prompt is not None
    assert handler.state_for(task.id) is None


async def test_the_vendor_echoes_the_current_targets_on_each_infeasible_round() -> None:
    """Case 28 vendor flow: overlap list, then Not feasible echoing the current targets."""
    handler = _agent_handler()
    settled = _settled_task()
    first = await handler.handle(
        _context(
            "Because LTE_RF_1039 and NRDT_Peru_102_63_21_15 in the A2ATestRegion zone "
            "experienced a power outage from 08:00 to 18:00 on the second day, the guaranteed "
            "bandwidth for LTE_RF_1039 and NRDT_Peru_102_63_21_15 needs to be modified to "
            "10 Mbit/s from 08:00 to 12:00 and 5 Mbit/s from 11:00 to 18:00.",
            task=settled,
            task_id=settled.id,
            context_id=settled.context_id,
        )
    )
    task = first.input_required_task
    assert task is not None
    assert task.status.message.parts[0].text.startswith(
        "Overlapping time periods in the rate guarantee target"
    )
    assert (
        "Current conflicting targets:\n"
        "- 10 Mbps from 08:00 to 12:00\n"
        "- 5 Mbps from 11:00 to 18:00" in task.status.message.parts[0].text
    )

    second = await handler.handle(
        _context(
            "The corrected rate guarantee target is: 10 Mbps from 08:00-11:00; "
            "5 Mbps from 11:00-18:00.",
            task=task,
            task_id=task.id,
            context_id=task.context_id,
        )
    )
    retried = second.input_required_task
    assert retried is not None
    assert retried.status.message.parts[0].text == (
        "Not feasible, please confirm.\n"
        "Current targets:\n"
        "- 10 Mbps from 08:00 to 11:00\n"
        "- 5 Mbps from 11:00 to 18:00\n"
        "Please confirm whether you still want to proceed with these targets, or provide "
        "adjusted rates/time ranges that are feasible."
    )

    third = await handler.handle(
        _context(
            "The corrected rate guarantee target is: 5 Mbps from 08:00-11:00; "
            "5 Mbps from 11:00-18:00.",
            task=retried,
            task_id=retried.id,
            context_id=retried.context_id,
        )
    )
    retried_again = third.input_required_task
    assert retried_again is not None
    assert (
        "- 5 Mbps from 08:00 to 11:00\n- 5 Mbps from 11:00 to 18:00"
        in retried_again.status.message.parts[0].text
    )

    final = await handler.handle(
        _context(
            "The corrected rate guarantee target is: 2 Mbps from 08:00-11:00; "
            "2 Mbps from 11:00-18:00.",
            task=retried_again,
            task_id=retried_again.id,
            context_id=retried_again.context_id,
        )
    )
    assert final.modify_prompt is not None


async def test_the_vendor_expands_a_single_rate_over_the_outage_windows() -> None:
    """Case 30 vendor flow: the current rate is echoed per outage window on each round."""
    handler = _agent_handler()
    settled = _settled_task()
    first = await handler.handle(
        _context(
            "Due to power outages at LTE_RF_1039 and NRDT_Peru_102_63_21_15 in the "
            "A2ATestRegion area from 08:00 to 10:00 and from 15:00 to 18:00 on the second day, "
            "the guaranteed bandwidth for LTE_RF_1039 and NRDT_Peru_102_63_21_15 during the "
            "power outage period needs to be modified to 15 Mbps.",
            task=settled,
            task_id=settled.id,
            context_id=settled.context_id,
        )
    )
    task = first.input_required_task
    assert task is not None
    assert task.status.message.parts[0].text == (
        "Not feasible, please confirm.\n"
        "The current rate target is 15 Mbps during 08:00-10:00 and 15 Mbps during 15:00-18:00.\n"
        "Please provide the rate and time range in HH:MM-HH:MM format that you would like to use."
    )

    second = await handler.handle(
        _context(
            "Lower the guaranteed throughput target to 10Mbps for both LTE_RF_1039 and "
            "NRDT_Peru_102_63_21_15 during the outage windows 08:00-10:00 and 15:00-18:00 on "
            "the second day.",
            task=task,
            task_id=task.id,
            context_id=task.context_id,
        )
    )
    retried = second.input_required_task
    assert retried is not None
    assert (
        "The current rate target is 10 Mbps during 08:00-10:00 and 10 Mbps during 15:00-18:00."
        in retried.status.message.parts[0].text
    )


async def test_answers_that_quote_the_old_rate_in_prose_do_not_resurrect_the_overlap() -> None:
    """Case 28 wire answers: "from 10Mbps to 5Mbps" and "earlier 10Mbps entry ... dropped"."""
    handler = _agent_handler()
    settled = _settled_task()
    first = await handler.handle(
        _context(
            "Because LTE_RF_1039 and NRDT_Peru_102_63_21_15 in the A2ATestRegion zone "
            "experienced a power outage from 08:00 to 18:00 on the second day, the guaranteed "
            "bandwidth for LTE_RF_1039 and NRDT_Peru_102_63_21_15 needs to be modified to "
            "10 Mbit/s from 08:00 to 12:00 and 5 Mbit/s from 11:00 to 18:00.",
            task=settled,
            task_id=settled.id,
            context_id=settled.context_id,
        )
    )
    task = first.input_required_task
    assert task is not None

    r1 = await handler.handle(
        _context(
            "To resolve the overlap from 11:00 to 12:00, use the non-overlapping target "
            "10Mbps from 08:00 to 11:00 and 5Mbps from 11:00 to 18:00; the overlapping hour "
            "is assigned to the lower 5Mbps target.",
            task=task,
            task_id=task.id,
            context_id=task.context_id,
        )
    )
    task = r1.input_required_task
    assert task is not None
    assert task.status.message.parts[0].text.startswith("Not feasible, please confirm.")
    assert "- 10 Mbps from 08:00 to 11:00\n- 5 Mbps from 11:00 to 18:00" in (
        task.status.message.parts[0].text
    )

    r2 = await handler.handle(
        _context(
            "Lower the 08:00-11:00 segment from 10Mbps to 5Mbps, keeping 11:00-18:00 at "
            "5Mbps, for a target of 5Mbps from 08:00 to 11:00 and 5Mbps from 11:00 to 18:00.",
            task=task,
            task_id=task.id,
            context_id=task.context_id,
        )
    )
    task = r2.input_required_task
    assert task is not None
    assert task.status.message.parts[0].text.startswith("Not feasible, please confirm.")
    assert "- 5 Mbps from 08:00 to 11:00\n- 5 Mbps from 11:00 to 18:00" in (
        task.status.message.parts[0].text
    )
    assert pure_metadata(task).get("phase") == "feasibility"

    final = await handler.handle(
        _context(
            "Lower the guaranteed throughput target to 2Mbps for both sites during the "
            "outage windows 08:00-11:00 and 11:00-18:00 on the second day.",
            task=task,
            task_id=task.id,
            context_id=task.context_id,
        )
    )
    assert final.modify_prompt is not None


async def test_the_per_site_case_29_flow_converges_in_three_feasibility_rounds() -> None:
    """Case 29: per-site rates over the same window are feasibility, not an overlap."""
    handler = _agent_handler()
    settled = _settled_task()
    first = await handler.handle(
        _context(
            "Due to a power outage at LTE_RF_1039 and NRDT_Peru_102_63_21_15 in the "
            "A2ATestRegion area from 08:00 to 18:00 on the second day, the guaranteed bandwidth "
            "of LTE_RF_1039 needs to be changed to 15 Mbit/s from 08:00 to 18:00, and the "
            "guaranteed bandwidth of NRDT_Peru_102_63_21_15 needs to be changed to 2 Mbit/s "
            "from 08:00 to 18:00.",
            task=settled,
            task_id=settled.id,
            context_id=settled.context_id,
        )
    )
    task = first.input_required_task
    assert task is not None
    text = task.status.message.parts[0].text
    assert text.startswith("Not feasible, please confirm.")
    assert "- 15 Mbps from 08:00 to 18:00\n- 2 Mbps from 08:00 to 18:00" in text
    assert pure_metadata(task).get("phase") == "feasibility"

    for rate in ("10", "5"):
        step = await handler.handle(
            _context(
                f"Lower the guaranteed throughput target for LTE_RF_1039 to {rate}Mbps during "
                "the outage.",
                task=task,
                task_id=task.id,
                context_id=task.context_id,
            )
        )
        task = step.input_required_task
        assert task is not None
        assert f"The current rate target is {rate} Mbps during 08:00-18:00." in (
            task.status.message.parts[0].text
        )

    final = await handler.handle(
        _context(
            "Lower the guaranteed throughput target for LTE_RF_1039 to 2Mbps during the outage.",
            task=task,
            task_id=task.id,
            context_id=task.context_id,
        )
    )
    assert final.modify_prompt is not None
    assert "{08:00-18:00,2Mbps}" in final.modify_prompt


async def test_the_setup_template_flow_resolves_rate_only_ladder_answers(monkeypatch) -> None:
    """Yellow-zone case 28 with the "Current setup / Proposed rates" template.

    The client answers the feasibility echo with rate-only ladder steps ("during the
    outage"); each step must lower the echoed windows, not the full day.
    """
    monkeypatch.setenv("A2AT_SAMPLE_MOCK_PURE_FEASIBILITY_TEMPLATE", "setup")
    handler = _agent_handler()
    settled = _settled_task()
    first = await handler.handle(
        _context(
            "Because LTE_RF_1039 and NRDT_Peru_102_63_21_15 in the A2ATestRegion zone "
            "experienced a power outage from 08:00 to 18:00 on the second day, the guaranteed "
            "bandwidth for LTE_RF_1039 and NRDT_Peru_102_63_21_15 needs to be modified to "
            "10 Mbit/s from 08:00 to 12:00 and 5 Mbit/s from 11:00 to 18:00.",
            task=settled,
            task_id=settled.id,
            context_id=settled.context_id,
        )
    )
    overlap = first.input_required_task
    assert overlap is not None

    second = await handler.handle(
        _context(
            "The corrected rate guarantee target is: 10 Mbps from 08:00-11:00; "
            "5 Mbps from 11:00-18:00.",
            task=overlap,
            task_id=overlap.id,
            context_id=overlap.context_id,
        )
    )
    task = second.input_required_task
    assert task is not None
    text = task.status.message.parts[0].text
    assert "Current setup:\n- Sites: LTE_RF_1039, NRDT_Peru_102_63_21_15\n" in text
    assert "  - 10 Mbps from 08:00–11:00\n  - 5 Mbps from 11:00–18:00" in text
    assert pure_metadata(task).get("phase") == "feasibility"

    third = await handler.handle(
        _context(
            "Lower the guaranteed throughput target to 5Mbps during the outage.",
            task=task,
            task_id=task.id,
            context_id=task.context_id,
        )
    )
    retried = third.input_required_task
    assert retried is not None
    assert "  - 5 Mbps from 08:00–11:00\n  - 5 Mbps from 11:00–18:00" in (
        retried.status.message.parts[0].text
    )

    final = await handler.handle(
        _context(
            "Lower the guaranteed throughput target to 2Mbps during the outage.",
            task=retried,
            task_id=retried.id,
            context_id=retried.context_id,
        )
    )
    assert final.modify_prompt is not None
    assert "{08:00-11:00,2Mbps}, {11:00-18:00,2Mbps}" in final.modify_prompt


async def test_the_setup_template_flow_expands_case_30_window_answers(monkeypatch) -> None:
    """Yellow-zone case 30: the ladder reply names both outage windows and stays two targets."""
    monkeypatch.setenv("A2AT_SAMPLE_MOCK_PURE_FEASIBILITY_TEMPLATE", "setup")
    handler = _agent_handler()
    settled = _settled_task()
    first = await handler.handle(
        _context(
            "Due to power outages at LTE_RF_1039 and NRDT_Peru_102_63_21_15 in the "
            "A2ATestRegion area from 08:00 to 10:00 and from 15:00 to 18:00 on the second day, "
            "the guaranteed bandwidth for LTE_RF_1039 and NRDT_Peru_102_63_21_15 during the "
            "power outage period needs to be modified to 15 Mbps.",
            task=settled,
            task_id=settled.id,
            context_id=settled.context_id,
        )
    )
    task = first.input_required_task
    assert task is not None
    assert "  - 15 Mbps from 08:00–10:00\n  - 15 Mbps from 15:00–18:00" in (
        task.status.message.parts[0].text
    )

    second = await handler.handle(
        _context(
            "Lower the guaranteed throughput target to 10Mbps during the outage windows "
            "08:00-10:00 and 15:00-18:00.",
            task=task,
            task_id=task.id,
            context_id=task.context_id,
        )
    )
    task = second.input_required_task
    assert task is not None
    assert "  - 10 Mbps from 08:00–10:00\n  - 10 Mbps from 15:00–18:00" in (
        task.status.message.parts[0].text
    )

    third = await handler.handle(
        _context(
            "Lower the guaranteed throughput target to 5Mbps during the outage windows "
            "08:00-10:00 and 15:00-18:00.",
            task=task,
            task_id=task.id,
            context_id=task.context_id,
        )
    )
    task = third.input_required_task
    assert task is not None
    assert "  - 5 Mbps from 08:00–10:00\n  - 5 Mbps from 15:00–18:00" in (
        task.status.message.parts[0].text
    )

    final = await handler.handle(
        _context(
            "Lower the guaranteed throughput target to 2Mbps during the outage windows "
            "08:00-10:00 and 15:00-18:00.",
            task=task,
            task_id=task.id,
            context_id=task.context_id,
        )
    )
    assert final.modify_prompt is not None
    assert "{08:00-10:00,2Mbps}, {15:00-18:00,2Mbps}" in final.modify_prompt
