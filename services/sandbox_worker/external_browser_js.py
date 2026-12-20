"""Page-side scripts the external-browser adapter evaluates (pico#1682, pico#1691)."""

from __future__ import annotations

# Describes one control for the risk gate: what it is, its form, and the words around it.
EL_JS = """(e, focused = false) => {
  const watch = window.__picoExtWatch;
  if (watch?.internal) watch.field = e;
  const lo = v => String(v || '').toLowerCase(),
    g = (n, k) => lo(n.getAttribute?.(k)),
    proseRoles = new Set([
      'main', 'region', 'article', 'document', 'heading', 'banner', 'contentinfo',
      'complementary', 'navigation', 'paragraph', 'blockquote', 'note',
      'presentation', 'none', 'generic', 'group', 'search', 'form',
      'list', 'listitem', 'table', 'row', 'rowgroup', 'cell', 'columnheader', 'rowheader',
      'figure', 'caption', 'term', 'definition', 'directory', 'feed', 'comment',
      'code', 'emphasis', 'strong', 'time', 'mark', 'deletion', 'insertion',
      'subscript', 'superscript', 'img', 'math', 'tabpanel', 'dialog', 'alertdialog',
      'status', 'alert', 'log', 'marquee', 'timer', 'tooltip',
    ]),
    inControl = node => {
      if (node.isContentEditable) return true;
      for (let n = node; n; n = n.parentElement || n.getRootNode?.()?.host) {
        if (n.matches?.('button,a[href],area[href],input,textarea,select,summary,'
            + 'option,optgroup,audio[controls],video[controls]')) return true;
        const roles = g(n, 'role').trim();
        if (roles && roles.split(/\\s+/).some(r => !proseRoles.has(r))) return true;
      }
      return false;
    };
  // Keep the frame identity for focus traversal without treating prose as a control name.
  if (focused && !inControl(e))
    return {tag: e.tagName, frame_url: self.origin};
  const q = (n, s) => [...n.querySelectorAll(s)],
    t = lo(e.type) || g(e, 'type'),
    r = g(e, 'role'),
    f = e.form || e.closest?.('form'),
    label = n => (n.ariaLabelledByElements || [])
      .map(l => g(l, 'aria-label') || l.textContent).join(' '),
    h = e.closest?.('button,a,[role=button],[role=link]') || e,
    ht = lo(h.tagName),
    ha = g(h, 'type'),
    hp = lo(h.type) || ha,
    fields = f ? [...f.elements] : [],
    ins = fields.filter(n => n.matches('input,textarea,select')
      && !/^(hidden|submit|button|image|reset)$/.test(lo(n.type))),
    v = ht === 'input' && /^(submit|button|image)$/.test(hp) ? h.value || '' : '',
    lb = e.labels ? [...e.labels].map(l => l.innerText).join(' ') : '';
  return {
    tag: e.tagName || '',
    type: t,
    role: r,
    in_form: !!f,
    is_submit: ha === 'submit'
      || (ht === 'input' && (hp === 'submit' || hp === 'image' && !!h.form))
      || (ht === 'button' && !!h.form && hp === 'submit'),
    is_search_box: t === 'search' || r === 'searchbox',
    is_search_form: !!f && (g(f, 'role') === 'search'
      || (g(f, 'method') || 'get') !== 'post' && ins.length > 0
        && ins.every(n => lo(n.type) === 'search' || g(n, 'role') === 'searchbox')),
    form_text: f ? [
      ...fields.filter(n => n.matches('button,input[type=submit],input[type=button]')),
      ...q(f.getRootNode(), 'input[type=image]').filter(n => n.form === f),
      ...q(f, '[role=button]'),
    ].map(s => [
      label(s), s.innerText, s.value, s.title, s.alt, g(s, 'aria-label'),
      ...[...s.labels || []].flatMap(l => [
        l.textContent, g(l, 'aria-label'), ...q(l, 'img[alt]').map(i => i.alt),
      ]),
      ...q(s, 'img[alt]').map(i => i.alt),
    ].join(' ')).join(' ') : '',
    label: label(h),
    text: [
      h.innerText, v, g(h, 'aria-label'), g(e, 'aria-label'), g(h, 'title'),
      g(e, 'title'), g(e, 'name'), lb,
    ].filter(Boolean).join(' ').slice(0, 200),
    inside_editable: !!e.isContentEditable && !e.hasAttribute('contenteditable'),
    action: h.matches('button,[role=button],input[type=image]') ? 'button'
      : h.matches('a,[role=link]') ? 'link' : null,
    ...(self === top && self.origin === location.origin ? {} : {frame_url: self.origin}),
  };
}"""

# The focused element, descending into open shadow roots.
FOCUS_JS = """root => {
  let e = root ? root.activeElement : document.activeElement;
  while (e?.shadowRoot?.activeElement) e = e.shadowRoot.activeElement;
  return e;
}"""

# The focused control described by EL_JS, only while this frame holds the focus.
ACTIVE_JS = f"""() => {{
  const e = ({FOCUS_JS})();
  if (!e || (self !== top && !document.hasFocus())) return null;
  return ({EL_JS})(e, true);
}}"""
