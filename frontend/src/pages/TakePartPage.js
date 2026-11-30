import { useEffect, useMemo, useState } from 'react';
import { useLocation, useNavigate } from 'react-router-dom';
import { useAuth } from '../context/AuthContext';
import TakePart from '../components/stores/TakePart';
import { sget } from '../components/stores/api';

// v8.2/8.3: where a scanned shelf label lands for anyone signed in (drivers included).
// Without a part in the link ("No label? Find the part" on the home page) it lists the
// stores parts to search and pick from.
export default function TakePartPage() {
  const { employee } = useAuth();
  const navigate = useNavigate();
  const fromLink = new URLSearchParams(useLocation().search).get('part');
  const [picked, setPicked] = useState(null);
  const partId = fromLink || picked;

  if (partId) {
    return (
      <div className="py-2">
        <TakePart partId={partId} me={employee?.employee_number} onDone={() => navigate('/')}
          onCancel={() => (fromLink ? navigate(-1) : setPicked(null))} />
      </div>
    );
  }
  return <FindPart onPick={setPicked} onBack={() => navigate('/')} />;
}

function FindPart({ onPick, onBack }) {
  const [parts, setParts] = useState(null);
  const [error, setError] = useState('');
  const [q, setQ] = useState('');

  useEffect(() => {
    sget('/api/stores/parts').then((d) => setParts(d.parts)).catch((e) => setError(e.message));
  }, []);

  const shown = useMemo(() => {
    const ql = q.trim().toLowerCase();
    return (parts || []).filter((p) => !ql || `${p.name} ${p.part_no} ${p.bin}`.toLowerCase().includes(ql));
  }, [parts, q]);

  return (
    <div className="py-2">
      <div className="bg-white rounded-2xl shadow-sm p-5 space-y-3 max-w-2xl">
        <div>
          <p className="text-[11px] font-extrabold uppercase tracking-[3px] text-[#4E7A17]">Take a part</p>
          <h2 className="font-serif text-2xl text-gray-900">Find the part</h2>
          <p className="text-sm text-gray-600">For parts without a label. If it has a label, scanning it is quicker.</p>
        </div>
        <input aria-label="Search parts" autoFocus value={q} onChange={(e) => setQ(e.target.value)} placeholder="Part name, number or bin"
          className="w-full border border-gray-300 rounded-lg px-3 min-h-[48px] text-base" />
        {error && <p className="text-sm text-red-700">{error}</p>}
        {!parts && !error && <p className="text-sm text-gray-500">Loading parts…</p>}
        {parts && shown.length === 0 && (
          <p className="text-sm text-gray-500">
            {parts.length ? 'No parts match.' : 'Nothing has been added to stores yet.'} Parts not in stores yet are added by the workshop (Workshop → Stores).
          </p>
        )}
        <div className="divide-y border border-gray-200 rounded-lg max-h-[60vh] overflow-y-auto">
          {shown.map((p) => (
            <button key={p.id} type="button" onClick={() => onPick(p.id)} className="w-full text-left px-3 py-2 min-h-[52px] hover:bg-[#F6F4EE]">
              <span className="block font-semibold text-gray-900">{p.name}</span>
              <span className="block text-xs text-gray-600">{p.part_no ? `${p.part_no} · ` : ''}Bin {p.bin} · {p.qty} on the shelf</span>
            </button>
          ))}
        </div>
        <button type="button" onClick={onBack} className="min-h-[44px] px-4 rounded-lg border border-gray-300 text-sm font-semibold">Back</button>
      </div>
    </div>
  );
}
