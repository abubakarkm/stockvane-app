// Small helpers for Stockvane pages. No framework needed.
(function () {
  // Confirm before destructive actions (forms with data-confirm).
  document.querySelectorAll('form[data-confirm]').forEach(f => {
    f.addEventListener('submit', e => { if (!confirm(f.dataset.confirm)) e.preventDefault(); });
  });

  // Stock count: live differences and scan mode.
  const form = document.getElementById('count-form');
  if (form) {
    const inputs = [...form.querySelectorAll('input.count')];
    const summary = document.getElementById('count-summary');
    const refresh = input => {
      const cell = input.closest('tr').querySelector('.diff');
      if (input.value === '') { cell.textContent = ''; cell.className = 'r diff'; }
      else {
        const d = parseInt(input.value, 10) - parseInt(input.dataset.system, 10);
        cell.textContent = d === 0 ? '✓' : (d > 0 ? '+' + d : d);
        cell.className = 'r diff ' + (d < 0 ? 'neg' : d > 0 ? 'pos' : 'muted');
      }
      const n = inputs.filter(i => i.value !== '').length;
      summary.textContent = n + (n === 1 ? ' product counted' : ' products counted');
    };
    inputs.forEach(i => i.addEventListener('input', () => refresh(i)));
    // Don't let Enter in a count box submit the whole form by accident.
    form.addEventListener('keydown', e => {
      if (e.key === 'Enter' && e.target.classList.contains('count')) {
        e.preventDefault();
        const next = inputs[inputs.indexOf(e.target) + 1];
        if (next) next.focus();
      }
    });
    const scan = document.getElementById('count-scan');
    const msg = document.getElementById('scan-msg');
    if (scan) scan.addEventListener('keydown', e => {
      if (e.key !== 'Enter') return;
      e.preventDefault();
      const code = scan.value.trim();
      scan.value = '';
      if (!code) return;
      const row = form.querySelector(`tr[data-barcode="${CSS.escape(code)}"]`) ||
                  form.querySelector(`tr[data-sku="${CSS.escape(code)}"]`);
      if (!row) { msg.textContent = `No product with code ${code} on this list.`; msg.className = 'neg small'; return; }
      const input = row.querySelector('input.count');
      input.value = (parseInt(input.value || '0', 10) + 1).toString();
      refresh(input);
      row.classList.add('scanned');
      row.scrollIntoView({ block: 'center', behavior: 'smooth' });
      msg.textContent = `${row.cells[0].textContent.trim()}: ${input.value}`;
      msg.className = 'pos small';
    });
  }

  // Installable app: register the service worker and show an Install button when the browser allows it.
  if ('serviceWorker' in navigator) {
    window.addEventListener('load', () => navigator.serviceWorker.register('/sw.js').catch(() => {}));
  }
  let deferred = null;
  const btn = document.getElementById('install-btn');
  window.addEventListener('beforeinstallprompt', e => {
    e.preventDefault();
    deferred = e;
    if (btn) btn.hidden = false;
  });
  if (btn) btn.addEventListener('click', async () => {
    if (!deferred) return;
    deferred.prompt();
    await deferred.userChoice;
    deferred = null;
    btn.hidden = true;
  });
})();

// Goods in: add an extra product on the "Type quantities" form.
(function () {
  const add = document.getElementById('extra-add');
  if (!add) return;
  add.addEventListener('click', () => {
    const pick = document.getElementById('extra-pick'), qty = document.getElementById('extra-qty');
    const id = pick.value, n = parseInt(qty.value || '0', 10);
    if (!id || n <= 0) return;
    const existing = document.querySelector(`input[name="recv_${id}"]`);
    if (existing) { existing.value = (parseInt(existing.value || '0', 10) + n).toString(); }
    else {
      const div = document.createElement('div');
      div.innerHTML = `+ ${n} × ${pick.options[pick.selectedIndex].text} <input type="hidden" name="recv_${id}" value="${n}">`;
      document.getElementById('extra-list').appendChild(div);
    }
    pick.value = ''; qty.value = '';
  });
})();

// Goods in: scan items. Each scan adds 1; unknown codes are kept to match on the next page.
(function () {
  const box = document.getElementById('gi-scan');
  if (!box) return;
  const cat = JSON.parse(document.getElementById('gi-catalogue').textContent || '{}');
  const counts = {}, unknown = {};
  const tbody = document.querySelector('#gi-table tbody'), hidden = document.getElementById('gi-hidden');
  const msg = document.getElementById('gi-msg');
  const draw = () => {
    tbody.innerHTML = ''; hidden.innerHTML = '';
    Object.entries(counts).forEach(([id, c]) => {
      const tr = document.createElement('tr');
      tr.innerHTML = `<td>${c.name}</td><td class="r b">${c.n}</td><td class="r"><button type="button" class="btn ghost" data-id="${id}">−1</button></td>`;
      tbody.appendChild(tr);
      hidden.insertAdjacentHTML('beforeend', `<input type="hidden" name="recv_${id}" value="${c.n}">`);
    });
    Object.entries(unknown).forEach(([code, n]) => {
      const tr = document.createElement('tr');
      tr.innerHTML = `<td class="neg">Unknown code ${code}</td><td class="r b">${n}</td><td></td>`;
      tbody.appendChild(tr);
      hidden.insertAdjacentHTML('beforeend', `<input type="hidden" name="unk_code" value="${code}"><input type="hidden" name="unk_qty" value="${n}">`);
    });
  };
  tbody.addEventListener('click', e => {
    const id = e.target.dataset && e.target.dataset.id;
    if (!id) return;
    counts[id].n -= 1;
    if (counts[id].n <= 0) delete counts[id];
    draw(); box.focus();
  });
  box.addEventListener('keydown', e => {
    if (e.key !== 'Enter') return;
    e.preventDefault();
    const code = box.value.trim(); box.value = '';
    if (!code) return;
    const hit = cat[code];
    if (hit) {
      counts[hit.id] = counts[hit.id] || { name: hit.name, n: 0 };
      counts[hit.id].n += 1;
      msg.textContent = `${hit.name}: ${counts[hit.id].n}`; msg.className = 'small pos';
    } else {
      unknown[code] = (unknown[code] || 0) + 1;
      msg.textContent = `Unknown code ${code}. You can match it on the next page.`; msg.className = 'small neg';
    }
    draw();
  });
})();

// Instant feedback: show a loading bar and highlight the menu item as soon as something is clicked.
(function () {
  const bar = document.getElementById('loadbar');
  function start() { if (bar) { bar.classList.add('go'); } document.body.classList.add('loading'); }
  function stop() { if (bar) { bar.classList.remove('go'); } document.body.classList.remove('loading'); }
  document.addEventListener('click', e => {
    const a = e.target.closest('a[href]');
    if (!a || e.defaultPrevented || e.ctrlKey || e.metaKey || e.shiftKey || a.target || a.hasAttribute('download')) return;
    const url = new URL(a.href, location.href);
    if (url.origin !== location.origin || url.pathname.endsWith('.csv') || url.hash && url.pathname === location.pathname) return;
    document.querySelectorAll('.sidebar nav a.on').forEach(x => x.classList.remove('on'));
    if (a.closest('.sidebar nav')) a.classList.add('on');
    start();
  });
  document.addEventListener('submit', e => { if (!e.defaultPrevented && !(e.target.action || '').includes('.csv')) start(); });
  window.addEventListener('pageshow', stop);
})();
