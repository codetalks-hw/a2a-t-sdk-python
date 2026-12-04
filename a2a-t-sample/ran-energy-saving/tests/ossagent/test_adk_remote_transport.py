"""The ADK send-channel adapter must preserve the flow's exact A2A request."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from a2a.client.client import ClientCallContext
from a2a.types import Message, Role, SendMessageRequest
from a2a_t.core.metadata import NEGOTIATION_T_EXTENSION_URI, TASK_T_EXTENSION_URI
from google.adk.a2a.agent import ParametersConfig
from integration_helpers import (
    free_tcp_port,
    offline_direct_config,
    run_scenario_flow,
    running_server,
)
from ossagent.business.scenario import SCENARIO_INFORMATION
from ossagent.runtime.assembly.observed import _SdkObservedTransport
from ossagent.runtime.discovery import ems_agent_card
from ossagent.runtime.transport.adk_remote import (
    AdkRemoteA2aTransport,
    AdkSendClient,
    AdkSendFrame,
    AdkSendResultBus,
    build_request_interceptor,
)
from shared.config import TRANSPORT_SSE, TRANSPORT_WEBHOOK, load_config


class RecordingSampleTransport:
    """Record every send and return one canned normalized batch."""

    def __init__(
        self,
        batch: list[dict[str, object]] | None = None,
        *,
        error: Exception | None = None,
    ) -> None:
        self.batch = list(batch or [])
        self.error = error
        self.requests: list[tuple[SendMessageRequest, ClientCallContext]] = []
        self.sinks: list[Any] = []
        self.cancelled: list[str] = []
        self.closed = False

    async def send(
        self,
        request: SendMessageRequest,
        call_context: ClientCallContext,
    ) -> list[dict[str, object]]:
        self.requests.append((request, call_context))
        if self.error is not None:
            raise self.error
        return list(self.batch)

    def set_event_sink(self, sink: Any | None) -> None:
        self.sinks.append(sink)

    async def cancel(self, task_id: str, call_context: ClientCallContext | None = None) -> None:
        del call_context
        self.cancelled.append(task_id)

    async def aclose(self) -> None:
        self.closed = True


def _flow_request() -> tuple[SendMessageRequest, ClientCallContext]:
    request = SendMessageRequest()
    request.message.message_id = "flow-message"
    request.message.role = Role.ROLE_USER
    request.message.parts.add().text = "operator label"
    request.message.context_id = "context-1"
    request.message.metadata[TASK_T_EXTENSION_URI] = "rendered Task-T"
    request.message.metadata["templateUri"] = "Task-T/network-layer/ran-energy-saving/v1"
    request.message.metadata[NEGOTIATION_T_EXTENSION_URI] = "rendered Negotiation-T"
    request.configuration.return_immediately = True
    call_context = ClientCallContext(
        service_parameters={
            "A2A-Extensions": f"{TASK_T_EXTENSION_URI},{NEGOTIATION_T_EXTENSION_URI}",
            "traceparent": "00-trace-span-01",
        },
        timeout=7.0,
    )
    return request, call_context


async def _drain(client: AdkSendClient, request: SendMessageRequest) -> list[Any]:
    return [item async for item in client.send_message(request)]


async def test_send_client_forwards_the_flow_request_exactly() -> None:
    """The ADK-built request is ignored; the sample sees the flow's original request."""
    request, call_context = _flow_request()
    batch: list[dict[str, object]] = [{"kind": "message", "text": "server reply"}]
    sample = RecordingSampleTransport(batch)
    frame = AdkSendFrame.from_request(request, call_context)
    bus = AdkSendResultBus()
    client = AdkSendClient(sample_transport=sample, frame_provider=lambda: frame, bus=bus)

    adk_request = SendMessageRequest()
    adk_request.message.message_id = "adk-generated"
    adk_request.message.parts.add().text = "adk label"

    assert await _drain(client, adk_request) == []
    assert len(sample.requests) == 1
    sent_request, sent_context = sample.requests[0]
    assert sent_request == request
    assert sent_request.message.metadata[TASK_T_EXTENSION_URI] == "rendered Task-T"
    assert sent_context.timeout == 7.0
    assert sent_context.service_parameters["A2A-Extensions"] == (
        f"{TASK_T_EXTENSION_URI},{NEGOTIATION_T_EXTENSION_URI}"
    )
    assert bus.frames == batch


async def test_interceptor_preserves_standard_extension_fields_and_headers() -> None:
    """The ADK message carries the standard A2A extension fields, not a private shape."""
    request, call_context = _flow_request()
    frame = AdkSendFrame.from_request(request, call_context)
    interceptor = build_request_interceptor(lambda: frame)

    adk_message = Message()
    adk_message.message_id = "adk-generated"
    adk_message.parts.add().text = "adk label"
    parameters = ParametersConfig(
        client_call_context=ClientCallContext(
            service_parameters={"traceparent": "00-trace-span-01"}
        )
    )

    intercepted, intercepted_parameters = await interceptor.before_request(
        None, adk_message, parameters
    )

    assert intercepted.message_id == "flow-message"
    assert intercepted.context_id == "context-1"
    assert intercepted.parts[0].text == "operator label"
    assert intercepted.metadata[TASK_T_EXTENSION_URI] == "rendered Task-T"
    assert intercepted.metadata["templateUri"] == "Task-T/network-layer/ran-energy-saving/v1"
    assert intercepted.metadata[NEGOTIATION_T_EXTENSION_URI] == "rendered Negotiation-T"
    assert intercepted_parameters.client_call_context is not None
    assert intercepted_parameters.client_call_context.timeout == 7.0
    assert intercepted_parameters.client_call_context.service_parameters["traceparent"] == (
        "00-trace-span-01"
    )
    assert intercepted_parameters.client_call_context.service_parameters["A2A-Extensions"] == (
        f"{TASK_T_EXTENSION_URI},{NEGOTIATION_T_EXTENSION_URI}"
    )


