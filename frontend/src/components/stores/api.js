import { API_BASE_URL } from '../../lib/api';

// Small fetch helpers for the stores and planner screens (v8.2).
export async function sget(path) {
  const r = await fetch(`${API_BASE_URL}${path}`);
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(d.detail || 'Something went wrong');
  return d;
}

export async function ssend(path, body, method = 'POST') {
  const r = await fetch(`${API_BASE_URL}${path}`, {
    method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  });
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(d.detail || 'Something went wrong');
  return d;
}

export const labelUrl = (id) => `${API_BASE_URL}/api/stores/label/${encodeURIComponent(id)}.png`;

const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

// Opens a print window of shelf labels: QR (PART:<id>), name, part no. and bin. 3 across on A4.
export function printPartLabels(parts) {
  const w = window.open('', '_blank');
  if (!w) return false;
  const cells = parts.map((p) => `
    <div class="label">
      <img src="${esc(labelUrl(p.id))}" alt="">
      <div class="name">${esc(p.name)}</div>
      <div class="meta">${p.part_no ? `${esc(p.part_no)} · ` : ''}Bin ${esc(p.bin)}</div>
      <div class="hint">Scan to take one</div>
    </div>`).join('');
  w.document.write(`<!doctype html><html><head><title>Stores labels</title><style>
    @page { size: A4; margin: 10mm; }
    body { font-family: Arial, sans-serif; margin: 0; }
    .grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; }
    .label { border: 1px dashed #bbb; padding: 8px; text-align: center; page-break-inside: avoid; }
    .label img { width: 120px; height: 120px; }
    .name { font-weight: bold; font-size: 13px; margin-top: 4px; }
    .meta { font-size: 11px; color: #333; }
    .hint { font-size: 9px; color: #666; margin-top: 2px; }
  </style></head><body><div class="grid">${cells}</div>
  <script>window.onload = function(){ setTimeout(function(){ window.print(); }, 400); };</script>
  </body></html>`);
  w.document.close();
  return true;
}
