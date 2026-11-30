import { useEffect, useState, useCallback } from 'react';
import { Link } from 'react-router-dom';
import { toast } from 'sonner';
import { API_BASE_URL } from '../lib/api';

// v8.0: the Workshop "Today" board. Every open fault from the daily checks and general repair
// reports, in four columns: New (nobody has marked it seen), Off the road, Fix by a date,
// At next service. Data: GET /api/faults/board.
const PLAN_LABEL = { off: 'Fix before it goes out', date: 'Fix by a date', service: 'At next service' };
const PILL = {
  urgent: 'bg-red-100 text-red-800',
  middle: 'bg-amber-100 text-amber-900',
  low: 'bg-gray-100 text-gray-700',
};
const COLS = [
  { key: 'new', kick: 'New', title: 'Not seen yet', hint: 'Mark each one seen and say what happens next.', bar: 'border-t-red-600', kc: 'text-red-800' },
  { key: 'off', kick: 'Fix before it goes out', title: 'Off the road', hint: 'Back on the road when completed with a photo of the fix.', bar: 'border-t-[#1F1F1D]', kc: 'text-[#1F1F1D]' },
  { key: 'date', kick: 'Longer term', title: 'Fix by a date', hint: 'Safe to use for now. Soonest first.', bar: 'border-t-amber-500', kc: 'text-amber-800' },
  { key: 'service', kick: 'Planned', title: 'At next service', hint: 'Done when the machine comes in.', bar: 'border-t-gray-400', kc: 'text-gray-700' },
];

const day = (iso) => {
  if (!iso) return '';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '';
  const today = new Date();
  if (d.toDateString() === today.toDateString()) return `Today ${d.toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' })}`;
  return d.toLocaleDateString('en-GB', { day: 'numeric', month: 'short' });
};
const todayStr = () => new Date().toISOString().slice(0, 10);

