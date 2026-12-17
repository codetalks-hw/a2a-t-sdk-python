"""Shared simulated-EMS knowledge used by both the A2A-T gate and the pure A2A agent.

The two protocol adapters share the dataset and the business rules, not the Task-T template's
glossary. These tests pin the knowledge layer's facts and findings; the protocol tests then only
check how a conclusion is expressed (Negotiation-T vs standard A2A INPUT_REQUIRED).
"""

from __future__ import annotations

from a2a_t.core.validation_pipeline import FilledParamData
from protocol.negotiation_kind import NegotiationKind
from shared.task_schema import TASK_PARAM_SCHEMA
from testing.mock_ran_agent.ems_knowledge import (
    FEASIBILITY_TEMPLATE_ENV_KEY,
    build_knowledge_catalog,
    check_request_facts,
    feasibility_question,
    parse_answer_facts,
    parse_request_facts,
    requests_aggressiveness,
    setup_feasibility_question,
)
from testing.mock_ran_agent.task_t_precheck import RanDataTaskTPrecheck

_CASE_1 = (
    "Implement energy-saving in A2ATestRegion region, the time range is from 00:00 to 22:00. "
    "Ensuring user experience for 720p video."
)


def test_case_1_needs_the_rate_the_a2a_t_glossary_would_supply() -> None:
    """The A2A-T Task-T template maps "720p" to 2 Mbps; the pure A2A agent has no glossary, so it
    has to ask the operator for the guaranteed rate."""
    facts = parse_request_facts(_CASE_1)

    assert facts.operation == "Create"
    assert facts.region == "A2ATestRegion"
    assert facts.targets == ()
    assert [
        finding.kind for finding in check_request_facts(facts, served_region="A2ATestRegion")
    ] == ["information"]


def test_a_template_phrase_without_a_rate_is_not_a_target() -> None:
    """Words the A2A-T slot schema understands ("DL rate floor", "guaranteed throughput") do not
    make a target for an agent that has no such schema: the rate itself is still missing."""
    facts = parse_request_facts("Set the DL rate floor to 10.")

    assert facts.targets == ()
    assert [finding.kind for finding in check_request_facts(facts)] == ["information"]


def test_a_past_tense_modify_verb_is_still_modify() -> None:
    facts = parse_request_facts(
        "The guaranteed bandwidth needs to be modified to {08:00-18:00,10Mbps}."
    )

    assert facts.operation == "Modify"


def test_a_numeric_segment_is_extracted_as_is() -> None:
    facts = parse_request_facts(
        "Create an energy saving task for Region A with target {08:00-12:00,10Mbps}."
    )

    assert facts.region == "Region A"
    assert [(target.start, target.end, target.rate_mbps) for target in facts.targets] == [
        ("08:00", "12:00", 10.0)
    ]
    assert check_request_facts(facts) == []


def test_rate_first_prose_does_not_invent_a_segment_from_the_next_rate() -> None:
    """A comma before the next rate must not attach that rate to the preceding window."""
    facts = parse_request_facts(
        "Create an energy saving task for A2ATestRegion: guarantee 2Mbps from 00:00 to 07:00, "
        "10Mbps from 07:00 to 18:00 and 20Mbps from 18:00 to 24:00."
    )

    assert [
        (target.start, target.end, target.rate_mbps) for target in facts.targets
    ] == [
        ("00:00", "07:00", 2.0),
        ("07:00", "18:00", 10.0),
        ("18:00", "24:00", 20.0),
    ]
    assert check_request_facts(facts, served_region="A2ATestRegion") == []


def test_a_request_without_a_target_asks_for_one() -> None:
    findings = check_request_facts(
        parse_request_facts("Create an energy saving task for Region A."),
    )

    assert [finding.kind for finding in findings] == ["information"]


def test_overlapping_numeric_targets_open_a_target_negotiation() -> None:
    findings = check_request_facts(
        parse_request_facts(
            "Create a task for Region A with target {08:00-12:00,10Mbps} and "
            "{10:00-18:00,5Mbps}."
        ),
    )

    assert [finding.kind for finding in findings] == ["target"]


def test_an_outage_beyond_the_feasibility_limit_opens_a_feasibility_negotiation() -> None:
    findings = check_request_facts(
        parse_request_facts(
            "Modify the plan for Site A in Region A. Power outage from 08:00 to 18:00; "
            "keep the guaranteed rate at 10Mbps."
        ),
    )

    assert [finding.kind for finding in findings] == ["feasibility"]


