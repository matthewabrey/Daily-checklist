import { API_BASE_URL } from './api';

// v8.2: every scanned code goes through the server, which knows machine labels
// (MACHINE:<make>:<name>, old ?make=&name= links, asset ids), stores part labels (PART:<id>)
// and retired machines. Returns { kind: 'machine', make, name, check_type, retired } or
// { kind: 'part', part_id }. Throws with a readable message otherwise.
export async function resolveScan(code) {
  const r = await fetch(`${API_BASE_URL}/api/assets/resolve-qr?code=${encodeURIComponent(code || '')}`);
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(d.detail || "That QR code doesn't match any machine");
  return d;
}

export const RETIRED_MSG = 'This label is for a machine that has been renamed or removed from the AssetList. Pick the machine from the list instead, and ask the office to print a new label.';
