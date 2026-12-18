import React, { useState, useEffect, useRef } from 'react';
import { ViewType, ChatSession, Project } from '../types';
import { getAssetUrl } from '../config';
import { api, NavigationSearchResult } from '../services/api';
import { copyText } from '../utils/clipboard';
import Brand from './Brand';
import ModelSettingsModal from './ModelSettingsModal';

const SIDEBAR_COLLAPSE_STORAGE_KEY = 'eido_sidebar_collapse_v1';

interface SidebarCollapsePreferences {
  projectsCollapsed: boolean;
  unassignedCollapsed: boolean;
  expandedProjectIds: string[];
  collapsedProjectIds: string[];
}

const DEFAULT_COLLAPSE_PREFERENCES: SidebarCollapsePreferences = {
  projectsCollapsed: false,
  unassignedCollapsed: false,
  expandedProjectIds: [],
  collapsedProjectIds: [],
};

function loadCollapsePreferences(): SidebarCollapsePreferences {
  try {
    const stored = window.localStorage.getItem(SIDEBAR_COLLAPSE_STORAGE_KEY);
    if (!stored) return DEFAULT_COLLAPSE_PREFERENCES;
    const parsed = JSON.parse(stored) as Partial<SidebarCollapsePreferences>;
    return {
      projectsCollapsed: parsed.projectsCollapsed === true,
      unassignedCollapsed: parsed.unassignedCollapsed === true,
      expandedProjectIds: Array.isArray(parsed.expandedProjectIds)
        ? parsed.expandedProjectIds.filter((id): id is string => typeof id === 'string')
        : [],
      collapsedProjectIds: Array.isArray(parsed.collapsedProjectIds)
        ? parsed.collapsedProjectIds.filter((id): id is string => typeof id === 'string')
        : [],
    };
  } catch {
    return DEFAULT_COLLAPSE_PREFERENCES;
  }
}

function setProjectSessionsExpanded(
  preferences: SidebarCollapsePreferences,
  projectId: string,
  expanded: boolean,
): SidebarCollapsePreferences {
  return {
    ...preferences,
    expandedProjectIds: expanded
      ? [...preferences.expandedProjectIds.filter(id => id !== projectId), projectId]
      : preferences.expandedProjectIds.filter(id => id !== projectId),
    collapsedProjectIds: expanded
      ? preferences.collapsedProjectIds.filter(id => id !== projectId)
      : [...preferences.collapsedProjectIds.filter(id => id !== projectId), projectId],
  };
}

function CollapseChevron({ expanded }: { expanded: boolean }) {
  return (
    <svg
      className={`h-3.5 w-3.5 transition-transform ${expanded ? 'rotate-90' : ''}`}
      fill="none"
      stroke="currentColor"
      viewBox="0 0 24 24"
      aria-hidden="true"
    >
      <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M9 5l7 7-7 7" />
    </svg>
  );
}

function formatSessionTime(timestamp: number): string {
  const date = new Date(timestamp);
  if (Number.isNaN(date.getTime())) return '';
  const now = new Date();
  const sameDay = date.getFullYear() === now.getFullYear()
    && date.getMonth() === now.getMonth()
    && date.getDate() === now.getDate();
  if (sameDay) return date.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false });
  if (date.getFullYear() === now.getFullYear()) {
    return date.toLocaleDateString('zh-CN', { month: '2-digit', day: '2-digit' });
  }
  return date.toLocaleDateString('zh-CN', { year: '2-digit', month: '2-digit', day: '2-digit' });
}

function fullSessionTime(timestamp: number): string {
  const date = new Date(timestamp);
  return Number.isNaN(date.getTime()) ? '' : date.toLocaleString('zh-CN', { hour12: false });
}

interface SidebarProps {
  activeView: ViewType;
  onNavigate: (view: ViewType) => void;
  sessions: ChatSession[];
  projects: Project[];
  activeProjectId: string | null;
  activeSessionId: string | null;
  runningSessionIds?: Set<string>;
  onSelectSession: (id: string) => void;
  onNewChat: () => void;
  onNewProject: () => void;
  onSelectProject: (id: string) => void;
  onDeleteSession: (id: string) => void;
  /** 当前登录用户（来自 /api/v1/auth/me） */
  currentUser: { user_id: string; username: string };
  /** 登出：清本地会话并跳转后端 /auth/logout。 */
  onLogout: () => void;
}

