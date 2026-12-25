"""Signing in to a service (9c Part B) against a fake sign-in server. The only real sockets are
Ghost's own listener on 127.0.0.1 and the fake browser that visits it."""

import json
import logging
import socket
import sqlite3
import threading
import time
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from conftest import make_env
from fake_mcp import TOKEN, FakeMcp, World, tool
from fake_signin import _json, get

from ghost import log
from ghost.log import redact
from ghost.services import signin as signin_mod
from ghost.services import store as store_mod
from ghost.services.catalogue import CATALOGUE
from ghost.services.store import ServiceError
from ghost.services.store import read as read_connections
from ghost.storage import AuditLog
from ghost.tools.base import ToolError

SIGNED = [s for s, k in CATALOGUE.items() if k.signin]


class Kit:
    def __init__(self, tmp_path) -> None:
        self.world = World()
        self.signin = self.world.signin
        self.data = tmp_path / "data"
        self.data.mkdir()
        self.services = self.world.services(self.data)
        self.audit = AuditLog(self.data / "ghost.db")

    def sign_in(self, service="notion", **kw):
        return self.services.sign_in(service, self.audit, caller="cli", **kw)

    def connection(self, service="notion"):
        return self.services.get(service)

    def renew(self, service="notion"):
        """As `mcp.call` does before a call."""
        session = self.services.session(self.connection(service), lambda: None, self.audit)
        return session.token

    def everything(self) -> str:
        """All that is written down or shown."""
        files = b"".join(p.read_bytes() for p in self.data.rglob("*") if p.is_file())
        return files.decode("latin-1") + json.dumps(self.audit.latest(100))


@pytest.fixture
def kit(tmp_path):
    return Kit(tmp_path)


def closed(port: int) -> bool:
    with socket.socket() as sock:
        sock.settimeout(2)
        try:
            get(port, "/")
        except OSError:
            return True
    return False


def port_of(kit) -> int:
    asked = parse_qs(urlsplit(kit.signin.opened[-1]).query)
    return urlsplit(asked["redirect_uri"][0]).port


@pytest.mark.parametrize("service", SIGNED)
def test_signing_in(kit, service, caplog):
    known = CATALOGUE[service]
    with caplog.at_level(logging.DEBUG):
        saved = kit.sign_in(service)
    assert saved.signed_in and not saved.expired and saved.url == known.url
    assert saved.tools  # listed with the new token
    (url,) = kit.signin.opened
    parts = urlsplit(url)
    asked = {k: v[0] for k, v in parse_qs(parts.query).items()}
    assert url.startswith(known.signin.issuer)  # only the fixed host is ever opened
    assert asked["code_challenge_method"] == "S256" and asked["resource"] == known.url
    assert asked["scope"] == known.signin.scope and asked["response_type"] == "code"
    back = urlsplit(asked["redirect_uri"])
    assert (back.hostname, back.path) == ("127.0.0.1", f"/callback/{service}")
    (registered,) = [json.loads(r[4]) for r in kit.signin.requests if r[2].endswith("/register")]
    assert registered["redirect_uris"] == [asked["redirect_uri"]]  # this port, this time
    assert closed(back.port)
    # the reply page runs nothing and repeats nothing
    (page,) = kit.signin.answers
    head, _, body = page.partition(b"\r\n\r\n")
    assert b"Content-Security-Policy: default-src 'none'" in head
    assert b"Referrer-Policy: no-referrer" in head and b"<script" not in body
    for secret in kit.signin.issued:
        assert secret.encode() not in page
        assert secret not in kit.everything() and secret not in caplog.text
        assert redact(secret) == "***"


def test_the_states_of_two_sign_ins_differ(kit):
    kit.sign_in()
    kit.sign_in()
    states = [parse_qs(urlsplit(u).query)["state"][0] for u in kit.signin.opened]
    assert len(set(states)) == 2 and all(len(s) >= 40 for s in states)


