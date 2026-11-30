import { useEffect, useMemo, useState } from 'react';
import { toast } from 'sonner';
import { sget } from './stores/api';

// v8.2: Review: every part scanned out of stores, by machine: what, how many, who, when.
const when = (iso) => {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? '' : d.toLocaleString('en-GB', { day: 'numeric', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit' });
};

export default function WorkshopReview() {
  const [days, setDays] = useState(365);
  const [list, setList] = useState(null);
  const [q, setQ] = useState('');
  const [sel, setSel] = useState(null);
  const [detail, setDetail] = useState(null);

  useEffect(() => {
    setList(null);
    sget(`/api/stores/review?days=${days}`).then((d) => setList(d.machines)).catch((e) => toast.error(e.message));
  }, [days]);

  useEffect(() => {
    if (!sel) { setDetail(null); return; }
    setDetail(null);
    sget(`/api/stores/review?asset_id=${encodeURIComponent(sel.asset_id)}&days=${days}`).then(setDetail).catch((e) => toast.error(e.message));
  }, [sel, days]);

  const shown = useMemo(() => {
    const ql = q.trim().toLowerCase();
    return (list || []).filter((m) => !ql || `${m.machine} ${m.machine_type}`.toLowerCase().includes(ql));
  }, [list, q]);

  return (
    <div className="grid lg:grid-cols-[320px_1fr] gap-4" data-testid="workshop-review">
      <section className="bg-white rounded-2xl shadow-sm p-4 space-y-3">
        <div>
          <p className="text-[11px] font-extrabold uppercase tracking-[3px] text-[#4E7A17]">Review</p>
          <h2 className="font-serif text-xl text-gray-900">Parts by machine</h2>
        </div>
        <div className="flex gap-2">
          <input aria-label="Search machines" value={q} onChange={(e) => setQ(e.target.value)} placeholder="Search machine"
            className="flex-1 border border-gray-300 rounded-lg px-2 min-h-[44px] text-sm" />
          <select aria-label="Period" value={days} onChange={(e) => setDays(Number(e.target.value))} className="border border-gray-300 rounded-lg px-2 min-h-[44px] text-sm bg-white">
            <option value={30}>30 days</option><option value={90}>90 days</option><option value={365}>12 months</option><option value={1825}>5 years</option>
          </select>
        </div>
        {!list && <p className="text-sm text-gray-500">Loading…</p>}
        {list && shown.length === 0 && <p className="text-sm text-gray-500">No parts taken in this period yet.</p>}
        <div className="divide-y max-h-[60vh] overflow-y-auto">
          {shown.map((m) => (
            <button key={m.asset_id} type="button" onClick={() => setSel(m)}
              className={`w-full text-left px-2 py-2 min-h-[44px] ${sel?.asset_id === m.asset_id ? 'bg-[#E8F2D5]' : 'hover:bg-[#F6F4EE]'}`}>
              <span className="block font-semibold text-sm text-gray-900">{m.machine}</span>
              <span className="block text-xs text-gray-600">{m.machine_type} · {m.units} part{m.units === 1 ? '' : 's'} · last {when(m.last).split(',')[0]}</span>
            </button>
          ))}
        </div>
      </section>

      <section className="bg-white rounded-2xl shadow-sm p-4 min-w-0">
        {!sel && <p className="text-sm text-gray-500">Pick a machine to see every part that went on it.</p>}
        {sel && !detail && <p className="text-sm text-gray-500">Loading…</p>}
        {sel && detail && (
          <div className="space-y-3">
            <div>
              <p className="text-[11px] font-extrabold uppercase tracking-[3px] text-[#4E7A17]">{sel.machine_type}</p>
              <h2 className="font-serif text-2xl text-gray-900">{sel.machine}</h2>
              <p className="text-sm text-gray-600">{detail.units} part{detail.units === 1 ? '' : 's'} taken</p>
            </div>
            <div className="flex flex-wrap gap-2">
              {detail.totals.map((t) => (
                <span key={t.part_id} className="text-sm rounded-full bg-[#E8F2D5] text-[#2F4A0D] px-3 py-1 font-semibold">{t.qty} × {t.part_name}</span>
              ))}
            </div>
            <div className="overflow-x-auto">
              <table className="w-full text-sm min-w-[560px]">
                <thead><tr className="text-left text-[11px] uppercase tracking-wider text-gray-500 border-b"><th className="py-2 pr-2">When</th><th className="pr-2">Part</th><th className="pr-2">Qty</th><th className="pr-2">Taken by</th><th>Note</th></tr></thead>
                <tbody>
                  {detail.moves.map((m) => (
                    <tr key={m.id} className="border-b border-gray-100">
                      <td className="py-2 pr-2 whitespace-nowrap">{when(m.at)}</td>
                      <td className="pr-2"><span className="font-semibold">{m.part_name}</span>{m.part_no ? <span className="text-xs text-gray-500"> · {m.part_no}</span> : null}</td>
                      <td className="pr-2">{Math.abs(m.qty)}</td>
                      <td className="pr-2">{m.who}</td>
                      <td className="text-gray-600">{m.note}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        )}
      </section>
    </div>
  );
}
