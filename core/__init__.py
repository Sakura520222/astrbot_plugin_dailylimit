"""DailyLimit 3.0 core package.

Responsibility split (one module per concern, no forwarding layers):

- ``cycles``: reset-period clock (cycle date, next reset, boundaries).
- ``rules``: parse/serialize the historical multi-line rule text formats and
  publish an immutable :class:`RulesSnapshot` used by every reader.
- ``storage``: SQLite persistence (aiosqlite) for quota buckets, usage
  summaries, identities, blocks and the migration ledger.
- ``quota``: one-request admit decision (scope + limit resolution + atomic
  reservation).
- ``security``: bounded-memory abuse detection with persisted blocks.
- ``notify``: admin notifications through explicitly configured UMOs.
- ``render``: chat message templates (status / exceeded / reminders).
- ``stats``: the single query layer consumed by both chat commands and the
  plugin Page.
- ``migration``: neutral snapshot import (from the transitional Redis export
  tool) with a write-once ledger.
- ``page``: plugin Page Web API handlers and the instance-agnostic
  dispatcher.

User-visible strings (chat replies, Page copy) stay Chinese per project
convention; code comments and log messages are English.
"""
