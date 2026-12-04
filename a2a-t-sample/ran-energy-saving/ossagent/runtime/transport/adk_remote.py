"""ADK RemoteA2aAgent as a per-message send channel.

The deterministic client flow stays the owner of the A2A-T protocol. This module only lets
``RemoteA2aAgent`` execute each send: the agent's A2A client delegates to the sample transport,
which already owns the HTTP/SSE/webhook behaviour, identity headers and evidence.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx
from a2a.client.client import ClientCallContext, ClientConfig
from a2a.client.client_factory import ClientFactory
from a2a.types import AgentCard, SendMessageRequest, StreamResponse
from a2a.utils.constants import TransportProtocol
from google.adk.a2a.agent.config import (
    A2aRemoteAgentConfig,
    ParametersConfig,
    RequestInterceptor,
)
from google.adk.agents.remote_a2a_agent import RemoteA2aAgent
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types as genai_types
from google.protobuf.json_format import MessageToDict


@dataclass(frozen=True)
class AdkSendFrame:
    """The exact flow-built request replayed through the ADK agent."""

    request: SendMessageRequest
    call_context: ClientCallContext

    @classmethod
    def from_request(
        cls,
        request: SendMessageRequest,
        call_context: ClientCallContext,
    ) -> AdkSendFrame:
        """Copy the flow request so later mutation cannot change what is sent."""
        copied_request = SendMessageRequest()
        copied_request.CopyFrom(request)
        copied_context = ClientCallContext(
            state=dict(call_context.state or {}),
            timeout=call_context.timeout,
            service_parameters=dict(call_context.service_parameters or {}),
        )
        return cls(request=copied_request, call_context=copied_context)


@dataclass
class AdkSendResultBus:
    """Run-scoped record of the sample transport's normalized batch."""

    frames: list[dict[str, object]] = field(default_factory=list)
    error: str | None = None

    def reset(self) -> None:
        """Clear the previous send's batch and error."""
        self.frames.clear()
        self.error = None

    def record(self, batch: list[dict[str, object]]) -> None:
        """Append one send's normalized events."""
        self.frames.extend(batch)


