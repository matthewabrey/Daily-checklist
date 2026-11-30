import { useCallback, useEffect, useMemo, useState } from 'react';
import { toast } from 'sonner';
import { sget, ssend } from './stores/api';
import { API_BASE_URL } from '../lib/api';

// v8.2: the yearly workshop planner. One row per AssetList machine type or single machine:
// the month they're needed and how many months of workshop time before it, with a lead
// mechanic. The green bar is worked back from "Needed". Edit as plans change.
const MON = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
const monLabel = (ym, withYear) => `${MON[Number(ym.slice(5, 7)) - 1]}${withYear ? ` ${ym.slice(2, 4)}` : ''}`;
const addMonths = (ym, n) => {
  let y = Number(ym.slice(0, 4)); let m = Number(ym.slice(5, 7)) + n;
  while (m > 12) { m -= 12; y += 1; }
  while (m < 1) { m += 12; y -= 1; }
  return `${y}-${String(m).padStart(2, '0')}`;
};

export default function WorkshopPlanner({ me }) {
  const [data, setData] = useState(null);
  const [editing, setEditing] = useState(false);
  const [adding, setAdding] = useState(false);

  const load = useCallback(() => sget('/api/planner').then(setData).catch((e) => toast.error(e.message)), []);
  useEffect(() => { load(); }, [load]);

  if (!data) return <p className="text-sm text-gray-500">Loading planner…</p>;
  const months = data.months;
  const first = months[0];
  const last = months[months.length - 1];
  const idx = (ym) => months.indexOf(ym);

  return (
    <div className="space-y-4" data-testid="workshop-planner">
      <div className="bg-white rounded-2xl shadow-sm p-4 space-y-3 min-w-0">
        <div className="flex flex-col sm:flex-row sm:items-end justify-between gap-2">
          <div>
            <p className="text-[11px] font-extrabold uppercase tracking-[3px] text-[#4E7A17]">{monLabel(first, true)} – {monLabel(last, true)}</p>
            <h2 className="font-serif text-2xl text-gray-900">Yearly workshop planner</h2>
            <p className="text-xs text-gray-600">Green = workshop time, worked back from the month the machines are needed. Machines come only from the AssetList.</p>
          </div>
          <div className="flex gap-2">
            <button type="button" onClick={() => { setAdding(true); setEditing(true); }} className="min-h-[44px] px-4 rounded-lg bg-[#E8F2D5] text-[#2F4A0D] text-sm font-semibold">+ Add to the plan</button>
            <button type="button" onClick={() => { setEditing((e) => !e); setAdding(false); }}
              className={`min-h-[44px] px-4 rounded-lg text-sm font-semibold ${editing ? 'bg-[#1F1F1D] text-white' : 'border border-gray-300'}`}>
              {editing ? 'Done editing' : 'Edit planner'}
            </button>
          </div>
        </div>

        {editing && (
          <div className="space-y-2">
            {adding && <RowEditor data={data} me={me} onSaved={() => { setAdding(false); load(); }} onCancel={() => setAdding(false)} />}
            {data.rows.map((r) => <RowEditor key={r.id} row={r} data={data} me={me} onSaved={load} />)}
            {!adding && data.rows.length === 0 && <p className="text-sm text-gray-500">Nothing planned yet. Press "+ Add to the plan".</p>}
          </div>
        )}

        <div className="overflow-x-auto">
          <div className="min-w-[900px]">
            <div className="grid gap-1 border-b pb-1 text-[11px] font-bold uppercase tracking-wider text-gray-500" style={{ gridTemplateColumns: '240px repeat(12, minmax(0, 1fr))' }}>
              <span>Machines</span>
              {months.map((m, i) => <span key={m} className="text-center">{monLabel(m, i === 0 || m.endsWith('-01'))}</span>)}
            </div>
            {data.rows.length === 0 && <p className="text-sm text-gray-500 py-4">No rows yet.</p>}
            {data.rows.map((r) => {
              const s = Math.max(0, idx(r.start_month) === -1 ? (r.start_month < first ? 0 : 12) : idx(r.start_month));
              const endEx = idx(r.need_month) === -1 ? (r.need_month > last ? 12 : 0) : idx(r.need_month);
              const span = endEx - s;
              const needI = idx(r.need_month);
              return (
                <div key={r.id} className="grid gap-1 items-center border-b border-gray-100 py-2" style={{ gridTemplateColumns: '240px repeat(12, minmax(0, 1fr))' }}>
                  <div style={{ gridRow: 1, gridColumn: 1 }} className="min-w-0 pr-2">
                    <div className="font-semibold text-sm text-gray-900 truncate">{r.label}{r.target_kind === 'group' ? ` (${r.machine_count})` : ''}</div>
                    <div className="text-xs text-gray-600 truncate">{r.lead || 'No lead set'}{r.walkround_due ? ' · walk-round due' : ''}</div>
                  </div>
                  {span > 0 && (
                    <div style={{ gridRow: 1, gridColumn: `${s + 2} / span ${span}` }}
                      className="bg-[#7DB82B] rounded-lg h-8 flex items-center px-2 text-xs font-bold text-[#1F1F1D] overflow-hidden whitespace-nowrap" title={r.jobs}>
                      {r.jobs || 'Workshop'}
                    </div>
                  )}
                  {needI >= 0 && (
                    <div style={{ gridRow: 1, gridColumn: needI + 2 }} className="justify-self-center bg-[#1F1F1D] text-white rounded-full px-2 py-1 text-[11px] font-bold whitespace-nowrap">Needed</div>
                  )}
                  {needI < 0 && r.need_month > last && (
                    <div style={{ gridRow: 1, gridColumn: 13 }} className="justify-self-end text-[11px] text-gray-500 whitespace-nowrap">Needed {monLabel(r.need_month, true)} →</div>
                  )}
                </div>
              );
            })}
          </div>
        </div>
      </div>
    </div>
  );
}

