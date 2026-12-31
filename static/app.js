'use strict';
const $ = id => document.getElementById(id);
const el = (tag, props = {}, ...kids) => { const e = Object.assign(document.createElement(tag), props); e.append(...kids.filter(k => k != null)); return e; };
let me, conversation = null, busy = false, poll;

async function api(path, { method = 'GET', json, form } = {}) {
  const headers = { 'X-Requested-With': 'manual-assistant' };
  if (json) headers['Content-Type'] = 'application/json';
  const r = await fetch(path, { method, headers, body: json ? JSON.stringify(json) : form });
  if (r.status === 401 && path !== '/api/login') { showLogin(); throw new Error('Please sign in again'); }
  if (!r.ok) {
    const d = (await r.json().catch(() => ({}))).detail;
    throw new Error(typeof d === 'string' ? d : 'Please check what you entered');
  }
  return r;
}
const get = async p => (await api(p)).json();

// ---------- sign in ----------
function showLogin() { clearTimeout(poll); $('app').hidden = true; $('login').hidden = false; $('email').focus(); }
async function start() {
  $('login').hidden = true; $('app').hidden = false; $('who').textContent = me.email;
  const tabs = [['Ask', 'chat']];
  if (me.role === 'admin') tabs.push(['Manuals', documentsView], ['Specifications', specsView], ['Review', reviewsView], ['Users', usersView]);
  tabs.push(['Password', passwordView]);
  $('tabs').replaceChildren(...tabs.map(([name, view]) => el('button', { textContent: name, onclick: e => open(view, e.target) })));
  open('chat', $('tabs').firstChild); newChat(); loadHistory();
}
function open(view, button) {
  clearTimeout(poll);
  for (const b of $('tabs').children) b.removeAttribute('aria-current');
  button.setAttribute('aria-current', 'page');
  $('chat').hidden = view !== 'chat'; $('admin').hidden = view === 'chat';
  if (view !== 'chat') { $('admin').replaceChildren('Loading…'); view().catch(e => $('admin').replaceChildren(el('p', { className: 'error', textContent: e.message }))); }
}
$('login-form').onsubmit = async e => {
  e.preventDefault(); $('login-error').textContent = '';
  try { me = await (await api('/api/login', { method: 'POST', json: { email: $('email').value, password: $('password').value } })).json(); $('password').value = ''; start(); }
  catch (x) { $('login-error').textContent = x.message; }
};
$('logout').onclick = async () => { await api('/api/logout', { method: 'POST' }); location.reload(); };

