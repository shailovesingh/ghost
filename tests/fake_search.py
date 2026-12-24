"""A stand-in for both search services: no network. It keeps every query it was sent."""

from __future__ import annotations

from collections.abc import Callable

HIT = {
    "title": "Agentic commerce explained",
    "url": "https://example.com/agentic-commerce",
    "extract": "Agents that buy things for people.",
}


class FakeSearch:
    def __init__(self, *results: dict[str, str], on_send: Callable[[str], None] | None = None):
        self.results = list(results) or [HIT]
        self.on_send = on_send
        self.queries: list[str] = []

    def __call__(self, query: str, check: Callable[[], None]) -> list[dict[str, str]]:
        if self.on_send:
            self.on_send(query)
        self.queries.append(query)
        return [dict(r) for r in self.results]