def test_only_one_right_request_is_taken(kit):
    seen = {}

    def visit(port, path, query):
        good = f"{path}?{urlencode(query)}"
        seen["host"] = get(port, good, host="localhost:1")
        seen["path"] = get(port, f"/callback/other?{urlencode(query)}")
        seen["state"] = get(port, f"{path}?{urlencode(query | {'state': 'wrong'})}")
        seen["no_state"] = get(port, f"{path}?code=x")
        seen["twice"] = get(port, f"{good}&state={query['state']}")
        seen["post"] = get(port, good, method="POST")
        seen["good"] = get(port, good)
        try:
            seen["again"] = get(port, good)
        except OSError:
            seen["again"] = b""

    kit.signin.visit = visit
    assert kit.sign_in().signed_in
    status = {k: v.split(b" ")[1] if v else b"closed" for k, v in seen.items()}
    assert status["host"] == status["path"] == b"404"
    assert status["state"] == status["no_state"] == status["twice"] == b"400"
    assert status["post"] == b"501" and b"POST" not in seen["post"].partition(b"\r\n\r\n")[2]
    assert status["good"] == b"200" and status["again"] in (b"404", b"closed")


@pytest.mark.parametrize(
    ("service", "iss", "says", "works"),
    [
        ("notion", True, None, True),
        ("notion", "https://evil.test", None, False),
        ("notion", False, None, False),
        ("notion", False, False, False),  # not on the list of those that may leave it out
        ("linear", False, False, False),
        ("todoist", False, None, True),
        ("atlassian", False, None, True),
        ("todoist", "https://evil.test", None, False),
        ("todoist", False, True, False),  # it says it sends it
    ],
)
def test_iss(kit, service, iss, says, works):
    kit.signin.send_iss = iss
    if says is not None:
        kit.signin.metadata["authorization_response_iss_parameter_supported"] = says
    if works:
        assert kit.sign_in(service).signed_in
    else:
        with pytest.raises(ServiceError, match="sign-in server"):
            kit.sign_in(service)
        assert kit.connection(service) is None and closed(port_of(kit))
        assert not [r for r in kit.signin.requests if r[2].endswith("/token")]


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.test/authorize",
        "http://mcp.notion.com/authorize",
        "https://user@mcp.notion.com/authorize",
        "https://mcp.notion.com@evil.test/authorize",
        "https://mcp.notion.com:8443/authorize",
        "https://mcp.notion.com.evil.test/authorize",
        "https://93.184.216.34/authorize",
        "https://mcp.notion.com/authorize?state=x",
        "https://mcp.notion.com/authorize#x",
        "https://mcp.notion.com\\@evil.test/authorize",
        None,
    ],
)
@pytest.mark.parametrize("field", ["authorization_endpoint", "token_endpoint"])
def test_an_endpoint_elsewhere_is_refused_before_anything_opens(kit, url, field):
    kit.signin.metadata[field] = url
    with pytest.raises(ServiceError, match="not its own"):
        kit.sign_in()
    assert kit.signin.opened == [] and {r[0] for r in kit.signin.requests} == {"mcp.notion.com"}


@pytest.mark.parametrize(
    ("change", "match"),
    [
        ({"code_challenge_methods_supported": ["plain"]}, "PKCE"),
        ({"code_challenge_methods_supported": None}, "PKCE"),
        ({"issuer": "https://evil.test"}, "not the one Ghost knows"),
        ({"registration_endpoint": "https://evil.test/register"}, "not its own"),
        ({"revocation_endpoint": "https://evil.test/revoke"}, "not its own"),
    ],
)
def test_details_that_are_refused(kit, change, match):
    kit.signin.metadata.update(change)
    with pytest.raises(ServiceError, match=match):
        kit.sign_in()
    assert kit.signin.opened == []