// ---------- chat ----------
function newChat() {
  conversation = null;
  $('log').replaceChildren(el('div', { className: 'answer' }, el('p', { textContent: 'Ask about wiring, setup, controls or faults. Include the model number, for example CMA-5400.' }),
    me.ai ? null : el('p', { className: 'notice', textContent: 'AI answers are off because GEMINI_API_KEY is blank. You will see search results from the manuals.' })));
  markHistory(); $('q').focus();
}
$('new').onclick = newChat;
$('delete').onclick = async () => {
  if (busy || !conversation || !confirm('Delete this conversation? This cannot be undone.')) return;
  await api('/api/conversations/' + conversation, { method: 'DELETE' }); newChat(); loadHistory();
};
async function loadHistory() {
  const list = await get('/api/conversations');
  $('history').replaceChildren(...list.map(c => { const b = el('button', { textContent: c.title, title: c.title, onclick: () => openChat(c.id) }); b.dataset.id = c.id; return b; }));
  markHistory();
}
function markHistory() { $('delete').hidden = !conversation; for (const b of $('history').children) b.toggleAttribute('aria-current', b.dataset.id === conversation); }
async function openChat(id) {
  if (busy) return;
  const messages = await get('/api/conversations/' + id); conversation = id;
  $('log').replaceChildren(...messages.map(m => m.role === 'user' ? el('div', { className: 'question', textContent: m.content }) : answer(m)));
  markHistory(); $('log').scrollTop = $('log').scrollHeight;
}
// Answer text -> page elements. Supports headings (#), **bold**, `code`, bullet and numbered lists, tables (| a | b |),
// dividers and [1] source references. Built from nodes, so manual text is never treated as HTML.
function inline(text, m) {
  return text.split(/(\*\*[^*]+\*\*|`[^`]+`|\[\d+\])/).filter(Boolean).map(t => {
    if (/^\*\*/.test(t)) return el('strong', { textContent: t.slice(2, -2) });
    if (/^`/.test(t)) return el('code', { textContent: t.slice(1, -1) });
    const n = /^\[(\d+)\]$/.exec(t), s = n && m.sources?.[n[1] - 1];
    return s ? el('button', { type: 'button', className: 'cite', textContent: n[1], title: s.name + (s.page ? `, page ${s.page}` : ''),
      onclick: e => { const d = e.target.closest('.answer').querySelector('details'); d.open = true; d.querySelectorAll('.source')[n[1] - 1].scrollIntoView({ block: 'nearest' }); } }) : t;
  });
}
const tableCells = line => line.trim().replace(/^\|/, '').replace(/\|$/, '').split('|').map(c => c.trim());
const tableRule = line => /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$/.test(line) && line.includes('-');
function answerTable(head, align, rows, m) {
  const cell = (tag, text, i) => { const c = el(tag, {}, ...inline(text, m)); c.style.textAlign = align[i] || 'left'; return c; };
  return el('div', { className: 'table-wrap' }, el('table', {},
    el('thead', {}, el('tr', {}, ...head.map((h, i) => cell('th', h, i)))),
    el('tbody', {}, ...rows.map(r => el('tr', {}, ...head.map((_, i) => cell('td', r[i] ?? '', i)))))));
}
function blocks(m) {
  const lines = m.content.split('\n'), out = []; let list = null;
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    if (line.includes('|') && i + 1 < lines.length && tableRule(lines[i + 1])) {
      const align = tableCells(lines[i + 1]).map(c => c.endsWith(':') ? (c.startsWith(':') ? 'center' : 'right') : 'left'), rows = [];
      for (i += 2; i < lines.length && lines[i].trim() && lines[i].includes('|'); i++) rows.push(tableCells(lines[i]));
      i--; list = null; out.push(answerTable(tableCells(line), align, rows, m)); continue;
    }
    const heading = /^\s*(#{1,6})\s+(.*?)\s*#*\s*$/.exec(line), item = /^\s*(?:([-*•])|(\d+)[.)])\s+(.*)$/.exec(line);
    if (heading) { list = null; out.push(el('h' + Math.min(heading[1].length + 2, 5), {}, ...inline(heading[2], m))); }
    else if (/^\s*([-*_])(\s*\1){2,}\s*$/.test(line)) { list = null; out.push(el('hr')); }
    else if (item) {
      const tag = item[1] ? 'UL' : 'OL';
      if (list?.tagName !== tag) { list = el(tag); if (item[2]) list.start = +item[2]; out.push(list); }
      list.append(el('li', {}, ...inline(item[3], m)));
    } else if (line.trim()) { list = null; out.push(el('p', {}, ...inline(line, m))); }
  }
  return out;
}
const pageLink = s => s.page_url ? el('a', { href: s.page_url, target: '_blank', rel: 'noopener', textContent: 'open page' }) : null;
const where = s => s.name + (s.page ? `, page ${s.page} · ` : '');
function answer(m) {
  const a = el('div', { className: 'answer' });
  if (m.notice) a.append(el('p', { className: 'notice', textContent: m.notice }));
  if (m.review) a.append(el('p', { className: 'notice', textContent: 'A service engineer will review this answer.' }));
  a.append(...blocks(m));
  if (m.figures?.length) a.append(el('div', { className: 'figures' }, ...m.figures.map(f => el('figure', {},
    el('button', { type: 'button', onclick: () => { $('zoom-img').src = f.url; $('zoom-img').alt = f.title; $('zoom').showModal(); } }, el('img', { src: f.url, alt: f.title, loading: 'lazy' })),
    el('figcaption', {}, el('strong', { textContent: f.title }), el('br'), where(f), pageLink(f))))));
  if (m.sources?.length) a.append(el('details', {}, el('summary', { textContent: `Sources (${m.sources.length})` }),
    ...m.sources.map((s, i) => el('div', { className: 'source' }, el('strong', { textContent: `${i + 1}. ${s.title}` }), el('p', { textContent: s.text }), el('span', { className: 'muted' }, where(s), pageLink(s))))));
  const vote = (label, value) => { const b = el('button', { type: 'button', textContent: label }); b.setAttribute('aria-pressed', m.rating === value);
    b.onclick = async () => { try { await api(`/api/messages/${m.id}/rating`, { method: 'POST', json: { rating: value } }); for (const x of b.parentNode.querySelectorAll('button')) x.setAttribute('aria-pressed', x === b); } catch (e) { alert(e.message); } }; return b; };
  a.append(el('div', { className: 'rate' }, 'Was this helpful?', vote('Yes', 1), vote('No', -1)));
  return a;
}
$('zoom-close').onclick = () => $('zoom').close();
$('q').onkeydown = e => { if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); $('ask').requestSubmit(); } };
$('q').oninput = () => { $('q').style.height = 'auto'; $('q').style.height = $('q').scrollHeight + 2 + 'px'; };
$('ask').onsubmit = async e => {
  e.preventDefault(); const question = $('q').value.trim(); if (!question || busy) return;
  busy = true; const button = $('ask').querySelector('button'); button.disabled = true;
  if (!conversation) $('log').replaceChildren();
  const asked = el('div', { className: 'question', textContent: question }), status = el('p', { className: 'muted', textContent: 'Thinking…' });
  let box = el('div', { className: 'answer' }, status); $('log').append(asked, box); $('q').value = ''; $('q').style.height = 'auto'; box.scrollIntoView({ block: 'end' });
  try {
    const r = await api('/api/chat', { method: 'POST', json: { question, conversation } });
    const reader = r.body.pipeThrough(new TextDecoderStream()).getReader(); let buffer = '', finished = false, text = '';
    for (;;) {
      const { value, done } = await reader.read(); if (done) break;
      const lines = (buffer + value).split('\n'); buffer = lines.pop();
      for (const line of lines) {
        const d = JSON.parse(line);
        if (d.conversation) conversation = d.conversation;
        if (d.step) status.textContent = d.step + '…';
        if (d.delta) { // the checked answer arrives a few words at a time; show it as it comes
          text += d.delta; box.replaceChildren(el('div', { className: 'streaming' }, ...blocks({ content: text, sources: [] })));
          const log = $('log'); if (log.scrollHeight - log.scrollTop - log.clientHeight < 160) log.scrollTop = log.scrollHeight;
        }
        if (d.error) throw new Error(d.error);
        if (d.message) { finished = true; const a = answer(d.message); box.replaceWith(a); box = a; asked.scrollIntoView({ block: 'start' }); }
      }
    }
    if (!finished) throw new Error('The connection was lost. Please ask again.');
    loadHistory();
  } catch (x) { box.replaceChildren(el('p', { className: 'error', textContent: x.message })); $('q').value = question; }
  busy = false; button.disabled = false; $('q').focus();
};

