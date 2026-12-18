import React, { useEffect, useRef, useState } from 'react';
import { api } from '../services/api';

export interface ConfiguredModel {
  id: string; label: string; model: string; description: string;
  source?: 'platform' | 'assigned' | 'personal';
  enabled?: boolean; base_url?: string; has_api_key?: boolean;
  auth_mode?: 'api_key' | 'bearer'; small_fast_model?: string;
}
export interface ModelSettings {
  models: ConfiguredModel[]; default: string; personal_default: string | null;
  inherited_default: string; warning: string;
}
const emptyForm = { label: '', model: '', description: '', base_url: '', api_key: '', auth_mode: 'api_key' as 'api_key' | 'bearer', small_fast_model: '', enabled: true };
const sourceName = (source?: string) => source === 'personal' ? '个人' : source === 'assigned' ? '管理员预置' : '平台';

export default function ModelSettingsModal({ onClose }: { onClose: () => void }) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [settings, setSettings] = useState<ModelSettings>();
  const [form, setForm] = useState(emptyForm);
  const [editing, setEditing] = useState<string | null>();
  const [error, setError] = useState('');
  const [status, setStatus] = useState('');
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(true);
  useEffect(() => {
    dialog.current?.showModal();
    let active = true;
    api.getModelSettings().then(result => { if (active) setSettings(result); })
      .catch(err => { if (active) setError(err.message); })
      .finally(() => { if (active) setLoading(false); });
    return () => { active = false; dialog.current?.close(); };
  }, []);
  const changed = (result: ModelSettings) => {
    setSettings(result);
    window.dispatchEvent(new Event('eido-models-changed'));
  };
  const action = async (operation: () => Promise<void>) => {
    setBusy(true); setError(''); setStatus('');
    try { await operation(); } catch (err) { setError(err instanceof Error ? err.message : '操作失败'); }
    finally { setBusy(false); }
  };
  const save = (event: React.FormEvent) => {
    event.preventDefault();
    action(async () => {
      changed(await api.savePersonalModel(form, editing || undefined));
      setForm(emptyForm); setEditing(undefined); setStatus('模型已保存');
    });
  };
  const edit = (model: ConfiguredModel) => {
    setEditing(model.id); setForm({ ...emptyForm, ...model, base_url: model.base_url || '', api_key: '', auth_mode: model.auth_mode || 'api_key' });
    setError(''); setStatus('');
  };
  // Explicit payload fields prevent read-only metadata from being sent back.
  const field = (key: keyof typeof emptyForm, value: string | boolean) => setForm(previous => ({ ...previous, [key]: value }));
  return <dialog ref={dialog} aria-label="模型设置" className="model-settings-dialog m-auto w-[calc(100%-2rem)] max-w-3xl rounded-2xl border border-gray-200 bg-white p-0 text-gray-800 shadow-xl backdrop:bg-black/30"
    onCancel={event => { event.preventDefault(); if (!busy) onClose(); }}>
    <div className="flex max-h-[90dvh] flex-col">
      <header className="flex shrink-0 items-center justify-between border-b px-5 py-4">
        <div><h2 className="text-lg font-bold">模型设置</h2><p className="mt-1 text-xs text-gray-500">支持 Anthropic 兼容协议。个人默认仅影响新会话。</p></div>
        <button type="button" aria-label="关闭模型设置" disabled={busy} onClick={onClose} className="rounded-lg px-3 py-2 hover:bg-gray-100">×</button>
      </header>
      <div className="min-h-0 overflow-y-auto p-4 sm:p-5">
        {error && <p role="alert" className="mb-3 break-words rounded-lg bg-red-50 p-3 text-sm text-red-700">{error}</p>}
        {status && <p role="status" className="mb-3 rounded-lg bg-green-50 p-3 text-sm text-green-700">{status}</p>}
        {loading && <p>正在加载模型…</p>}
        {settings && <>
          {settings.warning && <p className="mb-3 text-sm text-amber-700">{settings.warning}</p>}
          <label className="mb-5 block text-sm font-semibold">新会话默认模型
            <select aria-label="新会话默认模型" value={settings.personal_default || ''} disabled={busy}
              onChange={event => { const value = event.target.value; action(async () => { changed(await api.setDefaultModel(value || null)); setStatus('默认模型已更新，已有会话保持不变'); }); }}
              className="mt-2 w-full min-w-0 rounded-lg border bg-white px-3 py-2 font-normal">
              <option value="">继承默认（{settings.models.find(m => m.id === settings.inherited_default)?.label || settings.inherited_default}）</option>
              {settings.models.filter(m => m.enabled !== false).map(m => <option key={m.id} value={m.id}>{m.label} · {sourceName(m.source)}</option>)}
            </select>
          </label>
          <ul aria-label="可用模型" className="space-y-3">
            {settings.models.map(model => <li key={model.id} className="rounded-xl border border-gray-200 p-3">
              <div className="min-w-0 break-words text-sm font-semibold">{model.label} <span className="text-xs font-normal text-gray-500">{sourceName(model.source)}{model.id === settings.default ? ' · 当前默认' : ''}{model.enabled === false ? ' · 已停用' : ''}</span></div>
              <p className="mt-1 break-all text-xs text-gray-500">{model.model}</p>
              {model.source === 'personal' && <p className="mt-1 break-all text-xs text-gray-500">{model.base_url} · {model.has_api_key ? '密钥已保存' : '未配置密钥'}</p>}
              <div className="mt-2 flex flex-wrap gap-2 text-xs">
                {model.enabled !== false && <button type="button" disabled={busy} className="rounded-lg border px-3 py-2" onClick={() => action(async () => { const result = await api.testModel(model.id); setStatus(result.message); })}>测试连接（少量 Token）</button>}
                {model.source === 'personal' && <>
                  <button type="button" disabled={busy} className="rounded-lg border px-3 py-2" onClick={() => edit(model)}>编辑</button>
                  <button type="button" disabled={busy} className="rounded-lg border px-3 py-2" onClick={() => action(async () => {
                    changed(await api.savePersonalModel({ ...emptyForm, ...model, api_key: '', enabled: model.enabled === false }, model.id));
                    setStatus(model.enabled === false ? '模型已启用' : '模型已停用；已指定该模型的会话需要重新选择模型');
                  })}>{model.enabled === false ? '启用' : '停用'}</button>
                  <button type="button" disabled={busy} className="rounded-lg px-3 py-2 text-red-600" onClick={() => {
                    if (window.confirm(`删除个人模型「${model.label}」？使用它的会话需要重新选择模型。`)) action(async () => { changed(await api.deletePersonalModel(model.id)); if (editing === model.id) setEditing(undefined); setStatus('模型已删除'); });
                  }}>删除</button>
                </>}
              </div>
            </li>)}
          </ul>
          {editing === undefined ? <button type="button" disabled={busy} onClick={() => { setEditing(null); setForm(emptyForm); setStatus(''); }} className="mt-4 rounded-lg bg-gray-800 px-4 py-2 text-sm font-semibold text-white">添加个人模型</button> : <form onSubmit={save} className="mt-5 space-y-3 rounded-xl border bg-gray-50 p-4">
            <h3 className="font-bold">{editing ? '编辑个人模型' : '添加个人模型'}</h3>
            {([['label', '显示名称', '我的模型'], ['model', '模型 ID', 'provider-model-name'], ['base_url', 'Base URL', 'https://example.com/anthropic'], ['small_fast_model', '快速模型 ID（可选）', '留空使用相同模型']] as const).map(([key, label, placeholder]) =>
              <label key={key} className="block text-sm">{label}<input aria-label={label} required={key !== 'small_fast_model'} value={form[key]} onChange={event => field(key, event.target.value)} placeholder={placeholder} maxLength={key === 'base_url' ? 2048 : 200} className="mt-1 w-full min-w-0 rounded-lg border bg-white px-3 py-2" /></label>)}
            <label className="block text-sm">认证方式<select aria-label="认证方式" value={form.auth_mode} onChange={event => field('auth_mode', event.target.value)} className="mt-1 w-full rounded-lg border bg-white px-3 py-2"><option value="api_key">API Key（x-api-key）</option><option value="bearer">Bearer Token</option></select></label>
            <label className="block text-sm">API Key<input aria-label="模型 API Key" type="password" autoComplete="new-password" required={!editing} value={form.api_key} onChange={event => field('api_key', event.target.value)} placeholder={editing ? '留空保留原密钥；修改地址需重新填写' : '填写个人模型密钥'} className="mt-1 w-full rounded-lg border bg-white px-3 py-2" /></label>
            <p className="text-xs text-gray-500">密钥仅在保存时发送，保存后不会回显。测试连接与保存分开，测试成功不代表支持完整 Agent 能力。</p>
            <div className="flex gap-2"><button type="submit" disabled={busy} className="rounded-lg bg-gray-800 px-4 py-2 text-sm text-white disabled:opacity-50">{busy ? '处理中…' : '保存模型'}</button><button type="button" disabled={busy} onClick={() => { setEditing(undefined); setForm(emptyForm); }} className="rounded-lg border px-4 py-2 text-sm">取消编辑</button></div>
          </form>}
        </>}
      </div>
    </div>
  </dialog>;
}