export default function WorkshopToday({ me, isAdmin }) {
  const [data, setData] = useState(null);
  const [error, setError] = useState('');
  const [showOlder, setShowOlder] = useState(false);
  const [confirmClear, setConfirmClear] = useState(false);
  const [clearing, setClearing] = useState(false);
  const [type, setType] = useState('');
  const [q, setQ] = useState('');
  const [bulkOpen, setBulkOpen] = useState(false);

  const load = useCallback(async () => {
    try {
      const r = await fetch(`${API_BASE_URL}/api/faults/board`);
      if (!r.ok) throw new Error('Could not load the board');
      setData(await r.json());
      setError('');
    } catch (e) {
      setError(e.message);
    }
  }, []);

  useEffect(() => { load(); }, [load]);

  const clearBacklog = async () => {
    setClearing(true);
    try {
      const r = await fetch(`${API_BASE_URL}/api/faults/clear-backlog`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ employee_number: me }),
      });
      const d = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(d.detail || 'Could not clear the backlog');
      toast.success(`${d.cleared} older faults marked seen. They're under "Older, no plan yet".`);
      setConfirmClear(false);
      load();
    } catch (e) {
      toast.error(e.message);
    } finally {
      setClearing(false);
    }
  };

  if (error) return <p className="text-red-700 text-sm">{error}</p>;
  if (!data) return <p className="text-gray-500 text-sm">Loading faults…</p>;

  const ql = q.trim().toLowerCase();
  const keep = (f) => (!type || f.machine_type === type)
    && (!ql || `${f.machine} ${f.item} ${f.notes}`.toLowerCase().includes(ql));
  const filtering = !!type || !!ql;
  const g = Object.fromEntries(Object.entries(data.groups).map(([k, v]) => [k, v.filter(keep)]));
  const c = filtering ? Object.fromEntries(Object.entries(g).map(([k, v]) => [k, v.length])) : data.counts;
  const plannable = ['new', 'date', 'service', 'older'].flatMap(k => g[k]);
  const urgentNew = g.new.filter(f => f.urgency === 'urgent').length;
  const overdue = g.date.filter(f => f.due_date && f.due_date < todayStr()).length;
  const backlog = g.new.filter(f => (f.reported_at || '').slice(0, 10) < todayStr()).length;

  return (
    <div className="space-y-4" data-testid="workshop-today">
      <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
        <Stat kick="Off the road" kc="text-[#1F1F1D]" n={c.off} sub="not to be used" />
        <Stat kick="Not seen yet" kc="text-red-800" n={c.new} sub={urgentNew ? `${urgentNew} urgent` : 'none urgent'} />
        <Stat kick="Fix by a date" kc="text-amber-800" n={c.date} sub={overdue ? `${overdue} overdue` : 'none overdue'} />
        <Stat kick="At next service" kc="text-gray-700" n={c.service} sub="planned" />
      </div>

      {isAdmin && backlog > 0 && (
        <div className="bg-white rounded-xl border border-amber-300 p-3 flex flex-col sm:flex-row sm:items-center gap-3 justify-between">
          <p className="text-sm text-gray-800">
            <span className="font-semibold">{backlog} of the unseen faults were reported before today.</span> Clearing them marks them seen (they stay open to complete) so the banner only shows new faults.
          </p>
          {!confirmClear ? (
            <button type="button" onClick={() => setConfirmClear(true)} className="min-h-[44px] px-4 rounded-lg bg-amber-100 text-amber-900 font-semibold text-sm shrink-0">
              Clear the backlog
            </button>
          ) : (
            <div className="flex gap-2 shrink-0">
              <button type="button" disabled={clearing} onClick={clearBacklog} className="min-h-[44px] px-4 rounded-lg bg-[#1F1F1D] text-white font-semibold text-sm">
                {clearing ? 'Clearing…' : `Yes, clear ${backlog}`}
              </button>
              <button type="button" onClick={() => setConfirmClear(false)} className="min-h-[44px] px-4 rounded-lg border border-gray-300 bg-white text-sm font-semibold">Cancel</button>
            </div>
          )}
        </div>
      )}

      <div className="bg-white rounded-xl shadow-sm p-3 flex flex-col md:flex-row gap-2 md:items-end">
        <div className="flex-1">
          <label className="text-xs font-bold text-gray-800 block mb-1" htmlFor="wt-type">Machine type</label>
          <select id="wt-type" value={type} onChange={(e) => { setType(e.target.value); setBulkOpen(false); }}
            className="w-full border border-gray-300 rounded-lg px-2 min-h-[44px] text-sm bg-white">
            <option value="">All machines</option>
            {(data.types || []).map(t => <option key={t} value={t}>{t}</option>)}
          </select>
        </div>
        <div className="flex-1">
          <label className="text-xs font-bold text-gray-800 block mb-1" htmlFor="wt-q">Search</label>
          <input id="wt-q" value={q} onChange={(e) => { setQ(e.target.value); setBulkOpen(false); }} placeholder="Machine name or fault"
            className="w-full border border-gray-300 rounded-lg px-2 min-h-[44px] text-sm" />
        </div>
        {filtering && (
          <div className="flex gap-2">
            <button type="button" onClick={() => setBulkOpen(o => !o)} disabled={plannable.length === 0}
              className="min-h-[44px] px-4 rounded-lg bg-[#1F1F1D] text-white text-sm font-semibold disabled:opacity-40">
              Plan all {plannable.length} shown
            </button>
            <button type="button" onClick={() => { setType(''); setQ(''); setBulkOpen(false); }}
              className="min-h-[44px] px-3 rounded-lg border border-gray-300 text-sm font-semibold">Clear</button>
          </div>
        )}
      </div>

      {bulkOpen && (
        <BulkPlan me={me} items={plannable} label={type || `"${q}"`} offRoad={g.off.length}
          onDone={() => { setBulkOpen(false); load(); }} onCancel={() => setBulkOpen(false)} />
      )}

      <div className="grid gap-4 md:grid-cols-2 xl:grid-cols-4">
        {COLS.map(col => (
          <section key={col.key} className={`bg-white rounded-2xl shadow-sm border-t-[5px] ${col.bar} p-4 space-y-3 min-w-0`}>
            <div>
              <p className={`text-[11px] font-extrabold uppercase tracking-[3px] ${col.kc}`}>{col.kick}</p>
              <h2 className="font-serif text-xl text-gray-900">{col.title} <span className="text-gray-500 text-base">({c[col.key]})</span></h2>
              <p className="text-xs text-gray-600">{col.hint}</p>
            </div>
            {g[col.key].length === 0 && <p className="text-sm text-gray-500">Nothing here.</p>}
            {g[col.key].map(f => (
              <FaultCard key={f.id} f={f} col={col.key} me={me} onDone={load} />
            ))}
          </section>
        ))}
      </div>

      {c.older > 0 && (
        <section className="bg-white rounded-2xl shadow-sm p-4">
          <button type="button" onClick={() => setShowOlder(s => !s)} className="w-full text-left min-h-[44px] flex items-center justify-between">
            <span>
              <span className="font-serif text-lg text-gray-900">Older, no plan yet ({c.older})</span>
              <span className="block text-xs text-gray-600">Seen before the new system, or cleared as backlog. Still open: complete them in Repairs Due, or close any that are already fixed.</span>
            </span>
            <span className="text-sm font-semibold text-gray-700">{showOlder ? 'Hide' : 'Show'}</span>
          </button>
          {showOlder && (
            <ul className="mt-2 divide-y divide-gray-100">
              {g.older.map(f => (
                <li key={f.id} className="py-2 text-sm flex flex-wrap gap-2 items-center">
                  <span className={`text-xs font-bold px-2 py-0.5 rounded-full ${PILL[f.urgency] || PILL.middle}`}>{f.urgency_label}</span>
                  <span className="font-semibold">{f.machine}</span>
                  <span className="text-gray-700 break-words min-w-0">{f.item}{f.notes ? `: ${f.notes}` : ''}</span>
                  <span className="text-xs text-gray-500">{f.reported_by} · {day(f.reported_at)}</span>
                </li>
              ))}
            </ul>
          )}
        </section>
      )}
    </div>
  );
}

