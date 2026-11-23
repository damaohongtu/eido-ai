import type { Message, Subagent } from '../types';

const labels: Record<Subagent['status'], string> = {
  requested: '已请求', running: '运行中', completed: '已完成', failed: '失败', stopped: '已停止',
};

export default function TurnActivity({ subagents, stopped, childStatusUnknown }: Pick<Message, 'subagents' | 'stopped' | 'childStatusUnknown'>) {
  const statusLabel = (status: Subagent['status']) => {
    if (status !== 'requested' && status !== 'running') return labels[status];
    if (stopped) return labels.stopped;
    return childStatusUnknown ? '状态未知' : labels[status];
  };
  return <>
    {Boolean(subagents?.length) && (
      <ul aria-label="子代理" className="my-2 min-w-0 space-y-1 rounded-lg border border-gray-200 px-3 py-2 text-left text-xs text-gray-600">
        <li className="list-none font-semibold" role="presentation">子代理</li>
        {subagents?.map(row => <li key={row.id} className="flex min-w-0 items-baseline gap-2">
          <span className="shrink-0 text-gray-500">{statusLabel(row.status)}</span>
          <span className="min-w-0 [overflow-wrap:anywhere]">{row.title}{row.summary && <span className="text-gray-500"> · {row.summary}</span>}</span>
        </li>)}
      </ul>
    )}
    {stopped && <p className="my-1 text-xs font-semibold text-gray-600">本轮已停止</p>}
  </>;
}