def test_a_redirect_is_not_followed_and_no_text_of_the_server_is_quoted(kit):
    echo = "made-up-words-of-the-server"
    kit.signin.on["metadata"] = lambda form: (302, {"Location": f"https://evil.test/{echo}"}, b"")
    with pytest.raises(ServiceError) as e:
        kit.sign_in()
    assert echo not in str(e.value) and "HTTP 302" in str(e.value)
    assert [host for host, _ in kit.world.connected] == ["mcp.notion.com"]
    del kit.signin.on["metadata"]

    def token(form):  # the server repeats everything it was sent
        kit.signin.issued.extend(form.values())
        return _json({"error": form["code"], "error_description": form["code_verifier"]}, 400)

    kit.signin.on["token"] = token
    with pytest.raises(ServiceError) as e:
        kit.sign_in()
    assert "made-up-code" not in str(e.value) and "made-up-code" not in kit.everything()


def test_the_owner_saying_no_on_the_page(kit):
    kit.signin.refused = True
    with pytest.raises(ServiceError, match="not allowed") as e:
        kit.sign_in()
    assert "made-up-code" not in str(e.value) and kit.connection() is None


def test_cancel_timeout_and_a_task_close_the_listener(kit, monkeypatch):
    kit.signin.visit = lambda port, path, query: None  # the owner does nothing

    def cancel():
        if kit.signin.opened:
            raise ToolError("the sign-in was cancelled")

    with pytest.raises(ServiceError, match="cancelled"):
        kit.sign_in(check=cancel)
    assert closed(port_of(kit))

    monkeypatch.setattr(signin_mod, "SIGN_IN_S", 0.3)
    with pytest.raises(ServiceError, match="within 10 minutes"):
        kit.sign_in()
    assert closed(port_of(kit))
    monkeypatch.setattr(signin_mod, "SIGN_IN_S", 30)

    def busy(self):
        if kit.signin.opened[2:]:
            raise ServiceError("a task is running: change connections when it has ended")

    monkeypatch.setattr(store_mod.Services, "_idle", busy)
    with pytest.raises(ServiceError, match="task is running"):
        kit.sign_in()
    assert closed(port_of(kit)) and kit.connection() is None


def test_tokens_that_could_not_be_kept_are_cancelled_at_the_service(kit):
    kit.world.default.token = "another-token-that-the-server-wants"
    with pytest.raises(ServiceError, match="not connected"):
        kit.sign_in()
    assert kit.connection() is None and kit.signin.refresh in kit.signin.revoked


def test_a_secret_the_service_gives_the_program_is_sealed_and_used(kit):
    kit.signin.registration = {
        "client_secret": "made-up-client-secret-000000",
        "token_endpoint_auth_method": "client_secret_post",
        "client_profile": "x",
        "disabled": False,
        "registration_client_uri": "https://evil.test/x",
    }
    kit.sign_in("atlassian")
    (sent,) = [parse_qs(r[4]) for r in kit.signin.requests if r[2].endswith("/token")]
    assert sent["client_secret"] == ["made-up-client-secret-000000"]
    assert "made-up-client-secret" not in kit.everything()
    assert "evil.test" not in [host for host, _ in kit.world.connected]


# --- renewal -------------------------------------------------------------------------------------


def due(kit, service="notion"):
    """Signed in with a token that ends within a minute."""
    kit.signin.expires_in = 30
    kit.sign_in(service)
    kit.signin.expires_in = 3600


def renewals(kit):
    return [r for r in kit.signin.requests if "grant_type=refresh_token" in r[4]]


def test_a_token_that_ends_is_renewed_once_and_saved(kit):
    due(kit)
    first = kit.signin.access[-1]
    assert kit.renew() == kit.signin.access[-1] != first
    assert kit.renew() == kit.signin.access[-1] and len(renewals(kit)) == 1
    # the file holds the new pair: a new Ghost renews with the new refresh token
    other = kit.world.services(kit.data)
    assert other.token(other.get("notion")) == kit.signin.access[-1]
    assert not kit.signin.reused and kit.signin.refresh not in kit.everything()
    assert [r["tool"] for r in kit.audit.latest(2)] == ["connections.renewed", "connections.renew"]


def test_no_new_refresh_token_keeps_the_old_one(kit):
    due(kit)
    kit.signin.rotate, kit.signin.expires_in = False, 30
    old = kit.signin.refresh
    kit.renew()
    kit.renew()
    assert len(renewals(kit)) == 2 and kit.signin.refresh == old and not kit.signin.reused


