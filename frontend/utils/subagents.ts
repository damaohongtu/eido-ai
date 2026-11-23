import type { Subagent } from '../types';

const statuses = new Set<Subagent['status']>(['requested', 'running', 'completed', 'failed', 'stopped']);

function isSubagent(value: unknown): value is Subagent {
  if (!value || typeof value !== 'object') return false;
  const row = value as Partial<Subagent>;
  return typeof row.id === 'string' && Boolean(row.id.trim()) && typeof row.title === 'string' &&
    row.status !== undefined && statuses.has(row.status) && (row.summary === undefined || typeof row.summary === 'string');
}

/** Both replayed SSE and restored history may contain multiple snapshots of the same task. */
export function subagentRows(records: unknown): Subagent[] {
  if (!Array.isArray(records)) return [];
  return [...new Map(records.filter(isSubagent).map(row => [row.id, row])).values()];
}
