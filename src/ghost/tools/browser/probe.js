// The probe: see session.py. `%NAME%` and `%SECRETS%` are replaced by random names.
//
// It runs before any script of the page, in every frame. Two rules keep a page from lying to it:
//  1. Everything the page could replace is saved first, and everything is called through the saved
//     `Reflect.apply` (never `fn.call`, which the page can replace).
//  2. Every result is built from objects without a prototype (no setter or `toJSON` on
//     `Object.prototype`/`Array.prototype` can run) and leaves as a string made by the saved
//     `JSON.stringify`. The Python side checks that string strictly: it is untrusted input.
//  3. Nothing is cut silently: a name, value or label comes whole up to a limit with its true
//     length, and Ghost refuses what is longer than the limit.
// What it cannot do: look into a shadow root that was made before this script ran or by a
// `<template shadowrootmode>`; it refuses an element whose subtree has a closed root it knows of.
(() => {
  const NAME = %NAME%, SECRETS = %SECRETS%;
  const apply = Reflect.apply, create = Object.create, own = Object.getOwnPropertyDescriptor;
  const define = Object.defineProperty, J = JSON, stringify = JSON.stringify, URL_ = URL;
  const getter = (proto, prop) => own(proto, prop).get;
  const E = Element.prototype, N = Node.prototype, S = String.prototype;
  const getAttr = E.getAttribute, getAttrNS = E.getAttributeNS, hasAttr = E.hasAttribute;
  const lower = S.toLowerCase, slice = S.slice, indexOf = S.indexOf;
  const tagG = getter(E, 'tagName'), localG = getter(E, 'localName'), nsG = getter(E, 'namespaceURI');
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
  const WS = WeakSet.prototype, wsAdd = WS.add, wsHas = WS.has;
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
  const elementsG = getter(HTMLFormElement.prototype, 'elements');
  const collLen = getter(HTMLCollection.prototype, 'length'), collItem = HTMLCollection.prototype.item;
  const listLen = getter(NodeList.prototype, 'length'), listItem = NodeList.prototype.item;
  const selectedG = getter(select, 'selectedOptions'), optText = getter(HTMLOptionElement.prototype, 'text');
  const optValue = getter(HTMLOptionElement.prototype, 'value');
  const filesG = getter(input, 'files'), fileLen = getter(FileList.prototype, 'length');
  const fileItem = FileList.prototype.item, fileName = getter(File.prototype, 'name');
  const SVG = 'http://www.w3.org/2000/svg', XLINK = 'http://www.w3.org/1999/xlink';
  const XHTML = 'http://www.w3.org/1999/xhtml';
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
  const attr = (el, n) => { const v = apply(getAttr, el, [n]); return v === null ? '' : v; };
  const has = (el, n) => apply(hasAttr, el, [n]);
  const low = (s) => apply(lower, s, []);
  const cut = (s, n) => apply(slice, s, [0, n]);
  const tooDeep = () => { throw new Error('too deep'); };  // fail closed: Ghost refuses
  const secretAc = (ac) => apply(indexOf, ac, ['cc-']) !== -1 || apply(indexOf, ac, ['one-time-code']) !== -1
                           || apply(indexOf, ac, ['-password']) !== -1;
  const resolve = (raw, base) => {
    try { return apply(hrefG, new URL_(raw, base), []); } catch (e) { return 'invalid:' + cut(raw, 100); }
  };
  const text = (el) => {
    try { return apply(innerG, el, []); } catch (e) { const t = apply(textG, el, []); return t === null ? '' : t; }
  };
  const isLink = (n) => {
    const L = apply(localG, n, []);
    if (L !== 'a' && L !== 'area') return false;
    return has(n, 'href') || (apply(nsG, n, []) === SVG && apply(getAttrNS, n, [XLINK, 'href']) !== null);
  };
  const linkHref = (n) => {
    const raw = has(n, 'href') ? attr(n, 'href') : apply(getAttrNS, n, [XLINK, 'href']);
    return resolve(raw, apply(baseG, n, []));
  };
  const tagOf = (n) => apply(tagG, n, []);
  const isLabel = (n) => low(tagOf(n)) === 'label' && apply(nsG, n, []) !== SVG;
  // Things a click can land in and that are not a button, link or field: another page's frame, a
  // plug-in, anything with an image map.
  const isFrame = (n) => {
    const L = apply(localG, n, []);
    return L === 'iframe' || L === 'frame' || L === 'fencedframe' || L === 'object' || L === 'embed' || has(n, 'usemap');
  };
  const isControl = (n) => {
    const T = tagOf(n);
    if (T === 'BUTTON' || T === 'SELECT' || T === 'TEXTAREA' || T === 'SUMMARY') return true;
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
  // The element that reacts to a click on `el`: the nearest button, field, link, summary or label
  // (a label stands for its control). null: a closed shadow root is in the way (cannot tell).
  const reactor = (el) => {
    const r = up(el, (n) => {
      if (apply(wsHas, closedHosts, [n])) return null;
      if (isLabel(n)) return apply(labelControlG, n, []) || n;
      return isControl(n) ? n : undefined;
    });
    return r === undefined ? el : r;
  };
  const outerLink = (el) => up(el, (n) => isLink(n) ? n : undefined) || null;
  const enclosingForm = (el) => up(el, (n) => tagOf(n) === 'FORM' ? n : undefined) || null;
  // Is there another button, field or summary above `target` (a link above is shown, a label above
  // is inert: a click on interactive content inside a label does not reach the label's control)?
  const controlAbove = (el, target) =>
    up(parent(el), (n) => n !== target && !isLink(n) && isControl(n) ? true : undefined) === true;
  // Every element under (and including) `root`, open shadow roots and slotted elements included: fn(node) returns true
  // to stop. Returns 0 (finished), 1 (stopped by fn) or 2 (too many nodes).
  const walk = (root, fn) => {
    const stack = obj();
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
      // what is slotted into a slot is part of the tree below it (a click lands there too)
      if (apply(localG, n, []) === 'slot' && apply(nsG, n, []) === XHTML) {
        const assigned = apply(assignedFn, n, []);
        for (let i = 0; i < assigned.length; i = i + 1) {
          if (top > MAX_WALK) return 2;
          stack[top] = assigned[i]; top = top + 1;
        }
      }
    }
    return 0;
  };
  const holdsOther = (root, allowed) => walk(root, (n) => {
    if (apply(wsHas, closedHosts, [n]) || isFrame(n)) return true;
    return n !== root && n !== allowed && (isControl(n) || isLabel(n));
  }) !== 0;

  const kind = (el) => {
    const T = tagOf(el), type = low(attr(el, 'type')), ac = low(attr(el, 'autocomplete'));
    const field = T === 'INPUT' || T === 'TEXTAREA' || T === 'SELECT';
    return {T, type, ac, field, secret: field && ((T === 'INPUT' && type === 'password') || secretAc(ac))};
  };
  const facts = (el) => {
    const k = kind(el), T = k.T, type = k.type, field = k.field, secret = k.secret;
    const o = obj();
    o.tag = low(T); o.type = cut(type, 30); o.role = cut(low(attr(el, 'role')), 30);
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

  // Where a form sends to: its own address and method, or the ones a submit button overrides.
  const formTarget = (form, el) => {
    let raw = el ? apply(getAttr, el, ['formaction']) : null;
    if (raw === null) raw = apply(getAttr, form, ['action']);
    let m = el ? apply(getAttr, el, ['formmethod']) : null;
    if (m === null) m = apply(getAttr, form, ['method']);
    m = low(m === null ? 'get' : m);
    const f = obj();
    f.action = !raw ? apply(docURL, apply(ownerDocG, form, []), []) : resolve(raw, apply(baseG, form, []));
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
      const nm = attr(c, 'name') || attr(c, 'id');
      if (CT !== 'INPUT' && CT !== 'TEXTAREA' && CT !== 'SELECT') {  // a custom form element
        add(nm, 'custom', false, '', null, true);
        continue;
      }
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
    if (!target) {  // a closed shadow root is in the way
      const none = obj();
      none.closed = true;
      return apply(stringify, J, [none]);
    }
    const r = facts(target), o = r.o;
    if (mode === 'link' && isLink(target)) o.href = linkHref(target);
    if (mode === 'click') {
      if (isLink(target)) o.href = linkHref(target);
      else { const outer = outerLink(target); if (outer) o.outer_href = linkHref(outer); }
      formOfButton(target, r.T, r.type, o);
      // A script may send a form that the element sits in without belonging to it (a component
      // button in a shadow root, a `div` button): say so. A button that belongs to a form, and a
      // link, are what they say.
      if (!o.form && o.href === null && !(formOf[r.T] && apply(formOf[r.T], target, []))) {
        const form = enclosingForm(target);
        if (form) o.enclosing_form = formTarget(form, null);
      }
      // The browser tool accepts a click anywhere in the nearest button or link around `el` (a
      // field is its own); nothing else may be in there, and no button or field above `target`.
      const scope = apply(matchesFn, el, ['input, textarea, select']) ? el
        : apply(closestFn, el, ['button, [role=button], a, [role=link]']) || el;
      o.contains_controls = controlAbove(el, target)
        || holdsOther(scope, isLabel(el) ? apply(labelControlG, el, []) : target);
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
  define(window, NAME, {value: probe, writable: false, configurable: false, enumerable: false});
  define(window, SECRETS, {value: secrets, writable: false, configurable: false, enumerable: false});
})();