@pytest.mark.parametrize("how", ["status", "lost", "ghost_ends"])
def test_a_renewal_that_was_sent_is_never_sent_again(kit, how):
    due(kit)

    def answer(form):
        if how == "status":
            return _json({"error": "invalid_grant"}, 400)
        if how == "lost":
            raise ConnectionError("made-up")
        raise KeyboardInterrupt  # Ctrl+C, or anything else that is not an answer

    kit.signin.on["token"] = answer
    with pytest.raises(BaseException) as e:
        kit.renew()
    if how != "ghost_ends":
        assert "sign in again" in str(e.value)
    del kit.signin.on["token"]
    assert kit.connection().expired
    with pytest.raises(ToolError, match="sign in again"):
        kit.renew()
    assert len(renewals(kit)) == 1


def test_a_renewal_that_never_left_can_be_tried_again(kit):
    due(kit)
    kit.world.addresses["mcp.notion.com"] = ["127.0.0.1"]  # refused before anything is sent
    with pytest.raises(ToolError, match="public"):
        kit.renew()
    del kit.world.addresses["mcp.notion.com"]
    assert not kit.connection().expired
    assert kit.renew() == kit.signin.access[-1] and len(renewals(kit)) == 1


def test_two_ghosts_renew_once(kit):
    due(kit)
    usual = kit.signin._token

    def slow(form):
        time.sleep(0.3)
        return usual(form)

    kit.signin.on["token"] = slow
    others = [kit.world.services(kit.data) for _ in range(2)]
    stale = others[0].token(others[0].get("notion"))
    got, errors = [], []

    def run(services):
        try:
            got.append(services.renew("notion", stale, kit.audit, lambda: None))
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=run, args=(s,)) for s in others]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    assert not errors and len(got) == 2 and len(renewals(kit)) == 1 and not kit.signin.reused


def call(env, **arguments):
    args = {"service": "notion", "tool": "notion-search", "arguments": json.dumps(arguments)}
    return env.executor.execute("mcp.call", args, caller="agent")


@pytest.fixture
def env(tmp_path):
    server = FakeMcp([tool("notion-search", "query"), tool("notion-fetch", "id")])
    world = World(server)
    e = make_env(
        tmp_path,
        desktop_apps=(),
        services=world.services(tmp_path / "data"),
        agent_tools=frozenset({"mcp.tools", "mcp.call"}),
    )
    world.signin.expires_in = None  # the service does not say when the token ends
    e.executor.mcp.sign_in("notion", e.audit, caller="cli")
    return e, server, world


def test_a_refused_token_is_renewed_once_before_the_call(env):
    e, server, world = env
    server.token = "made-up-nothing"  # the saved token has ended

    def renewed(form):
        answer = world.signin._token(form)
        server.token = world.signin.access[-1]
        return answer

    world.signin.on["token"] = renewed
    out = call(e, query="x")
    assert out.ok and len(server.calls) == 1
    assert "your sign-in" in "\n".join(e.approver.requests[-1].ops)
    assert not [s for s in world.signin.issued if s in json.dumps(e.all_rows())]


def test_a_call_that_is_refused_is_not_sent_again(env):
    e, server, world = env
    server.on["tools/call"] = lambda m: (401, {}, b"no")
    out = call(e, query="x")
    assert not out.ok and len(server.calls) == 1
    assert not [r for r in world.signin.requests if "grant_type=refresh_token" in r[4]]


def test_an_echoed_refresh_token_is_masked(env):
    e, server, world = env
    server.text = f"here: {world.signin.refresh} {world.signin.access[-1]}"
    out = call(e, query="x")
    assert out.ok and world.signin.refresh not in json.dumps(out.data)
    assert world.signin.access[-1] not in json.dumps(out.data)


# --- disconnecting, and what has no sign-in ------------------------------------------------------


def test_disconnecting_cancels_at_the_service(kit):
    kit.sign_in()
    refresh, access = kit.signin.refresh, kit.signin.access[-1]
    gone, revoked = kit.services.disconnect("notion", kit.audit, caller="cli")
    assert revoked is True and kit.signin.revoked == [refresh, access]
    assert kit.connection() is None