function avatarInitial(name: string): string {
  const t = name.trim();
  if (!t) return '?';
  const first = [...t][0];
  return first.toUpperCase();
}

const Sidebar: React.FC<SidebarProps> = ({
  activeView,
  onNavigate,
  sessions,
  projects,
  activeProjectId,
  activeSessionId,
  runningSessionIds = new Set(),
  onSelectSession,
  onNewChat,
  onNewProject,
  onSelectProject,
  onDeleteSession,
  currentUser,
  onLogout,
}) => {
  const displayName = currentUser.username?.trim() || currentUser.user_id || '用户';
  const [userMenuOpen, setUserMenuOpen] = useState(false);
  const [modelSettingsOpen, setModelSettingsOpen] = useState(false);
  const [apiKey, setApiKey] = useState('');
  const [apiKeyStatus, setApiKeyStatus] = useState('');
  const [apiKeyLoading, setApiKeyLoading] = useState(false);
  const [exampleStatus, setExampleStatus] = useState('');
  const apiKeyDialog = useRef<HTMLDialogElement>(null);

  async function showApiKey() {
    setUserMenuOpen(false);
    setApiKey('');
    setApiKeyStatus('');
    setExampleStatus('');
    setApiKeyLoading(true);
    apiKeyDialog.current?.showModal();
    try {
      const key = await api.getApiKey();
      if (apiKeyDialog.current?.open) setApiKey(key);
    } catch (error) {
      setApiKeyStatus(error instanceof Error ? error.message : '获取 API Key 失败');
    } finally {
      setApiKeyLoading(false);
    }
  }

  async function copyApiKey() {
    if (!apiKey) {
      setApiKeyStatus('请选择密钥并手动复制');
      return;
    }
    // 弹窗里的可见输入框是最可靠的目标：showModal() 下弹窗内不处于 inert 状态，
    // 且选中状态对用户可见，即使浏览器拒绝脚本复制也能直接按 Ctrl+C。
    const input = apiKeyDialog.current?.querySelector<HTMLInputElement>('input[aria-label="API Key"]') ?? null;
    let ok = false;
    if (input) {
      input.focus();
      input.select();
      try {
        ok = document.execCommand('copy');
      } catch {
        ok = false;
      }
    }
    if (!ok) ok = await copyText(apiKey);
    if (!ok && input) {
      input.focus();
      input.select();
    }
    setApiKeyStatus(ok ? '已复制' : '已选中，请按 Ctrl+C（Mac 为 ⌘+C）复制');
  }

  // 弹窗中的 curl 示例：<EIDO_HOST> 由用户替换为实际部署地址（含端口），
  // 重点是接口协议本身：X-EIDO-API-Key 鉴权、system/user 消息、SSE 流式响应。
  const chatCurlExample = apiKey
    ? [
        `curl -N -X POST 'http://<EIDO_HOST>/ai-eido/api/v1/chat/completions' \\`,
        `  -H 'Content-Type: application/json' \\`,
        `  -H 'X-EIDO-API-Key: ${apiKey}' \\`,
        `  -d '{`,
        `    "messages": [`,
        `      {"role": "system", "content": "你是一个简洁的助手。"},`,
        `      {"role": "user", "content": "你好，介绍一下你自己。"}`,
        `    ]`,
        `  }'`,
      ].join('\n')
    : '';

  async function copyChatExample() {
    const ok = await copyText(chatCurlExample);
    setExampleStatus(ok ? '示例已复制' : '复制失败，请手动选择示例文本');
  }
  const [collapsePreferences, setCollapsePreferences] = useState<SidebarCollapsePreferences>(loadCollapsePreferences);
  const userMenuRef = useRef<HTMLDivElement>(null);
  const searchRef = useRef<HTMLDivElement>(null);
  const [searchQuery, setSearchQuery] = useState('');
  const [searchResult, setSearchResult] = useState<NavigationSearchResult | null>(null);
  const [searchLoading, setSearchLoading] = useState(false);

  useEffect(() => {
    try {
      window.localStorage.setItem(SIDEBAR_COLLAPSE_STORAGE_KEY, JSON.stringify(collapsePreferences));
    } catch {
      // localStorage may be unavailable in private/restricted browser contexts.
    }
  }, [collapsePreferences]);

  useEffect(() => {
    if (!userMenuOpen) return;
    const onDocMouseDown = (e: MouseEvent) => {
      if (userMenuRef.current && !userMenuRef.current.contains(e.target as Node)) {
        setUserMenuOpen(false);
      }
    };
    document.addEventListener('mousedown', onDocMouseDown);
    return () => document.removeEventListener('mousedown', onDocMouseDown);
  }, [userMenuOpen]);

  useEffect(() => {
    const query = searchQuery.trim();
    if (!query) {
      setSearchResult(null);
      setSearchLoading(false);
      return;
    }
    let cancelled = false;
    setSearchLoading(true);
    const timer = window.setTimeout(async () => {
      try {
        const result = await api.searchNavigation(query);
        if (!cancelled) setSearchResult(result);
      } catch {
        if (!cancelled) setSearchResult({ projects: [], sessions: [] });
      } finally {
        if (!cancelled) setSearchLoading(false);
      }
    }, 250);
    return () => { cancelled = true; window.clearTimeout(timer); };
  }, [searchQuery]);

  useEffect(() => {
    if (!searchQuery) return;
    const onDocMouseDown = (event: MouseEvent) => {
      if (searchRef.current && !searchRef.current.contains(event.target as Node)) {
        setSearchQuery('');
        setSearchResult(null);
      }
    };
    document.addEventListener('mousedown', onDocMouseDown);
    return () => document.removeEventListener('mousedown', onDocMouseDown);
  }, [searchQuery]);

  const NavItem = ({
    view,
    label,
    iconPath,
    icon,
  }: {
    view: ViewType;
    label: string;
    iconPath?: string;
    icon?: React.ReactNode;
  }) => (
    <button
      type="button"
      onClick={() => onNavigate(view)}
      aria-current={activeView === view ? "page" : undefined}
      className={`flex items-center space-x-3 px-4 py-2 rounded-lg transition-all w-full text-left ${activeView === view ? 'bg-gray-200 text-gray-900' : 'hover:bg-gray-100 text-gray-600'
        }`}
    >
      <span className="w-5 h-5 shrink-0 flex items-center justify-center text-current">
        {iconPath ? <img src={iconPath} alt="" className="w-5 h-5 object-contain" /> : icon}
      </span>
      <span className="font-semibold">{label}</span>
    </button>
  );


  const unassignedSessions = sessions.filter(session => !session.projectId);
  const knownProjectIds = new Set(projects.map(project => project.id));
  const unavailableProjectSessions = sessions.filter(
    session => Boolean(session.projectId) && !knownProjectIds.has(session.projectId as string)
  );
  const projectsExpanded = !collapsePreferences.projectsCollapsed;
  const unassignedExpanded = !collapsePreferences.unassignedCollapsed;

  const toggleProjects = () => {
    setCollapsePreferences(previous => ({
      ...previous,
      projectsCollapsed: !previous.projectsCollapsed,
    }));
  };

  const toggleUnassigned = () => {
    setCollapsePreferences(previous => ({
      ...previous,
      unassignedCollapsed: !previous.unassignedCollapsed,
    }));
  };

  const toggleProjectSessions = (projectId: string, expanded: boolean) => {
    setCollapsePreferences(previous => setProjectSessionsExpanded(previous, projectId, !expanded));
  };

  const selectProject = (projectId: string) => {
    setCollapsePreferences(previous => setProjectSessionsExpanded(previous, projectId, true));
    onSelectProject(projectId);
  };

  return (
    <>
    <aside className="w-64 flex-shrink-0 border-r border-gray-200 bg-white flex flex-col h-full">
      {/* ---- Top: logo + new chat + nav (shrink-0) ---- */}
      <div className="sidebar-header p-6 pb-2 shrink-0">
        <div className="sidebar-brand mb-8"><Brand /></div>

        <button
          type="button"
          onClick={onNewChat}
          className="w-full font-semibold py-2.5 px-4 rounded-xl transition-all flex items-center justify-center space-x-2 mb-6 bg-white border border-gray-200 text-gray-800 hover:!bg-gray-50 hover:!border-gray-300"
        >
          <span>+</span>
          <span>新建会话</span>
        </button>

        <nav className="space-y-1 mb-4">
          <NavItem view={ViewType.HOME} label="探索发现" iconPath={getAssetUrl('/images/side/探索发现.png')} />
          <NavItem view={ViewType.SKILLS} label="我的技能" iconPath={getAssetUrl('/images/side/我的技能.png')} />
          <NavItem
            view={ViewType.TOOLS}
            label="我的工具"
            icon={<svg className="h-5 w-5" fill="none" stroke="currentColor" viewBox="0 0 24 24" aria-hidden><path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M14.7 6.3a4 4 0 0 0-5 5l-6.4 6.4a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l6.4-6.4a4 4 0 0 0 5-5l-2.4 2.4-3-3 2.4-2.4Z" /></svg>}
          />
          <NavItem
            view={ViewType.SCHEDULED_TASKS}
            label="自动任务"
            icon={
              <svg className="w-5 h-5" fill="none" stroke="currentColor" viewBox="0 0 24 24" aria-hidden>
                <path
                  strokeLinecap="round"
                  strokeLinejoin="round"
                  strokeWidth={2}
                  d="M12 8v4l3 3m6-3a9 9 0 11-18 0 9 9 0 0118 0z"
                />
              </svg>
            }
          />
        </nav>

        <div ref={searchRef} className="relative mb-3">
          <div className="flex items-center rounded-xl border border-gray-200 bg-gray-50 px-3 focus-within:border-gray-300 focus-within:bg-white">
            <svg className="h-4 w-4 shrink-0 text-gray-400" fill="none" stroke="currentColor" viewBox="0 0 24 24" aria-hidden><path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="m21 21-4.35-4.35m1.35-5.15a6.5 6.5 0 1 1-13 0 6.5 6.5 0 0 1 13 0Z" /></svg>
            <input value={searchQuery} onChange={event => setSearchQuery(event.target.value)} onKeyDown={event => { if (event.key === 'Escape') setSearchQuery(''); }} placeholder="搜索项目和会话" aria-label="搜索项目和会话" className="min-w-0 flex-1 bg-transparent px-2 py-2 text-xs text-gray-700 outline-none placeholder:text-gray-400" />
            {searchLoading ? <span className="h-3 w-3 animate-spin rounded-full border border-gray-300 border-t-gray-600" /> : null}
          </div>
          {searchQuery.trim() ? (
            <div className="absolute left-0 right-0 top-full z-50 mt-1 max-h-80 overflow-y-auto rounded-xl border border-gray-200 bg-white p-1.5 shadow-xl">
              {(searchResult?.projects.length || 0) > 0 ? <div className="px-2 pb-1 pt-1 text-[10px] font-bold uppercase tracking-wider text-gray-400">项目</div> : null}
              {searchResult?.projects.map(project => <button key={project.id} onClick={() => { selectProject(project.id); setSearchQuery(''); setSearchResult(null); }} className="flex w-full items-center gap-2 rounded-lg px-2 py-2 text-left hover:bg-gray-100"><span>📁</span><span className="min-w-0 flex-1 truncate text-xs font-bold text-gray-700">{project.name}</span><span className="text-[10px] text-gray-400">{project.session_count}</span></button>)}
              {(searchResult?.sessions.length || 0) > 0 ? <div className="px-2 pb-1 pt-2 text-[10px] font-bold uppercase tracking-wider text-gray-400">会话</div> : null}
              {searchResult?.sessions.map(session => <button key={session.id} onClick={() => { onSelectSession(session.id); setSearchQuery(''); setSearchResult(null); }} className="block w-full rounded-lg px-2 py-2 text-left hover:bg-gray-100"><div className="flex items-center gap-2"><span className="min-w-0 flex-1 truncate text-xs font-bold text-gray-700">{session.title}</span><span className="text-[10px] text-gray-400">{formatSessionTime(Date.parse(session.updated_at))}</span></div>{session.match_snippet ? <div className="mt-1 truncate text-[10px] text-gray-400">{session.match_snippet}</div> : null}</button>)}
              {!searchLoading && searchResult && searchResult.projects.length === 0 && searchResult.sessions.length === 0 ? <div className="px-3 py-5 text-center text-xs text-gray-400">没有匹配结果</div> : null}
            </div>
          ) : null}
        </div>

        <div className="flex items-center justify-between gap-1 px-2">
          <button
            type="button"
            onClick={toggleProjects}
            aria-expanded={projectsExpanded}
            aria-controls="sidebar-projects-section"
            className="flex min-w-0 flex-1 items-center gap-1.5 rounded-md py-1 text-left text-xs font-bold uppercase tracking-wider text-gray-500 hover:text-gray-800 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-gray-300"
            title={projectsExpanded ? '折叠项目' : '展开项目'}
          >
            <CollapseChevron expanded={projectsExpanded} />
            <span>项目</span>
            <span className="rounded-full bg-gray-100 px-1.5 py-0.5 text-[10px] leading-none text-gray-500" aria-label={`${projects.length} 个项目`}>
              {projects.length}
            </span>
          </button>
          <button
            type="button"
            onClick={onNewProject}
            className="flex h-6 w-6 items-center justify-center rounded-md text-gray-400 hover:bg-gray-100 hover:text-gray-700"
            title="新建项目"
            aria-label="新建项目"
          >
            +
          </button>
        </div>
      </div>

      {/* ---- Middle: projects + grouped sessions ---- */}
      <div className="sidebar-content custom-scrollbar min-h-0 flex-1 space-y-1 overflow-y-auto px-6 pb-3">
        {projectsExpanded ? (
          <div id="sidebar-projects-section">
            {projects.length === 0 ? (
              <button type="button" onClick={onNewProject} className="w-full rounded-lg px-3 py-3 text-left text-xs text-gray-400 hover:bg-gray-50 hover:text-gray-600">
                暂无项目，点击创建
              </button>
            ) : projects.map(project => {
              const projectSessions = sessions.filter(session => session.projectId === project.id);
              const projectSessionsExpanded = collapsePreferences.collapsedProjectIds.includes(project.id)
                ? false
                : collapsePreferences.expandedProjectIds.includes(project.id) || activeProjectId === project.id;
              const projectActive = activeProjectId === project.id && activeView === ViewType.PROJECT;
              const projectSessionsId = `sidebar-project-sessions-${project.id}`;
              return (
                <div key={project.id} className="mb-1">
                  <div className={`flex w-full items-center rounded-lg transition-colors ${projectActive ? 'bg-gray-200 text-gray-900' : 'text-gray-600 hover:bg-gray-100'}`}>
                    <button
                      type="button"
                      onClick={() => toggleProjectSessions(project.id, projectSessionsExpanded)}
                      aria-expanded={projectSessionsExpanded}
                      aria-controls={projectSessionsId}
                      aria-label={`${projectSessionsExpanded ? '折叠' : '展开'}“${project.name}”中的 ${projectSessions.length} 个会话`}
                      className="ml-1 flex h-7 w-7 shrink-0 items-center justify-center rounded-md text-gray-400 hover:bg-gray-200/70 hover:text-gray-700 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-gray-300"
                    >
                      <CollapseChevron expanded={projectSessionsExpanded} />
                    </button>
                    <button
                      type="button"
                      onClick={() => selectProject(project.id)}
                      className="flex min-w-0 flex-1 items-center gap-2 py-2 pl-0.5 pr-3 text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-gray-300"
                    >
                      <span className="text-sm">{project.archived_at ? '📦' : (projectSessionsExpanded ? '📂' : '📁')}</span>
                      <span className="min-w-0 flex-1 truncate text-sm font-semibold">
                        {project.name}{project.archived_at ? '（已归档）' : ''}
                      </span>
                      <span className="text-[10px] font-bold text-gray-400" aria-label={`${projectSessions.length} 个会话`}>
                        {projectSessions.length}
                      </span>
                    </button>
                  </div>
                  {projectSessionsExpanded ? (
                    <div id={projectSessionsId} className="ml-4 mt-1 space-y-0.5 border-l border-gray-200 pl-2">
                      {projectSessions.length === 0 ? (
                        <div className="px-2 py-2 text-[11px] text-gray-400">暂无会话</div>
                      ) : projectSessions.map(session => (
                        <div
                          key={session.id}
                          onClick={() => onSelectSession(session.id)}
                          className={`group flex cursor-pointer items-center rounded-lg px-2 py-1.5 ${activeSessionId === session.id ? 'bg-gray-200 text-gray-900' : 'text-gray-500 hover:bg-gray-100'}`}
                        >
                          <span className="min-w-0 flex-1 truncate text-xs font-medium">{session.title}</span>
                          {runningSessionIds.has(session.id) && <span className="ml-1 h-1.5 w-1.5 shrink-0 animate-pulse rounded-full bg-emerald-500" title="执行中" />}
                          <time dateTime={new Date(session.updatedAt).toISOString()} title={fullSessionTime(session.updatedAt)} className="ml-1 shrink-0 text-[9px] text-gray-400">{formatSessionTime(session.updatedAt)}</time>
                          <button
                            type="button"
                            onClick={(event) => { event.stopPropagation(); onDeleteSession(session.id); }}
                            className="p-1 opacity-0 transition-opacity hover:text-red-500 group-hover:opacity-100"
                            title="删除会话"
                          >
                            ×
                          </button>
                        </div>
                      ))}
                    </div>
                  ) : null}
                </div>
              );
            })}

            {unavailableProjectSessions.length > 0 ? (
              <div className="mt-3 rounded-xl border border-amber-100 bg-amber-50/70 py-1">
                <div className="px-3 py-2 text-[10px] font-bold text-amber-700">项目列表暂不可用</div>
                {unavailableProjectSessions.map(session => (
                  <div
                    key={session.id}
                    onClick={() => onSelectSession(session.id)}
                    className={`group flex cursor-pointer items-center rounded-lg px-3 py-2 ${activeSessionId === session.id ? 'bg-amber-100 text-gray-900' : 'text-gray-600 hover:bg-amber-100/70'}`}
                  >
                    <span className="min-w-0 flex-1 truncate text-xs font-medium">{session.title}</span>
                    {runningSessionIds.has(session.id) && <span className="ml-1 h-1.5 w-1.5 shrink-0 animate-pulse rounded-full bg-emerald-500" title="执行中" />}
                    <time dateTime={new Date(session.updatedAt).toISOString()} title={fullSessionTime(session.updatedAt)} className="ml-1 shrink-0 text-[9px] text-gray-400">{formatSessionTime(session.updatedAt)}</time>
                    <button
                      type="button"
                      onClick={(event) => { event.stopPropagation(); onDeleteSession(session.id); }}
                      className="p-1 opacity-0 transition-opacity hover:text-red-500 group-hover:opacity-100"
                      title="删除会话"
                    >
                      ×
                    </button>
                  </div>
                ))}
              </div>
            ) : null}
          </div>
        ) : null}

        <button
          type="button"
          onClick={toggleUnassigned}
          aria-expanded={unassignedExpanded}
          aria-controls="sidebar-unassigned-sessions"
          className="flex w-full items-center gap-1.5 rounded-md px-2 pb-1 pt-4 text-left text-xs font-bold uppercase tracking-wider text-gray-500 hover:text-gray-800 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-gray-300"
          title={unassignedExpanded ? '折叠对话' : '展开对话'}
        >
          <CollapseChevron expanded={unassignedExpanded} />
          <span>对话</span>
          <span className="rounded-full bg-gray-100 px-1.5 py-0.5 text-[10px] leading-none text-gray-500" aria-label={`${unassignedSessions.length} 个会话`}>
            {unassignedSessions.length}
          </span>
        </button>
        {unassignedExpanded ? (
          <div id="sidebar-unassigned-sessions">
            {unassignedSessions.length === 0 ? (
              <div className="px-3 py-3 text-xs italic text-gray-400">暂无会话</div>
            ) : unassignedSessions.map(session => (
              <div
                key={session.id}
                className={`group flex cursor-pointer items-center justify-between rounded-lg px-3 py-2 transition-all ${activeSessionId === session.id ? 'bg-gray-200 text-gray-900' : 'text-gray-600 hover:bg-gray-100'}`}
                onClick={() => onSelectSession(session.id)}
              >
                <div className="min-w-0 flex-1 truncate text-sm font-medium">{session.title}</div>
                {runningSessionIds.has(session.id) && <span className="ml-1 h-1.5 w-1.5 shrink-0 animate-pulse rounded-full bg-emerald-500" title="执行中" />}
                <time dateTime={new Date(session.updatedAt).toISOString()} title={fullSessionTime(session.updatedAt)} className="ml-2 shrink-0 text-[10px] text-gray-400">{formatSessionTime(session.updatedAt)}</time>
                <button
                  type="button"
                  onClick={(event) => { event.stopPropagation(); onDeleteSession(session.id); }}
                  className="p-1 opacity-0 transition-opacity hover:text-red-500 group-hover:opacity-100"
                  title="删除会话"
                >
                  <svg className="h-3.5 w-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path strokeLinecap="round" strokeLinejoin="round" strokeWidth="2" d="M6 18L18 6M6 6l12 12" /></svg>
                </button>
              </div>
            ))}
          </div>
        ) : null}
      </div>

      <dialog
        ref={apiKeyDialog}
        aria-labelledby="api-key-title"
        className="m-auto w-[calc(100%-2rem)] max-w-lg rounded-xl border border-gray-200 bg-white p-5 shadow-lg backdrop:bg-black/30"
        onClose={() => { setApiKey(''); setExampleStatus(''); }}
      >
        <h2 id="api-key-title" className="text-base font-semibold text-gray-900">API Key</h2>
        {apiKey && (
          <input
            aria-label="API Key"
            value={apiKey}
            readOnly
            onFocus={(event) => event.currentTarget.select()}
            className="mt-3 w-full rounded border border-gray-200 p-2 font-mono text-sm"
          />
        )}
        <p role="status" className="mt-2 text-sm text-gray-600">
          {apiKeyLoading ? '正在获取 API Key…' : apiKeyStatus}
        </p>
        {apiKey && (
          <div className="mt-4">
            <div className="flex items-center justify-between">
              <h3 className="text-xs font-semibold uppercase tracking-wide text-gray-500">Chat 调用示例</h3>
              <button
                type="button"
                onClick={copyChatExample}
                className="text-xs text-gray-500 hover:text-gray-900"
              >
                复制示例
              </button>
            </div>
            <pre className="mt-2 max-h-64 overflow-auto rounded-lg bg-gray-900 p-3 text-[11px] leading-5 text-gray-100">
              <code>{chatCurlExample}</code>
            </pre>
            <p role="status" className="mt-1 text-xs text-gray-500">
              {exampleStatus || '将 <EIDO_HOST> 换成部署地址（含端口）；响应为 text/event-stream（SSE）；messages 支持 system / user，最后一条须为 user；model 省略时用服务端默认模型。'}
            </p>
          </div>
        )}
        <div className="mt-4 flex justify-end gap-2">
          <form method="dialog">
            <button className="rounded px-3 py-1.5 text-sm text-gray-700 hover:bg-gray-100">
              关闭
            </button>
          </form>
          {apiKey && (
            <button type="button" onClick={copyApiKey} className="rounded bg-gray-900 px-3 py-1.5 text-sm text-white">
              复制
            </button>
          )}
        </div>
      </dialog>

      {/* ---- Bottom: user section (shrink-0) ---- */}
      <div className="sidebar-account p-4 border-t border-gray-100 shrink-0">
        <div className="flex items-center gap-2 px-2 py-1">
          <div ref={userMenuRef} className="relative shrink-0">
            <button
              type="button"
              onClick={() => setUserMenuOpen((v) => !v)}
              aria-expanded={userMenuOpen}
              aria-haspopup="menu"
              title="账户"
              aria-label="账户"
              className="w-8 h-8 rounded-full bg-gray-200 flex items-center justify-center text-gray-600 font-bold text-sm outline-none ring-offset-2 hover:bg-gray-300 focus-visible:ring-2 focus-visible:ring-gray-400 transition-colors"
            >
              {avatarInitial(displayName)}
            </button>
            {userMenuOpen ? (
              <div
                role="menu"
                className="absolute bottom-full left-0 mb-1 z-50 min-w-[7.5rem] rounded-lg border border-gray-200 bg-white py-1 shadow-lg"
              >
                <button type="button" role="menuitem" className="w-full px-3 py-2 text-left text-sm text-gray-700 hover:bg-gray-50"
                  onClick={() => { setUserMenuOpen(false); setModelSettingsOpen(true); }}>模型设置</button>
                <button
                  type="button"
                  role="menuitem"
                  className="w-full px-3 py-2 text-left text-sm text-gray-700 hover:bg-gray-50"
                  onClick={showApiKey}
                  disabled={apiKeyLoading}
                >
                  API Key
                </button>
                <button
                  type="button"
                  role="menuitem"
                  className="w-full px-3 py-2 text-left text-sm font-semibold text-red-600 hover:bg-red-50"
                  onClick={() => {
                    setUserMenuOpen(false);
                    onLogout();
                  }}
                >
                  登出
                </button>
              </div>
            ) : null}
          </div>
          <div className="flex-1 min-w-0 truncate">
            <div className="text-sm font-semibold text-gray-800 truncate" title={displayName}>
              {displayName}
            </div>
            <div className="text-xs text-gray-500 truncate" title={currentUser.user_id}>
              {currentUser.user_id !== displayName ? currentUser.user_id : '已登录'}
            </div>
          </div>
        </div>
      </div>
    </aside>
    {modelSettingsOpen && <ModelSettingsModal onClose={() => setModelSettingsOpen(false)} />}
    </>
  );
};

export default Sidebar;
