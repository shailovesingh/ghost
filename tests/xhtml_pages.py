"""Turn the sloppy HTML of the test pages into well-formed XHTML, so the same pages can be served
as `application/xhtml+xml` (`pytest -m browser`). Only for test pages written by hand: it closes
elements, quotes attributes and wraps scripts in CDATA; it is not a general HTML converter."""

import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from xml.sax.saxutils import escape

XHTML = "http://www.w3.org/1999/xhtml"
SVG = "http://www.w3.org/2000/svg"
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "wbr"}
# `HTMLParser` lower-cases attribute names; XML (and SMIL) is case-sensitive
_CASE = {k.lower(): k for k in ("attributeName", "calcMode", "repeatCount", "viewBox")}
_ATTR = {"&": "&amp;", "<": "&lt;", '"': "&quot;", "\n": "&#10;", "\r": "&#13;", "\t": "&#9;"}


def _attr(value: str) -> str:
    return "".join(_ATTR.get(c, c) for c in value)


class _Writer(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.stack: list[str] = []

    def _open(self, tag: str, attrs: list[tuple[str, str | None]], closed: bool) -> str:
        if tag == "svg" and not any(k == "xmlns" for k, _ in attrs):
            attrs = [*attrs, ("xmlns", SVG)]  # inline SVG needs its namespace in XML
        body = "".join(f' {_CASE.get(k, k)}="{_attr(v or "")}"' for k, v in attrs)
        return f"<{tag}{body}{'/' if closed else ''}>"

    def handle_starttag(self, tag, attrs):  # noqa: ANN001
        self.out.append(self._open(tag, attrs, tag in VOID))
        if tag not in VOID:
            self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):  # noqa: ANN001
        self.out.append(self._open(tag, attrs, True))

    def handle_endtag(self, tag):  # noqa: ANN001
        if tag in VOID or tag not in self.stack:
            return
        while self.stack:
            top = self.stack.pop()
            self.out.append(f"</{top}>")
            if top == tag:
                break

    def handle_data(self, data):  # noqa: ANN001
        if self.stack and self.stack[-1] in ("script", "style"):
            self.out.append(f"//<![CDATA[\n{data}\n//]]>")
        else:
            self.out.append(escape(data))


def to_xhtml(html: str) -> str:
    """The page as an XHTML document (an `html` root in the XHTML namespace, with the `body`
    Playwright needs). Raises if the result is not well-formed, so a bad test page fails here and
    not as a browser error page."""
    w = _Writer()
    w.feed(html)
    w.close()
    w.out += [f"</{t}>" for t in reversed(w.stack)]
    doc = f'<html xmlns="{XHTML}"><body>{"".join(w.out)}</body></html>'
    ET.fromstring(doc)
    return doc