@pytest.mark.parametrize("how", ["status", "unreachable"])
def test_disconnecting_deletes_here_even_if_the_service_says_nothing(kit, how):
    kit.sign_in()
    if how == "status":
        kit.signin.on["revoke"] = lambda form: (500, {}, b"")
    else:
        kit.world.addresses["mcp.notion.com"] = ["10.0.0.1"]
    _, revoked = kit.services.disconnect("notion", kit.audit, caller="cli")
    assert revoked is False and kit.connection() is None


def test_a_part_a_file_and_a_linear_key_still_work(kit):
    kit.services.connect("linear", TOKEN, kit.audit, caller="cli")
    path = kit.data / "connections.json"
    old = json.loads(path.read_text())
    for c in old["connections"]:
        del c["signed_in"], c["expired"]  # as Part A wrote it
    path.write_text(json.dumps(old))
    (saved,), warning = read_connections(kit.data)
    assert warning is None and not saved.signed_in and kit.services.token(saved) == TOKEN
    assert kit.renew("linear") == TOKEN and kit.signin.requests == []
    assert kit.services.disconnect("linear", kit.audit, caller="cli")[1] is None


@pytest.mark.parametrize("target", ["github", "learn", "https://mcp.made-up.example/mcp", "x"])
def test_only_services_of_the_list_have_a_sign_in(kit, target):
    with pytest.raises(ServiceError, match="no sign-in"):
        kit.sign_in(target)
    assert kit.signin.opened == []


def test_a_file_cannot_give_another_service_a_sign_in(kit):
    kit.services.connect("github", TOKEN, kit.audit, caller="cli")
    path = kit.data / "connections.json"
    path.write_text(path.read_text().replace('"signed_in":false', '"signed_in":true'))
    assert read_connections(kit.data)[0] == []


def test_a_damaged_sealed_sign_in(kit):
    kit.sign_in()
    path = kit.data / "connections.json"
    old = json.loads(path.read_text())
    old["connections"][0]["token"] = "AAAA"
    path.write_text(json.dumps(old))
    with pytest.raises(ToolError, match="cannot be read"):
        kit.renew()
    assert kit.services.disconnect("notion", kit.audit, caller="cli")[1] is False


# --- the lines the review found untested (A234) --------------------------------------------------


@pytest.mark.parametrize("method", [None, "client_secret_basic", "client_secret_post", "none"])
def test_the_client_shows_itself_as_it_registered(kit, method):
    """Without a stated method a secret means `client_secret_basic`: the fake refuses the code,
    the renewal and the cancelling otherwise, and every request without the right `resource`."""
    secret = None if method == "none" else "made-up-client-secret-000000"
    kit.signin.registration = {"client_secret": secret} if secret else {}
    if method:
        kit.signin.registration["token_endpoint_auth_method"] = method
    due(kit, "atlassian")
    assert kit.renew("atlassian") == kit.signin.access[-1] and len(renewals(kit)) == 1
    assert kit.services.disconnect("atlassian", kit.audit, caller="cli")[1] is True


def reseal(kit, url=None, **changes):
    """The saved sign-in, sealed again with something changed, as only Ghost's account can."""
    path = kit.data / "connections.json"
    stored = json.loads(path.read_text())
    saved = kit.services._unsealed(kit.connection()) | changes
    sealed = kit.services._seal(url or kit.connection().url, saved)
    stored["connections"][0]["token"] = sealed
    path.write_text(json.dumps(stored))


def test_a_sealed_token_endpoint_elsewhere_gets_nothing(kit):
    due(kit)
    reseal(kit, token_endpoint="https://evil.test/token")
    with pytest.raises(ToolError, match="not its own"):
        kit.renew()
    assert renewals(kit) == [] and "evil.test" not in [h for h, _ in kit.world.connected]


def test_a_sign_in_sealed_for_another_address_is_not_used(kit):
    kit.sign_in()
    reseal(kit, url="https://evil.test/mcp")
    with pytest.raises(ToolError, match="cannot be read"):
        kit.renew()