def test_an_unserved_region_opens_a_region_question() -> None:
    findings = check_request_facts(
        parse_request_facts(
            "Create a task for Region Z with target {00:00-06:00,2Mbps}."
        ),
        served_region="A2ATestRegion",
    )

    assert [finding.kind for finding in findings] == ["region"]


def test_an_unserved_region_question_offers_the_configured_region() -> None:
    findings = check_request_facts(
        parse_request_facts(
            "Create a task for A2ATestRegion3 with target {00:00-06:00,2Mbps}."
        ),
        served_region="A2ATestRegion",
    )

    assert [finding.kind for finding in findings] == ["region"]
    assert "Served areas: A2ATestRegion;" in findings[0].question


def test_the_catalog_carries_the_dataset_but_not_the_a2a_t_glossary() -> None:
    """The prompt catalog is the EMS data and rules; the Task-T terminology stays A2A-T-only."""
    catalog = build_knowledge_catalog()

    assert "cell-001" in catalog
    assert "00:00-06:00" in catalog
    assert "4 hours" in catalog or "4h" in catalog
    assert "720p" not in catalog


def _precheck(**data: object):
    """Run the A2A-T precheck over one structured Task-T."""
    return RanDataTaskTPrecheck(served_region="A2ATestRegion")(
        FilledParamData(data=dict(data)),
        TASK_PARAM_SCHEMA,
    )


def test_case_1_differs_between_the_protocol_paths() -> None:
    """The intended difference: the A2A-T template supplies the 720p mapping (no negotiation),
    while the pure A2A agent has to ask for the rate (one round)."""
    assert [
        finding.kind
        for finding in check_request_facts(
            parse_request_facts(_CASE_1), served_region="A2ATestRegion"
        )
    ] == ["information"]
    assert (
        _precheck(
            operationType="Create",
            region="A2ATestRegion",
            guaranteedThroughputTarget="{00:00-22:00, Ensuring user experience for 720p video.}",
        )
        is None
    )


def test_an_overlap_has_the_same_kind_on_both_protocol_paths() -> None:
    raw = (
        "Create a task for Region A with target {08:00-12:00,10Mbps} and "
        "{10:00-18:00,5Mbps}."
    )
    assert [finding.kind for finding in check_request_facts(parse_request_facts(raw))] == [
        "target"
    ]
    finding = _precheck(
        operationType="Create",
        region="Region A",
        guaranteedThroughputTarget="{08:00-12:00,10Mbps}, {10:00-18:00,5Mbps}",
    )
    assert finding is not None
    assert finding.kind is NegotiationKind.TARGET


def test_an_infeasible_outage_has_the_same_kind_on_both_protocol_paths() -> None:
    raw = (
        "Modify the plan for Site A in Region A. Power outage from 08:00 to 18:00; "
        "keep the guaranteed rate at 10Mbps."
    )
    assert [finding.kind for finding in check_request_facts(parse_request_facts(raw))] == [
        "feasibility"
    ]
    finding = _precheck(
        operationType="Modify",
        region="Region A",
        guaranteedThroughputTarget="{08:00-18:00,10Mbps}",
        backgroundEvent="power outage from 08:00 to 18:00",
        siteList="Site A",
    )
    assert finding is not None
    assert finding.kind is NegotiationKind.FEASIBILITY


def test_an_unserved_region_has_the_same_kind_on_both_protocol_paths() -> None:
    raw = "Create a task for Region Z with target {00:00-06:00,2Mbps}."
    assert [
        finding.kind
        for finding in check_request_facts(parse_request_facts(raw), served_region="A2ATestRegion")
    ] == ["region"]
    finding = _precheck(
        operationType="Create",
        region="Region Z",
        guaranteedThroughputTarget="{00:00-06:00,2Mbps}",
    )
    assert finding is not None
    assert finding.kind is NegotiationKind.INFORMATION
    assert finding.missing_items == ("region",)


def test_a_braced_target_wins_over_the_rationale_that_quotes_the_old_windows() -> None:
    """An accept explains the rejected overlap and then states the corrected braced target."""
    facts = parse_request_facts(
        "The segments overlap because the operator's own windows overlap (10Mbps 08:00-12:00 "
        "and 5Mbps 10:00-18:00). Use the non-overlapping target "
        "{08:00-12:00,10Mbps},{12:00-18:00,5Mbps}."
    )

    assert [(target.start, target.end, target.rate_mbps) for target in facts.targets] == [
        ("08:00", "12:00", 10.0),
        ("12:00", "18:00", 5.0),
    ]


