// The probe: see session.py. `%NAME%`, `%SECRETS%` and `%CHECK%` are replaced by random values.
//
// It runs before any script of the page, in every frame. Two rules keep a page from lying to it:
//  1. Everything the page could replace is saved first, and everything is called through the saved
//     `Reflect.apply` (never `fn.call`, which the page can replace).
//  2. Every result is built from objects without a prototype (no setter or `toJSON` on
//     `Object.prototype`/`Array.prototype` can run) and leaves as a string made by the saved
//     `JSON.stringify`. The Python side checks that string strictly: it is untrusted input.
//  3. Nothing is cut silently: a name, value or label comes whole up to a limit with its true
//     length, and Ghost refuses what is longer than the limit.
// What it cannot do: look into a closed shadow root. It only knows the closed roots that `attachShadow`
// made after this script ran. A `<template shadowrootmode="closed">`, `setHTMLUnsafe`, a cloned root
// or one made before this script are invisible to the page's own API, so for a click the Python side
// asks the browser (the debugging protocol) about the elements this file lists (`listing`) and
// refuses when one of them has a closed root. Every probe call ends with one `console.debug(CHECK,
// listing)` through the saved native function: Python reads it as a protocol event. CHECK is a random
// value in this script's source that no page script can read, so only this probe can send it: a page
// that made its own `window[NAME]` (it can, in a frame where this script stopped halfway) cannot
// answer in the probe's place. The page never gets a value from Python. Not stopped: a page script that
// makes this probe answer about another element (A81, see the known limitations in PROJECT_BRAIN).
(() => {
  const NAME = %NAME%, SECRETS = %SECRETS%, CHECK = %CHECK%;
  const debug = console.debug, con = console;
  const apply = Reflect.apply, create = Object.create, own = Object.getOwnPropertyDescriptor;
  const define = Object.defineProperty, J = JSON, stringify = JSON.stringify, URL_ = URL;
  const getter = (proto, prop) => own(proto, prop).get;
  const E = Element.prototype, N = Node.prototype, S = String.prototype;
  const getAttrNS = E.getAttributeNS, hasAttrNS = E.hasAttributeNS;
  const slice = S.slice, indexOf = S.indexOf, charCode = S.charCodeAt, fromCode = String.fromCharCode;
  const lowerFn = S.toLowerCase, setProto = Object.setPrototypeOf;
  const localG = getter(E, 'localName'), nsG = getter(E, 'namespaceURI');
  const shadowG = getter(E, 'shadowRoot'), slotG = getter(E, 'assignedSlot');
  const elFirstG = getter(E, 'firstElementChild'), elNextG = getter(E, 'nextElementSibling');
  const fragFirstG = getter(DocumentFragment.prototype, 'firstElementChild');
  const hostG = getter(ShadowRoot.prototype, 'host'), modeG = getter(ShadowRoot.prototype, 'mode');
  const typeG = getter(N, 'nodeType'), parentG = getter(N, 'parentNode'), baseG = getter(N, 'baseURI');
  const textG = getter(N, 'textContent'), innerG = getter(HTMLElement.prototype, 'innerText');
  const docElG = getter(Document.prototype, 'documentElement');
  const hrefG = getter(URL.prototype, 'href'), docURL = getter(Document.prototype, 'URL');
  const ownerDocG = getter(N, 'ownerDocument');
  const closestFn = E.closest, matchesFn = E.matches, assignedFn = HTMLSlotElement.prototype.assignedElements;
  // Playwright starts every call through `window.eval`: a page that replaced it could answer
  // for the probe. Lock it before any page script runs.
  define(window, 'eval', {value: window.eval, writable: false, configurable: false, enumerable: false});
  const WeakSet_ = WeakSet, WS = WeakSet.prototype, wsAdd = WS.add, wsHas = WS.has;
  const labelControlG = getter(HTMLLabelElement.prototype, 'control');
  const input = HTMLInputElement.prototype, button = HTMLButtonElement.prototype;
  const select = HTMLSelectElement.prototype, area = HTMLTextAreaElement.prototype;
  const value = {INPUT: getter(input, 'value'), TEXTAREA: getter(area, 'value'),
                 SELECT: getter(select, 'value'), BUTTON: getter(button, 'value')};
  const checkedG = getter(input, 'checked');
  const formOf = {INPUT: getter(input, 'form'), BUTTON: getter(button, 'form'),
                  SELECT: getter(select, 'form'), TEXTAREA: getter(area, 'form')};
  const labelsOf = {INPUT: getter(input, 'labels'), SELECT: getter(select, 'labels'),
                    TEXTAREA: getter(area, 'labels'), BUTTON: getter(button, 'labels')};
  // Looked up by an element's name: nothing may come from `Object.prototype` (`constructor`).
  for (const t of [value, formOf, labelsOf]) setProto(t, null);
  const elementsG = getter(HTMLFormElement.prototype, 'elements');
  const collLen = getter(HTMLCollection.prototype, 'length'), collItem = HTMLCollection.prototype.item;
  const listLen = getter(NodeList.prototype, 'length'), listItem = NodeList.prototype.item;
  const selectedG = getter(select, 'selectedOptions'), optText = getter(HTMLOptionElement.prototype, 'text');
  const optValue = getter(HTMLOptionElement.prototype, 'value');
  const filesG = getter(input, 'files'), fileLen = getter(FileList.prototype, 'length');
  const fileItem = FileList.prototype.item, fileName = getter(File.prototype, 'name');
  const SVG = 'http://www.w3.org/2000/svg';
  const XHTML = 'http://www.w3.org/1999/xhtml';
  // An SVG link's address can be animated without a script (`<set attributeName=href to=...>`):
  // the browser follows `href.animVal`, the current value, not the attribute as written.
  const svgHrefG = getter(SVGAElement.prototype, 'href'), animValG = getter(SVGAnimatedString.prototype, 'animVal');
  const svgHref = (n) => apply(animValG, apply(svgHrefG, n, []), []);
  // `<use href="#k">` draws a live copy of another element: if that is a link, the copy is one too.
  const useHrefG = getter(SVGUseElement.prototype, 'href');
  const rootG = N.getRootNode, byIdDoc = Document.prototype.getElementById;
  const byIdFrag = DocumentFragment.prototype.getElementById, decode = decodeURIComponent;
  const closedHosts = new WeakSet();
  // Limits: fields in a form, characters of a value, of a name, nodes looked at, levels of nesting.
  const MAX_FIELDS = 100, MAX_VALUE = 50000, MAX_NAME = 200, MAX_WALK = 200000, MAX_DEPTH = 1000;

  // Remember which elements have a closed shadow root: they cannot be looked into later.
  const origAttach = E.attachShadow;
  define(E, 'attachShadow', {configurable: true, writable: true, value: function attachShadow(init) {
    const root = apply(origAttach, this, arguments);
    if (apply(modeG, root, []) === 'closed') apply(wsAdd, closedHosts, [this]);
    return root;
  }});

  const obj = () => create(null);
  // Attributes by local name in no namespace, as the browser reads them. `getAttribute('type')`
  // would also return an attribute `type` of another namespace (`setAttributeNS('urn:x', 'type',
  // 'checkbox')`), which the browser ignores.
  const attrOrNull = (el, n) => apply(getAttrNS, el, [null, n]);
  const attr = (el, n) => { const v = attrOrNull(el, n); return v === null ? '' : v; };
  const has = (el, n) => apply(hasAttrNS, el, [null, n]);
  // HTML compares keywords (`type`, `method`, tag names) ASCII case-insensitively. `toLowerCase`
  // is Unicode-aware and turns the Kelvin sign (U+212A) into `k`, so `chec&#x212A;box` would read
  // as `checkbox` here while the browser sees an unknown type (text). Every other non-ASCII letter
  // lower-cases to something that is no keyword either, so only that one sign is set apart.
  const KELVIN = '\u212A';
  const low = (s) => {
    let r = '', i = 0, j = apply(indexOf, s, [KELVIN, 0]);
    while (j !== -1) {
      r = r + apply(lowerFn, apply(slice, s, [i, j]), []) + KELVIN;
      i = j + 1;
      j = apply(indexOf, s, [KELVIN, i]);
    }
    return r + apply(lowerFn, apply(slice, s, [i]), []);
  };
  const cut = (s, n) => apply(slice, s, [0, n]);
  const tooDeep = () => { throw new Error('too deep'); };  // fail closed: Ghost refuses
  const secretAc = (ac) => apply(indexOf, ac, ['cc-']) !== -1 || apply(indexOf, ac, ['one-time-code']) !== -1
                           || apply(indexOf, ac, ['-password']) !== -1;
  const resolve = (raw, base) => {
    try { return apply(hrefG, new URL_(raw, base), []); } catch (e) { return 'invalid:' + raw; }
  };
  const text = (el) => {
    try { return apply(innerG, el, []); } catch (e) { const t = apply(textG, el, []); return t === null ? '' : t; }
  };
  // An SVG `a` is a link when the browser says so (`:any-link`: an `href` or `xlink:href`, also one
  // that only an animation gives it, even an empty one). Its address is `href.animVal`, the value
  // the browser follows: the static one when nothing is animated, and an empty value is a value
  // (it is resolved against the `<base>`).
  const isLink = (n) => {
    const T = tagOf(n);
    if (T === 'A' || T === 'AREA') return has(n, 'href');
    return apply(nsG, n, []) === SVG && apply(localG, n, []) === 'a' && apply(matchesFn, n, [':any-link']);
  };
  const linkHref = (n) =>
    resolve(apply(nsG, n, []) === SVG ? svgHref(n) : attr(n, 'href'), apply(baseG, n, []));
  // What an element is, by the browser's own answer (local name and namespace), never by
  // `tagName`: that is lower case in an XHTML page and has the prefix in `x:input`. An HTML element
  // gives its name in ASCII upper case ('INPUT'); anything else (another namespace, an unknown
  // element with a capital in its name) gives lower case, so it can equal no keyword here.
  const tagOf = (n) => {
    const L = apply(localG, n, []);
    if (L.length > 40) return '?';  // longer than any name we look for
    const l = low(L);
    if (L !== l || apply(nsG, n, []) !== XHTML) return l;
    let r = '';
    for (let i = 0; i < l.length; i = i + 1) {
      const c = apply(charCode, l, [i]);
      r = r + (c >= 97 && c <= 122 ? apply(fromCode, String, [c - 32]) : l[i]);
    }
    return r;
  };
  const isLabel = (n) => tagOf(n) === 'LABEL';
  // Things a click can land in and that are not a button, link or field: another page's frame, a
  // plug-in, anything with an image map.
  const isFrame = (n) => {
    const T = tagOf(n);
    return T === 'IFRAME' || T === 'FRAME' || T === 'FENCEDFRAME' || T === 'OBJECT' || T === 'EMBED' || has(n, 'usemap');
  };
  const isControl = (n) => {
    const T = tagOf(n);
    if (T === 'BUTTON' || T === 'SELECT' || T === 'TEXTAREA') return true;
    // A summary outside any `details` does nothing: a click on it goes on to the control of the
    // label around it (checked in Chromium). Inside a `details` (even a second or a nested one,
    // which toggle nothing) the click goes no further.
    if (T === 'SUMMARY') return inDetails(n);
    if (T === 'INPUT') return low(attr(n, 'type')) !== 'hidden';
    return isLink(n);
  };
  // The parent in the flat tree: a slotted element's parent is its slot, a shadow root's is its host.
  const parent = (n) => {
    const s = apply(slotG, n, []);
    if (s) return s;
    const p = apply(parentG, n, []);
    if (p && apply(typeG, p, []) === 11) {
      try { return apply(hostG, p, []) || null; } catch (e) { return null; }
    }
    return p;
  };
  // Walk up the flat tree from `n`; fn(node) returns undefined to go on, anything else to stop with
  // that. More than MAX_DEPTH levels is an error, never a guess: Ghost then refuses.
  const up = (n, fn) => {
    for (let hops = 0; n && apply(typeG, n, []) === 1; hops = hops + 1) {
      if (hops > MAX_DEPTH) tooDeep();
      const r = fn(n);
      if (r !== undefined) return r;
      n = parent(n);
    }
    return undefined;
  };
  // A component can say "a label for me means this element inside me" (`referenceTarget`, Chromium 160):
  // the browser then presses the element inside, while `label.control` still answers the component.
  // The property may not exist (an older browser: nothing to follow); any trouble reading it counts as set.
  const refG = (own(ShadowRoot.prototype, 'referenceTarget') || {}).get;
  const hasReference = (c) => {
    try {
      const sr = apply(shadowG, c, []);  // an open root; a closed one is the protocol check's business
      if (!sr || !refG) return false;
      const v = apply(refG, sr, []);
      return v !== null && v !== undefined && v !== '';
    } catch (e) { return true; }
  };
  const REFERENCE = obj();  // what `reactor` answers when it cannot tell where the label sends the click
  // The element that reacts to a click on `el`: the nearest button, field, link, summary or label
  // (a label stands for its control). null: a closed shadow root is in the way (cannot tell);
  // REFERENCE: the label's control passes the click on to something inside it (cannot tell).
  const reactor = (el) => {
    const r = up(el, (n) => {
      if (apply(wsHas, closedHosts, [n])) return null;
      if (isLabel(n)) {
        const c = apply(labelControlG, n, []);
        return c && hasReference(c) ? REFERENCE : c || n;
      }
      return isControl(n) ? n : undefined;
    });
    return r === undefined ? el : r;
  };
  const outerLink = (el) => up(el, (n) => isLink(n) ? n : undefined) || null;
  // A `details` stops the click, unless a label sits between it and the summary: then the click
  // goes on through the label to its control (checked in Chromium).
  const inDetails = (n) => up(parent(n), (a) => tagOf(a) === 'DETAILS' ? true : isLabel(a) ? false : undefined) === true;
  const enclosingForm = (el) => up(el, (n) => tagOf(n) === 'FORM' ? n : undefined) || null;
  // Is there another button, field or summary above `target` (a link above is shown, a label above
  // is inert: a click on interactive content inside a label does not reach the label's control)?
  const controlAbove = (el, target) =>
    up(parent(el), (n) => n !== target && !isLink(n) && isControl(n) ? true : undefined) === true;
  // The elements a `use` copies, as an object {n, 0, 1, ...} and `unknown`. The browser decides once
  // what a reference names (with the address and base of that moment) and keeps following it after the
  // base or the page address changed, so Ghost does not use the address at all: it takes the fragment
  // from the browser's URL parser and looks the id up in the `use`'s own tree, as written and decoded,
  // whatever address the reference names, and looks into what it finds. An id that cannot be decoded is
  // "cannot tell" (unknown). Nothing found is not a reason to refuse: an element that was removed,
  // renamed or moved to another tree is no longer copied (checked in Chromium 160). Without a fragment
  // nothing is copied. null: no reference at all.
  const useTarget = (n) => {
    if (apply(nsG, n, []) !== SVG || apply(localG, n, []) !== 'use') return null;
    const raw = apply(animValG, apply(useHrefG, n, []), []);
    let href;
    try { href = apply(hrefG, new URL_(raw, 'https://x.invalid/'), []); } catch (e) { return null; }
    const k = apply(indexOf, href, ['#']);
    if (k === -1) return null;
    const frag = apply(slice, href, [k + 1]);
    const tree = apply(rootG, n, []), type = apply(typeG, tree, []);
    const byId = type === 9 ? byIdDoc : type === 11 ? byIdFrag : null;
    const out = obj();
    out.n = 0;
    const look = (id) => {
      const found = byId ? apply(byId, tree, [id]) : null;
      if (found && (out.n === 0 || out[0] !== found)) { out[out.n] = found; out.n = out.n + 1; }
    };
    look(frag);
    out.unknown = false;
    try { look(decode(frag)); } catch (e) { out.unknown = true; }
    return out;
  };
  // Every element under (and including) `root`, open shadow roots and slotted elements included: fn(node) returns true
  // to stop. Returns 0 (finished), 1 (stopped by fn) or 2 (too many nodes). `strict` (a click) also
  // follows the copies a `use` draws and refuses ("stopped") when it cannot tell what one draws; the
  // copies are listed in `sink` (at most MAX_COPIES). The password check does not need them: a copy
  // holds no field, and following them would count a big chart twice.
  const MAX_COPIES = 200;
  const walk = (root, fn, strict, sink) => {
    const stack = obj(), copied = new WeakSet_();  // each copied element is visited once
    let top = 0, seen = 0;
    stack[top] = root; top = top + 1;
    while (top > 0) {
      top = top - 1;
      const n = stack[top];
      seen = seen + 1;
      if (seen > MAX_WALK) return 2;
      if (fn(n)) return 1;
      const sr = apply(shadowG, n, []);
      let c = sr ? apply(fragFirstG, sr, []) : null;
      while (c) {
        if (top > MAX_WALK) return 2;
        stack[top] = c; top = top + 1;
        c = apply(elNextG, c, []);
      }
      c = apply(elFirstG, n, []);
      while (c) {
        if (top > MAX_WALK) return 2;
        stack[top] = c; top = top + 1;
        c = apply(elNextG, c, []);
      }
      // a `use` draws the element it points at: a click lands there, so it is below it too
      const copies = strict ? useTarget(n) : null;
      if (copies) {
        if (copies.unknown) return 1;  // cannot tell what is drawn here: refuse
        for (let i = 0; i < copies.n; i = i + 1) {
          if (apply(wsHas, copied, [copies[i]])) continue;
          apply(wsAdd, copied, [copies[i]]);
          if (sink) {
            if (sink.n >= MAX_COPIES) sink.over = true;
            else { sink[sink.n] = copies[i]; sink.n = sink.n + 1; }
          }
          if (top > MAX_WALK) return 2;
          stack[top] = copies[i]; top = top + 1;
        }
      }
      // what is slotted into a slot is part of the tree below it (a click lands there too)
      if (tagOf(n) === 'SLOT') {
        const assigned = apply(assignedFn, n, []);
        for (let i = 0; i < assigned.length; i = i + 1) {
          if (top > MAX_WALK) return 2;
          stack[top] = assigned[i]; top = top + 1;
        }
      }
    }
    return 0;
  };
  const holdsOther = (root, allowed, sink) => walk(root, (n) => {
    if (apply(wsHas, closedHosts, [n]) || isFrame(n)) return true;
    return n !== root && n !== allowed && (isControl(n) || isLabel(n));
  }, true, sink) !== 0;

  // What the Python side must ask the browser about for a click (it is the only one who can see a
  // closed shadow root): the subtree of the scope and of every copy drawn in it (`deep`), and the
  // element, its reactor and all their ancestors (a slotted element sits in a closed root of an
  // ancestor; a label's control can be anywhere). It leaves with the probe's one console message.
  let listing = null;
  const keep = (el, target, scope, sink) => {
    const c = obj();
    let k = 0;
    c[k] = scope; k = k + 1;
    for (let i = 0; i < sink.n; i = i + 1) { c[k] = sink[i]; k = k + 1; }
    c.nd = k;
    c[k] = el; k = k + 1;
    c[k] = target; k = k + 1;
    let reached = target === el;
    up(parent(scope), (n) => { c[k] = n; k = k + 1; if (n === target) reached = true; return undefined; });
    // a control that is not above the area (a label's control): its ancestors too
    if (!reached) up(parent(target), (n) => { c[k] = n; k = k + 1; return undefined; });
    c.n = k; c.over = sink.over === true;
    listing = c;
  };

  const kind = (el) => {
    const T = tagOf(el), type = low(attr(el, 'type')), ac = low(attr(el, 'autocomplete'));
    const field = T === 'INPUT' || T === 'TEXTAREA' || T === 'SELECT';
    return {T, type, ac, field, secret: field && ((T === 'INPUT' && type === 'password') || secretAc(ac))};
  };
  const facts = (el) => {
    const k = kind(el), T = k.T, type = k.type, field = k.field, secret = k.secret;
    const o = obj();
    // `tag` is what the Python side decides on ('input', 'textarea', 'select'): only a real HTML
    // element gets its own name; a look-alike from another namespace is `x-...`.
    const lowT = low(T);
    o.tag = T !== lowT ? lowT : (apply(nsG, el, []) === SVG && T === 'a' ? 'a' : 'x-' + cut(lowT, 20));
    o.type = cut(type, 30); o.role = cut(low(attr(el, 'role')), 30);
    o.secret = secret;
    o.disabled = has(el, 'disabled'); o.readonly = has(el, 'readonly');
    let label = attr(el, 'aria-label');
    const labels = labelsOf[T];
    if (!label && labels) {
      const ls = apply(labels, el, []);
      if (ls && apply(listLen, ls, []) > 0) label = text(apply(listItem, ls, [0]));
    }
    if (!label && T === 'INPUT' && (type === 'submit' || type === 'button' || type === 'reset')) label = attr(el, 'value');
    if (!label && !field) label = text(el);
    if (!label) label = attr(el, 'title') || attr(el, 'alt') || attr(el, 'placeholder') || attr(el, 'name');
    o.label = cut(label, 200); o.label_length = label.length;
    o.href = null; o.outer_href = null; o.value = null; o.selected_text = null;
    o.submit = false; o.form = null; o.enclosing_form = null; o.contains_controls = false;
    if (value[T] && !secret) o.value = cut(apply(value[T], el, []), 500);
    if (T === 'SELECT') {
      const opts = apply(selectedG, el, []);
      o.selected_text = apply(collLen, opts, []) > 0 ? cut(apply(optText, apply(collItem, opts, [0]), []), 200) : '';
    }
    return {o, T, type, secret};
  };

  const seq = (items, n) => { const s = obj(); s.n = n; for (let i = 0; i < n; i = i + 1) s['' + i] = items[i]; return s; };

  // An address of nothing but HTML white space (space, tab, line feed, form feed, carriage return)
  // is empty: the browser then sends to the page itself, whatever a `<base>` says.
  const isBlank = (raw) => {
    for (let i = 0; i < raw.length; i = i + 1) {
      const c = apply(charCode, raw, [i]);
      if (c !== 32 && c !== 9 && c !== 10 && c !== 12 && c !== 13) return false;
    }
    return true;
  };
  // Where a form sends to: its own address and method, or the ones a submit button overrides.
  const formTarget = (form, el) => {
    let raw = el ? attrOrNull(el, 'formaction') : null;
    if (raw === null) raw = attrOrNull(form, 'action');
    let m = el ? attrOrNull(el, 'formmethod') : null;
    if (m === null) m = attrOrNull(form, 'method');
    m = low(m === null ? 'get' : m);
    const f = obj();
    f.action = raw === null || isBlank(raw) ? apply(docURL, apply(ownerDocG, form, []), []) : resolve(raw, apply(baseG, form, []));
    f.method = (m === 'post' || m === 'dialog') ? m : 'get';
    return f;
  };

  // What a file field holds: how many files and their names (a page can set files itself).
  const filesText = (c) => {
    const list = apply(filesG, c, []), n = list ? apply(fileLen, list, []) : 0;
    let s = n + (n === 1 ? ' file' : ' files');
    for (let i = 0; i < n && s.length < MAX_VALUE; i = i + 1) {
      s = s + (i === 0 ? ': ' : ', ') + apply(fileName, apply(fileItem, list, [i]), []);
    }
    return s;
  };

  const formOfButton = (el, T, type, o) => {
    o.submit = (T === 'BUTTON' && type !== 'button' && type !== 'reset') || (T === 'INPUT' && (type === 'submit' || type === 'image'));
    if (!o.submit) return;
    const form = formOf[T] ? apply(formOf[T], el, []) : null;
    if (!form) return;
    const f = formTarget(form, el);
    const name = attr(el, 'name');
    f.submitter = null;
    if (name) {
      const s = obj(), v = apply(value[T], el, []);
      s.name = cut(name, MAX_NAME); s.name_length = name.length;
      s.value = cut(v, MAX_VALUE); s.value_length = v.length;
      f.submitter = s;
    }
    const list = apply(elementsG, form, []), n = apply(collLen, list, []);
    const items = obj();
    let k = 0;
    f.more_fields = 0;
    // One entry per thing the form would send: a multiple choice sends one per chosen option.
    const add = (nm, type2, secret, raw, checked, unreadable) => {
      if (k >= MAX_FIELDS) { f.more_fields = f.more_fields + 1; return; }
      const x = obj();
      x.name = cut(nm, MAX_NAME); x.name_length = nm.length;
      x.type = type2; x.secret = secret; x.unreadable = unreadable;
      x.length = raw.length;
      x.value = secret ? '' : cut(raw, MAX_VALUE);
      x.checked = checked;
      items[k] = x; k = k + 1;
    };
    for (let i = 0; i < n; i = i + 1) {
      const c = apply(collItem, list, [i]), fc = kind(c), CT = fc.T, ct = fc.type;
      if (CT === 'BUTTON' || CT === 'FIELDSET' || CT === 'OBJECT' || CT === 'OUTPUT' ||
          (CT === 'INPUT' && (ct === 'submit' || ct === 'button' || ct === 'reset' || ct === 'image'))) continue;
      // Not sent: a disabled field (also through a disabled fieldset; `:disabled` knows the
      // exception for its first legend). A custom form element is checked before the name (the
      // HTML standard's order): it can send entries under names of its own, so it is listed with
      // or without a name. A built-in field without a name sends nothing. When unsure, list it.
      if (apply(matchesFn, c, [':disabled'])) continue;
      const nm = attr(c, 'name');
      if (CT !== 'INPUT' && CT !== 'TEXTAREA' && CT !== 'SELECT') {  // a custom form element
        add(nm, 'custom', false, '', null, true);
        continue;
      }
      if (nm === '') continue;
      // `dirname` makes the browser send one more field, named by the page, with the text direction
      if (CT !== 'SELECT' && has(c, 'dirname')) add(attr(c, 'dirname'), 'dirname', false, '', null, true);
      if (CT === 'SELECT' && !fc.secret && has(c, 'multiple')) {
        const chosen = apply(selectedG, c, []), m = apply(collLen, chosen, []);
        if (m === 0) add(nm, 'select-multiple', false, '', null, false);
        for (let j = 0; j < m; j = j + 1) {
          add(nm, 'select-multiple', false, apply(optValue, apply(collItem, chosen, [j]), []), null, false);
        }
      } else if (CT === 'INPUT' && ct === 'file') {
        add(nm, 'file', fc.secret, filesText(c), null, false);
      } else {
        const raw = apply(value[CT], c, []);
        const type2 = CT === 'INPUT' ? cut(ct || 'text', 30) : low(CT);
        const checked = (CT === 'INPUT' && (ct === 'checkbox' || ct === 'radio')) ? apply(checkedG, c, []) === true : null;
        add(nm, type2, fc.secret, raw, checked, false);
      }
    }
    f.fields = seq(items, k);
    o.form = f;
  };

  // mode: 'self' (the element itself), 'link' (the link it is in) or 'click' (what reacts).
  const probe = (el, mode) => {
    if (!el) throw new Error('no element');  // the page broke the way arguments reach us
    let target = el;
    if (mode === 'link') target = outerLink(el) || el;
    if (mode === 'click') target = reactor(el);
    if (!target || target === REFERENCE) {  // cannot tell where the click goes
      const none = obj();
      if (target === REFERENCE) none.reference = true; else none.closed = true;
      return apply(stringify, J, [none]);
    }
    const r = facts(target), o = r.o;
    if (mode === 'link' && isLink(target)) o.href = linkHref(target);
    if (mode === 'click') {
      if (isLink(target)) o.href = linkHref(target);
      else { const outer = outerLink(target); if (outer) o.outer_href = linkHref(outer); }
      formOfButton(target, r.T, r.type, o);
      // A script may send a form without a submit button: a button of type button or reset (its
      // form owner, also through `form=`), a component button in a shadow root or a `div` button
      // (the form it sits in). Say so. A submit button shows its form in full; links, checkboxes,
      // drop-downs and fields show none (some sites wrap a whole page in one form).
      if (!o.form && o.href === null) {
        const owner = formOf[r.T] ? apply(formOf[r.T], target, []) : null;
        const plain = r.T === 'BUTTON' || (r.T === 'INPUT' && (r.type === 'button' || r.type === 'reset'));
        const form = owner ? (plain ? owner : null) : enclosingForm(target);
        if (form) o.enclosing_form = formTarget(form, null);
      }
      // The browser tool accepts a click anywhere in the nearest button or link around `el` (a
      // field is its own); nothing else may be in there, and no button or field above `target`.
      const scope = apply(matchesFn, el, ['input, textarea, select']) ? el
        : apply(closestFn, el, ['button, [role=button], a, [role=link]']) || el;
      const sink = obj();
      sink.n = 0;
      o.contains_controls = controlAbove(el, target)
        || holdsOther(scope, isLabel(el) ? apply(labelControlG, el, []) : target, sink);
      keep(el, target, scope, sink);
    }
    return apply(stringify, J, [o]);
  };

  // The values of every password, card and one-time-code field of this frame (inside Ghost only).
  const secrets = () => {
    const items = obj();
    let k = 0, status = 0;
    const root = apply(docElG, document, []);
    if (root) status = walk(root, (n) => {
      const f = kind(n);
      // A drop-down is not looked for in the text: its options are the page's own words (a card's
      // expiry year is one), but its lines stay hidden (the Python side).
      if (f.secret && f.T !== 'SELECT') {
        const v = apply(value[f.T], n, []);
        if (v) { items[k] = v; k = k + 1; }
      }
      return false;
    });
    const out = obj();
    out.complete = status === 0;
    out.values = seq(items, k);
    return apply(stringify, J, [out]);
  };
  // Every answer is confirmed by one message that only this script can send (see the top).
  const entry = (el, mode) => {
    listing = null;
    const out = probe(el, mode);
    const l = listing;
    listing = null;
    apply(debug, con, l ? [CHECK, l] : [CHECK]);
    return out;
  };
  define(window, NAME, {value: entry, writable: false, configurable: false, enumerable: false});
  define(window, SECRETS, {value: secrets, writable: false, configurable: false, enumerable: false});
})();
