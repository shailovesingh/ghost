"""The local API and page of `ghost ui` (Phase 6, decisions D46-D49).

Only this package imports `fastapi` and `uvicorn`, and only `ghost ui` imports this package's
server: `ghost do` and `ghost info` never load them.
"""