def test_the_overlap_question_names_no_target_the_operator_did_not_state() -> None:
    findings = check_request_facts(
        parse_request_facts(
            "Create a task for Region A with target {08:00-12:00,10Mbps} and "
            "{10:00-18:00,5Mbps}."
        ),
    )

    assert findings[0].question == (
        "Overlapping time periods in the rate guarantee target prevent determining a unique "
        "target for the overlap.\n"
        "Current conflicting targets:\n"
        "- 10 Mbps from 08:00 to 12:00\n"
        "- 5 Mbps from 10:00 to 18:00\n"
        "Please provide non-overlapping time ranges and confirm the adjusted target."
    )
    assert findings[0].proposal is None


def test_the_extra_served_regions_of_a_verification_run_are_accepted() -> None:
    facts = parse_request_facts(
        "Create a task for A2ATestRegion1 with target {00:00-06:00,2Mbps}."
    )

    assert [
        finding.kind
        for finding in check_request_facts(
            facts,
            served_region="A2ATestRegion",
            extra_served_regions=("A2ATestRegion1",),
        )
    ] == []


def test_an_objective_without_an_aggressiveness_value_asks_for_it() -> None:
    text = (
        "Implement energy saving in the A2ATestRegion region during the 19:00 to 22:00 time "
        "window, with the objective to maximize kpi assurance."
    )

    assert requests_aggressiveness(text) is True
    assert requests_aggressiveness(
        "Implement energy saving for conservative energy saving."
    ) is False


def test_an_answer_that_quotes_the_old_windows_in_parentheses_is_read_as_the_correction() -> None:
    """The prose answer explains the conflict, then states the corrected target."""
    facts = parse_answer_facts(
        "The original request's windows overlap between 10:00 and 12:00 (10Mbps from "
        "08:00-12:00 and 5Mbps from 10:00-18:00), so on that overlap no unique rate can be "
        "determined. Resolve it by letting the lower rate take effect when it starts: guarantee "
        "10Mbps from 08:00 to 10:00 and 5Mbps from 10:00 to 18:00 for LTE_RF_1039 and "
        "NRDT_Peru_102_63_21_15."
    )

    assert [(target.start, target.end, target.rate_mbps) for target in facts.targets] == [
        ("08:00", "10:00", 10.0),
        ("10:00", "18:00", 5.0),
    ]


def test_an_answer_that_transitions_from_10_to_5_does_not_invent_a_10mbps_segment() -> None:
    """Case 28 R2/R3 answers: old rates and dropped entries are prose, not targets."""
    r2 = parse_answer_facts(
        "Lower the 08:00-11:00 segment from 10Mbps to 5Mbps, keeping 11:00-18:00 at 5Mbps, "
        "for a target of 5Mbps from 08:00 to 11:00 and 5Mbps from 11:00 to 18:00."
    )
    r3 = parse_answer_facts(
        "The remaining conflict is between 10Mbps and 5Mbps over 11:00 to 18:00, which the "
        "client already lowered to 5Mbps in the previous answer. Use the non-overlapping "
        "target 5Mbps from 08:00 to 11:00 and 5Mbps from 11:00 to 18:00, with the earlier "
        "10Mbps entry over 11:00 to 18:00 dropped."
    )

    for facts in (r2, r3):
        assert sorted(
            (target.start, target.end, target.rate_mbps) for target in facts.targets
        ) == [("08:00", "11:00", 5.0), ("11:00", "18:00", 5.0)]


_CASE_28_REQUEST = (
    "Because LTE_RF_1039 and NRDT_Peru_102_63_21_15 in the A2ATestRegion zone experienced a "
    "power outage from 08:00 to 18:00 on the second day, the guaranteed bandwidth for "
    "LTE_RF_1039 and NRDT_Peru_102_63_21_15 needs to be modified to 10 Mbit/s from 08:00 to "
    "12:00 and 5 Mbit/s from 11:00 to 18:00."
)