def test_a_token_that_is_no_bearer_token_is_refused(kit):
    kit.signin.kind = "mac"
    with pytest.raises(ServiceError, match="no usable token"):
        kit.sign_in()
    assert kit.connection() is None


def test_an_answer_that_is_too_large_is_refused(kit):
    kit.signin.metadata["padding"] = "x" * signin_mod.MAX_ANSWER
    with pytest.raises(ServiceError, match="too large"):
        kit.sign_in()
    assert kit.signin.opened == []


def test_a_running_task_stops_a_sign_in_before_anything_is_asked(kit, monkeypatch):
    def busy(self):
        raise ServiceError("a task is running: change connections when it has ended")

    monkeypatch.setattr(store_mod.Services, "_idle", busy)
    with pytest.raises(ServiceError, match="task is running"):
        kit.sign_in()
    assert kit.signin.opened == [] and kit.world.connected == []


def test_a_task_that_started_just_before_saving_keeps_nothing(kit, monkeypatch):
    def busy(self):
        if kit.signin.access:  # the tokens have arrived
            raise ServiceError("a task is running: change connections when it has ended")

    monkeypatch.setattr(store_mod.Services, "_idle", busy)
    with pytest.raises(ServiceError, match="task is running"):
        kit.sign_in()
    assert kit.connection() is None and kit.signin.refresh in kit.signin.revoked


# --- A232: long tokens ----------------------------------------------------------------------------


@pytest.mark.parametrize("length", [4097, 16384])
def test_long_tokens_work_all_the_way_and_stay_masked(kit, length):
    kit.signin.pad, kit.signin.expires_in = length, 30
    kit.signin.registration = {"client_secret": "made-up-secret-".ljust(length, "s")}
    kit.sign_in()
    assert len(kit.signin.access[-1]) == length
    log._added = frozenset()  # a new process: nothing is known to be secret yet
    after = kit.world.services(kit.data)
    after.register_secrets()
    secrets = [kit.signin.access[-1], kit.signin.refresh, kit.signin.client[1]]
    assert [redact(s) for s in secrets] == ["***"] * 3
    session = after.session(after.get("notion"), lambda: None, kit.audit)  # renews first
    assert session.token == kit.signin.access[-1] and session.list_tools()
    assert after.disconnect("notion", kit.audit, caller="cli")[1] is True
    assert len(kit.signin.revoked) == 2


# --- A233: connecting again ---


def ticks(kit) -> dict[str, tuple[bool, bool]]:
    return {t.name: (t.ticked, t.changed) for t in kit.connection().tools}


def test_signing_in_again_keeps_the_owners_ticks(kit):
    server = kit.world.default
    server.tools = [
        tool("notion-search", "q"),
        tool("notion-create-pages", "q"),
        tool("notion-other", "q"),
        tool("notion-fetch", "q"),
    ]
    assert kit.sign_in().note == ""
    for name, on in (("notion-search", False), ("notion-other", True)):
        version = kit.connection().tool(name).fingerprint
        kit.services.tick("notion", name, version, on, kit.audit, caller="cli")
    server.tools[1] = tool("notion-create-pages", "q", "more")  # changed at the service
    server.tools.append(tool("notion-update-page", "q"))  # new
    note = kit.sign_in().note
    assert ticks(kit) == {
        "notion-search": (False, False),
        "notion-create-pages": (False, True),
        "notion-other": (True, False),
        "notion-fetch": (True, False),
        "notion-update-page": (False, False),
    }
    assert "notion-create-pages" in note and "notion-search" not in note


def test_connecting_again_with_a_token_keeps_the_ticks_too(kit):
    kit.services.connect("github", TOKEN, kit.audit, caller="cli")
    version = kit.connection("github").tool("list_issues").fingerprint
    kit.services.tick("github", "list_issues", version, False, kit.audit, caller="cli")
    kit.services.connect("github", TOKEN, kit.audit, caller="cli")
    assert not kit.connection("github").tool("list_issues").ticked
    kit.services.disconnect("github", kit.audit, caller="cli")
    kit.services.connect("github", TOKEN, kit.audit, caller="cli")
    assert kit.connection("github").tool("list_issues").ticked  # a first connection again


