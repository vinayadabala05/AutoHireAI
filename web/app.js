{
const API = '/api/v1';
const $ = s => document.querySelector(s);
const main = $('#main');
const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
// Links from job postings: only http(s), so a posting cannot smuggle in a javascript: link.
const safeUrl = v => { try { const u = new URL(String(v ?? ''), location.href); return /^https?:$/.test(u.protocol) ? esc(u.href) : '#'; } catch { return '#'; } };
const BOARDS = {linkedin:'LinkedIn',naukri:'Naukri',foundit:'Foundit',unstop:'Unstop',indeed:'Indeed',glassdoor:'Glassdoor',ziprecruiter:'ZipRecruiter',adzuna:'Adzuna',workday:'Workday',smartrecruiters:'SmartRecruiters',greenhouse:'Greenhouse',lever:'Lever',ashby:'Ashby',workable:'Workable',company_site:'Company site',other:'Other'};
const STATUS = {
  new:['New','p-co'], prepared:['Resume ready','p-co'], submitted:['Submitted','p-ok'], applied:['Submitted','p-ok'],
  review:['Waiting for you','p-warn'], awaiting_review:['Waiting for you','p-warn'], needs_answers:['Needs answers','p-warn'],
  needs_reconnect:['Reconnect board','p-warn'], partial:['Partly filled','p-warn'], blocked:['Board pushed back','p-bad'],
  failed:['Failed','p-bad'], skipped:['Skipped',''], queued:['Queued','p-co'], applying:['Applying now','p-co'],
  filled:['Filled, waiting for you','p-warn'], deferred:['Daily cap reached','p-warn'], already_applied:['Already applied','p-ok'],
  unconfirmed:['Submitted, not confirmed','p-warn'], duplicate:['Already handled','']
};
const pill = s => { const [t, c] = STATUS[s] || [s || 'New', '']; return `<span class="pill ${c}">${esc(t)}</span>`; };
const boardName = b => BOARDS[b] || b || 'Other';
let toastT;
const toast = m => { const t = $('#toast'); t.textContent = m; t.classList.add('show'); clearTimeout(toastT); toastT = setTimeout(() => t.classList.remove('show'), 3200); };

async function api(path, opt = {}) {
  const o = {...opt, headers: {...(opt.body && !(opt.body instanceof FormData) ? {'Content-Type':'application/json'} : {}), ...(opt.headers || {})}};
  if (o.body && typeof o.body === 'object' && !(o.body instanceof FormData)) o.body = JSON.stringify(o.body);
  const r = await fetch(API + path, o);
  const txt = await r.text();
  let data; try { data = txt ? JSON.parse(txt) : null; } catch { data = txt; }
  if (!r.ok) throw new Error((data && data.detail) ? (typeof data.detail === 'string' ? data.detail : JSON.stringify(data.detail)) : `HTTP ${r.status}`);
  return data;
}
const busy = (btn, on, label) => { if (!btn) return; if (on) { btn.dataset.l = btn.innerHTML; btn.disabled = true; btn.innerHTML = `<i class="spin"></i>${esc(label || 'Working')}`; } else { btn.disabled = false; btn.innerHTML = btn.dataset.l || btn.innerHTML; } };
const fail = (where, e) => { main.innerHTML = `<div class="head"><h1>${esc(where)}</h1></div><div class="empty"><h3>Could not load this</h3><p>${esc(e.message)}</p><p>Check that the API is running: <code>uvicorn app.main:app</code>, and that <code>config/autohire.yaml</code> exists (<code>python -m app.autopilot init</code>).</p></div>`; };

/* ---------- mode box + question badge ---------- */
async function refreshChrome() {
  try {
    const s = await api('/autopilot/status');
    $('#modebox').innerHTML = `<b>${esc({dry_run:'Dry run',review:'Review',submit:'Submit'}[s.mode] || s.mode)}</b><span>${s.scheduled ? 'Searching every ' + esc(s.polling_interval_minutes) + ' min' : 'Schedule off'}${s.busy ? ' · running now' : ''}</span>`;
  } catch { $('#modebox').innerHTML = '<b>Offline</b><span>API not reachable</span>'; }
  try {
    const q = await api('/questions');
    const b = $('#qcount'); b.hidden = !q.length; b.textContent = q.length;
  } catch {}
}

/* ---------- Jobs ---------- */
const NEED = ['needs_answers','review','awaiting_review','needs_reconnect','partial','blocked','filled','deferred','unconfirmed'];
const DONE = ['submitted','applied','already_applied'];
const grp = {ready:['new','prepared'], need: NEED, done: DONE};
const jobState = {board: 'all', status: 'all', sel: new Set(), jobs: []};
const sampleWarn = list => list && list.length ? `<div class="card" style="margin-bottom:16px;border-color:#e0a2a2;background:#fdf1f1"><h2 style="color:#9b1c1c">Your profile still has sample data</h2><p style="margin:0 0 8px">Resumes would show a fake employer or degree, so tailoring and applying are paused until you replace these. Go to <a href="#profile">Profile</a> and press <b>Import from my resume</b>, or edit them.</p><ul style="margin:0">${list.map(x => `<li>${esc(x)}</li>`).join('')}</ul></div>` : '';

async function viewJobs() {
  main.innerHTML = `<div class="head"><div><h1>Matched jobs</h1><p>Ranked by fit against your profile, from every board and career site you set up.</p></div><div class="row"><button class="btn" id="refresh">Find new jobs</button><button class="btn" id="applySel" disabled>Apply to selected</button><button class="btn pri" id="applyAll">Apply to all top matches</button></div></div><div id="jstats" class="stats"></div><div class="bar" id="bfil"></div><div class="bar" id="sfil"></div><div class="jobs" id="jlist"><div class="empty"><i class="spin"></i> Loading jobs</div></div>`;
  api('/profile').then(p => { const w = sampleWarn(p.sample_problems); if (w) $('.head').insertAdjacentHTML('afterend', w); }).catch(() => {});
  $('#refresh').onclick = async e => { busy(e.currentTarget, true, 'Searching'); try { const r = await api('/jobs/refresh', {method:'POST'}); toast(`${r.found ?? 0} jobs found, ${r.new ?? 0} new`); await loadJobs(); } catch (x) { toast(x.message); } busy(e.currentTarget, false); };
  $('#applySel').onclick = e => applyJobs([...jobState.sel], e.currentTarget);
  $('#applyAll').onclick = e => applyJobs(null, e.currentTarget);
  await loadJobs();
}
async function loadJobs() {
  try { const r = await api('/jobs'); jobState.jobs = r.jobs || r; } catch (e) { return fail('Matched jobs', e); }
  renderJobs();
}
function renderJobs() {
  const js = jobState.jobs;
  const n = s => js.filter(j => s.includes(j.status)).length;
  $('#jstats').innerHTML = [[js.length,'Matched'],[n(['new','prepared']),'Ready to apply'],[n(DONE),'Submitted'],[n(NEED),'Need you']].map(([v,l]) => `<div class="stat"><b>${v}</b><span>${l}</span></div>`).join('');
  const boards = [...new Set(js.map(j => j.board || 'other'))];
  $('#bfil').innerHTML = ['all', ...boards].map(b => `<button class="chip ${jobState.board === b ? 'on' : ''}" data-b="${esc(b)}">${b === 'all' ? 'All boards' : esc(boardName(b))} <span>${b === 'all' ? js.length : js.filter(j => (j.board || 'other') === b).length}</span></button>`).join('');
  const sts = [['all','Any status'],['ready','Ready'],['need','Needs you'],['done','Submitted']];
  $('#sfil').innerHTML = sts.map(([k,l]) => `<button class="chip ${jobState.status === k ? 'on' : ''}" data-s="${k}">${l}</button>`).join('');
  $('#bfil').onclick = e => { const b = e.target.closest('[data-b]'); if (b) { jobState.board = b.dataset.b; renderJobs(); } };
  $('#sfil').onclick = e => { const b = e.target.closest('[data-s]'); if (b) { jobState.status = b.dataset.s; renderJobs(); } };
  
  const list = js.filter(j => (jobState.board === 'all' || (j.board || 'other') === jobState.board) && (jobState.status === 'all' || grp[jobState.status].includes(j.status)));
  if (!js.length) { $('#jlist').innerHTML = `<div class="empty"><h3>No jobs yet</h3><p>Add searches and companies in <a href="#setup">Search setup</a>, then press Find new jobs.</p></div>`; return; }
  if (!list.length) { $('#jlist').innerHTML = `<div class="empty"><h3>Nothing matches these filters</h3></div>`; return; }
  $('#jlist').innerHTML = list.map(j => {
    const ats = j.ats_score, sc = ats ?? j.score ?? 0, cls = sc >= 90 ? 'hi' : sc < 70 ? 'lo' : '';
    const done = DONE.includes(j.status) || ['queued','applying'].includes(j.status);
    return `<div class="job"><input type="checkbox" aria-label="Select ${esc(j.title)}" data-id="${esc(j.id)}" ${jobState.sel.has(j.id) ? 'checked' : ''} ${done ? 'disabled' : ''}>
      <div><a class="t" href="#job-${encodeURIComponent(j.id)}">${esc(j.title)}</a><div class="m"><span>${esc(j.company)}</span>${j.location ? `<span>${esc(j.location)}</span>` : ''}<span class="pill">${esc(boardName(j.board))}</span>${j.easy_apply ? '<span class="pill p-co">Easy apply</span>' : ''}${pill(j.status)}</div></div>
      <div class="meter"><span>${ats != null ? 'ATS score' : 'Match score'} <b>${Math.round(sc)}</b></span><div class="tr"><div class="fl ${cls}" style="width:${Math.max(0, Math.min(100, sc))}%"></div></div></div>
      <div class="row">${done ? '' : `<button class="btn" data-apply="${esc(j.id)}">Apply</button>`}</div></div>`;
  }).join('');
  $('#jlist').onchange = e => { const c = e.target.closest('input[data-id]'); if (!c) return; c.checked ? jobState.sel.add(c.dataset.id) : jobState.sel.delete(c.dataset.id); $('#applySel').disabled = !jobState.sel.size; $('#applySel').textContent = jobState.sel.size ? `Apply to ${jobState.sel.size} selected` : 'Apply to selected'; };
  $('#jlist').onclick = e => { const b = e.target.closest('[data-apply]'); if (b) applyJobs([b.dataset.apply], b); };
}
async function applyJobs(ids, btn) {
  busy(btn, true, 'Starting');
  try {
    const r = ids ? await api('/jobs/apply', {method:'POST', body:{job_ids: ids}}) : await api('/jobs/apply-all', {method:'POST'});
    toast(`${r.queued ?? (ids ? ids.length : 0)} applications started. Follow them in Activity.`);
    jobState.sel.clear(); location.hash = '#activity';
  } catch (e) { toast(e.message); busy(btn, false); }
}

/* ---------- Job detail ---------- */
async function viewJob(id) {
  main.innerHTML = `<div class="empty"><i class="spin"></i> Loading job</div>`;
  let j; try { j = await api('/jobs/' + encodeURIComponent(id)); } catch (e) { return fail('Job', e); }
  const a = j.ats;
  const brk = a && a.breakdown ? Object.entries(a.breakdown).map(([k, v]) => { const val = typeof v === 'object' ? (v.score ?? 0) : v; return `<div><span>${esc(k.replace(/_/g, ' '))}</span><div class="tr"><div class="fl" style="width:${Math.max(0, Math.min(100, val))}%"></div></div><b>${Math.round(val)}</b></div>`; }).join('') : '';
  const kws = (arr, cls) => (arr || []).map(k => `<span class="pill ${cls}">${esc(k)}</span>`).join('') || '<span class="pill">None</span>';
  main.innerHTML = `<div class="head"><div><p><a href="#jobs">Back to jobs</a></p><h1>${esc(j.title)}</h1><p>${esc(j.company)}${j.location ? ' · ' + esc(j.location) : ''} · ${esc(boardName(j.board))} ${pill(j.status)}</p></div>
    <div class="row"><a class="btn" href="${safeUrl(j.apply_url || j.url)}" target="_blank" rel="noopener">Open posting</a><button class="btn" id="tailor">${a ? 'Re-tailor resume' : 'Tailor resume'}</button>${['submitted','applied'].includes(j.status) ? '' : '<button class="btn pri" id="apply">Apply now</button>'}</div></div>
    <div class="grid2"><div>
      <div class="card"><h2>Tailored resume</h2>${j.resume_url ? `<iframe class="resume" title="Tailored resume" src="${esc(j.resume_url)}"></iframe><p class="row" style="margin-top:10px"><a href="${esc(j.resume_url)}" target="_blank" rel="noopener">Open in a new tab</a>${j.resume_pdf_url ? `<a href="${esc(j.resume_pdf_url)}" target="_blank" rel="noopener">PDF</a>` : ''}</p>` : '<div class="empty"><h3>No resume for this job yet</h3><p>Press Tailor resume to write one against this job description.</p></div>'}</div>
    </div><div>
      <div class="card"><h2>ATS check</h2>${a ? `<div class="row" style="align-items:baseline"><span class="big">${Math.round(a.score)}</span><span>/ 100</span>${a.target_met ? '<span class="pill p-ok">Target met</span>' : `<span class="pill p-warn">Below target</span>`}</div>
        ${a.reason && !a.target_met ? `<p style="color:var(--mute)">${esc(a.reason)}</p>` : ''}
        <div class="brk">${brk}</div>
        ${a.naturalness != null ? `<p style="margin-top:12px">Natural writing score <b>${Math.round(a.naturalness)}</b> / 100</p>` : ''}
        <h3 style="margin-top:14px">Keywords on your resume</h3><div class="kw">${kws(a.matched_keywords, 'p-ok')}</div>
        <h3>You have these, but they are not on the resume</h3><div class="kw">${kws(a.missing_but_in_profile, 'p-warn')}</div>
        <h3>Not in your profile</h3><div class="kw">${kws(a.missing_not_in_profile, 'p-bad')}</div>
        ${(a.fixes || []).length ? `<h3>Fixes</h3><ul>${a.fixes.map(f => `<li>${esc(f)}</li>`).join('')}</ul>` : ''}` : '<p style="color:var(--mute)">No ATS report yet. Tailor the resume to score it.</p>'}</div>
      <div class="card"><h2>Why it matched</h2><p><b>Match score ${Math.round(j.score ?? 0)}</b></p><ul>${(j.reasons || []).map(r => `<li>${esc(r)}</li>`).join('') || '<li>No reasons recorded</li>'}</ul></div>
      <div class="card"><h2>Job description</h2><div class="desc">${esc(j.description || 'No description available.')}</div></div>
    </div></div>`;
  $('#tailor').onclick = async e => { busy(e.currentTarget, true, 'Tailoring'); try { await api(`/jobs/${encodeURIComponent(id)}/tailor`, {method:'POST'}); toast('Resume tailored'); viewJob(id); } catch (x) { toast(x.message); busy(e.currentTarget, false); } };
  const ap = $('#apply'); if (ap) ap.onclick = e => applyJobs([id], e.currentTarget);
}

/* ---------- Activity ---------- */
let es;
const evClass = s => /submit|confirm|done|success/i.test(s) ? 'ok' : /fail|error|block/i.test(s) ? 'bad' : /wait|need|review|reconnect|pause/i.test(s) ? 'warn' : '';
const evRow = e => { const t = e.timestamp ? new Date(e.timestamp) : null; return `<div class="e ${evClass((e.status || '') + ' ' + (e.step || ''))}"><time>${t && !isNaN(t) ? t.toLocaleTimeString([], {hour:'2-digit', minute:'2-digit', second:'2-digit'}) : ''}</time><span class="s">${esc(e.step || e.status || '')}</span><div>${e.job_title ? `<b>${esc(e.job_title)}</b>${e.company ? ' · ' + esc(e.company) : ''} · ` : ''}${esc(e.message || '')}${e.screenshot_url ? ` <a href="${esc(e.screenshot_url)}" target="_blank" rel="noopener">screenshot</a>` : ''}</div></div>`; };
async function viewActivity() {
  main.innerHTML = `<div class="head"><div><h1>Activity</h1><p>Every step of every application, as it happens. A job is marked submitted only after the confirmation page is seen.</p></div><span class="pill" id="live">Connecting</span></div><div class="card"><div class="log" id="log"><div class="empty"><i class="spin"></i> Loading</div></div></div>`;
  try { const evs = await api('/activity?limit=200'); $('#log').innerHTML = evs.length ? evs.slice().reverse().map(evRow).join('') : '<div class="empty"><h3>Nothing has run yet</h3><p>Apply to a job from the Jobs page and its steps appear here.</p></div>'; } catch (e) { return fail('Activity', e); }
  if (es) es.close();
  es = new EventSource(API + '/activity/stream');
  es.onopen = () => { const l = $('#live'); if (l) { l.className = 'pill p-ok'; l.textContent = 'Live'; } };
  es.onerror = () => { const l = $('#live'); if (l) { l.className = 'pill p-warn'; l.textContent = 'Reconnecting'; } };
  es.onmessage = m => { const log = $('#log'); if (!log) return; let ev; try { ev = JSON.parse(m.data); } catch { return; } const em = log.querySelector('.empty'); if (em) em.remove(); log.insertAdjacentHTML('afterbegin', evRow(ev)); if (/needs_answers/.test(ev.status || '')) refreshChrome(); };
}

/* ---------- Questions ---------- */
async function viewQuestions() {
  main.innerHTML = `<div class="head"><div><h1>Questions waiting for you</h1><p>The agent stopped on these because your profile had no answer. Your answers are remembered and reused on every future form.</p></div></div><div class="card" id="qs"><div class="empty"><i class="spin"></i> Loading</div></div>`;
  let qs; try { qs = await api('/questions'); } catch (e) { return fail('Questions', e); }
  if (!qs.length) { $('#qs').innerHTML = '<div class="empty"><h3>No questions waiting</h3><p>When a form asks something new, it shows up here.</p></div>'; return; }
  $('#qs').innerHTML = `<form id="qf">${qs.map((q, i) => `<div class="q"><label for="q${i}">${esc(q.question)}</label><small>${esc(q.job_title || '')}${q.company ? ' · ' + esc(q.company) : ''}</small>${(q.options || []).length ? `<select id="q${i}" data-id="${esc(q.id)}"><option value="">Choose</option>${q.options.map(o => `<option>${esc(o)}</option>`).join('')}</select>` : `<input id="q${i}" data-id="${esc(q.id)}" autocomplete="off">`}</div>`).join('')}<div class="row" style="margin-top:14px"><button class="btn pri" type="submit">Save answers and retry these jobs</button></div></form>`;
  $('#qf').onsubmit = async e => { e.preventDefault(); const answers = [...e.target.querySelectorAll('[data-id]')].filter(x => x.value.trim()).map(x => ({id: x.dataset.id, answer: x.value.trim()})); if (!answers.length) return toast('Answer at least one question'); const b = e.submitter; busy(b, true, 'Saving'); try { const r = await api('/questions/answers', {method:'POST', body:{answers, retry:true}}); toast(`${answers.length} answers saved${r.retried ? `, ${r.retried} jobs retried` : ''}`); viewQuestions(); refreshChrome(); } catch (x) { toast(x.message); busy(b, false); } };
}

/* ---------- Connections ---------- */
async function viewBoards() {
  main.innerHTML = `<div class="head"><div><h1>Connections</h1><p>Log in to each job board once in the browser window that opens. AutoHireAI keeps the session on this computer and never sees your password.</p></div></div>
    <div class="note">LinkedIn, Naukri, Indeed and Foundit do not allow automated applying in their terms, and can restrict accounts that use it. AutoHireAI applies one job at a time with random pauses, a daily cap and a long back-off when a board pushes back. Review mode, where you click Submit yourself, is the safest setting.</div>
    <div class="boards" id="bl"><div class="empty"><i class="spin"></i> Loading</div></div>`;
  let bs; try { bs = await api('/boards'); } catch (e) { return fail('Connections', e); }
  $('#bl').innerHTML = bs.map(b => `<div class="bd"><div class="row"><h3>${esc(b.label || boardName(b.board))}</h3>${b.connected ? (b.valid === false ? '<span class="pill p-warn">Session expired</span>' : '<span class="pill p-ok">Connected</span>') : '<span class="pill">Not connected</span>'}</div>
    ${b.blocked_until ? `<p>Paused until ${esc(new Date(b.blocked_until).toLocaleTimeString())} after the board pushed back.</p>` : ''}
    ${b.daily_cap != null ? `<p>${esc(b.used_today ?? 0)} of ${esc(b.daily_cap)} applications used today</p>` : ''}
    <label>Applying<select data-mode="${esc(b.board)}"><option value="review" ${b.mode === 'review' ? 'selected' : ''}>I click Submit</option><option value="submit" ${b.mode === 'submit' ? 'selected' : ''}>Submit for me</option></select></label>
    <label>Daily cap<input type="number" min="1" max="200" value="${esc(b.daily_cap ?? '')}" data-cap="${esc(b.board)}"></label>
    <div class="row">${b.connected ? `<button class="btn" data-conn="${esc(b.board)}">Reconnect</button><button class="btn" data-disc="${esc(b.board)}">Disconnect</button>` : `<button class="btn pri" data-conn="${esc(b.board)}">Connect</button>`}</div></div>`).join('');
  $('#bl').onclick = async e => {
    const c = e.target.closest('[data-conn]'), d = e.target.closest('[data-disc]');
    if (c) { busy(c, true, 'Opening browser'); try { await api(`/boards/${c.dataset.conn}/connect`, {method:'POST'}); toast('Log in in the browser window that opened. This page updates when you are done.'); pollBoard(c.dataset.conn); } catch (x) { toast(x.message); busy(c, false); } }
    if (d) { busy(d, true, 'Disconnecting'); try { await api(`/boards/${d.dataset.disc}/disconnect`, {method:'POST'}); toast('Disconnected'); viewBoards(); } catch (x) { toast(x.message); busy(d, false); } }
  };
  $('#bl').onchange = async e => { const m = e.target.dataset.mode, cp = e.target.dataset.cap, board = m || cp; if (!board) return; try { await api(`/boards/${board}`, {method:'PUT', body: m ? {mode: e.target.value} : {daily_cap: +e.target.value}}); toast('Saved'); } catch (x) { toast(x.message); } };
}
function pollBoard(board) { let n = 0; const t = setInterval(async () => { n++; try { const bs = await api('/boards'); const b = bs.find(x => x.board === board); if ((b && b.connected && b.valid !== false) || n > 100) { clearInterval(t); if (location.hash === '#boards') viewBoards(); if (b && b.connected) toast(`${boardName(board)} connected`); } } catch { clearInterval(t); } }, 3000); }

/* ---------- Profile ---------- */
const PF = [['full_name','Full name'],['email','Email'],['phone','Phone'],['location','Location'],['headline','Headline'],['linkedin_url','LinkedIn URL'],['portfolio_url','Portfolio or GitHub URL']];
async function viewProfile() {
  main.innerHTML = `<div class="head"><div><h1>Profile</h1><p>The only source of facts for your resumes and form answers. Nothing outside it is ever added.</p></div></div><div id="pf"><div class="empty"><i class="spin"></i> Loading</div></div>`;
  let p; try { p = await api('/profile'); } catch (e) { return fail('Profile', e); }
  const pi = p.personal_info || {};
  $('#pf').innerHTML = sampleWarn(p.sample_problems) + `<div class="card" style="margin-bottom:16px"><h2>Start from your resume</h2><p style="margin:0 0 10px;color:var(--mute)">Upload your current resume (PDF, DOCX or TXT). A draft profile appears below for you to check and save. Nothing is saved until you press Save YAML.</p><div class="row"><input type="file" id="impfile" accept=".pdf,.docx,.txt,.md" style="max-width:340px"><button class="btn pri" type="button" id="impbtn">Import from my resume</button></div><div id="impmsg"></div></div>
    <form id="pform"><fieldset><legend>Contact and headline</legend><div class="form">${PF.map(([k, l]) => `<label>${l}<input id="pf_${k}" name="${k}" value="${esc(pi[k] || '')}"></label>`).join('')}<label class="full">Summary<textarea id="pf_summary" name="summary">${esc(pi.summary || '')}</textarea></label></div></fieldset>
    <fieldset><legend>Skills</legend><label>One per line, as you would want them on a resume<textarea id="pf_skills" name="skills">${esc((p.skills || []).map(s => s.name || s).join('\n'))}</textarea></label></fieldset>
    <fieldset><legend>Your own resume file</legend><p style="margin-top:0;color:var(--mute)">Optional. If set, this PDF is uploaded instead of the tailored resume.</p><div class="row"><input type="file" id="rfile" accept=".pdf,.doc,.docx" style="max-width:340px"><span>${p.resume_file ? 'Current: <code>' + esc(p.resume_file) + '</code> <button class="btn" type="button" id="clearres">Use tailored resumes instead</button>' : 'Using tailored resumes'}</span></div></fieldset>
    <div class="row"><button class="btn pri" type="submit">Save profile</button></div></form>
    <details style="margin-top:20px"><summary class="btn">Edit everything as YAML (experience, projects, education)</summary><div class="card" style="margin-top:10px"><textarea id="yaml" style="min-height:420px;font:13px/1.5 'JetBrains Mono',monospace">${esc(p.yaml || '')}</textarea><div class="row" style="margin-top:10px"><button class="btn pri" id="saveyaml">Save YAML</button></div></div></details>`;
  $('#pform').onsubmit = async e => { e.preventDefault(); const b = e.submitter; busy(b, true, 'Saving'); const fd = new FormData(e.target); const personal = {}; PF.forEach(([k]) => personal[k] = fd.get(k)); personal.summary = fd.get('summary');
    try { await api('/profile', {method:'PATCH', body:{personal_info: personal, skills: String(fd.get('skills')).split('\n').map(s => s.trim()).filter(Boolean)}}); const f = $('#rfile').files[0]; if (f) { const r = await fetch(API + '/profile/resume', {method:'POST', body: f, headers: {'Content-Type': 'application/octet-stream', 'X-Filename': f.name}}); if (!r.ok) { let d = {}; try { d = await r.json(); } catch {} throw new Error(d.detail || 'Upload failed'); } } toast('Profile saved'); viewProfile(); } catch (x) { toast(x.message); busy(b, false); } };
  const cr = $('#clearres'); if (cr) cr.onclick = async () => { try { await api('/profile/resume', {method:'DELETE'}); toast('Tailored resumes will be uploaded'); viewProfile(); } catch (x) { toast(x.message); } };
  $('#impbtn').onclick = async e => { const f = $('#impfile').files[0]; if (!f) return toast('Choose your resume file first'); const b = e.currentTarget; busy(b, true, 'Reading resume');
    try { const r = await fetch(API + '/profile/import', {method:'POST', body: f, headers: {'Content-Type':'application/octet-stream', 'X-Filename': f.name}}); const d = await r.json(); if (!r.ok) throw new Error(d.detail || 'Import failed');
      $('#yaml').value = d.yaml; const det = $('#yaml').closest('details'); det.open = true; det.scrollIntoView({behavior:'smooth'});
      $('#impmsg').innerHTML = `<p style="margin:10px 0 0">${d.used_llm ? 'Draft ready: experience, projects, education and skills were read from your resume.' : 'Draft ready with contact details and skills.'} Check it below, then press <b>Save YAML</b>.</p>${(d.warnings || []).map(w => `<p class="note" style="margin:8px 0 0">${esc(w)}</p>`).join('')}`;
    } catch (x) { toast(x.message); } busy(b, false); };
  $('#saveyaml').onclick = async e => { busy(e.currentTarget, true, 'Saving'); try { await api('/profile', {method:'PUT', body:{yaml: $('#yaml').value}}); toast('Profile saved'); viewProfile(); } catch (x) { toast(x.message); busy(e.currentTarget, false); } };
}

/* ---------- Search setup ---------- */
const SEARCH_BOARDS = ['linkedin','naukri','foundit','unstop','jsearch','adzuna'];
const COMPANY_PROV = ['greenhouse','lever','ashby','workable','workday','smartrecruiters'];
async function viewSetup() {
  main.innerHTML = `<div class="head"><div><h1>Search setup</h1><p>Where to look, what to look for, and how much to apply per run.</p></div></div><div id="st"><div class="empty"><i class="spin"></i> Loading</div></div>`;
  let s; try { s = await api('/settings'); } catch (e) { return fail('Search setup', e); }
  const srow = (x = {}) => `<div class="form srow" style="grid-template-columns:minmax(0,1fr) minmax(0,2fr) minmax(0,2fr) 90px auto;align-items:end;margin-bottom:8px"><label>Board<select name="board">${SEARCH_BOARDS.map(b => `<option value="${b}" ${x.board === b ? 'selected' : ''}>${esc(b === 'jsearch' ? 'Indeed, Glassdoor and more (JSearch)' : boardName(b))}</option>`).join('')}</select></label><label>Keywords<input name="keywords" value="${esc((x.keywords || []).join(', '))}" placeholder="python developer, backend engineer"></label><label>Locations<input name="locations" value="${esc((x.locations || []).join(', '))}" placeholder="Bengaluru, Remote"></label><label>Limit<input name="limit" type="number" min="1" max="200" value="${esc(x.limit ?? 50)}"></label><button class="btn" type="button" data-rm>Remove</button></div>`;
  const crow = (x = {}) => `<div class="form crow" style="grid-template-columns:minmax(0,1fr) minmax(0,2fr) minmax(0,1.4fr) auto;align-items:end;margin-bottom:8px"><label>System<select name="provider">${COMPANY_PROV.map(b => `<option value="${b}" ${x.provider === b ? 'selected' : ''}>${esc(boardName(b))}</option>`).join('')}</select></label><label>Board token or career-site URL<input name="board_token" value="${esc(x.board_token || x.url || '')}"></label><label>Company name<input name="company_name" value="${esc(x.company_name || '')}"></label><button class="btn" type="button" data-rm>Remove</button></div>`;
  $('#st').innerHTML = `<form id="sform">
    <fieldset><legend>What you want</legend><div class="form"><label>Target roles, comma separated<input name="target_roles" value="${esc((s.target_roles || []).join(', '))}"></label><label>Skip titles containing<input name="exclude_title_keywords" value="${esc((s.exclude_title_keywords || []).join(', '))}"></label>
      <label>Run mode<select name="mode"><option value="dry_run" ${s.mode === 'dry_run' ? 'selected' : ''}>Dry run: write resumes, send nothing</option><option value="review" ${s.mode === 'review' ? 'selected' : ''}>Review: fill forms, I click Submit</option><option value="submit" ${s.mode === 'submit' ? 'selected' : ''}>Submit: apply for me</option></select></label>
      <label>Applications per run<input name="max_applications_per_run" type="number" min="1" max="200" value="${esc(s.max_applications_per_run ?? 5)}"></label>
      <label>ATS target score<input name="ats_target" type="number" min="50" max="100" value="${esc(s.ats?.target_score ?? 90)}"></label>
      <label>Search every (minutes)<input name="polling_interval_minutes" type="number" min="5" value="${esc(s.polling_interval_minutes ?? 60)}"></label><label>Work type<select name="work_type">${[["any","Any: office, hybrid or remote"],["remote","Remote only"],["hybrid","Hybrid only"],["onsite","Office only"]].map(([v,l]) => `<option value="${v}" ${(s.work_type || "any") === v ? "selected" : ""}>${l}</option>`).join("")}</select><small style="color:var(--mute)">Most job posts don't say, so anything except Any finds far fewer jobs.</small></label></div></fieldset>
    <fieldset><legend>Job board searches</legend><div id="srows">${(s.searches || []).map(srow).join('')}</div><button class="btn" type="button" id="adds">Add a search</button><p style="color:var(--mute);font-size:13px">Indeed and Glassdoor come through JSearch and need <code>JSEARCH_API_KEY</code> in <code>.env</code>. Adzuna needs <code>ADZUNA_APP_ID</code> and <code>ADZUNA_APP_KEY</code>.</p></fieldset>
    <fieldset><legend>Company career sites</legend><div id="crows">${(s.companies || []).map(crow).join('')}</div><button class="btn" type="button" id="addc">Add a company</button><p class="note" style="margin:10px 0 0">Paste the link of the company's job list. It must be on Greenhouse (boards.greenhouse.io/<i>company</i>), Lever (jobs.lever.co/<i>company</i>), Ashby, Workable, SmartRecruiters or Workday (<i>company</i>.wd5.myworkdayjobs.com/<i>site</i>). A company's own website, such as careers.tcs.com, can't be read. Find those jobs through a LinkedIn, Naukri or JSearch search.</p></fieldset>
    <div class="row"><button class="btn pri" type="submit">Save setup</button><button class="btn" type="button" id="checksrc">Check sources</button><button class="btn" type="button" id="sched">${s.scheduled ? 'Stop automatic search' : 'Start automatic search'}</button></div></form><div id="srcres"></div>`;
  $('#checksrc').onclick = async e => { const b = e.currentTarget; busy(b, true, 'Checking every source'); $('#srcres').innerHTML = '<div class="card" style="margin-top:16px"><i class="spin"></i> Running one small search on each saved source. This can take a minute.</div>';
    try { const rows = await api('/sources/check', {method:'POST'}); renderSources(rows); } catch (x) { $('#srcres').innerHTML = ''; toast(x.message); } busy(b, false); };
  $('#adds').onclick = () => $('#srows').insertAdjacentHTML('beforeend', srow());
  $('#addc').onclick = () => $('#crows').insertAdjacentHTML('beforeend', crow());
  $('#sform').onclick = e => { const r = e.target.closest('[data-rm]'); if (r) r.parentElement.remove(); };
  const list = v => String(v || '').split(',').map(x => x.trim()).filter(Boolean);
  $('#sform').onsubmit = async e => { e.preventDefault(); const b = e.submitter; const f = new FormData(e.target);
    const body = {mode: f.get('mode'), target_roles: list(f.get('target_roles')), exclude_title_keywords: list(f.get('exclude_title_keywords')), max_applications_per_run: +f.get('max_applications_per_run'), polling_interval_minutes: +f.get('polling_interval_minutes'), work_type: f.get('work_type'), ats: {target_score: +f.get('ats_target')},
      searches: [...document.querySelectorAll('.srow')].map(r => ({board: r.querySelector('[name=board]').value, keywords: list(r.querySelector('[name=keywords]').value), locations: list(r.querySelector('[name=locations]').value), limit: +r.querySelector('[name=limit]').value || 50})).filter(x => x.keywords.length),
      companies: [...document.querySelectorAll('.crow')].map(r => { const pv = r.querySelector('[name=provider]').value, tok = r.querySelector('[name=board_token]').value.trim(), nm = r.querySelector('[name=company_name]').value.trim() || null; return tok ? (pv === 'workday' ? {provider: pv, url: tok, company_name: nm} : {provider: pv, board_token: tok, company_name: nm}) : null; }).filter(Boolean)};
    busy(b, true, 'Saving'); try { await api('/settings', {method:'PUT', body}); toast('Setup saved'); refreshChrome(); } catch (x) { toast(x.message); } busy(b, false); };
  $('#sched').onclick = async e => { busy(e.currentTarget, true); try { await api(s.scheduled ? '/autopilot/stop' : '/autopilot/start', {method:'POST'}); toast(s.scheduled ? 'Automatic search stopped' : 'Automatic search started'); viewSetup(); refreshChrome(); } catch (x) { toast(x.message); busy(e.currentTarget, false); } };
}

function renderSources(rows) {
  const K = {ok:['Working','p-ok'], empty:['No jobs found','p-warn'], blocked:['Blocked','p-bad'], missing_key:['API key missing','p-warn'], wrong_setup:['Fix this entry','p-bad'], rate_limited:['Busy, try later','p-warn'], not_found:['Not found','p-bad'], http_error:['Site error','p-bad'], network:['Unreachable','p-bad'], timeout:['Too slow','p-warn'], error:['Failed','p-bad']};
  if (!rows.length) { $('#srcres').innerHTML = '<div class="card" style="margin-top:16px">No sources saved yet. Add a search or a company, press Save setup, then check again.</div>'; return; }
  const report = rows.map(r => `${r.label}: ${(K[r.kind] || [r.kind])[0]} (${r.jobs} jobs, ${r.seconds}s) ${r.message}`).join('\n');
  $('#srcres').innerHTML = `<div class="card" style="margin-top:16px"><div class="row" style="justify-content:space-between"><h2>Source check</h2><button class="btn" type="button" id="copyrep">Copy report</button></div>
    ${rows.map(r => { const [t, c] = K[r.kind] || [r.kind, '']; return `<div class="q"><div class="row" style="justify-content:space-between"><b>${esc(r.label)}</b><span class="pill ${c}">${esc(t)}</span></div><small>${esc(r.message)} · ${esc(r.seconds)}s</small>${(r.sample || []).length ? `<ul style="margin:4px 0 0">${r.sample.map(j => `<li><a href="${safeUrl(j.url)}" target="_blank" rel="noopener">${esc(j.title)}</a> · ${esc(j.company)}${j.location ? ' · ' + esc(j.location) : ''}${j.has_description ? '' : ' <span class="pill">no description</span>'}</li>`).join('')}</ul>` : ''}</div>`; }).join('')}
    <p style="color:var(--mute);font-size:13px">If a source fails, press Copy report and send it to whoever maintains your setup.</p></div>`;
  $('#copyrep').onclick = async () => { try { await navigator.clipboard.writeText(report); toast('Report copied'); } catch { toast('Copy failed; select the text instead'); } };
}

/* ---------- router ---------- */
const views = {jobs: viewJobs, activity: viewActivity, questions: viewQuestions, boards: viewBoards, profile: viewProfile, setup: viewSetup};
function route() {
  const h = location.hash.slice(1) || 'jobs';
  if (es && h !== 'activity') { es.close(); es = null; }
  const isJob = h.startsWith('job-');
  document.querySelectorAll('#nav a').forEach(a => a.classList.toggle('on', a.dataset.v === (isJob ? 'jobs' : h)));
  if (isJob) viewJob(decodeURIComponent(h.slice(4))); else (views[h] || viewJobs)();
  main.focus({preventScroll: true});
}
addEventListener('hashchange', route);
route(); refreshChrome(); setInterval(refreshChrome, 30000);
}
