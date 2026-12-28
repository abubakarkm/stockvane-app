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