function BulkPlan({ me, items, label, offRoad, onDone, onCancel }) {
  const [plan, setPlan] = useState('date');
  const [due, setDue] = useState('');
  const [note, setNote] = useState('');
  const [err, setErr] = useState('');
  const [busy, setBusy] = useState(false);

  const apply = async () => {
    if (plan === 'date' && !due) { setErr('Pick the date they will be fixed by.'); return; }
    setBusy(true);
    try {
      const r = await fetch(`${API_BASE_URL}/api/faults/plan-bulk`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ employee_number: me, repair_ids: items.map(f => f.id), plan, note, due_date: plan === 'date' ? due : null }),
      });
      const d = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(d.detail || 'Could not save the plan');
      toast.success(`${d.updated} faults planned${d.skipped_off_road ? ` (${d.skipped_off_road} off-road left as they are)` : ''}`);
      onDone();
    } catch (e) {
      setErr(e.message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="bg-white rounded-xl border-2 border-[#1F1F1D] p-4 space-y-3">
      <div>
        <p className="font-semibold text-gray-900">Plan all {items.length} {label} faults</p>
        <p className="text-xs text-gray-600">
          Marks them all seen with the same plan. They move to the matching column.
          {offRoad > 0 && ` The ${offRoad} off the road ${offRoad === 1 ? 'is' : 'are'} left as ${offRoad === 1 ? 'it is' : 'they are'}: ${offRoad === 1 ? 'it needs' : 'they need'} fixing with a photo first.`}
        </p>
      </div>
      <div className="flex flex-wrap gap-1.5">
        {Object.entries(PLAN_LABEL).filter(([id]) => id !== 'off').map(([id, l]) => (
          <button key={id} type="button" onClick={() => { setPlan(id); setErr(''); }}
            className={`min-h-[44px] px-4 rounded-lg border text-sm font-semibold ${plan === id ? 'bg-[#1F1F1D] text-white border-[#1F1F1D]' : 'bg-white text-gray-800 border-gray-300'}`}>
            {l}
          </button>
        ))}
      </div>
      {plan === 'date' && (
        <div>
          <label className="text-xs font-bold text-gray-800 block mb-1" htmlFor="bulk-due">Fix by</label>
          <input id="bulk-due" type="date" value={due} onChange={(e) => { setDue(e.target.value); setErr(''); }}
            className="border border-gray-300 rounded-lg px-2 min-h-[44px] text-sm" />
        </div>
      )}
      <div>
        <label className="text-xs font-bold text-gray-800 block mb-1" htmlFor="bulk-note">Note (optional)</label>
        <input id="bulk-note" value={note} onChange={(e) => setNote(e.target.value)} placeholder="e.g. Winter irrigator service, ready for the season"
          className="w-full border border-gray-300 rounded-lg px-2 min-h-[44px] text-sm" />
      </div>
      {err && <p className="text-sm text-red-700">{err}</p>}
      <div className="flex gap-2">
        <button type="button" disabled={busy} onClick={apply} className="min-h-[44px] px-4 rounded-lg bg-[#5D8F1C] text-white text-sm font-semibold">
          {busy ? 'Saving…' : `Apply to ${items.length}`}
        </button>
        <button type="button" onClick={onCancel} className="min-h-[44px] px-4 rounded-lg border border-gray-300 text-sm font-semibold">Cancel</button>
      </div>
    </div>
  );
}

function Stat({ kick, kc, n, sub }) {
  return (
    <div className="bg-white rounded-xl shadow-sm p-3">
      <p className={`text-[11px] font-extrabold uppercase tracking-[2px] ${kc}`}>{kick}</p>
      <p className="font-serif text-3xl text-gray-900">{n}</p>
      <p className="text-xs text-gray-600">{sub}</p>
    </div>
  );
}