function RowEditor({ row, data, me, onSaved, onCancel }) {
  const firstGroup = data.groups[0]?.name || '';
  const [kind, setKind] = useState(row?.target_kind || 'group');
  const [target, setTarget] = useState(row?.target || firstGroup);
  const [lead, setLead] = useState(row?.lead || '');
  const [need, setNeed] = useState(row?.need_month || addMonths(data.months[0], 4));
  const [months, setMonths] = useState(String(row?.months || 2));
  const [jobs, setJobs] = useState(row?.jobs || '');
  const [busy, setBusy] = useState(false);
  const needOptions = useMemo(() => Array.from({ length: 24 }, (_, i) => addMonths(data.months[0], i)), [data.months]);

  const save = async () => {
    if (!target) { toast.error('Pick the machines.'); return; }
    setBusy(true);
    try {
      await ssend('/api/planner/rows', { employee_number: me, id: row?.id, target_kind: kind, target, lead, need_month: need, months: Number(months), jobs });
      toast.success('Planner saved');
      onSaved();
    } catch (e) { toast.error(e.message); } finally { setBusy(false); }
  };
  const remove = async () => {
    setBusy(true);
    try {
      const r = await fetch(`${API_BASE_URL}/api/planner/rows/${row.id}?employee_number=${encodeURIComponent(me || '')}`, { method: 'DELETE' });
      if (!r.ok) throw new Error('Could not remove it');
      toast.success('Removed from the planner');
      onSaved();
    } catch (e) { toast.error(e.message); } finally { setBusy(false); }
  };

  const sel = 'w-full border border-gray-300 rounded-lg px-2 min-h-[44px] text-sm bg-white';
  const lbl = 'text-xs font-bold text-gray-800 block mb-1';
  const id = row?.id || 'new';
  return (
    <div className={`border rounded-xl p-3 grid gap-2 md:grid-cols-[110px_2fr_1.3fr_1fr_1fr_1.5fr_auto] items-end ${row ? 'border-gray-200' : 'border-[#7DB82B] bg-[#F6F4EE]'}`}>
      <div>
        <label className={lbl} htmlFor={`k-${id}`}>Plan for</label>
        <select id={`k-${id}`} className={sel} value={kind} onChange={(e) => { setKind(e.target.value); setTarget(e.target.value === 'group' ? firstGroup : (data.machines[0]?.id || '')); }}>
          <option value="group">A type</option><option value="machine">One machine</option>
        </select>
      </div>
      <div>
        <label className={lbl} htmlFor={`t-${id}`}>Machines (AssetList)</label>
        <select id={`t-${id}`} className={sel} value={target} onChange={(e) => setTarget(e.target.value)}>
          {kind === 'group'
            ? data.groups.map((g) => <option key={g.name} value={g.name}>{g.name} ({g.count})</option>)
            : data.machines.map((m) => <option key={m.id} value={m.id}>{m.label} · {m.type}</option>)}
        </select>
      </div>
      <div>
        <label className={lbl} htmlFor={`l-${id}`}>Lead mechanic</label>
        <select id={`l-${id}`} className={sel} value={lead} onChange={(e) => setLead(e.target.value)}>
          <option value="">Not set</option>
          {data.mechanics.map((m) => <option key={m} value={m}>{m}</option>)}
        </select>
      </div>
      <div>
        <label className={lbl} htmlFor={`n-${id}`}>Needed in</label>
        <select id={`n-${id}`} className={sel} value={need} onChange={(e) => setNeed(e.target.value)}>
          {needOptions.map((m) => <option key={m} value={m}>{monLabel(m, true)}</option>)}
        </select>
      </div>
      <div>
        <label className={lbl} htmlFor={`m-${id}`}>Workshop time</label>
        <select id={`m-${id}`} className={sel} value={months} onChange={(e) => setMonths(e.target.value)}>
          {[1, 2, 3, 4, 5, 6].map((n) => <option key={n} value={n}>{n} month{n > 1 ? 's' : ''}</option>)}
        </select>
      </div>
      <div>
        <label className={lbl} htmlFor={`j-${id}`}>Main jobs</label>
        <input id={`j-${id}`} className={sel} value={jobs} onChange={(e) => setJobs(e.target.value)} placeholder="e.g. Reels, nozzles, hoses" />
      </div>
      <div className="flex gap-1">
        <button type="button" disabled={busy} onClick={save} className="min-h-[44px] px-3 rounded-lg bg-[#5D8F1C] text-white text-sm font-semibold">Save</button>
        {row
          ? <button type="button" disabled={busy} onClick={remove} className="min-h-[44px] px-3 rounded-lg bg-red-50 text-red-800 text-sm font-semibold">Remove</button>
          : <button type="button" onClick={onCancel} className="min-h-[44px] px-3 rounded-lg border text-sm">Cancel</button>}
      </div>
    </div>
  );
}