async def test_send_client_records_transport_error_instead_of_raising() -> None:
    """ADK turns send exceptions into events; the adapter records the real error."""
    request, call_context = _flow_request()
    sample = RecordingSampleTransport(error=RuntimeError("vendor reset"))
    frame = AdkSendFrame.from_request(request, call_context)
    bus = AdkSendResultBus()
    client = AdkSendClient(sample_transport=sample, frame_provider=lambda: frame, bus=bus)

    assert await _drain(client, SendMessageRequest()) == []
    assert bus.error == "vendor reset"
    assert bus.frames == []


async def test_send_client_requires_a_current_frame() -> None:
    """One send at a time: a missing frame is a programming error, not an empty send."""
    sample = RecordingSampleTransport()
    bus = AdkSendResultBus()
    client = AdkSendClient(sample_transport=sample, frame_provider=lambda: None, bus=bus)

    try:
        await _drain(client, SendMessageRequest())
    except RuntimeError as error:
        assert "frame" in str(error).lower()
    else:  # pragma: no cover - the assertion below explains the failure
        raise AssertionError("the client must reject a send without a flow frame")


async def test_adapter_runs_remote_agent_and_returns_the_sample_batch() -> None:
    """The real ADK agent executes the send; the sample transport owns the wire and the batch."""
    request, call_context = _flow_request()
    batch: list[dict[str, object]] = [{"kind": "message", "text": "server reply"}]
    sample = RecordingSampleTransport(batch)
    card = ems_agent_card("http://127.0.0.1:1/a2a/json")
    async with httpx.AsyncClient() as http:
        adapter = AdkRemoteA2aTransport(
            sample_transport=sample,
            agent_card=card,
            run_id="run-1",
            httpx_client=http,
        )
        try:
            result = await adapter.send(request, call_context)
        finally:
            await adapter.aclose()

    assert result == batch
    assert len(sample.requests) == 1
    assert sample.requests[0][0] == request


async def test_adapter_raises_the_sample_transport_error() -> None:
    """ADK wraps send exceptions in events; the adapter must surface the real failure."""
    request, call_context = _flow_request()
    sample = RecordingSampleTransport(error=RuntimeError("vendor reset"))
    card = ems_agent_card("http://127.0.0.1:1/a2a/json")
    async with httpx.AsyncClient() as http:
        adapter = AdkRemoteA2aTransport(
            sample_transport=sample,
            agent_card=card,
            run_id="run-1",
            httpx_client=http,
        )
        try:
            try:
                await adapter.send(request, call_context)
            except RuntimeError as error:
                assert "vendor reset" in str(error)
            else:  # pragma: no cover - the assertion below explains the failure
                raise AssertionError("the adapter must raise the transport error")
        finally:
            await adapter.aclose()


async def test_adapter_forwards_the_live_event_sink_to_the_sample_transport() -> None:
    """The Web UI timeline must keep updating while the ADK-driven phase is running."""
    sample = RecordingSampleTransport()
    card = ems_agent_card("http://127.0.0.1:1/a2a/json")
    sink: list[dict[str, object]] = []

    async with httpx.AsyncClient() as http:
        adapter = AdkRemoteA2aTransport(
            sample_transport=sample,
            agent_card=card,
            run_id="run-1",
            httpx_client=http,
        )
        try:
            adapter.set_event_sink(sink.append)
            assert sample.sinks[-1] == sink.append
        finally:
            await adapter.aclose()


async def test_observed_wrapper_forwards_lifecycle_to_the_inner_transport(
    tmp_path: Path,
) -> None:
    """The SDK span decorator must not hide the sink/cancel/aclose seams of the EMS transport."""
    inner = RecordingSampleTransport()
    observed = _SdkObservedTransport(
        inner,
        config=load_config(env_path=tmp_path / ".env"),
        operation="SendMessage",
    )
    sink: list[dict[str, object]] = []

    observed.set_event_sink(sink.append)
    await observed.cancel("task-1")
    await observed.aclose()

    assert inner.sinks[-1] == sink.append
    assert inner.cancelled == ["task-1"]
    assert inner.closed is True


@pytest.mark.parametrize("event_transport", [TRANSPORT_SSE, TRANSPORT_WEBHOOK])
async def test_the_adk_send_channel_preserves_the_negotiation_sequence(
    event_transport: str,
    english_language: None,
) -> None:
    """The real server sees the same A2A-T wire whether ADK or the plain transport sends it."""
    del english_language
    server_config = offline_direct_config(free_tcp_port(), transport=event_transport)
    adk_config = replace(server_config, client_adk_transport=True)

    with running_server(server_config):
        baseline, baseline_exchange = await run_scenario_flow(
            server_config, SCENARIO_INFORMATION, event_transport
        )
        adk_result, adk_exchange = await run_scenario_flow(
            adk_config, SCENARIO_INFORMATION, event_transport
        )

    assert adk_result.final_state == baseline.final_state
    assert adk_exchange.steps == baseline_exchange.steps