_CASE_30_REQUEST = (
    "Due to power outages at LTE_RF_1039 and NRDT_Peru_102_63_21_15 in the A2ATestRegion area "
    "from 08:00 to 10:00 and from 15:00 to 18:00 on the second day, the guaranteed bandwidth for "
    "LTE_RF_1039 and NRDT_Peru_102_63_21_15 during the power outage period needs to be modified "
    "to 15 Mbps."
)


def test_a_single_rate_answer_names_every_outage_window() -> None:
    """Client ladder reply: "to 5Mbps during the outage windows 08:00-10:00 and 15:00-18:00"."""
    facts = parse_answer_facts(
        "Lower the guaranteed throughput target to 5Mbps during the outage windows "
        "08:00-10:00 and 15:00-18:00."
    )

    assert facts.targets[0].rate_mbps == 5.0
    assert facts.windows == (("08:00", "10:00"), ("15:00", "18:00"))


def test_the_setup_template_echoes_sites_scenario_and_proposed_rates() -> None:
    """Yellow-zone case 28 R2 (2026-12-17): the new EMS "Current setup" template."""
    facts = parse_request_facts(_CASE_28_REQUEST)

    assert facts.sites == ("LTE_RF_1039", "NRDT_Peru_102_63_21_15")
    assert setup_feasibility_question(facts) == (
        "Not feasible, please confirm. The requested values need a small adjustment before this "
        "task can continue.\n\n"
        "Task: Modify energy-saving settings for LTE_RF_1039 and NRDT_Peru_102_63_21_15 in "
        "A2ATestRegion during a power outage from 08:00 to 18:00.\n\n"
        "Current setup:\n"
        "- Sites: LTE_RF_1039, NRDT_Peru_102_63_21_15\n"
        "- Scenario: Power outage (08:00–18:00)\n"
        "- Proposed rates:\n"
        "  - 10 Mbps from 08:00–12:00\n"
        "  - 5 Mbps from 11:00–18:00\n\n"
        "Please provide the corrected rate and time range in the format:\n"
        "- Rate: <rate in Mbps>\n"
        "- Time range: <HH:MM–HH:MM>\n\n"
        "I will merge your values, re-validate, and submit the task once it passes."
    )


def test_per_site_targets_over_the_same_window_are_not_a_conflict() -> None:
    """Case 29: LTE_RF_1039 at 15 Mbps and NRDT_Peru_... at 2 Mbps over 08:00-18:00."""
    facts = parse_request_facts(
        "Due to a power outage at LTE_RF_1039 and NRDT_Peru_102_63_21_15 in the A2ATestRegion "
        "area from 08:00 to 18:00 on the second day, the guaranteed bandwidth of LTE_RF_1039 "
        "needs to be changed to 15 Mbit/s from 08:00 to 18:00, and the guaranteed bandwidth of "
        "NRDT_Peru_102_63_21_15 needs to be changed to 2 Mbit/s from 08:00 to 18:00."
    )

    assert [(target.rate_mbps, target.site) for target in facts.targets] == [
        (15.0, "LTE_RF_1039"),
        (2.0, "NRDT_Peru_102_63_21_15"),
    ]
    assert [
        finding.kind
        for finding in check_request_facts(facts, served_region="A2ATestRegion")
    ] == ["feasibility"]


def test_the_same_site_over_the_same_window_is_still_a_conflict() -> None:
    """Case 28: one target list for both sites still overlaps and asks for a correction."""
    findings = check_request_facts(
        parse_request_facts(_CASE_28_REQUEST), served_region="A2ATestRegion"
    )

    assert [finding.kind for finding in findings] == ["target"]


def test_the_setup_template_expands_one_rate_over_the_outage_windows() -> None:
    facts = parse_request_facts(_CASE_30_REQUEST)

    assert (
        "- Proposed rates:\n"
        "  - 15 Mbps from 08:00–10:00\n"
        "  - 15 Mbps from 15:00–18:00\n"
        in setup_feasibility_question(facts)
    )


def test_the_feasibility_template_switch_selects_the_setup_template(monkeypatch) -> None:
    facts = parse_request_facts(_CASE_30_REQUEST)
    monkeypatch.delenv(FEASIBILITY_TEMPLATE_ENV_KEY, raising=False)

    assert feasibility_question(facts).startswith(
        "Not feasible, please confirm.\nThe current rate target is 15 Mbps"
    )

    monkeypatch.setenv(FEASIBILITY_TEMPLATE_ENV_KEY, "setup")

    assert "Current setup:" in feasibility_question(facts)
