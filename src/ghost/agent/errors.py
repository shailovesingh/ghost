"""The exceptions of the agent loop and its host: small, so that anything can import them."""

from __future__ import annotations


class CannotResume(Exception):
    """The task cannot be continued (unknown id, damaged state, another provider). `delete` says
    the loop found nothing left to continue and the task's saved files are to be deleted (in the
    box the host does it, as the box cannot)."""

    def __init__(self, message: str = "", *, delete: bool = False) -> None:
        super().__init__(message)
        self.delete = delete


class TaskBusy(CannotResume):
    """Another Ghost process is running this task."""


class HostError(Exception):
    """The host refused a request, or the pipe broke. `kind` says which (`limit`, `refused`,
    `gone`, ...). In the box this ends the task like any other unexpected failure."""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind
