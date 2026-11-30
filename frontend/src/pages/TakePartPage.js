import { useLocation, useNavigate } from 'react-router-dom';
import { useAuth } from '../context/AuthContext';
import TakePart from '../components/stores/TakePart';

// v8.2: where a scanned shelf label lands for anyone signed in (drivers included).
export default function TakePartPage() {
  const { employee } = useAuth();
  const navigate = useNavigate();
  const partId = new URLSearchParams(useLocation().search).get('part');
  if (!partId) return <p className="text-gray-600">Scan a part's shelf label to take one.</p>;
  return (
    <div className="py-2">
      <TakePart partId={partId} me={employee?.employee_number} onDone={() => navigate('/')} onCancel={() => navigate(-1)} />
    </div>
  );
}
