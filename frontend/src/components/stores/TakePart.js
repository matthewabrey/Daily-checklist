import { useEffect, useMemo, useState } from 'react';
import { toast } from 'sonner';
import { sget, ssend } from './api';

// v8.2: "Take a part": opened by scanning a shelf label (PART:<id>) or from the stock list.
// How many, which machine (AssetList only), booked to whoever is signed in.
export default function TakePart({ partId, me, onDone, onCancel }) {
  const [part, setPart] = useState(null);
  const [machines, setMachines] = useState([]);
  const [error, setError] = useState('');
  const [qty, setQty] = useState(1);
  const [type, setType] = useState('');
  const [q, setQ] = useState('');
  const [assetId, setAssetId] = useState('');
  const [note, setNote] = useState('');
  const [err, setErr] = useState('');
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    let live = true;
    Promise.all([sget(`/api/stores/parts/${encodeURIComponent(partId)}`), sget('/api/stores/machines')])
      .then(([p, m]) => { if (live) { setPart(p.part); setMachines(m); } })
      .catch((e) => { if (live) setError(e.message); });
    return () => { live = false; };
  }, [partId]);

  const types = useMemo(() => [...new Set(machines.map((m) => m.type))].sort(), [machines]);
  const shown = useMemo(() => {
    const ql = q.trim().toLowerCase();
    return machines.filter((m) => (!type || m.type === type) && (!ql || `${m.make} ${m.name}`.toLowerCase().includes(ql))).slice(0, 60);
  }, [machines, type, q]);
  const chosen = machines.find((m) => m.id === assetId);

  if (error) {
    return (
      <div className="bg-white rounded-2xl shadow-sm p-5 space-y-3">
        <p className="text-red-700 font-semibold">{error}</p>
        {onCancel && <button type="button" onClick={onCancel} className="min-h-[44px] px-4 rounded-lg border border-gray-300 text-sm font-semibold">Back</button>}
      </div>
    );
  }
  if (!part) return <p className="text-sm text-gray-500">Loading part…</p>;

  const submit = async () => {
    if (!assetId) { setErr('Pick the machine it\'s going on.'); return; }
    if (qty < 1) { setErr('How many did you take?'); return; }
    setBusy(true);
    try {
      const r = await ssend('/api/stores/take', { employee_number: me, part_id: part.id, qty, asset_id: assetId, note });
      toast.success(`${qty} × ${part.name} booked to ${r.machine}${r.short ? '. Stores showed fewer than that, so please count the shelf' : ''}`);
      onDone && onDone();
    } catch (e) {
      setErr(e.message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="bg-white rounded-2xl shadow-sm p-5 space-y-4 max-w-2xl" data-testid="take-part">
      <div>
        <p className="text-[11px] font-extrabold uppercase tracking-[3px] text-[#4E7A17]">Take a part</p>
        <h2 className="font-serif text-2xl text-gray-900">{part.name}</h2>
        <p className="text-sm text-gray-600">{part.part_no ? `${part.part_no} · ` : ''}Bin {part.bin} · {part.qty} on the shelf</p>
      </div>

      <div>
        <p className="text-sm font-bold text-gray-800 mb-1">How many did you take?</p>
        <div className="flex items-center gap-3">
          <button type="button" aria-label="One fewer" onClick={() => setQty((n) => Math.max(1, n - 1))} className="w-12 h-12 rounded-lg bg-gray-100 text-2xl">−</button>
          <span className="font-serif text-3xl w-12 text-center">{qty}</span>
          <button type="button" aria-label="One more" onClick={() => setQty((n) => n + 1)} className="w-12 h-12 rounded-lg bg-gray-100 text-2xl">+</button>
        </div>
      </div>

      <div className="space-y-2">
        <p className="text-sm font-bold text-gray-800">Which machine is it going on?</p>
        {chosen ? (
          <div className="flex items-center justify-between gap-2 rounded-lg bg-[#E8F2D5] p-3">
            <span className="font-semibold text-[#2F4A0D]">{chosen.make} {chosen.name} <span className="font-normal text-sm">({chosen.type})</span></span>
            <button type="button" onClick={() => setAssetId('')} className="min-h-[44px] px-3 rounded-lg bg-white text-sm font-semibold">Change</button>
          </div>
        ) : (
          <>
            <div className="flex flex-col sm:flex-row gap-2">
              <select aria-label="Machine type" value={type} onChange={(e) => setType(e.target.value)} className="border border-gray-300 rounded-lg px-2 min-h-[44px] text-sm bg-white sm:w-48">
                <option value="">All types</option>
                {types.map((t) => <option key={t} value={t}>{t}</option>)}
              </select>
              <input aria-label="Search machines" value={q} onChange={(e) => setQ(e.target.value)} placeholder="Search machine name or number"
                className="flex-1 border border-gray-300 rounded-lg px-2 min-h-[44px] text-sm" />
            </div>
            <div className="max-h-64 overflow-y-auto border border-gray-200 rounded-lg divide-y">
              {shown.length === 0 && <p className="p-3 text-sm text-gray-500">No machines match.</p>}
              {shown.map((m) => (
                <button key={m.id} type="button" onClick={() => { setAssetId(m.id); setErr(''); }}
                  className="w-full text-left px-3 min-h-[44px] text-sm hover:bg-[#F6F4EE]">
                  <span className="font-semibold">{m.make} {m.name}</span> <span className="text-gray-500">· {m.type}</span>
                </button>
              ))}
            </div>
          </>
        )}
      </div>

      <div>
        <label className="text-sm font-bold text-gray-800 block mb-1" htmlFor="take-note">Note (optional)</label>
        <input id="take-note" value={note} onChange={(e) => setNote(e.target.value)} placeholder="e.g. drive side reel bearing"
          className="w-full border border-gray-300 rounded-lg px-2 min-h-[44px] text-sm" />
      </div>

      {err && <p className="text-sm text-red-700">{err}</p>}
      <div className="flex gap-2">
        <button type="button" disabled={busy} onClick={submit} className="min-h-[44px] px-5 rounded-lg bg-[#5D8F1C] text-white font-semibold">
          {busy ? 'Booking…' : 'Book it out to me'}
        </button>
        {onCancel && <button type="button" onClick={onCancel} className="min-h-[44px] px-4 rounded-lg border border-gray-300 text-sm font-semibold">Cancel</button>}
      </div>
    </div>
  );
}
