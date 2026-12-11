"""Tests of the client-to-server bearer token and the secured AgentCard."""

from __future__ import annotations

from dataclasses import replace
from typing import Any, cast

import httpx
import pytest
from a2a.server.agent_execution.agent_executor import AgentExecutor
from a2a.server.agent_execution.context import RequestContext
from a2a.server.events.event_queue import EventQueue
from ossagent.runtime.client_runtime import _server_auth_headers
from shared.config import SampleConfig
from testing.mock_ran_agent.server_app import (
    EMS_SESSION_PATH,
    SERVE_AGENT_CARD_ENV_KEY,
    _serve_agent_card_from_env,
    build_agent_card,
    build_rest_app,
)


class _NoopExecutor(AgentExecutor):
    """Executor double that satisfies the request handler contract."""

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        del context, event_queue

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        del context, event_queue


def _app(token: str, *, serve_agent_card: bool = True) -> Any:
    card = build_agent_card(host="127.0.0.1", port=8000, secured=bool(token))
    return build_rest_app(
        agent_card=card,
        executor=cast(Any, _NoopExecutor()),
        auth_token=token,
        serve_agent_card=serve_agent_card,
    )


async def test_a2a_routes_require_the_server_bearer() -> None:
    """Discovery and health stay public; every message/task route needs the token."""
    app = _app("server-secret")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        card = await client.get("/.well-known/agent-card.json")
        health = await client.get("/health")
        metrics = await client.get("/metrics")
        anonymous = await client.post("/message:send", json={})
        tenant = await client.post("/tenant-a/message:send", json={})
        authorized = await client.post(
            "/message:send",
            json={},
            headers={"Authorization": "Bearer server-secret"},
        )

    assert card.status_code == 200
    assert health.status_code == 200
    assert metrics.status_code == 401
    assert anonymous.status_code == 401
    assert tenant.status_code == 401
    assert authorized.status_code != 401


def test_the_card_declares_bearer_only_when_secured() -> None:
    secured = build_agent_card(host="127.0.0.1", port=8000, secured=True)
    open_card = build_agent_card(host="127.0.0.1", port=8000)

    assert "bearer" in secured.security_schemes
    assert secured.security_requirements
    assert not open_card.security_schemes
    assert not open_card.security_requirements


def test_the_client_header_follows_the_configured_token(
    offline_config: SampleConfig,
) -> None:
    assert _server_auth_headers(offline_config) == {}

    secured = replace(offline_config, server_auth_token="server-secret")
    assert _server_auth_headers(secured) == {"Authorization": "Bearer server-secret"}


async def test_ems_session_endpoint_issues_the_service_token() -> None:
    """The vendor-style session PUT is public and returns the token the A2A routes accept."""
    app = _app("server-secret")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        session = await client.put(
            EMS_SESSION_PATH,
            json={"grantType": "password", "userName": "operator", "value": "secret"},
        )
        token = session.json()["accessSession"]
        authorized = await client.post(
            "/message:send",
            json={},
            headers={"Authorization": f"Bearer {token}"},
        )

    assert session.status_code == 200
    assert token == "server-secret"
    assert session.json()["expires"] == 1800
    assert authorized.status_code != 401


async def test_ems_session_endpoint_rejects_invalid_credentials() -> None:
    """Missing credentials are refused and a malformed body is a client error."""
    app = _app("server-secret")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        missing = await client.put(EMS_SESSION_PATH, json={"grantType": "password"})
        malformed = await client.put(
            EMS_SESSION_PATH,
            content=b"not-json",
            headers={"Content-Type": "application/json"},
        )

    assert missing.status_code == 401
    assert malformed.status_code == 400


async def test_ems_session_endpoint_stays_open_without_a_service_token() -> None:
    """An unsecured reference server still answers the session PUT with a usable token."""
    app = _app("")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        session = await client.put(
            EMS_SESSION_PATH,
            json={"grantType": "password", "userName": "operator", "value": "secret"},
        )

    assert session.status_code == 200
    assert session.json()["accessSession"]
    assert session.json()["expires"] == 1800


async def test_the_mock_can_run_without_the_agent_card() -> None:
    """An EMS-only run must not expose discovery, while the session and A2A routes keep working."""
    app = _app("", serve_agent_card=False)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        card = await client.get("/.well-known/agent-card.json")
        extended = await client.get("/extendedAgentCard", follow_redirects=True)
        tenant_extended = await client.get("/tenant-a/extendedAgentCard", follow_redirects=True)
        health = await client.get("/health")
        session = await client.put(
            EMS_SESSION_PATH,
            json={"grantType": "password", "userName": "operator", "value": "secret"},
        )
        send = await client.post("/message:send", json={})

    assert card.status_code == 404
    assert extended.status_code == 404
    assert tenant_extended.status_code == 404
    assert health.status_code == 200
    assert session.status_code == 200
    assert send.status_code != 404


def test_the_agent_card_switch_reads_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """The standalone mock can be pinned to EMS-only with one environment key."""
    monkeypatch.delenv(SERVE_AGENT_CARD_ENV_KEY, raising=False)
    assert _serve_agent_card_from_env() is True

    for value in ("0", "false", "no", "off", "FALSE"):
        monkeypatch.setenv(SERVE_AGENT_CARD_ENV_KEY, value)
        assert _serve_agent_card_from_env() is False

    monkeypatch.setenv(SERVE_AGENT_CARD_ENV_KEY, "1")
    assert _serve_agent_card_from_env() is True


async def test_the_blocking_send_wrapper_ignores_return_immediately() -> None:
    """A direct client that does not poll still gets the negotiation question in the response."""
    from testing.mock_ran_agent.server_app import _BlockingSendRequestHandler

    class _Inner:
        seen: bool | None = None

        async def on_message_send(self, params: Any, context: Any) -> str:
            del context
            self.seen = params.configuration.return_immediately
            return "task"

    class _Configuration:
        return_immediately = True

    class _Params:
        configuration = _Configuration()

    inner = _Inner()
    handler = _BlockingSendRequestHandler(inner)
    params = _Params()

    assert await handler.on_message_send(params, object()) == "task"
    assert inner.seen is False