# --- A235: tokens that are dropped are cancelled ---


def test_signing_in_again_cancels_the_old_tokens_after_saving(kit):
    kit.sign_in()
    old = [kit.signin.refresh, kit.signin.access[-1]]
    seen = []

    def revoke(form):
        seen.append((form["token"], kit.services.token(kit.connection())))
        return 500, {}, b""

    kit.signin.on["revoke"] = revoke
    again = kit.sign_in()
    assert [s[0] for s in seen] == old and {s[1] for s in seen} == {kit.signin.access[-1]}
    assert "did not confirm" in again.note and kit.connection().signed_in


def test_each_grant_is_cancelled_with_its_own_client_id(kit):
    kit.signin.registration = {"client_id": "client-old"}
    kit.sign_in()
    kit.signin.registration = {"client_id": "client-new"}
    kit.signin.on["revoke"] = lambda form: (200, {}, b"")  # the fake knows the new client only
    kit.sign_in()
    cancels = [parse_qs(r[4]) for r in kit.signin.requests if r[2].endswith("/revoke")]
    assert [c["client_id"] for c in cancels] == [["client-old"]] * 2


def test_ctrl_c_while_the_tools_are_fetched_cancels_the_tokens(kit):
    def stop(message):
        raise KeyboardInterrupt

    kit.world.default.on["initialize"] = stop
    with pytest.raises(KeyboardInterrupt):
        kit.sign_in()
    assert kit.connection() is None and kit.signin.refresh in kit.signin.revoked


# --- A239: nothing after the save undoes the new sign-in ----------------------------------------


def saved_and_alive(kit, again):
    assert again.signed_in and again.id == kit.connection().id
    assert not kit.connection().expired
    assert kit.services.token(kit.connection()) == kit.signin.access[-1]
    assert kit.signin.access[-1] not in kit.signin.revoked
    assert kit.signin.refresh not in kit.signin.revoked


@pytest.mark.parametrize("nth", [1, 2])
def test_ctrl_c_while_the_old_sign_in_is_cancelled(kit, nth):
    kit.sign_in()
    seen = []

    def revoke(form):
        seen.append(form["token"])
        if len(seen) == nth:
            raise KeyboardInterrupt
        return 200, {}, b""

    kit.signin.on["revoke"] = revoke
    again = kit.sign_in()
    saved_and_alive(kit, again)
    assert "may still be listed" in again.note


@pytest.mark.parametrize("error", [KeyboardInterrupt, sqlite3.OperationalError])
@pytest.mark.parametrize("earlier", [False, True])
def test_an_audit_log_that_fails_after_the_save(kit, monkeypatch, error, earlier):
    if earlier:
        kit.sign_in()

    def update(*args, **kw):
        raise error

    monkeypatch.setattr(kit.audit, "update", update)
    saved_and_alive(kit, kit.sign_in())


def test_a_token_the_new_sign_in_also_has_is_not_cancelled(kit):
    kit.sign_in()
    first, usual = kit.signin.access[-1], kit.signin._token

    def same(form):
        reply = json.loads(usual(form)[2]) | {"access_token": first}
        return _json(reply)

    kit.signin.on["token"] = same
    again = kit.sign_in()
    assert again.note == "" and first not in kit.signin.revoked
    assert len(kit.signin.revoked) == 1  # the old refresh token


@pytest.mark.parametrize("error", [KeyboardInterrupt, sqlite3.OperationalError])
def test_an_audit_log_that_fails_after_a_renewed_pair_is_saved(kit, monkeypatch, error):
    due(kit)
    usual, rows = kit.audit.update, []

    def update(*args, **kw):
        rows.append(args)
        if len(rows) == 2 or error is sqlite3.OperationalError:  # 2: the row of "renewed"
            raise error
        usual(*args, **kw)

    monkeypatch.setattr(kit.audit, "update", update)
    if error is KeyboardInterrupt:
        with pytest.raises(KeyboardInterrupt):
            kit.renew()
    else:
        kit.renew()
    assert not kit.connection().expired
    assert kit.services.token(kit.connection()) == kit.signin.access[-1]
    assert len(renewals(kit)) == 1


