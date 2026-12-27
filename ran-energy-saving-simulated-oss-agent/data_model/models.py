"""Structured models exchanged between the sample's ADK agents and protocol layers.

``A2ATNegotiationDecision`` and ``PureNegotiationDecision`` are the decision model's protocol-specific
``output_schema`` values: the LLM only states an intent and its rationale, while the deterministic
client flow turns that intent into protocol content. ``NegotiationDecision`` is the common runtime
decision type (the standard-A2A schema, which keeps the pure-only counter fields). The
``NegotiationProposeView`` is the read-only projection of an inbound server ``Propose`` handed to a
decision provider, so providers never parse raw A2A-T metadata themselves.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Literal

from pydantic import BaseModel, Field

#: Decision intents the decision model may return.
NegotiationAction = Literal["accept", "reject", "abort", "counter"]


@dataclass(frozen=True)
class DecisionBasis:
    """The client's own ground for accepting or rejecting a negotiation proposal.

    Two layers: the shared negotiation principles (frozen per tester batch, with the version they
    came from) and the optional case-specific client conditions. The decision agent sees both; the
    conditions take precedence over the shared principles. A run without either layer keeps the
    historical decision prompt: this value stays ``None``.

    Attributes:
        principles: Body of the shared negotiation principles.
        principles_version: Version identifier of those principles.
        client_conditions: Optional case-level conditions of this request.
    """

    principles: str = ""
    principles_version: str = ""
    client_conditions: str = ""

    def grounding_text(self) -> str:
        """Return both layers as one text a deterministic grounding check can search."""
        return "\n".join(
            part
            for part in (self.principles, self.client_conditions)
            if part and part.strip()
        )


class _DecisionFields(BaseModel):
    """Fields shared by the protocol decision schemas and the runtime decision.

    Attributes:
        action: Intent of the decision.
        rationale: Human-readable reason shown in the CLI, the Web UI, and the transcript.
        filled_params: Task-T parameters to fill on ``accept`` (missing-information negotiation).
        confirmed_intent: On ``accept``, the task intent the client confirms, when the negotiation
            type requires one. Optional: a pure-A2A reply renders from ``filled_params`` and
            ``rationale``, so the transcript records ``null`` when the model omits it. A ``null``
            here is not a missing decision.
        feasibility_summary: On ``accept``, the client's feasibility summary, when the negotiation
            type requires one. Optional for the same reason as ``confirmed_intent``.
    """

    action: NegotiationAction
    rationale: str
    filled_params: dict[str, object] | None = None
    confirmed_intent: str | None = None
    feasibility_summary: str | None = None


class A2ATNegotiationDecision(_DecisionFields):
    """Decision schema exposed to the A2A-T decision model.

    A2A-T has no counter performative, so the schema omits ``counter_proposal`` and
    ``counter_params``. Exposing them lets a model return ``action=accept`` together with counter
    fields, a self-contradictory decision the client then rejects and retries.

    Attributes:
        action: Intent of the decision on the A2A-T reply channel.
    """

    action: Literal["accept", "reject", "abort"]


class PureNegotiationDecision(_DecisionFields):
    """Decision schema exposed to the standard-A2A decision model.

    Standard A2A has a free-text reply channel, so a revised plan is a ``counter`` carrying
    ``counter_proposal`` and optional ``counter_params``. An A2A-T decision is never validated
    against this schema by the model; the flow still uses it as the common runtime decision type.

    Attributes:
        counter_proposal: Natural-language revised answer on ``counter``.
        counter_params: Sample-only ``{cellId, window, targetRate}`` plan accompanying a sample
            ``counter`` decision. It is not an A2A-T wire field and is never sent to the vendor.
    """

    counter_proposal: str | None = None
    counter_params: dict[str, object] | None = None


#: Runtime decision type returned by every decision provider and consumed by the flows. It is
#: the standard-A2A schema (the superset): A2A-T model output is parsed into it too, while the
#: flows never read the counter fields of an A2A-T decision.
NegotiationDecision = PureNegotiationDecision


#: Decision fields that only an ``accept`` or ``counter`` may carry. A terminal refusal that still
#: states an agreed plan is a self-contradictory decision, not a valid one.
_ACTION_ONLY_FIELDS: Final[tuple[str, ...]] = (
    "filled_params",
    "counter_proposal",
    "counter_params",
    "confirmed_intent",
    "feasibility_summary",
)

#: Decision fields that belong only to a ``counter``. An ``accept`` carrying one of them states two
#: actions at once: the model agreed with the server while also proposing a counter plan.
_COUNTER_ONLY_FIELDS: Final[tuple[str, ...]] = (
    "counter_proposal",
    "counter_params",
)


def decision_consistency_problem(decision: NegotiationDecision) -> str | None:
    """Return why one decision contradicts itself, or ``None`` when it is consistent.

    The model can finish a turn with ``action=reject`` while its other fields state the accepted
    plan (the reported live run), or with ``action=accept`` while it also carries counter fields.
    Downstream code must not guess which field the model meant: the caller retries once and then
    fails instead of silently accepting or rejecting.
    """
    if decision.action in ("reject", "abort"):
        carried = [
            name
            for name in _ACTION_ONLY_FIELDS
            if _decision_field_has_value(getattr(decision, name, None))
        ]
        if carried:
            return f"{decision.action} also carries {', '.join(carried)}"
        return None
    if decision.action == "accept":
        carried = [
            name
            for name in _COUNTER_ONLY_FIELDS
            if _decision_field_has_value(getattr(decision, name, None))
        ]
        if carried:
            return f"accept also carries {', '.join(carried)}"
    return None


def _decision_field_has_value(value: object) -> bool:
    """Return whether one optional decision field carries anything meaningful."""
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (dict, list, tuple, set)):
        return bool(value)
    return True


class NegotiationAreaOption(BaseModel):
    """One selectable area on an information proposal.

    Attributes:
        value: Canonical English name of the area.
        labels: Localized canonical names.
        aliases: Other accepted spellings.
        score: Fuzzy-match score in ``[0, 1]``.
        recommended: Whether the server ranks this area as the closest match.
    """

    value: str
    labels: dict[str, str] = Field(default_factory=dict)
    aliases: list[str] = Field(default_factory=list)
    score: float = 0.0
    recommended: bool = False

    def label(self, language: str) -> str:
        """Return the option label in ``language``, falling back to the canonical value."""
        return self.labels.get(language, self.value)


class NegotiationOptions(BaseModel):
    """Sample-only choices attached to one inbound proposal.

    Attributes:
        field: Task-T parameter the choices fill.
        requested: Value the client originally requested.
        keep: Task-T parameters the choice leaves unchanged.
        options: Selectable values, best match first.
    """

    field: str = "region"
    requested: str | None = None
    keep: list[str] = Field(default_factory=list)
    options: list[NegotiationAreaOption] = Field(default_factory=list)


class NegotiationProposeView(BaseModel):
    """Provider-facing view of one inbound ``Propose`` message.

    Attributes:
        negotiation_id: Negotiation session identifier (``negotiationContext.id``).
        kind: Negotiation type on A2A-T (``information``, ``target`` or ``feasibility``);
            ``untagged`` on standard A2A, which has no negotiation-type extension.
        round: Current 1-based negotiation round.
        max_rounds: Round budget of the session.
        content: Rendered Negotiation-T text of the proposal.
        performative: Performative of the inbound message, always ``PROPOSE`` in this view.
        template_uri: Negotiation-T template URI carried by the message.
        context_id: A2A context id the negotiation belongs to, when known.
        parameters: Proposal parameters, when the server sent structured content.
        options: Sample-only choices the client may select (for example served areas).
    """

    negotiation_id: str
    kind: str
    round: int = Field(ge=1)
    max_rounds: int = Field(ge=1)
    content: str
    performative: str = "PROPOSE"
    template_uri: str | None = None
    context_id: str | None = None
    parameters: dict[str, object] | None = None
    options: NegotiationOptions | None = None
