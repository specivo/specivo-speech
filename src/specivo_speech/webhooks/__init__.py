"""Webhooks: tell a tenant's registered endpoints when a job ends.

- ``signing``: Standard Webhooks signatures (``webhook-id``, ``webhook-timestamp``,
  ``webhook-signature``) and the sealing of each endpoint's secret.
- ``egress``: which addresses the service may call, and one checked HTTP request (the
  resolved address is checked and connected to; no redirects; bounded time and size).
- ``dispatch``: the housekeeper's loop: fan the outbox out into deliveries, send due
  deliveries, record attempts with the retry schedule, turn failing endpoints off.

The event names, their payloads and the request body are in ``core.webhook_events``, which
every writer of an event uses.

Only the housekeeper (``dispatch``) makes outbound calls; the API only checks a URL.
"""
