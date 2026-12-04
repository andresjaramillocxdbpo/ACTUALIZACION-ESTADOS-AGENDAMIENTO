// Utilidades compartidas
window.esc = s => String(s ?? '').replace(/[&<>"']/g, c =>
  ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));

const CSRF = document.querySelector('meta[name="csrf-token"]')?.content || '';

// fetch que devuelve JSON (o {ok:false,error}) sin lanzar; agrega el token CSRF
window.api = async (url, {method = 'GET', json, body} = {}) => {
  const opts = {method, headers: {'X-CSRF-Token': CSRF, 'X-Requested-With': 'fetch'}};
  if (json !== undefined) {
    opts.headers['Content-Type'] = 'application/json';
    opts.body = JSON.stringify(json);
  } else if (body) {
    opts.body = body;
  }
  try {
    const res = await fetch(url, opts);
    if (res.status === 401) { location.href = '/login?next=' + encodeURIComponent(location.pathname); }
    const data = await res.json().catch(() => ({ok: false, error: `HTTP ${res.status}`}));
    if (!res.ok && data.ok === undefined) data.ok = false;
    return data;
  } catch (e) {
    return {ok: false, error: 'No se pudo contactar al servidor.'};
  }
};

window.spinner = msg => `<span class="spinner-border spinner-border-sm"></span> <span class="small text-muted">${esc(msg)}</span>`;

// Formularios: data-confirm pide confirmación; los POST llevan el token CSRF
document.addEventListener('submit', e => {
  const form = e.target;
  const msg = form.dataset.confirm;
  if (msg && !confirm(msg)) { e.preventDefault(); return; }
  if (CSRF && (form.method || '').toLowerCase() === 'post' && !form.elements._csrf) {
    const inp = document.createElement('input');
    inp.type = 'hidden'; inp.name = '_csrf'; inp.value = CSRF;
    form.appendChild(inp);
  }
});

// Tablas sin contenedor con scroll: se envuelven para que en pantallas angostas se desplacen
// de lado en vez de desbordar la página
const envolverTablas = raiz => {
  raiz.querySelectorAll('table').forEach(t => {
    if (t.closest('.table-responsive, .tabla-scroll')) return;
    const div = document.createElement('div');
    div.className = 'tabla-scroll';
    t.parentNode.insertBefore(div, t);
    div.appendChild(t);
  });
};
document.addEventListener('DOMContentLoaded', () => envolverTablas(document));

// Rellena un modal de edición desde data-* del botón que lo abre
document.addEventListener('show.bs.modal', e => {
  const btn = e.relatedTarget;
  if (!btn || !btn.dataset.fill) return;
  const datos = JSON.parse(btn.dataset.fill);
  const form = e.target.querySelector('form');
  form.reset();
  for (const [k, v] of Object.entries(datos)) {
    const el = form.elements[k];
    if (!el) continue;
    if (el.type === 'checkbox') el.checked = !!v;
    else el.value = v ?? '';
  }
  form.dispatchEvent(new Event('filled'));
});
