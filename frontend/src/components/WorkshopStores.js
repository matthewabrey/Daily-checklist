import { useCallback, useEffect, useMemo, useState } from 'react';
import { toast } from 'sonner';
import QRScanner from './QRScanner';
import TakePart from './stores/TakePart';
import { sget, ssend, labelUrl, printPartLabels } from './stores/api';
import { resolveScan } from '../lib/qr';

// v8.2: the Stores tab. Scan a shelf label to take a part; add new parts and print their
// QR labels; book deliveries in; count a shelf; stock list with "weeks left" worked out
// from the last 90 days of use.
const STATUS = {
  reorder: ['Reorder', 'bg-red-100 text-red-800'],
  low: ['Running low', 'bg-amber-100 text-amber-900'],
  ok: ['OK', 'bg-[#E8F2D5] text-[#2F4A0D]'],
};

export default function WorkshopStores({ me, openPart, clearOpenPart }) {
  const [data, setData] = useState(null);
  const [taking, setTaking] = useState(openPart || null);
  const [scanning, setScanning] = useState(false);
  const [adding, setAdding] = useState(false);
  const [justAdded, setJustAdded] = useState(null);
  const [q, setQ] = useState('');
  const [selected, setSelected] = useState(new Set());
  const [rowAction, setRowAction] = useState(null); // {id, kind: 'receive'|'count'}

  const load = useCallback(() => sget('/api/stores/parts').then(setData).catch((e) => toast.error(e.message)), []);
  useEffect(() => { load(); }, [load]);
  useEffect(() => { if (openPart) setTaking(openPart); }, [openPart]);

  const parts = useMemo(() => {
    const ql = q.trim().toLowerCase();
    return (data?.parts || []).filter((p) => !ql || `${p.name} ${p.part_no} ${p.bin}`.toLowerCase().includes(ql));
  }, [data, q]);

  const onScan = async (code) => {
    setScanning(false);
    try {
      const r = await resolveScan(code);
      if (r.kind !== 'part') { toast.error("That's a machine label, not a part label."); return; }
      setTaking(r.part_id);
    } catch (e) { toast.error(e.message); }
  };

  if (taking) {
    return (
      <TakePart partId={taking} me={me}
        onDone={() => { setTaking(null); clearOpenPart && clearOpenPart(); load(); }}
        onCancel={() => { setTaking(null); clearOpenPart && clearOpenPart(); }} />
    );
  }
  if (!data) return <p className="text-sm text-gray-500">Loading stores…</p>;

  const toggle = (id) => setSelected((s) => { const n = new Set(s); if (n.has(id)) n.delete(id); else n.add(id); return n; });
  const printSel = () => {
    const list = (data.parts || []).filter((p) => selected.has(p.id));
    if (!list.length) { toast.error('Tick the parts you want labels for.'); return; }
    if (!printPartLabels(list)) toast.error('Pop-up blocked. Allow pop-ups to print labels.');
  };

  return (
    <div className="space-y-4" data-testid="workshop-stores">
      <div className="grid sm:grid-cols-3 gap-3">
        <button type="button" onClick={() => setScanning(true)} className="bg-[#1F1F1D] text-white rounded-xl p-4 text-left min-h-[88px]">
          <span className="block text-[11px] font-extrabold uppercase tracking-[3px] text-[#A5CE8C]">At the shelf</span>
          <span className="block font-serif text-xl">Scan a part label</span>
          <span className="block text-xs text-gray-300">How many, which machine, booked to you</span>
        </button>
        <button type="button" onClick={() => { setAdding((a) => !a); setJustAdded(null); }} className="bg-white rounded-xl shadow-sm p-4 text-left min-h-[88px]">
          <span className="block text-[11px] font-extrabold uppercase tracking-[3px] text-[#4E7A17]">New part arrives</span>
          <span className="block font-serif text-xl text-gray-900">Add a part and print its label</span>
        </button>
        <div className="bg-white rounded-xl shadow-sm p-4">
          <p className="text-[11px] font-extrabold uppercase tracking-[3px] text-[#4E7A17]">Stock</p>
          <p className="text-sm text-gray-800"><span className="font-serif text-2xl">{data.parts.length}</span> parts ·{' '}
            <span className="text-red-800 font-semibold">{data.counts.reorder} to reorder</span> ·{' '}
            <span className="text-amber-900 font-semibold">{data.counts.low} running low</span></p>
        </div>
      </div>

      {adding && <AddPart me={me} onAdded={(p) => { setJustAdded(p); setAdding(false); load(); }} onCancel={() => setAdding(false)} />}
      {justAdded && (
        <div className="bg-white rounded-xl border-2 border-[#7DB82B] p-4 flex flex-col sm:flex-row gap-4 items-center">
          <img src={labelUrl(justAdded.id)} alt={`QR label for ${justAdded.name}`} className="w-32 h-32" />
          <div className="flex-1">
            <p className="font-semibold text-gray-900">{justAdded.name} added</p>
            <p className="text-sm text-gray-600">{justAdded.part_no ? `${justAdded.part_no} · ` : ''}Bin {justAdded.bin} · {justAdded.qty} in stock</p>
            <p className="text-xs text-gray-500 mt-1">Print the label and stick it on the shelf or box.</p>
          </div>
          <div className="flex gap-2">
            <button type="button" onClick={() => { if (!printPartLabels([justAdded])) toast.error('Pop-up blocked. Allow pop-ups to print labels.'); }}
              className="min-h-[44px] px-4 rounded-lg bg-[#1F1F1D] text-white text-sm font-semibold">Print label</button>
            <button type="button" onClick={() => setJustAdded(null)} className="min-h-[44px] px-3 rounded-lg border border-gray-300 text-sm">Done</button>
          </div>
        </div>
      )}

      <div className="bg-white rounded-2xl shadow-sm p-4 space-y-3 min-w-0">
        <div className="flex flex-col sm:flex-row gap-2 sm:items-end justify-between">
          <div>
            <h2 className="font-serif text-xl text-gray-900">Stock list</h2>
            <p className="text-xs text-gray-600">Weeks left = stock ÷ how fast it was used over the last 90 days. A full stocktake can be done later with "Count".</p>
          </div>
          <div className="flex gap-2">
            <input aria-label="Search parts" value={q} onChange={(e) => setQ(e.target.value)} placeholder="Search part, number or bin"
              className="border border-gray-300 rounded-lg px-2 min-h-[44px] text-sm" />
            <button type="button" onClick={printSel} className="min-h-[44px] px-3 rounded-lg border border-gray-300 text-sm font-semibold whitespace-nowrap">
              Print labels{selected.size ? ` (${selected.size})` : ''}
            </button>
          </div>
        </div>
        {parts.length === 0 ? (
          <p className="text-sm text-gray-500">{data.parts.length ? 'No parts match.' : 'No parts yet. Add the first one above when a new part comes in.'}</p>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-sm min-w-[760px]">
              <thead>
                <tr className="text-left text-[11px] uppercase tracking-wider text-gray-500 border-b">
                  <th className="py-2 pr-2"><span className="sr-only">Select</span></th>
                  <th className="py-2 pr-2">Part</th><th className="pr-2">Bin</th><th className="pr-2">In stock</th>
                  <th className="pr-2">Reorder at</th><th className="pr-2">Used 90 days</th><th className="pr-2">Weeks left</th>
                  <th className="pr-2">Status</th><th />
                </tr>
              </thead>
              <tbody>
                {parts.map((p) => (
                  <PartRow key={p.id} p={p} me={me} checked={selected.has(p.id)} onToggle={() => toggle(p.id)}
                    action={rowAction?.id === p.id ? rowAction.kind : null} setAction={(k) => setRowAction(k ? { id: p.id, kind: k } : null)}
                    onTake={() => setTaking(p.id)} reload={load} />
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>

      {scanning && <QRScanner onScan={onScan} onClose={() => setScanning(false)} />}
    </div>
  );
}

function PartRow({ p, me, checked, onToggle, action, setAction, onTake, reload }) {
  const [n, setN] = useState('');
  const [busy, setBusy] = useState(false);
  const [label, cls] = STATUS[p.status] || STATUS.ok;
  const save = async () => {
    const v = parseInt(n, 10);
    if (Number.isNaN(v) || v < 0 || (action === 'receive' && v < 1)) { toast.error('Enter a number.'); return; }
    setBusy(true);
    try {
      await ssend(`/api/stores/parts/${p.id}/${action}`, { employee_number: me, qty: v });
      toast.success(action === 'receive' ? `${v} × ${p.name} booked in` : `${p.name} set to ${v}`);
      setAction(null); setN(''); reload();
    } catch (e) { toast.error(e.message); } finally { setBusy(false); }
  };
  return (
    <>
      <tr className="border-b border-gray-100 align-middle">
        <td className="py-2 pr-2"><input type="checkbox" aria-label={`Select ${p.name}`} checked={checked} onChange={onToggle} className="w-5 h-5" /></td>
        <td className="py-2 pr-2"><div className="font-semibold">{p.name}</div>{p.part_no && <div className="text-xs text-gray-500">{p.part_no}</div>}</td>
        <td className="pr-2">{p.bin}</td>
        <td className="pr-2 font-semibold">{p.qty}</td>
        <td className="pr-2">{p.min_qty}</td>
        <td className="pr-2">{p.used_90}</td>
        <td className="pr-2">{p.weeks_left == null ? '—' : p.weeks_left > 52 ? '52+' : Math.floor(p.weeks_left)}</td>
        <td className="pr-2"><span className={`text-xs font-bold px-2 py-0.5 rounded-full ${cls}`}>{label}</span></td>
        <td className="py-2 whitespace-nowrap text-right">
          <button type="button" onClick={onTake} className="min-h-[36px] px-2 rounded-md bg-[#E8F2D5] text-[#2F4A0D] text-xs font-semibold mr-1">Take</button>
          <button type="button" onClick={() => setAction(action === 'receive' ? null : 'receive')} className="min-h-[36px] px-2 rounded-md border text-xs font-semibold mr-1">Book in</button>
          <button type="button" onClick={() => setAction(action === 'count' ? null : 'count')} className="min-h-[36px] px-2 rounded-md border text-xs font-semibold">Count</button>
        </td>
      </tr>
      {action && (
        <tr className="bg-[#F6F4EE]">
          <td colSpan={9} className="p-2">
            <div className="flex flex-wrap items-center gap-2">
              <label className="text-sm font-semibold" htmlFor={`n-${p.id}`}>{action === 'receive' ? 'How many came in?' : 'How many are on the shelf now?'}</label>
              <input id={`n-${p.id}`} type="number" min="0" value={n} onChange={(e) => setN(e.target.value)} className="border rounded-lg px-2 min-h-[40px] w-24" />
              <button type="button" disabled={busy} onClick={save} className="min-h-[40px] px-3 rounded-lg bg-[#1F1F1D] text-white text-sm font-semibold">Save</button>
              <button type="button" onClick={() => setAction(null)} className="min-h-[40px] px-3 rounded-lg border text-sm">Cancel</button>
            </div>
          </td>
        </tr>
      )}
    </>
  );
}

function AddPart({ me, onAdded, onCancel }) {
  const [f, setF] = useState({ name: '', part_no: '', bin: '', qty: '', min_qty: '' });
  const [err, setErr] = useState('');
  const [busy, setBusy] = useState(false);
  const set = (k) => (e) => { setF({ ...f, [k]: e.target.value }); setErr(''); };
  const save = async () => {
    if (!f.name.trim() || !f.bin.trim()) { setErr('Give it a name and a shelf / bin.'); return; }
    setBusy(true);
    try {
      const r = await ssend('/api/stores/parts', { employee_number: me, ...f, qty: Number(f.qty) || 0, min_qty: Number(f.min_qty) || 0 });
      onAdded(r.part);
    } catch (e) { setErr(e.message); } finally { setBusy(false); }
  };
  const field = (k, label, props = {}) => (
    <div>
      <label className="text-xs font-bold text-gray-800 block mb-1" htmlFor={`ap-${k}`}>{label}</label>
      <input id={`ap-${k}`} value={f[k]} onChange={set(k)} className="w-full border border-gray-300 rounded-lg px-2 min-h-[44px] text-sm" {...props} />
    </div>
  );
  return (
    <div className="bg-white rounded-2xl shadow-sm p-4 space-y-3">
      <h3 className="font-serif text-lg text-gray-900">Add a new part</h3>
      <div className="grid sm:grid-cols-2 lg:grid-cols-5 gap-3">
        <div className="sm:col-span-2">{field('name', 'Part name', { placeholder: 'e.g. Bearing 6205-2RS' })}</div>
        {field('part_no', 'Part no.')}
        {field('bin', 'Shelf / bin', { placeholder: 'e.g. C2' })}
        <div className="grid grid-cols-2 gap-2">
          {field('qty', 'In stock', { type: 'number', min: 0 })}
          {field('min_qty', 'Reorder at', { type: 'number', min: 0 })}
        </div>
      </div>
      {err && <p className="text-sm text-red-700">{err}</p>}
      <div className="flex gap-2">
        <button type="button" disabled={busy} onClick={save} className="min-h-[44px] px-4 rounded-lg bg-[#5D8F1C] text-white text-sm font-semibold">{busy ? 'Saving…' : 'Add part and make label'}</button>
        <button type="button" onClick={onCancel} className="min-h-[44px] px-4 rounded-lg border border-gray-300 text-sm">Cancel</button>
      </div>
    </div>
  );
}