function FaultCard({ f, col, me, onDone }) {
  const [open, setOpen] = useState(false);
  const [note, setNote] = useState('');
  const [plan, setPlan] = useState(f.off_road ? 'off' : '');
  const [due, setDue] = useState('');
  const [err, setErr] = useState('');
  const [busy, setBusy] = useState(false);

  const submit = async () => {
    if (!note.trim()) { setErr("Say what you're going to do."); return; }
    if (!plan) { setErr('Pick when it will be fixed.'); return; }
    if (plan === 'date' && !due) { setErr('Pick the date it will be fixed by.'); return; }
    setBusy(true);
    try {
      const r = await fetch(`${API_BASE_URL}/api/faults/seen`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ repair_id: f.id, employee_number: me, plan, note: note.trim(), due_date: plan === 'date' ? due : null }),
      });
      const d = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(d.detail || 'Could not mark it seen');
      toast.success('Marked seen');
      onDone();
    } catch (e) {
      setErr(e.message);
    } finally {
      setBusy(false);
    }
  };

  const overdue = f.due_date && f.due_date < todayStr();
  const repairsLink = `/repairs-needed?view=${f.acknowledged ? 'acknowledged' : 'new'}`;

  return (
    <div className="border border-gray-200 rounded-xl p-3 space-y-2">
      <div className="flex flex-wrap gap-1.5">
        <span className={`text-xs font-bold px-2 py-0.5 rounded-full ${PILL[f.urgency] || PILL.middle}`}>{f.urgency_label}</span>
        {f.off_road && <span className="text-xs font-bold px-2 py-0.5 rounded-full bg-[#1F1F1D] text-white">Off the road</span>}
        {f.plan === 'date' && f.due_date && (
          <span className={`text-xs font-bold px-2 py-0.5 rounded-full ${overdue ? 'bg-red-600 text-white' : 'bg-amber-50 text-amber-900'}`}>
            {overdue ? 'Overdue: ' : 'By '}{new Date(f.due_date).toLocaleDateString('en-GB', { day: 'numeric', month: 'short' })}
          </span>
        )}
      </div>
      <div>
        <p className="font-semibold text-gray-900 text-sm">{f.machine}</p>
        <p className="text-sm text-gray-800 break-words">{f.item}{f.notes ? `: ${f.notes}` : ''}</p>
        <p className="text-xs text-gray-500">{f.reported_by} · {day(f.reported_at)}</p>
      </div>
      {f.seen_by && (
        <p className="text-xs bg-gray-50 rounded-lg p-2 text-gray-800">
          <span className="font-semibold">Seen by {f.seen_by}</span>{f.plan_note ? `: ${f.plan_note}` : ''}
        </p>
      )}

      {col === 'new' && !open && (
        <button type="button" onClick={() => setOpen(true)} className="w-full min-h-[44px] rounded-lg bg-[#1F1F1D] text-white text-sm font-semibold">Mark seen</button>
      )}
      {col === 'new' && open && (
        <div className="space-y-2 pt-1">
          <label className="text-xs font-bold text-gray-800 block" htmlFor={`n-${f.id}`}>What I'm going to do</label>
          <textarea id={`n-${f.id}`} value={note} onChange={(e) => { setNote(e.target.value); setErr(''); }} rows={2}
            className="w-full border border-gray-300 rounded-lg p-2 text-sm" placeholder="e.g. Hayden to change the hose this morning" />
          <div className="flex flex-wrap gap-1.5">
            {Object.entries(PLAN_LABEL).map(([id, label]) => (
              <button key={id} type="button" onClick={() => { setPlan(id); setErr(''); }}
                className={`min-h-[44px] px-3 rounded-lg border text-xs font-semibold flex-1 ${plan === id ? 'bg-[#1F1F1D] text-white border-[#1F1F1D]' : 'bg-white text-gray-800 border-gray-300'}`}>
                {label}
              </button>
            ))}
          </div>
          {plan === 'date' && (
            <input type="date" aria-label="Fix by" value={due} onChange={(e) => { setDue(e.target.value); setErr(''); }}
              className="w-full border border-gray-300 rounded-lg px-2 min-h-[44px] text-sm" />
          )}
          {err && <p className="text-xs text-red-700">{err}</p>}
          <div className="flex gap-2">
            <button type="button" disabled={busy} onClick={submit} className="flex-1 min-h-[44px] rounded-lg bg-[#5D8F1C] text-white text-sm font-semibold">{busy ? 'Saving…' : 'Mark seen'}</button>
            <button type="button" onClick={() => setOpen(false)} className="min-h-[44px] px-3 rounded-lg border border-gray-300 text-sm">Cancel</button>
          </div>
        </div>
      )}
      {col !== 'new' && (
        <Link to={repairsLink} className="block text-center min-h-[44px] leading-[44px] rounded-lg bg-[#E8F2D5] text-[#2F4A0D] text-sm font-semibold">
          {f.off_road ? 'Fixed: complete with photo' : 'Open in Repairs'}
        </Link>
      )}
    </div>
  );
}
