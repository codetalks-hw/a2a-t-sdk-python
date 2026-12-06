"""Process-level webhook receiver and per-run router of the A2A client.

The receiver is a capability of the A2A client, not a generic shared utility: the client owns the
callback port, the per-run queue routing and the push-to-run binding described in
:mod:`ossagent.runtime.webhook.router`.
"""

from ossagent.runtime.webhook.router import (
    SharedWebhook,
    WebhookRouter,
    WebhookSubscription,
    close_shared_webhooks,
    get_shared_webhook,
)

__all__ = [
    "SharedWebhook",
    "WebhookRouter",
    "WebhookSubscription",
    "close_shared_webhooks",
    "get_shared_webhook",
]