class AdkSendClient:
    """Minimal A2A client surface consumed by ``RemoteA2aAgent``.

    ``RemoteA2aAgent`` only needs ``send_message``; the request it builds is intentionally
    ignored. The flow's own request is the exact wire contract, including the standard A2A-T
    metadata and extension header.
    """

    def __init__(
        self,
        *,
        sample_transport: Any,
        frame_provider: Callable[[], AdkSendFrame | None],
        bus: AdkSendResultBus,
    ) -> None:
        self._sample_transport = sample_transport
        self._frame_provider = frame_provider
        self._bus = bus

    async def send_message(
        self,
        request: SendMessageRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> AsyncIterator[StreamResponse]:
        """Delegate one send to the sample transport and record its batch.

        ADK converts a send exception into an event instead of propagating it. The real error is
        recorded on the bus so the flow-level adapter can raise it after the ADK run.
        """
        del request, context
        frame = self._frame_provider()
        if frame is None:
            raise RuntimeError("No ADK send frame is active")
        try:
            batch = await self._sample_transport.send(frame.request, frame.call_context)
        except Exception as exc:  # noqa: BLE001 - the flow must see the transport error
            self._bus.error = str(exc)
        else:
            self._bus.record(batch)
        if False:  # pragma: no cover - keeps this an async generator
            yield StreamResponse()

    async def close(self) -> None:
        """No owned resource: the sample transport owns the HTTP client."""
        return None


def build_request_interceptor(
    frame_provider: Callable[[], AdkSendFrame | None],
) -> RequestInterceptor:
    """Build the interceptor that copies the flow request onto ADK's A2A message."""

    async def before_request(
        ctx: Any,
        message: Any,
        parameters: ParametersConfig,
    ) -> tuple[Any, ParametersConfig]:
        del ctx
        frame = frame_provider()
        if frame is None:
            raise RuntimeError("No ADK send frame is active")

        message.CopyFrom(frame.request.message)
        call_context = parameters.client_call_context or ClientCallContext()
        merged = dict(call_context.service_parameters or {})
        merged.update(frame.call_context.service_parameters or {})
        call_context.service_parameters = merged
        if frame.call_context.timeout is not None:
            call_context.timeout = frame.call_context.timeout
        parameters.client_call_context = call_context
        if frame.request.metadata:
            parameters.request_metadata = MessageToDict(frame.request.metadata)
        return message, parameters

    return RequestInterceptor(before_request=before_request)


class AdkTransportError(RuntimeError):
    """Raised when the ADK send path cannot complete the flow's request."""


class _InjectedClientFactory(ClientFactory):
    """Give ``RemoteA2aAgent`` the sample-backed client instead of a real transport."""

    def __init__(self, *, client: AdkSendClient, config: ClientConfig) -> None:
        super().__init__(config)
        self._client = client

    def create(
        self,
        card: AgentCard,
        interceptors: list[Any] | None = None,
    ) -> Any:
        del card, interceptors
        return self._client


class AdkRemoteA2aTransport:
    """Flow-level ``ClientTransport`` that executes every send through ``RemoteA2aAgent``.

    The deterministic flow still builds the exact ``SendMessageRequest``. ``RemoteA2aAgent``
    runs one invocation per send and its A2A client delegates to the sample transport, which
    owns the HTTP/SSE/webhook call, identity headers, push registration and wire evidence.
    """

    def __init__(
        self,
        *,
        sample_transport: Any,
        agent_card: AgentCard,
        run_id: str,
        httpx_client: httpx.AsyncClient | None = None,
        user_id: str = "oss-client",
        app_name: str = "ran_oss_remote_a2a",
        timeout: float = 600.0,
    ) -> None:
        self._sample = sample_transport
        self._run_id = run_id
        self._user_id = user_id
        self._bus = AdkSendResultBus()
        self._frame: AdkSendFrame | None = None
        self._sends = 0
        self._send_lock = asyncio.Lock()
        self._owns_httpx = httpx_client is None
        self._httpx_client = httpx_client or httpx.AsyncClient(trust_env=False)

        client_config = ClientConfig(
            streaming=True,
            httpx_client=self._httpx_client,
            supported_protocol_bindings=[TransportProtocol.HTTP_JSON],
            use_client_preference=True,
        )
        send_client = AdkSendClient(
            sample_transport=sample_transport,
            frame_provider=lambda: self._frame,
            bus=self._bus,
        )
        self._agent = RemoteA2aAgent(
            name="ran_peer",
            agent_card=agent_card,
            description="RAN energy-saving peer reached through the deterministic client flow.",
            httpx_client=self._httpx_client,
            timeout=timeout,
            a2a_client_factory=_InjectedClientFactory(
                client=send_client,
                config=client_config,
            ),
            config=A2aRemoteAgentConfig(
                request_interceptors=[build_request_interceptor(lambda: self._frame)],
                forward_session_id_as_context_id=False,
            ),
            use_legacy=True,
        )
        self._runner = Runner(
            agent=self._agent,
            app_name=app_name,
            session_service=InMemorySessionService(),
            auto_create_session=True,
        )

    async def send(
        self,
        request: SendMessageRequest,
        call_context: ClientCallContext,
    ) -> list[dict[str, object]]:
        """Run one ADK invocation and return the sample transport's normalized batch."""
        async with self._send_lock:
            self._frame = AdkSendFrame.from_request(request, call_context)
            self._bus.reset()
            self._sends += 1
            events: list[str] = []
            try:
                label = request.message.parts[0].text if request.message.parts else "send"
                new_message = genai_types.Content(
                    role="user",
                    parts=[genai_types.Part(text=str(label or "send"))],
                )
                async for event in self._runner.run_async(
                    user_id=self._user_id,
                    session_id=f"{self._run_id}:{self._sends}",
                    new_message=new_message,
                ):
                    if event.error_message:
                        events.append(event.error_message)
            finally:
                self._frame = None

            if self._bus.error is not None:
                raise AdkTransportError(self._bus.error)
            if events:
                raise AdkTransportError(events[0])
            return list(self._bus.frames)

    def set_event_sink(self, event_sink: Callable[[dict[str, object]], None] | None) -> None:
        """Forward the flow's live sink to the transport that actually streams events."""
        setter = getattr(self._sample, "set_event_sink", None)
        if callable(setter):
            setter(event_sink)

    async def cancel(
        self,
        task_id: str,
        call_context: ClientCallContext | None = None,
    ) -> None:
        """Delegate cancellation to the sample transport."""
        cancel = getattr(self._sample, "cancel", None)
        if not callable(cancel):
            raise AdkTransportError("The A2A transport cannot cancel a Task")
        await cancel(task_id, call_context)

    async def aclose(self) -> None:
        """Close the ADK runner/agent and any HTTP client this adapter owns."""
        close_runner = getattr(self._runner, "close", None)
        if callable(close_runner):
            await close_runner()
        cleanup = getattr(self._agent, "cleanup", None)
        if callable(cleanup):
            await cleanup()
        close_sample = getattr(self._sample, "aclose", None)
        if callable(close_sample):
            await close_sample()
        if self._owns_httpx:
            await self._httpx_client.aclose()
