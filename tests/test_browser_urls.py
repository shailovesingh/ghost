"""Address rules (security/browser.check_url): everything that is not a plain https address to a
public name on port 443 is refused, and what is accepted is rebuilt so that what is shown is what
is opened."""

import pytest

from ghost.security.browser import MAX_URL, WebDenied, check_url, host_key, live_address


@pytest.mark.parametrize(
    "raw",
    [
        # other schemes
        "http://example.com/",
        "HTTP://example.com/",
        "file:///C:/Windows/win.ini",
        "file://example.com/x",
        "data:text/html,<script>alert(1)</script>",
        "javascript:alert(1)",
        "JaVaScRiPt:alert(1)",
        "chrome://settings",
        "chrome-extension://abc/x.html",
        "about:blank",
        "blob:https://example.com/abc",
        "ftp://example.com/",
        "ms-settings:about",
        "mailto:a@example.com",
        "view-source:https://example.com",
        "ws://example.com/",
        # no scheme, or a broken one
        "example.com",
        "//example.com/",
        "https:example.com",
        "https:/example.com",
        "https//example.com",
        ":",
        "",
        # user names and the classic tricks
        "https://google.com@evil.example/",
        "https://user:pw@example.com/",
        "https://google.com%40evil.example@example.com/",
        "https://example.com\\@evil.example/",
        "https://example.com\\evil.example/",
        # other ports
        "https://example.com:8443/",
        "https://example.com:80/",
        "https://example.com:0/",
        "https://example.com:443443/",
        "https://example.com:abc/",
        # IP addresses in every form
        "https://127.0.0.1/",
        "https://10.0.0.1/",
        "https://192.168.1.1/admin",
        "https://169.254.169.254/latest/meta-data",
        "https://8.8.8.8/",
        "https://[::1]/",
        "https://[::ffff:127.0.0.1]/",
        "https://[2001:db8::1]:443/",
        "https://2130706433/",
        "https://0x7f.0x0.0x0.0x1/",
        "https://0x7f.1/",
        "https://0177.0.0.1/",
        "https://127.1/",
        "https://1.2.3.4.5/",
        # local names
        "https://localhost/",
        "https://foo.localhost/",
        "https://printer.local/",
        "https://router.lan/",
        "https://intranet/",
        "https://corp/",
        "https://service.internal/",
        "https://abc.onion/",
        # odd host names
        "https:///path",
        "https://./",
        "https://.example.com/",
        "https://example..com/",
        "https://-example.com/",
        "https://example-.com/",
        "https://exa mple.com/",
        "https://exa_mple.com/",
        "https://example.com%2f@evil.com/",
        "https://" + "a" * 64 + ".com/",
        "https://" + ".".join(["abcdefghi"] * 30) + ".com/",
        "https://xn--/",
        "https://xn--zz.com/",
        # control characters, spaces, newlines, non-ASCII outside the host
        "https://example.com/a b",
        " https://example.com/",
        "https://example.com/ ",
        "https://example.com/\n",
        "https://example.com/\r\nHost: evil",
        "https://example.com/\x00",
        "https://example.com/\x7f",
        "https://example.com/\t",
        "https://example.com/caf\u00e9",
        "https://example.com/?q=\u202e",
        "https://example.com/\u2028",
    ],
)
def test_refused_addresses(raw):
    with pytest.raises(WebDenied):
        check_url(raw)


@pytest.mark.parametrize(
    ("raw", "url", "host"),
    [
        ("https://example.com", "https://example.com/", "example.com"),
        ("https://example.com/", "https://example.com/", "example.com"),
        ("HTTPS://Example.COM/Path", "https://example.com/Path", "example.com"),
        ("https://example.com:443/a?b=c#d", "https://example.com/a?b=c#d", "example.com"),
        ("https://example.com?q=1", "https://example.com/?q=1", "example.com"),
        ("https://example.com#frag", "https://example.com/#frag", "example.com"),
        ("https://www.example.com/", "https://www.example.com/", "www.example.com"),
        ("https://a.b.example.co.uk/x/y", "https://a.b.example.co.uk/x/y", "a.b.example.co.uk"),
        ("https://shop.test/p%20q", "https://shop.test/p%20q", "shop.test"),
        ("https://example.com./", "https://example.com/", "example.com"),
        (
            "https://xn--bcher-kva.example/",
            "https://xn--bcher-kva.example/",
            "xn--bcher-kva.example",
        ),
    ],
)
def test_accepted_addresses_are_rebuilt(raw, url, host):
    address = check_url(raw)
    assert (address.url, address.host) == (url, host)


def test_international_names_are_shown_in_ascii_so_a_lookalike_is_visible():
    # a Cyrillic "a" in place of the Latin one: a different, visibly different name
    real = check_url("https://apple.com/")
    fake = check_url("https://\u0430pple.com/")
    assert fake.host.startswith("xn--") and fake.host != real.host
    assert fake.url.startswith("https://xn--")
    assert fake.url.isascii()
    german = check_url("https://b\u00fccher.example/")
    assert german.host == "xn--bcher-kva.example"


def test_the_length_limit():
    ok = "https://example.com/" + "x" * (MAX_URL - len("https://example.com/"))
    assert len(ok) == MAX_URL
    check_url(ok)
    with pytest.raises(WebDenied, match="limit"):
        check_url(ok + "x")
    # an address read from a page has its own, larger limit
    long = "https://example.com/" + "x" * 900
    with pytest.raises(WebDenied):
        check_url(long)
    assert check_url(long, limit=1000).url == long


def test_www_and_subdomains():
    assert host_key("www.example.com") == host_key("example.com") == "example.com"
    assert host_key("shop.example.com") != host_key("example.com")
    assert host_key("www.shop.example.com") == "shop.example.com"
    assert host_key("wwwexample.com") == "wwwexample.com"
    assert host_key("www.www.example.com") == "www.example.com"  # only one prefix is dropped


def test_a_live_page_address_is_parsed_with_the_same_rules():
    assert live_address("https://shop.test/a?b#c").host == "shop.test"
    for url in ("about:blank", "blob:https://shop.test/x", "https://shop.test:8443/", "chrome://x"):
        assert live_address(url) is None
    # a very long live address is fine (it is only parsed, never shown whole)
    assert live_address("https://shop.test/" + "a" * 5000).host == "shop.test"


# --- A52: international names ---------------------------------------------------------


@pytest.mark.parametrize("host", ["faß.de", "straße.example", "ςίγμα.example", "a\u200db.example"])
def test_names_that_standards_spell_differently_are_refused_with_a_hint(host):
    with pytest.raises(WebDenied, match="xn--"):
        check_url(f"https://{host}/")


def test_the_xn_form_of_such_a_name_is_accepted_as_given():
    assert check_url("https://xn--fa-hia.de/x").url == "https://xn--fa-hia.de/x"
    assert check_url("https://münchen.example/").host == "xn--mnchen-3ya.example"


@pytest.mark.parametrize("host", ["xn--.example", "xn--a-.example", "xn--zzzz-.example"])
def test_a_broken_xn_label_is_refused(host):
    with pytest.raises(WebDenied):
        check_url(f"https://{host}/")
