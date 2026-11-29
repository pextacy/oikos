// Oikos UI behaviour. Served from /static so the page can run with a strict CSP (no inline script).
(function () {
  'use strict';
  const csrf = (document.querySelector('meta[name="csrf-token"]') || {}).content || '';

  // Confirm dialogs (replaces inline onsubmit=...)
  document.querySelectorAll('form[data-confirm]').forEach((f) => {
    f.addEventListener('submit', (e) => { if (!window.confirm(f.dataset.confirm)) e.preventDefault(); });
  });

  // Dismissible flash messages
  document.querySelectorAll('.flash .x').forEach((b) => b.addEventListener('click', () => b.parentElement.remove()));

  // Ask box: fetch the answer fragment; falls back to a normal form post without JS.
  const form = document.getElementById('askform');
  if (form) {
    const out = document.getElementById('answer');
    const q = document.getElementById('q');
    const btn = form.querySelector('button');
    let busy = false;
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      if (busy || !q.value.trim()) return;
      busy = true; btn.setAttribute('aria-busy', 'true'); btn.disabled = true;
      out.innerHTML = '';
      const wait = document.createElement('div');
      wait.className = 'answer muted';
      wait.textContent = form.dataset.waiting || 'Looking through your documents…';
      out.appendChild(wait);
      try {
        const r = await fetch(form.getAttribute('action') || '/ask', {
          method: 'POST', body: new FormData(form), credentials: 'same-origin',
          headers: { 'X-Requested-With': 'fetch', 'X-CSRF-Token': csrf },
        });
        if (r.status === 401 || r.redirected && r.url.includes('/login')) { window.location = '/login'; return; }
        // Server output is rendered by Jinja with autoescape, so it is safe to insert.
        out.innerHTML = r.ok ? await r.text()
          : '<div class="answer bad">Sorry, that didn\'t work (' + r.status + '). Reload the page and try again.</div>';
        // Keep the agent's conversation going: carry the session id the answer came back with.
        const sid = out.querySelector('input[name="session"]');
        const mine = form.querySelector('input[name="session"]');
        if (sid && mine) mine.value = sid.value;
      } catch (err) {
        out.innerHTML = '<div class="answer bad">Couldn\'t reach Oikos. Check your connection and try again.</div>';
      } finally {
        busy = false; btn.removeAttribute('aria-busy'); btn.disabled = false;
      }
    });
    document.querySelectorAll('.ex').forEach((a) => a.addEventListener('click', (e) => {
      e.preventDefault(); q.value = a.textContent; form.requestSubmit();
    }));
  }

  // Drop zone: drag & drop, click, or keyboard (the file input stays focusable).
  const drop = document.getElementById('drop');
  const up = document.getElementById('up');
  if (drop && up) {
    const input = up.querySelector('input[type=file]');
    const maxBytes = Number(up.dataset.maxBytes || 0);
    const status = document.getElementById('drop-status');
    const send = (files) => {
      if (!files || !files.length) return;
      let total = 0; for (const f of files) total += f.size;
      if (maxBytes && total > maxBytes) {
        status.textContent = 'Too large: at most ' + Math.round(maxBytes / 1048576) + ' MB per upload.';
        return;
      }
      status.textContent = 'Uploading ' + files.length + ' file' + (files.length > 1 ? 's' : '') + '…';
      up.submit();
    };
    ['dragover', 'dragenter'].forEach((t) => drop.addEventListener(t, (e) => { e.preventDefault(); drop.classList.add('hover'); }));
    ['dragleave', 'drop'].forEach((t) => drop.addEventListener(t, (e) => { e.preventDefault(); drop.classList.remove('hover'); }));
    drop.addEventListener('drop', (e) => { input.files = e.dataTransfer.files; send(input.files); });
    input.addEventListener('change', () => send(input.files));
  }

  // Background jobs (inbox check, watchers, digest): poll status, reload when done.
  const jobs = document.getElementById('jobs');
  if (jobs && jobs.dataset.running === '1') {
    const tick = async () => {
      try {
        const r = await fetch('/api/jobs', { headers: { Accept: 'application/json' }, credentials: 'same-origin' });
        if (r.ok && !(await r.json()).running) { window.location.reload(); return; }
      } catch (e) { /* try again */ }
      setTimeout(tick, 1500);
    };
    setTimeout(tick, 1200);
  }
})();
