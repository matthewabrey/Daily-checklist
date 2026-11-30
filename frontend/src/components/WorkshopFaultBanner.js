import { useEffect, useState, useCallback } from 'react';
import { Link } from 'react-router-dom';
import { API_BASE_URL } from '../lib/api';

// v7.9: shown under the header to everyone with Workshop Control = yes (or admin) while there
// are faults nobody has marked seen. Acknowledge hides it for this person until a newer
// fault is reported. Marking a fault seen (Repairs Needed) clears it for everyone.
const PILL = {
  urgent: 'bg-red-100 text-red-800',
  middle: 'bg-amber-100 text-amber-900',
  low: 'bg-gray-100 text-gray-700',
};

export default function WorkshopFaultBanner({ employee }) {
  const [data, setData] = useState(null);
  const [busy, setBusy] = useState(false);
  const emp = employee?.employee_number;

  const load = useCallback(async () => {
    if (!emp) return;
    try {
      const r = await fetch(`${API_BASE_URL}/api/faults/banner?employee_number=${encodeURIComponent(emp)}`);
      if (r.ok) setData(await r.json());
    } catch {
      /* banner is best-effort */
    }
  }, [emp]);

  useEffect(() => {
    load();
    const t = setInterval(load, 2 * 60 * 1000);
    return () => clearInterval(t);
  }, [load]);

  if (!data?.show) return null;

  const acknowledge = async () => {
    setBusy(true);
    try {
      await fetch(`${API_BASE_URL}/api/faults/banner/ack`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ employee_number: emp }),
      });
      setData(d => ({ ...d, show: false }));
    } finally {
      setBusy(false);
    }
  };

  const others = data.count - data.urgent;
  const title = data.urgent > 0
    ? `${data.urgent} urgent fault${data.urgent === 1 ? '' : 's'}${others > 0 ? ` and ${others} other${others === 1 ? '' : 's'}` : ''} not seen yet`
    : `${data.count} new fault${data.count === 1 ? '' : 's'} not seen yet`;

  return (
    <div className="max-w-7xl mx-auto px-2 sm:px-4 lg:px-8 pt-4" data-testid="workshop-fault-banner">
      <div className={`rounded-xl border-2 ${data.urgent > 0 ? 'border-red-600' : 'border-amber-500'} bg-white shadow-sm p-4`}>
        <div className="flex flex-col sm:flex-row sm:items-start sm:justify-between gap-3">
          <div className="min-w-0">
            <p className="text-[11px] font-extrabold uppercase tracking-[3px] text-red-800">Workshop · since you last looked</p>
            <p className="text-lg font-bold text-gray-900">{title}</p>
            {data.off_road > 0 && (
              <p className="text-sm text-gray-800">{data.off_road} machine{data.off_road === 1 ? ' is' : 's are'} off the road.</p>
            )}
          </div>
          <div className="flex gap-2 shrink-0">
            <Link
              to="/repairs-needed?view=new"
              className="inline-flex items-center justify-center min-h-[44px] px-4 rounded-lg bg-gray-900 text-white text-sm font-semibold"
            >
              Review and mark seen
            </Link>
            <button
              type="button"
              onClick={acknowledge}
              disabled={busy}
              className="min-h-[44px] px-4 rounded-lg border border-gray-300 bg-white text-gray-900 text-sm font-semibold"
            >
              Acknowledge
            </button>
          </div>
        </div>
        <ul className="mt-3 divide-y divide-gray-100">
          {data.items.map(f => (
            <li key={f.id} className="py-2 flex flex-wrap items-center gap-2 text-sm">
              <span className={`text-xs font-bold px-2 py-0.5 rounded-full ${PILL[f.urgency] || PILL.middle}`}>{f.urgency_label}</span>
              {f.off_road && <span className="text-xs font-bold px-2 py-0.5 rounded-full bg-gray-900 text-white">Off the road</span>}
              <span className="font-semibold text-gray-900">{f.machine}</span>
              <span className="text-gray-700 min-w-0 break-words">{f.item}{f.notes ? `: ${f.notes}` : ''}</span>
              <span className="text-gray-500 text-xs">{f.reported_by}</span>
            </li>
          ))}
        </ul>
        {data.count > data.items.length && (
          <p className="text-xs text-gray-500 mt-1">and {data.count - data.items.length} more on Repairs Needed</p>
        )}
      </div>
    </div>
  );
}
