"""Shared simulated-EMS knowledge of the mock RAN Agent.

Both protocol adapters must reach the same business conclusion from the same dataset:

* the A2A-T gate receives a structured Task-T and validates it;
* the pure A2A agent receives the operator's plain text and must understand it itself.

This module owns the facts and the deterministic checks that are common to both: the mock cells
(regions, windows, capacity), the target grammar, the served-area rule and the outage feasibility
rule. It deliberately does **not** import the A2A-T SDK: the pure A2A agent is an independent
implementation, so a comparison between the two protocols stays meaningful.

The Task-T template's terminology (for example the video-bitrate mapping) is **not** here: it is
knowledge the A2A-T extension hands its slot extractor, and giving it to the pure A2A agent would
erase the difference the two paths exist to compare.

The layer returns protocol-neutral findings. The adapters decide how to express them:
Negotiation-T messages on the A2A-T side, standard A2A ``INPUT_REQUIRED`` questions on the pure
side.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Final, Literal

from ossagent.business.served_areas import (
    build_area_proposal_text,
    match_served_areas,
    normalize_area,
    serves_area,
)
from protocol.target_grammar import TargetSegment, find_segments, find_windows, has_overlap
from shared import energy_rules

from testing.mock_ran_agent import ran_data

#: Canonical operation names.
OPERATION_CREATE: Final[str] = "Create"
OPERATION_MODIFY: Final[str] = "Modify"

#: Finding kinds, aligned with the pure A2A negotiation vocabulary.
FINDING_INFORMATION: Final[str] = "information"
FINDING_TARGET: Final[str] = "target"
FINDING_REGION: Final[str] = "region"
FINDING_FEASIBILITY: Final[str] = "feasibility"

#: The vendor's terse feasibility objection. The real EMS does not render the business detail on
#: the standard-A2A front end: every infeasible round is this one sentence, and the client has to
#: derive the concession itself ("Not feasible, please confirm" in the yellow-zone report).
FEASIBILITY_QUESTION: Final[str] = "Not feasible, please confirm"

#: Echo template of the pure A2A feasibility question: ``targets`` (default) is the blue-zone
#: 2026-12-16 "Current targets:" wording, ``setup`` the yellow-zone 2026-12-17 "Current setup /
#: Proposed rates" template.
FEASIBILITY_TEMPLATE_ENV_KEY: Final[str] = "A2AT_SAMPLE_MOCK_PURE_FEASIBILITY_TEMPLATE"
FEASIBILITY_TEMPLATE_TARGETS: Final[str] = "targets"
FEASIBILITY_TEMPLATE_SETUP: Final[str] = "setup"

#: The vendor's overlap objection. It names no alternative on purpose: any target the vendor
#: invents would be a value the operator never stated, and the client is right to refuse it.
TARGET_CONFLICT_QUESTION: Final[str] = (
    "Overlapping time periods in the rate guarantee target prevent determining a unique target "
    "for the overlap."
)

#: Question asking for the energy saving aggressiveness when the request states an objective but
#: no explicit value (the corpus maps "maximize KPI assurance" to Conservative on the client).
AGGRESSIVENESS_QUESTION: Final[str] = (
    "The request does not state the energy saving aggressiveness. "
    "Please provide it (Aggressive or Conservative)."
)

#: Extra regions this mock serves, on top of ``A2AT_SAMPLE_EMS_REGION`` (comma separated).
#: The yellow-zone harness treats A2ATestRegion1 as a served area; the single-region default does
#: not, so a verification run can say so without changing the deployment contract.
EXTRA_SERVED_ENV_KEY: Final[str] = "A2AT_SAMPLE_MOCK_PURE_SERVED_REGIONS"

FindingKind = Literal["information", "target", "region", "feasibility"]

#: Default window when the request states neither an energy-saving range nor a target window.
FULL_DAY: Final[tuple[str, str]] = ("00:00", "24:00")

#: Non-overlapping baseline the EMS offers when a request's target windows conflict.
DEFAULT_TARGET_PROPOSAL: Final[str] = (
    "{00:00-17:30,10Mbps}, {17:30-23:00,20Mbps}, {23:00-24:00,10Mbps}"
)

#: One rate followed by the prose window the corpus and the vendor write, e.g.
#: "10 Mbit/s from 08:00 to 12:00".
#:
#: The gap must not cross a second rate or a word that marks a rejected/old target: an answer
#: that explains itself ("lower the segment from 10Mbps to 5Mbps, keeping 11:00-18:00 at 5Mbps"
#: or "the earlier 10Mbps entry over 11:00 to 18:00 dropped") quotes the old rate next to a
#: window, and pairing them resurrects the overlap the client just resolved.
_PROSE_RATE_FIRST: Final[re.Pattern[str]] = re.compile(
    r"(?P<rate>\d+(?:\.\d+)?)\s*(?:Mbit/s|Mbits?|Mbps)\b"
    r"(?:(?!\d+(?:\.\d+)?\s*(?:Mbit/s|Mbits?|Mbps)\b)"
    r"(?!\b(?:entr(?:y|ies)|earlier|previous(?:ly)?|old|original|dropped?|rejected?|conflict)\b)"
    r"[^.\n]){0,24}?"
    r"(?P<start>\d{1,2}:\d{2})(?::\d{2})?\s*(?:~|～|-|–|—|\bto\b|until|至|到)\s*"
    r"(?P<end>\d{1,2}:\d{2})",
    re.IGNORECASE,
)

#: One window followed by its rate with an arrow, e.g. "08:00-12:00→10Mbps,12:00-18:00→5Mbps".
#: The corpus writes answers in this form.
_PROSE_WINDOW_ARROW: Final[re.Pattern[str]] = re.compile(
    r"(?P<start>\d{1,2}:\d{2})(?::\d{2})?\s*(?:~|～|-|–|—|至|到)\s*(?P<end>\d{1,2}:\d{2})(?::\d{2})?"
    r"\s*(?:→|->|⇒)\s*(?P<rate>\d+(?:\.\d+)?)\s*(?:Mbit/s|Mbits?|Mbps)\b",
    re.IGNORECASE,
)

#: One rate in a plain answer ("lower it to 5Mbps").
_PROSE_RATE: Final[re.Pattern[str]] = re.compile(
    r"(\d+(?:\.\d+)?)\s*(?:Mbit/s|Mbits?|Mbps)\b", re.IGNORECASE
)

#: One clock range in a plain request ("from 08:00 to 18:00").
_ANY_RANGE: Final[re.Pattern[str]] = re.compile(
    r"(\d{1,2}:\d{2})(?::\d{2})?\s*(?:~|～|-|–|—|\bto\b|until|至|到)\s*(\d{1,2}:\d{2})",
    re.IGNORECASE,
)

#: A region mentioned with its keyword ("region A", "区域A").
_REGION_MENTION: Final[re.Pattern[str]] = re.compile(
    r"(?:\b(?:region|area|zone)\b|区域|地区|片区)\s*([A-Za-z0-9][A-Za-z0-9_-]*)",
    re.IGNORECASE,
)

#: A one-word region identifier such as ``A2ATestRegion`` or ``Region-Z``.
_REGION_CAMEL: Final[re.Pattern[str]] = re.compile(
    r"\b[A-Za-z][A-Za-z0-9_-]*[Rr]egion[A-Za-z0-9_-]*\b"
)

#: A title-case region name with a space (``Region A``).
_REGION_TITLE: Final[re.Pattern[str]] = re.compile(
    r"\bRegion\s+[A-Za-z0-9][A-Za-z0-9_-]*\b", re.IGNORECASE
)

#: A compact catalogue name (``RegionA``, ``Region-Z``). Case-sensitive so the prose word
#: "Regional" and the plural "Regions" are not read as names.
_REGION_COMPACT: Final[re.Pattern[str]] = re.compile(
    r"\bRegion[A-Z0-9_-][A-Za-z0-9_-]*\b"
)

#: Words that follow "region" in prose but are not the region's name.
_REGION_STOPWORDS: Final[frozenset[str]] = frozenset(
    {"a", "an", "and", "for", "in", "is", "of", "that", "the", "this", "to", "with"}
)

#: Operation verbs that mean Modify. The slot schema normalizes the same synonym sets; the
#: inflections matter because a request often says "needs to be modified" rather than "modify".
_MODIFY_VERB: Final[re.Pattern[str]] = re.compile(
    r"\b(?:modif(?:y|ied|ies|ying|ication)|updat(?:e|ed|es|ing)|adjust(?:ed|ing|s)?|"
    r"chang(?:e|ed|es|ing)|revis(?:e|ed|es|ing)|edit(?:ed|ing|s)?)\b",
    re.IGNORECASE,
)

#: A concrete site identifier (at least one underscore-separated part), e.g. ``LTE_RF_1039``.
_SITE_IDENTIFIER: Final[re.Pattern[str]] = re.compile(
    r"\b[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)+\b"
)

#: An explicit aggressiveness value, which answers the aggressiveness question.
_EXPLICIT_AGGRESSIVENESS: Final[re.Pattern[str]] = re.compile(
    r"\b(?:aggressive|conservative)\b", re.IGNORECASE
)

#: An energy-saving objective that states no aggressiveness value ("maximize KPI assurance").
_AGGRESSIVENESS_OBJECTIVE: Final[re.Pattern[str]] = re.compile(
    r"\bmaximi[sz]e\s+"
    r"(?:kpi|key\s+performance(?:\s+indicator)?|user\s+experience|ux)\s+assurance\b",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class KnowledgeTarget:
    """One guaranteed-throughput target understood from a request.

    Attributes:
        start: target start clock, ``HH:MM``.
        end: target end clock, ``HH:MM``.
        text: the operator's target content (a canonical segment or the model's phrase).
        rate_mbps: numeric rate used by the business checks.
        site: site the target belongs to when the request assigns it, or ``None``.
    """

    start: str
    end: str
    text: str
    rate_mbps: float | None
    site: str | None = None


@dataclass(frozen=True, slots=True)
class RequestFacts:
    """Business facts of one plain A2A request.

    Attributes:
        operation: ``Create`` or ``Modify``.
        region: the last region the request names, or ``None``.
        targets: guaranteed-throughput targets in source order.
        outage_hours: duration of the outage the request names, or ``None``.
        windows: every ``HH:MM-HH:MM`` window the text names, in source order. The vendor echoes
            the current rate over the outage windows when it asks the client to confirm.
        sites: the concrete site identifiers the text names, in source order.
    """

    operation: str
    region: str | None
    targets: tuple[KnowledgeTarget, ...]
    outage_hours: float | None
    windows: tuple[tuple[str, str], ...] = ()
    sites: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class KnowledgeFinding:
    """One protocol-neutral reason the request cannot create or modify a Task yet.

    Attributes:
        kind: ``information``, ``target``, ``region`` or ``feasibility``.
        detail: short machine-readable explanation for logs.
        question: question the adapter can publish to the client.
        proposal: proposed target, when the finding is a target conflict.
    """

    kind: FindingKind
    detail: str
    question: str
    proposal: str | None = None


def _clock(value: str) -> str:
    """Normalize ``H:MM`` to the canonical ``HH:MM``."""
    hour, _, minute = value.partition(":")
    return f"{int(hour):02d}:{minute}"


def _first_window(text: str) -> tuple[str, str]:
    """Return the first clock window of the text, or the full day when it states none."""
    windows = find_windows(text)
    return windows[0] if windows else FULL_DAY


def parse_prose_segments(text: str) -> tuple[TargetSegment, ...]:
    """Extract the rate-first prose windows of one request.

    A real request writes its target as sentences, not in the canonical ``{HH:MM-HH:MM,NMbps}``
    notation. A single goal without its own window inherits the one range the request states.

    Args:
        text: operator request.

    Returns:
        The parsed segments in source order.
    """
    if not isinstance(text, str) or not text.strip():
        return ()
    arrowed = tuple(
        TargetSegment(
            _clock(match.group("start")),
            _clock(match.group("end")),
            float(match.group("rate")),
            match.group(0),
        )
        for match in _PROSE_WINDOW_ARROW.finditer(text)
    )
    if arrowed:
        return arrowed
    paired = tuple(
        TargetSegment(
            _clock(match.group("start")),
            _clock(match.group("end")),
            float(match.group("rate")),
            match.group(0),
        )
        for match in _PROSE_RATE_FIRST.finditer(text)
    )
    if paired:
        return paired
    ranges = list(_ANY_RANGE.finditer(text))
    rates = [float(match.group(1)) for match in _PROSE_RATE.finditer(text)]
    if len(ranges) == 1 and len(rates) == 1:
        return (
            TargetSegment(
                _clock(ranges[0].group(1)),
                _clock(ranges[0].group(2)),
                rates[0],
                text.strip(),
            ),
        )
    return ()


def numeric_targets(text: str) -> tuple[KnowledgeTarget, ...]:
    """Return the numeric targets a request states, in source order.

    ``find_segments`` reads the canonical ``{window,rate}`` form but also matches an unbraced
    ``window, rate``. In rate-first prose ("2Mbps from 00:00 to 07:00, 10Mbps from ...") that
    unbraced form attaches the *next* rate to the preceding window and invents an overlapping
    target. When the prose parser finds a rate-first segment, keep only braced canonical segments
    from ``find_segments`` and take the rest from the prose parser.

    A braced canonical target is the authoritative answer: an accept may quote the rejected
    windows in its rationale ("10Mbps 08:00-12:00 and 5Mbps 10:00-18:00 overlap") before giving
    the corrected target, and merging the prose would resurrect the overlap the client just
    resolved.
    """
    segments = find_segments(text)
    braced = [segment for segment in segments if segment.raw.strip().startswith("{")]
    if braced:
        return _dedupe_targets(_knowledge_targets(braced, text))
    prose = parse_prose_segments(text)
    if prose:
        return _dedupe_targets(_knowledge_targets(prose, text))
    targets: list[KnowledgeTarget] = list(_knowledge_targets(segments, text))
    if targets:
        return _dedupe_targets(targets)
    # A single stated rate with no window inherits the request's energy-saving range (or the full
    # day), matching the Task-T slot rule for a full-period goal.
    start, end = _first_window(text)
    for rate in _PROSE_RATE.finditer(text):
        targets.append(
            KnowledgeTarget(
                start=start,
                end=end,
                text=f"{float(rate.group(1)):g}Mbps",
                rate_mbps=float(rate.group(1)),
                site=_site_before(text, rate.start()),
            )
        )
    return _dedupe_targets(targets)


def _knowledge_targets(segments: Iterable[TargetSegment], text: str = "") -> list[KnowledgeTarget]:
    """Adapt grammar segments to the knowledge-layer target form, with their site owner."""
    targets: list[KnowledgeTarget] = []
    cursor = 0
    for segment in segments:
        offset = text.find(segment.raw, cursor) if text else -1
        if offset >= 0:
            cursor = offset + len(segment.raw)
        targets.append(
            KnowledgeTarget(
                start=segment.start,
                end=segment.end,
                text=segment.canonical(),
                rate_mbps=segment.rate_mbps,
                site=_site_before(text, offset) if offset >= 0 else None,
            )
        )
    return targets


def _site_before(text: str, offset: int) -> str | None:
    """Return the last site identifier of the clause that ends at ``offset``.

    A request may give different sites different rates over the same window ("LTE_RF_1039 ...
    15 Mbit/s from 08:00 to 18:00, and NRDT_Peru_... 2 Mbit/s from 08:00 to 18:00", case 29).
    Those targets belong to different sites, so the clause before each target names its owner.
    Clause separators are sentence and comma/semicolon marks; an answer that names no site in
    the clause yields ``None``.
    """
    if offset <= 0 or not text:
        return None
    prefix = text[:offset]
    boundary = max(prefix.rfind(sep) for sep in ".!?。！？,，;；")
    clause = prefix[boundary + 1 :] if boundary >= 0 else prefix
    sites = list(_SITE_IDENTIFIER.finditer(clause))
    return sites[-1].group(0) if sites else None


def _dedupe_targets(targets: Iterable[KnowledgeTarget]) -> tuple[KnowledgeTarget, ...]:
    """Drop duplicate targets with the same window and rate (different notations)."""
    unique: dict[tuple[str, str, float | None], KnowledgeTarget] = {}
    for target in targets:
        unique.setdefault((target.start, target.end, target.rate_mbps), target)
    return tuple(unique.values())


def find_region(text: str, *, configured_region: str = "") -> str | None:
    """Return the last region the request names, or ``None``.

    A named region is an opaque identifier. The configured deployment region seeds the second
    form (``A2ATestRegion`` appears as one word), and the last mention wins because it is the
    region the caller means to act on.
    """
    regions = find_regions(text, configured_region=configured_region)
    return regions[-1] if regions else None


def find_regions(text: str, *, configured_region: str = "") -> tuple[str, ...]:
    """Return every distinct region the text names, in the order they appear.

    A multi-region request names several identifiers ("A2ATestRegion, A2ATestRegion2, and
    RegionB"); the vendor asks the client to choose one instead of silently picking a region the
    operator did not choose.
    """
    found: list[tuple[int, str]] = []
    for match in _REGION_MENTION.finditer(text):
        name = match.group(1).strip()
        single_letter = len(name) == 1 and name.isalpha()
        if not single_letter and name.casefold() in _REGION_STOPWORDS:
            continue
        if not _looks_like_region_name(name):
            continue
        found.append((match.start(), match.group(0).strip()))
    for match in _REGION_CAMEL.finditer(text):
        if _looks_like_region_name(match.group(0)):
            found.append((match.start(), match.group(0).strip()))
    for match in _REGION_TITLE.finditer(text):
        # ``Region A``; "region for" is prose, not a name. "A" is a valid area label here even
        # though it is also a generic word.
        tail = match.group(0).split()[-1]
        if not _looks_like_region_name(tail):
            continue
        found.append((match.start(), match.group(0).strip()))
    found.extend(
        (match.start(), match.group(0).strip())
        for match in _REGION_COMPACT.finditer(text)
    )
    configured = configured_region.strip()
    if configured:
        pattern = re.compile(
            rf"(?<![A-Za-z0-9_-]){re.escape(configured)}[A-Za-z0-9_-]*",
            re.IGNORECASE,
        )
        found.extend((match.start(), match.group(0)) for match in pattern.finditer(text))
    regions: list[str] = []
    seen: set[str] = set()
    for _, name in sorted(found, key=lambda item: item[0]):
        key = normalize_area(name)
        if not key or key in seen:
            continue
        seen.add(key)
        regions.append(name)
    return tuple(regions)


def _looks_like_region_name(name: str) -> bool:
    """Return whether one token reads as a region identifier rather than a prose word.

    Region identifiers are capitalized, numbered or hyphenated/underscored (``A2ATestRegion``,
    ``Region A``, ``Region-Z``). A lowercase English word that merely follows "region"/"zone"
    ("zone experienced a power outage") is prose.
    """
    return (len(name) == 1 and name.isalpha()) or any(
        character.isupper() or character.isdigit() or character in "_-"
        for character in name
    )


def find_sites(text: str) -> tuple[str, ...]:
    """Return the concrete site identifiers one text names, in source order, deduplicated."""
    sites: list[str] = []
    for match in _SITE_IDENTIFIER.finditer(text):
        name = match.group(0)
        if name not in sites:
            sites.append(name)
    return tuple(sites)


def parse_request_facts(text: str, *, configured_region: str = "") -> RequestFacts:
    """Extract the business facts the EMS needs from one plain request.

    Args:
        text: operator request.
        configured_region: region this deployment serves; it seeds the one-word region form.

    Returns:
        The request facts. Only a target the request states numerically is a target; a phrase
        without a rate is not one (the agent must ask for the rate).
    """
    operation = (
        OPERATION_MODIFY
        if _MODIFY_VERB.search(text)
        else OPERATION_CREATE
    )
    targets = numeric_targets(text)
    return RequestFacts(
        operation=operation,
        region=find_region(text, configured_region=configured_region),
        targets=targets,
        outage_hours=energy_rules.outage_duration_hours(text),
        windows=find_windows(text),
        sites=find_sites(text),
    )


def _target_segments(targets: Iterable[KnowledgeTarget]) -> list[TargetSegment]:
    """Adapt knowledge targets to the shared overlap grammar."""
    return [
        TargetSegment(target.start, target.end, target.rate_mbps or 0.0, target.text)
        for target in targets
    ]


def _information_finding() -> KnowledgeFinding:
    return KnowledgeFinding(
        kind=FINDING_INFORMATION,
        detail="the request defines no guaranteed-throughput target",
        question=(
            "The request does not define the time-segmented guaranteed throughput target. "
            "Please provide it in the form {HH:MM-HH:MM,NMbps}."
        ),
    )


def _target_finding(targets: Sequence[KnowledgeTarget]) -> KnowledgeFinding:
    lines = [
        _target_bullet(target)
        for target in targets
        if target.rate_mbps is not None
    ]
    question = TARGET_CONFLICT_QUESTION
    if lines:
        # Echo the conflicting targets the request itself stated; never a proposed replacement.
        question += (
            "\nCurrent conflicting targets:\n"
            + "\n".join(lines)
            + "\nPlease provide non-overlapping time ranges and confirm the adjusted target."
        )
    return KnowledgeFinding(
        kind=FINDING_TARGET,
        detail="the request's target segments overlap",
        question=question,
    )


def _feasibility_finding(facts: RequestFacts) -> KnowledgeFinding:
    """Build the vendor's "Not feasible, please confirm." question with the current target echo.

    The vendor restates the target the client just supplied (rate and windows) and offers no
    alternative value. A client must read the echoed rate as the current target, not as a
    feasible recommendation.
    """
    rates = [target.rate_mbps for target in facts.targets if target.rate_mbps is not None]
    strongest = max(rates) if rates else 0.0
    return KnowledgeFinding(
        kind=FINDING_FEASIBILITY,
        detail=f"an outage of {facts.outage_hours or 0.0:g}h at {strongest:g}Mbps is infeasible",
        question=feasibility_question(facts),
    )


def feasibility_question(facts: RequestFacts, *, template: str | None = None) -> str:
    """Return the vendor's feasibility question with the current targets echoed back."""
    if _feasibility_template(template) == FEASIBILITY_TEMPLATE_SETUP:
        return setup_feasibility_question(facts)
    targets = [target for target in facts.targets if target.rate_mbps is not None]
    if not targets:
        return f"{FEASIBILITY_QUESTION}."
    windows = _distinct_windows(targets, facts.windows)
    if len(targets) > 1 or len({(target.start, target.end) for target in targets}) > 1:
        ordered = sorted(targets, key=lambda target: (target.start, target.end))
        lines = "\n".join(_target_bullet(target) for target in ordered)
        return (
            f"{FEASIBILITY_QUESTION}.\nCurrent targets:\n{lines}\n"
            "Please confirm whether you still want to proceed with these targets, or provide "
            "adjusted rates/time ranges that are feasible."
        )
    rate = targets[0].rate_mbps
    if len(windows) > 1:
        parts = [f"{rate:g} Mbps during {start}-{end}" for start, end in windows]
        phrase = _join_and(parts)
        target_line = f"The current rate target is {phrase}."
    else:
        start, end = windows[0] if windows else (targets[0].start, targets[0].end)
        target_line = f"The current rate target is {rate:g} Mbps during {start}-{end}."
    return (
        f"{FEASIBILITY_QUESTION}.\n{target_line}\n"
        "Please provide the rate and time range in HH:MM-HH:MM format that you would like to use."
    )


def _feasibility_template(template: str | None) -> str:
    """Return the feasibility echo template selected by the caller or the environment."""
    value = (
        template
        if template is not None
        else os.environ.get(FEASIBILITY_TEMPLATE_ENV_KEY, "")
    )
    if value.strip().lower() == FEASIBILITY_TEMPLATE_SETUP:
        return FEASIBILITY_TEMPLATE_SETUP
    return FEASIBILITY_TEMPLATE_TARGETS


def setup_feasibility_question(facts: RequestFacts) -> str:
    """Return the yellow-zone "Current setup / Proposed rates" feasibility template.

    The yellow-zone EMS (case 28 R2, 2026-12-17) rejects the corrected target and lists the
    client's own sites, scenario and proposed rates under ``Current setup``. The echoed rates
    are the client's current target, never a feasible alternative.
    """
    targets = [target for target in facts.targets if target.rate_mbps is not None]
    if not targets:
        return f"{FEASIBILITY_QUESTION}."
    sites = ", ".join(facts.sites) if facts.sites else "the requested sites"
    task_sites = _join_and(facts.sites) if facts.sites else sites
    region = facts.region or "the requested region"
    start, end = _outage_span(facts, targets)
    action = "Modify" if facts.operation == OPERATION_MODIFY else "Create"
    rates = "\n".join(_proposed_rate_bullets(targets, facts.windows))
    return (
        f"{FEASIBILITY_QUESTION}. The requested values need a small adjustment before this "
        "task can continue.\n\n"
        f"Task: {action} energy-saving settings for {task_sites} in {region} during a power "
        f"outage from {start} to {end}.\n\n"
        "Current setup:\n"
        f"- Sites: {sites}\n"
        f"- Scenario: Power outage ({start}–{end})\n"
        "- Proposed rates:\n"
        f"{rates}\n\n"
        "Please provide the corrected rate and time range in the format:\n"
        "- Rate: <rate in Mbps>\n"
        "- Time range: <HH:MM–HH:MM>\n\n"
        "I will merge your values, re-validate, and submit the task once it passes."
    )


def _proposed_rate_bullets(
    targets: Sequence[KnowledgeTarget],
    windows: Sequence[tuple[str, str]],
) -> list[str]:
    """Render the current targets as the indented ``Proposed rates`` bullet lines."""
    rates = {target.rate_mbps for target in targets}
    distinct = _distinct_windows(targets, windows)
    if len(rates) == 1 and len(distinct) > 1:
        rate = targets[0].rate_mbps
        return [f"  - {rate:g} Mbps from {start}–{end}" for start, end in distinct]
    ordered = sorted(targets, key=lambda target: (target.start, target.end))
    bullets = [
        f"  - {target.rate_mbps:g} Mbps from {target.start}–{target.end}"
        for target in ordered
    ]
    return list(dict.fromkeys(bullets))


def _outage_span(
    facts: RequestFacts,
    targets: Sequence[KnowledgeTarget],
) -> tuple[str, str]:
    """Return the envelope (earliest start, latest end) of the current target windows."""
    windows = _distinct_windows(targets, facts.windows)
    if not windows:
        return targets[0].start, targets[0].end
    return min(window[0] for window in windows), max(window[1] for window in windows)


def _target_bullet(target: KnowledgeTarget) -> str:
    """Render one current target as a vendor bullet line."""
    return f"- {target.rate_mbps:g} Mbps from {target.start} to {target.end}"


def _distinct_windows(
    targets: Sequence[KnowledgeTarget],
    windows: Sequence[tuple[str, str]],
) -> list[tuple[str, str]]:
    """Return the distinct windows of the current target, in source order."""
    chosen: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for window in list(windows) + [(target.start, target.end) for target in targets]:
        if window in seen:
            continue
        seen.add(window)
        chosen.append(window)
    return chosen


def _join_and(parts: Sequence[str]) -> str:
    """Join phrases as ``a``, ``b and c``."""
    if len(parts) <= 1:
        return "".join(parts)
    return ", ".join(parts[:-1]) + " and " + parts[-1]


def _region_finding(region: str, language: str, served_region: str = "") -> KnowledgeFinding:
    matches = match_served_areas(region, configured_region=served_region)
    return KnowledgeFinding(
        kind=FINDING_REGION,
        detail=f"the deployment does not serve area '{region}'",
        question=build_area_proposal_text(region, matches, language),
    )


def _targets_conflict(targets: Sequence[KnowledgeTarget]) -> bool:
    """Return whether targets of the same site have overlapping time windows.

    The vendor model is by-site: LTE_RF_1039 at 15 Mbps and NRDT_Peru_... at 2 Mbps over the
    same 08:00-18:00 outage are not a conflict (case 29). Only when every target names its site
    can the overlap check be scoped to each owner; an unattributed list keeps the global check.
    """
    segments = _target_segments(targets)
    if not segments:
        return False
    if not all(target.site is not None for target in targets):
        return has_overlap(segments)
    groups: dict[str, list[TargetSegment]] = {}
    for target, segment in zip(targets, segments):
        groups.setdefault(target.site or "", []).append(segment)
    return any(has_overlap(group) for group in groups.values())


def check_request_facts(
    facts: RequestFacts,
    *,
    served_region: str = "",
    language: str = "en-US",
    extra_served_regions: Sequence[str] = (),
) -> list[KnowledgeFinding]:
    """Return the negotiations this request needs, in protocol-neutral form.

    The order follows the A2A-T precheck: a missing target first, then a target/feasibility
    conflict, then the served-area question.

    Args:
        facts: extracted request facts.
        served_region: region the deployment serves.
        language: language of the generated question.
        extra_served_regions: additional served areas of a verification run.

    Returns:
        The findings; an empty list means the request can create or modify the Task.
    """
    if not facts.targets:
        return [_information_finding()]
    if _targets_conflict(facts.targets):
        return [_target_finding(facts.targets)]
    rates = [target.rate_mbps for target in facts.targets]
    if energy_rules.is_outage_infeasible(facts.outage_hours, rates):
        return [_feasibility_finding(facts)]
    if facts.region and not is_served_region(
        facts.region,
        served_region=served_region,
        extra_regions=extra_served_regions,
    ):
        return [_region_finding(facts.region, language, served_region)]
    return []


def extra_served_regions_from_env() -> tuple[str, ...]:
    """Return the extra served regions configured for this mock process."""
    raw = os.environ.get(EXTRA_SERVED_ENV_KEY, "")
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def is_served_region(
    value: str,
    *,
    served_region: str,
    extra_regions: Sequence[str] = (),
) -> bool:
    """Return whether one region is served, including the verification-run extras."""
    if serves_area(value, configured_region=served_region):
        return True
    target = normalize_area(value)
    return bool(target) and any(
        normalize_area(extra) == target for extra in extra_regions if extra.strip()
    )


def requests_aggressiveness(text: str) -> bool:
    """Return whether the request states an objective but no explicit aggressiveness value.

    The corpus maps "maximize KPI assurance" to Conservative on the client; the vendor EMS asked
    which aggressiveness to use instead of asking for a rate (case 10). The explicit words
    "aggressive"/"conservative" satisfy the question without another round.
    """
    if _EXPLICIT_AGGRESSIVENESS.search(text):
        return False
    return _AGGRESSIVENESS_OBJECTIVE.search(text) is not None


#: A parenthesized aside. A client answer may quote the rejected windows there before stating
#: the corrected target, and the quote must not be read as the answer.
_PARENTHESIZED: Final[re.Pattern[str]] = re.compile(r"[（(][^（()）]*[)）]")


def parse_answer_facts(text: str, *, configured_region: str = "") -> RequestFacts:
    """Parse the facts of a client answer, preferring the target outside a quoted aside.

    A prose answer explains the conflict before resolving it: "The windows overlap between
    10:00 and 12:00 (10Mbps from 08:00-12:00 and 5Mbps from 10:00-18:00) ... guarantee 10Mbps
    from 08:00 to 10:00 and 5Mbps from 10:00 to 18:00". Reading the quoted windows too makes the
    answer look overlapping again and the negotiation never advances. When the plain parse
    overlaps but dropping the parenthesized asides yields a non-overlapping target, the latter is
    the answer.
    """
    facts = parse_request_facts(text, configured_region=configured_region)
    if not _targets_overlap(facts):
        return facts
    stripped = _PARENTHESIZED.sub(" ", text)
    if stripped == text:
        return facts
    alternative = parse_request_facts(stripped, configured_region=configured_region)
    if alternative.targets and not _targets_overlap(alternative):
        return alternative
    return facts


def _targets_overlap(facts: RequestFacts) -> bool:
    """Return whether the facts' targets overlap."""
    return has_overlap(_target_segments(facts.targets))


def render_target(facts: RequestFacts) -> str | None:
    """Render the facts' targets in the canonical form the executor prompt expects."""
    if not facts.targets:
        return None
    return ", ".join(
        target.text
        if find_segments(target.text)
        else f"{{{target.start}-{target.end},{target.text}}}"
        for target in facts.targets
    )


def build_knowledge_catalog() -> str:
    """Render the mock dataset and feasibility rule for the A2A agent prompt."""
    lines = ["Deployment regions:", *sorted({cell.region for cell in ran_data.load_cells()})]
    lines.append("Cells:")
    for cell in ran_data.load_cells():
        windows = ", ".join(cell.available_windows)
        lines.append(
            f"- {cell.cell_id} ({cell.name}, {cell.region}): max_saving_rate="
            f"{cell.max_saving_rate:g}%, windows=[{windows}], "
            f"SLA floor={cell.capacity.sla_min_throughput_mbps:g} Mbps"
        )
    lines.extend(
        [
            "Feasibility rule:",
            f"- an outage longer than {energy_rules.FEASIBILITY_OUTAGE_HOURS} hours at a rate "
            f"above {energy_rules.FEASIBILITY_RATE_MBPS:g} Mbps is infeasible",
        ]
    )
    return "\n".join(lines)


__all__ = [
    "AGGRESSIVENESS_QUESTION",
    "DEFAULT_TARGET_PROPOSAL",
    "EXTRA_SERVED_ENV_KEY",
    "FEASIBILITY_QUESTION",
    "FEASIBILITY_TEMPLATE_ENV_KEY",
    "FEASIBILITY_TEMPLATE_SETUP",
    "FEASIBILITY_TEMPLATE_TARGETS",
    "FINDING_FEASIBILITY",
    "FINDING_INFORMATION",
    "FINDING_REGION",
    "FINDING_TARGET",
    "OPERATION_CREATE",
    "OPERATION_MODIFY",
    "TARGET_CONFLICT_QUESTION",
    "KnowledgeFinding",
    "KnowledgeTarget",
    "RequestFacts",
    "build_knowledge_catalog",
    "check_request_facts",
    "extra_served_regions_from_env",
    "find_region",
    "find_regions",
    "find_sites",
    "is_served_region",
    "numeric_targets",
    "parse_answer_facts",
    "parse_prose_segments",
    "parse_request_facts",
    "render_target",
    "requests_aggressiveness",
    "setup_feasibility_question",
]
