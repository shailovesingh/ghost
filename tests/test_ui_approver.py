"""WebApprover: the page's answer is accepted only for the one open question, once, and only for
the hash that was shown (decision D47). Everything else is refused and never approves."""

import threading
import time

from ghost.api.approver import WebApprover
from ghost.security.approval import ApprovalRequest, make_request
from ghost.tools.base import CancelToken, RiskTier


def request(*ops: str) -> ApprovalRequest:
    return make_request("fs.move", RiskTier.R2, ops or ("move a -> b",))


class Asking:
    """Runs `approver.ask` on a thread (as the task does) and records what the page was told."""

    def __init__(self, timeout=30.0, cancel=None, req=None):
        self.cancel = cancel or CancelToken()
        self.opened: list[tuple[ApprovalRequest, str, float]] = []
        self.closed: list[tuple[str, str]] = []
        self.opened_event = threading.Event()
        self.closed_event = threading.Event()
        self.approver = WebApprover(self.cancel, self._open, self._close, timeout=timeout)
        self.request = req or request()
        self.result = None
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        assert self.opened_event.wait(5)

    def _open(self, req, request_id, seconds):
        self.opened.append((req, request_id, seconds))
        self.opened_event.set()

    def _close(self, request_id, reason):
        self.closed.append((request_id, reason))
        self.closed_event.set()

    def _run(self):
        self.result = self.approver.ask(self.request)

    @property
    def id(self) -> str:
        return self.opened[0][1]

    def finish(self):
        self.thread.join(5)
        assert not self.thread.is_alive()
        return self.result


def test_approve_for_the_shown_hash_approves():
    a = Asking()
    assert a.approver.answer(a.id, a.request.ops_hash, True) is True
    r = a.finish()
    assert r.approved and r.ops_hash == a.request.ops_hash and not r.unattended
    assert a.closed == [(a.id, "approved")]


def test_deny_is_a_no_from_the_owner_not_unattended():
    a = Asking()
    assert a.approver.answer(a.id, a.request.ops_hash, False) is True
    r = a.finish()
    assert not r.approved and not r.unattended and r.reason == "not approved"
    assert a.closed == [(a.id, "denied")]


def test_the_page_is_told_the_question_and_the_seconds():
    a = Asking(timeout=30)
    req, _, seconds = a.opened[0]
    assert req is a.request and seconds == 30
    a.approver.answer(a.id, a.request.ops_hash, False)
    a.finish()


def test_a_wrong_hash_denies_the_question_and_never_approves():
    a = Asking()
    assert a.approver.answer(a.id, "0" * 64, True) is False
    r = a.finish()
    assert not r.approved and r.ops_hash == a.request.ops_hash
    assert a.closed == [(a.id, "denied")]


def test_an_answer_for_another_question_is_refused_and_the_question_stays_open():
    a = Asking()
    assert a.approver.answer("not-the-id", a.request.ops_hash, True) is False
    assert a.thread.is_alive() and a.closed == []  # a stale click does not end the real question
    assert a.approver.current() is not None
    a.approver.answer(a.id, a.request.ops_hash, False)
    a.finish()


def test_a_second_answer_is_refused():
    a = Asking()
    assert a.approver.answer(a.id, a.request.ops_hash, True) is True
    a.finish()
    assert a.approver.answer(a.id, a.request.ops_hash, True) is False
    assert a.approver.answer(a.id, a.request.ops_hash, False) is False
    assert a.result.approved  # the first answer stands


def test_an_answer_with_nothing_open_is_refused():
    approver = WebApprover(CancelToken(), lambda *a: None, lambda *a: None)
    assert approver.answer("x", "y", True) is False
    assert approver.current() is None


def test_no_answer_in_time_is_a_deny_that_says_nobody_answered():
    a = Asking(timeout=0.3)
    r = a.finish()
    assert not r.approved and r.unattended and r.reason == "timed out"
    assert a.closed == [(a.id, "timed out")]


def test_an_answer_after_the_timeout_is_refused_and_does_not_approve():
    a = Asking(timeout=0.2)
    r = a.finish()
    assert a.approver.answer(a.id, a.request.ops_hash, True) is False
    assert not r.approved and r.unattended


def test_stop_ends_the_wait_as_cancelled_within_a_moment():
    a = Asking()
    start = time.monotonic()
    a.cancel.cancel()
    r = a.finish()
    assert time.monotonic() - start < 2
    assert not r.approved and not r.unattended and r.reason == "cancelled"
    assert a.closed == [(a.id, "cancelled")]
    assert a.approver.answer(a.id, a.request.ops_hash, True) is False


def test_the_answer_and_the_timeout_cannot_both_count():
    # many rounds at the edge of the deadline: whichever wins, the result and the page's
    # notice agree, and approval never comes after a timeout
    for _ in range(30):
        a = Asking(timeout=0.12)
        time.sleep(0.11)
        accepted = a.approver.answer(a.id, a.request.ops_hash, True)
        r = a.finish()
        assert r.approved == accepted
        assert a.closed[0][1] == ("approved" if accepted else "timed out")


def test_only_one_question_can_be_open():
    a = Asking()
    other = a.approver.ask(request("move c -> d"))  # a second ask while one is open
    assert not other.approved
    assert a.thread.is_alive()
    a.approver.answer(a.id, a.request.ops_hash, False)
    a.finish()


def test_current_reports_the_open_question_with_the_time_left():
    a = Asking(timeout=30)
    req, request_id, left = a.approver.current()
    assert req is a.request and request_id == a.id and 28 < left <= 30
    a.approver.answer(a.id, a.request.ops_hash, False)
    a.finish()
    assert a.approver.current() is None


def test_one_approver_can_ask_again_after_a_question_has_ended():
    approver = WebApprover(CancelToken(), lambda *a: None, lambda *a: None, timeout=0.2)
    first = approver.ask(request())  # nobody answers
    assert not first.approved and first.unattended
    assert approver.current() is None
    second = approver.ask(request("move c -> d"))  # not refused as "another question is open"
    assert second.reason == "timed out"


def test_only_the_first_resolution_of_a_question_counts():
    from ghost.api.approver import _Open
    from ghost.security.approval import ApprovalResult

    approver = WebApprover(CancelToken(), lambda *a: None, lambda *a: None)
    req = request()
    opened = _Open(req, "id", time.monotonic() + 30)
    no = ApprovalResult(False, req.ops_hash, "timed out", True)
    yes = ApprovalResult(True, req.ops_hash)
    assert approver._resolve(opened, no) is True
    assert approver._resolve(opened, yes) is False  # a late "yes" cannot replace the timeout
    assert opened.result is no and opened.event.is_set()


def test_a_question_whose_page_could_not_be_told_is_settled_and_cannot_be_answered_later():
    """A129: if telling the page fails, `ask()` still settles the question once (through
    `_resolve`), as a deny; a late answer for it is refused and never approves."""
    told = []

    def broken_open(req, request_id, seconds):
        told.append(request_id)
        raise RuntimeError("the page could not be told")

    closed = []
    approver = WebApprover(CancelToken(), broken_open, lambda i, r: closed.append((i, r)))
    req = request()
    try:
        approver.ask(req)
        raise AssertionError("the error was swallowed")
    except RuntimeError:
        pass
    assert approver.current() is None
    assert approver.answer(told[0], req.ops_hash, True) is False
    assert closed and closed[0][0] == told[0]