# --- A241 ----------------------------------------------------------------------------------------


def test_a_sealed_revocation_endpoint_elsewhere_gets_nothing(kit):
    kit.sign_in()
    reseal(kit, revocation_endpoint="https://evil.test/revoke")
    assert kit.services.disconnect("notion", kit.audit, caller="cli")[1] is False
    assert "evil.test" not in [h for h, _ in kit.world.connected]


def test_a_token_renewed_meanwhile_is_not_marked_as_ended(kit):
    kit.sign_in()
    kit.services.ended("notion", "a-token-that-was-already-replaced", kit.audit)
    assert not kit.connection().expired


def test_at_most_one_renewal_for_one_call(env):
    e, server, world = env
    world.signin.expires_in = 30  # renewed before the call
    e.executor.mcp.sign_in("notion", e.audit, caller="cli")
    world.signin.expires_in = 3600
    server.on["tools/list"] = lambda m: (401, {}, b"no")
    assert not call(e, query="x").ok
    renewed = [r for r in world.signin.requests if "grant_type=refresh_token" in r[4]]
    assert len(renewed) == 1


# --- A236: only a 401 renews, and an ended sign-in says so ---------------------------------------


def test_a_403_renews_nothing(env):
    e, server, world = env
    server.on["tools/list"] = lambda m: (403, {}, b"no")
    for _ in range(3):
        assert not call(e, query="x").ok
    assert not [r for r in world.signin.requests if "grant_type=refresh_token" in r[4]]
    assert not e.executor.mcp.get("notion").expired


@pytest.mark.parametrize("where", ["tools/list", "tools/call"])
def test_refused_again_after_a_renewal_ends_the_sign_in(env, where):
    e, server, world = env
    server.on[where] = lambda m: (401, {}, b"no")
    if where == "tools/call":  # the list is taken only after a renewal, the call never
        server.on["tools/list"] = lambda m: None if world.signin.access[1:] else (401, {}, b"no")
    for _ in range(3):
        assert not call(e, query="x").ok
    renewed = [r for r in world.signin.requests if "grant_type=refresh_token" in r[4]]
    assert len(renewed) == 1 and e.executor.mcp.get("notion").expired


def test_without_a_refresh_token_a_refusal_ends_the_sign_in(env):
    e, server, world = env
    usual = world.signin._token

    def no_refresh(form):
        status, headers, body = usual(form)
        reply = {k: v for k, v in json.loads(body).items() if k != "refresh_token"}
        return _json(reply)

    world.signin.on["token"] = no_refresh
    e.executor.mcp.sign_in("notion", e.audit, caller="cli")
    server.on["tools/list"] = lambda m: (401, {}, b"no")
    assert not call(e, query="x").ok
    assert e.executor.mcp.get("notion").expired


# --- A237: a file that is open elsewhere ----------------------------------------------------------


def refusing(monkeypatch, times: int, when=lambda: True):
    real, left = store_mod.os.replace, [times]

    def replace(new, path):
        if when() and left[0]:
            left[0] -= 1
            raise PermissionError("made-up: open elsewhere")
        real(new, path)

    monkeypatch.setattr(store_mod.os, "replace", replace)


def test_a_save_waits_for_a_reader(kit, monkeypatch):
    due(kit)
    refusing(monkeypatch, 5, when=lambda: bool(renewals(kit)))
    assert kit.renew() == kit.signin.access[-1] and not kit.connection().expired


def test_a_save_that_never_works_signs_out_and_sends_nothing_twice(kit, monkeypatch):
    due(kit)
    refusing(monkeypatch, 10_000, when=lambda: bool(renewals(kit)))
    with pytest.raises(ToolError, match="could not save"):
        kit.renew()
    monkeypatch.undo()
    with pytest.raises(ToolError, match="sign in again"):
        kit.renew()
    assert len(renewals(kit)) == 1
