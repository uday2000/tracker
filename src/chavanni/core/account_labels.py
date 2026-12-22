"""Account label formatting shared by the API, MCP, previews and logs.

Other account identities (demat numbers, folios) are shown as stored.
"""

from __future__ import annotations


def account_label(
    institution: str | None, external_id: str | None, kind: str | None = None
) -> str:
    """Display label for an account."""
    ext = str(external_id or "")
    return f"{institution or ''} · {ext}"