// ---------- administration ----------
const heading = t => el('h2', { textContent: t });
const table = (heads, rows) => rows.length ? el('div', { className: 'table' }, el('table', {}, el('thead', {}, el('tr', {}, ...heads.map(h => el('th', { textContent: h })))), el('tbody', {}, ...rows.map(r => el('tr', {}, ...r.map(c => el('td', {}, c))))))) : el('p', { className: 'muted', textContent: 'Nothing here yet.' });
const act = (label, fn, ask) => el('button', { type: 'button', textContent: label, onclick: async e => { if (ask && !confirm(ask)) return; e.target.disabled = true; try { await fn(); } catch (x) { alert(x.message); e.target.disabled = false; } } });

async function documentsView() {
  const input = el('input', { type: 'file', multiple: true, accept: 'application/pdf' }), note = el('p', { className: 'muted' }), list = el('div');
  input.setAttribute('aria-label', 'Choose PDF manuals');
  input.onchange = async () => {
    const files = [...input.files], bad = []; input.disabled = true;
    for (const [i, f] of files.entries()) { note.textContent = `Uploading ${i + 1} of ${files.length}`; const form = new FormData(); form.append('file', f); try { await api('/api/documents', { method: 'POST', form }); } catch (x) { bad.push(x.message); } }
    note.textContent = `${files.length - bad.length} uploaded. ${bad.join('. ')}`; input.value = ''; input.disabled = false; refresh();
  };
  const refresh = async () => {
    clearTimeout(poll); const d = await get('/api/documents'); if (!list.isConnected) return;
    const waiting = d.filter(x => x.status === 'queued' || x.status === 'processing').length;
    list.replaceChildren(el('p', { className: 'muted', textContent: `${d.length} manuals${waiting ? `, ${waiting} waiting or being read` : ''}` }), table(['Manual', 'Status', 'Pages', 'Drawings', ''], d.map(x => [x.name,
      x.status === 'ready' ? (x.ocr_pages ? `Ready (${x.ocr_pages} pages read by OCR)` : 'Ready') : x.status === 'queued' ? 'Waiting' : x.status === 'processing' ? 'Being read' : `Failed: ${x.error}`, x.pages, x.figures,
      x.status === 'processing' ? '' : el('span', {}, x.status === 'queued' ? null : act('Read again', async () => { await api(`/api/documents/${x.id}/retry`, { method: 'POST' }); refresh(); }), act('Delete', async () => { await api(`/api/documents/${x.id}`, { method: 'DELETE' }); refresh(); }, `Delete ${x.name}? This cannot be undone.`))])));
    if (waiting) poll = setTimeout(() => refresh().catch(() => { }), 3000);
  };
  $('admin').replaceChildren(heading('Manuals'), el('div', { className: 'bar' }, input), note, list); await refresh();
}
async function specsView() {
  const input = el('input', { type: 'file', accept: '.csv,text/csv' }), note = el('p', { className: 'muted', textContent: 'Upload a CSV with the columns product, name, value, source. Only add values an engineer has checked: the assistant trusts these over the manuals.' }), list = el('div');
  input.setAttribute('aria-label', 'Choose a CSV file');
  const refresh = async () => { const d = await get('/api/specs'); list.replaceChildren(table(['Product', 'Specification', 'Value', 'Source', ''], d.map(x => [x.product, x.name, x.value, x.source, act('Delete', async () => { await api('/api/specs/' + x.id, { method: 'DELETE' }); refresh(); }, `Delete ${x.product} ${x.name}?`)]))); };
  input.onchange = async () => { const form = new FormData(); form.append('file', input.files[0]); try { const r = await (await api('/api/specs', { method: 'POST', form })).json(); note.textContent = `${r.imported} specifications imported.`; } catch (x) { note.textContent = x.message; } input.value = ''; refresh(); };
  $('admin').replaceChildren(heading('Checked specifications'), el('div', { className: 'bar' }, input), note, list); await refresh();
}
async function reviewsView() {
  const d = await get('/api/reviews');
  $('admin').replaceChildren(heading('Answers to review'), ...(d.length ? d.map(r => { const note = el('input', { placeholder: 'Note (optional)', maxLength: 2000 }); note.setAttribute('aria-label', 'Note');
    return el('div', { className: 'card review' }, el('span', { className: 'muted', textContent: `${r.email} · ${new Date(r.created + 'Z').toLocaleString()} · ${r.reason}` }), el('p', {}, el('strong', { textContent: r.question })), el('p', { textContent: r.answer }), el('div', { className: 'bar' }, note, act('Mark as done', async () => { await api(`/api/reviews/${r.id}/close`, { method: 'POST', json: { note: note.value } }); reviewsView(); }))); }) : [el('p', { className: 'muted', textContent: 'No answers are waiting for review.' })]));
}
async function usersView() {
  const d = await get('/api/users'), email = el('input', { type: 'email', placeholder: 'Email', required: true }), pass = el('input', { type: 'password', placeholder: 'Password, 12 or more characters', required: true, minLength: 12, autocomplete: 'new-password' }), role = el('select', {}, el('option', { value: 'user', textContent: 'User' }), el('option', { value: 'admin', textContent: 'Administrator' })), note = el('p', { className: 'error' });
  email.setAttribute('aria-label', 'Email'); pass.setAttribute('aria-label', 'Password'); role.setAttribute('aria-label', 'Role');
  const form = el('form', { className: 'bar' }, email, pass, role, el('button', { className: 'primary', textContent: 'Add user' }));
  form.onsubmit = async e => { e.preventDefault(); try { await api('/api/users', { method: 'POST', json: { email: email.value, password: pass.value, role: role.value } }); usersView(); } catch (x) { note.textContent = x.message; } };
  $('admin').replaceChildren(heading('Users'), form, note, table(['Email', 'Role', 'Status', ''], d.map(u => [u.email, u.role === 'admin' ? 'Administrator' : 'User', u.active ? 'Active' : 'Blocked', u.email === me.email ? '' : act(u.active ? 'Block' : 'Unblock', async () => { await api('/api/users/' + u.id, { method: 'PATCH', json: { active: !u.active } }); usersView(); })])));
}
async function passwordView() {
  const a = el('input', { type: 'password', placeholder: 'Current password', required: true, autocomplete: 'current-password' }), b = el('input', { type: 'password', placeholder: 'New password, 12 or more characters', required: true, minLength: 12, autocomplete: 'new-password' }), note = el('p', { className: 'muted' });
  a.setAttribute('aria-label', 'Current password'); b.setAttribute('aria-label', 'New password');
  const form = el('form', { className: 'bar' }, a, b, el('button', { className: 'primary', textContent: 'Change password' }));
  form.onsubmit = async e => { e.preventDefault(); try { await api('/api/password', { method: 'POST', json: { current: a.value, new: b.value } }); note.textContent = 'Password changed. Other devices have been signed out.'; form.reset(); } catch (x) { note.textContent = x.message; } };
  $('admin').replaceChildren(heading('Change password'), form, note);
}

(async () => { try { me = await get('/api/me'); start(); } catch { showLogin(); } })();
