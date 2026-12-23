import { Component, type ReactNode, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { CodexCache } from './storage/codexCache';
import { Cable, ChevronRight, Monitor, Orbit, RotateCw, Settings2, ShieldAlert, SquareTerminal } from 'lucide-react';
import {
  api,
  type ApprovalPolicy,
  type AuthStatus,
  type BridgeStatus,
  type ModelFamily,
  type PendingApproval,
  type PermissionSpec,
  type PermissionTier,
  type ProjectItem,
  type SettingsData,
} from './api/client';
import { ChatWorkbench } from './pages/ChatWorkbench';
import { AgentWorkbench } from './pages/AgentWorkbench';
import { useDesktopSelection } from './utils/desktopSelection';
import { agentApi, type AgentLink } from './api/agents';
import type { RemoteDraft } from './api/codex';
import { CodexWorkbench } from './pages/CodexWorkbench';
import { DesktopRemote } from './pages/DesktopRemote';
import { LockScreen, PocketMark } from './pages/LockScreen';
import { SettingsDrawer } from './pages/SettingsDrawer';
import { isTheme, readInitialTheme, syncTheme, THEME_KEY, type ThemeChoice } from './utils/theme';
import { UserManualModal } from './components/UserManualModal';
import {
  applyDisplayPrefs,
  loadDisplayPrefs,
  saveDisplayPrefs,
  type DisplayPrefs,
} from './utils/displayPrefs';
import { loadRemotePrefs, saveRemotePrefs, type RemotePrefs } from './utils/remotePrefs';
import './styles/shell.css';

const TABS = [
  { id: 'chat', label: '反重力', icon: Orbit },
  { id: 'codex', label: 'Codex', icon: SquareTerminal },
  { id: 'agents', label: 'Agent', icon: Cable },
  { id: 'desktop', label: '电脑遥控', icon: Monitor },
] as const;
type Tab = (typeof TABS)[number]['id'];

// Keep Antigravity and remote desktop usable if a new Codex event breaks rendering.
class CodexBoundary extends Component<{ children: ReactNode; onFailure: () => void }> {
  state = { failed: false };

  static getDerivedStateFromError() { return { failed: true }; }
  componentDidCatch() { this.props.onFailure(); }
  render() {
    if (!this.state.failed) return this.props.children;
    return (
      <div className="pocket-connecting" role="alert">
        <span>Codex 工作台显示异常</span>
        <button type="button" className="pocket-action" onClick={() => this.setState({ failed: false })}>
          <RotateCw size={16} /> 重新加载 Codex
        </button>
      </div>
    );
  }
}

function lastWorkbench(): Tab {
  try {
    return sessionStorage.getItem('agypocket-workbench') === 'codex' ? 'codex' : 'chat';
  } catch {
    return 'chat';
  }
}

const PERM_CYCLE: PermissionTier[] = ['auto', 'full', 'controlled', 'readonly'];
const APPROVAL_CYCLE: ApprovalPolicy[] = ['remote_smart', 'remote_all', 'desktop_only'];
const APPROVAL_LABELS: Record<ApprovalPolicy, string> = {
  remote_smart: '手机智能审批',
  remote_all: '手机全量审批',
  desktop_only: '仅电脑端审批',
};

interface BeforeInstallPromptEvent extends Event {
  prompt: () => Promise<void>;
  userChoice: Promise<{ outcome: 'accepted' | 'dismissed'; platform: string }>;
}

export function App() {
  const [auth, setAuth] = useState<AuthStatus | null>(null);
  const codexCache = useMemo(() => new CodexCache(auth?.codex_cache_scope || ''), [auth?.codex_cache_scope]);
  const [connectFailed, setConnectFailed] = useState(false);
  const [settings, setSettings] = useState<SettingsData | null>(null);
  const [permissionSpecs, setPermissionSpecs] = useState<PermissionSpec[]>([]);
  const [bridgeStatus, setBridgeStatus] = useState<BridgeStatus | null>(null);
  const [projects, setProjects] = useState<ProjectItem[]>([]);
  const [boundProjectId, setBoundProjectId] = useState<string>('');
  const [modelFamilies, setModelFamilies] = useState<ModelFamily[]>([]);
  const [modelsLoading, setModelsLoading] = useState(false);
  const [modelsError, setModelsError] = useState('');
  const [modelPickerOpen, setModelPickerOpen] = useState(false);
  const [pendingApprovals, setPendingApprovals] = useState<PendingApproval[]>([]);

  const [codexPending, setCodexPending] = useState(0);
  const [links, setLinks] = useState<AgentLink[]>([]);
  const [activeTab, setActiveTab] = useState<Tab>(lastWorkbench);
  const [desktopFullscreen, setDesktopFullscreen] = useState(false);
  const [remoteDraft, setRemoteDraft] = useState<RemoteDraft>();
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [manualOpen, setManualOpen] = useState(false);
  const [theme, setTheme] = useState<ThemeChoice>(readInitialTheme);
  const [displayPrefs, setDisplayPrefs] = useState<DisplayPrefs>(loadDisplayPrefs);
  const [remotePrefs, setRemotePrefs] = useState<RemotePrefs>(loadRemotePrefs);
  const [toast, setToast] = useState('');
  const [installPrompt, setInstallPrompt] = useState<BeforeInstallPromptEvent | null>(null);
  const chatBackHandlerRef = useRef<(() => boolean) | null>(null);
  const codexBackHandlerRef = useRef<(() => boolean) | null>(null);

  const registerChatBackHandler = useCallback((fn: () => boolean) => {
    chatBackHandlerRef.current = fn;
  }, []);

  const registerCodexBackHandler = useCallback((fn: () => boolean) => {
    codexBackHandlerRef.current = fn;
  }, []);

  const switchTab = (next: Tab) => {
    setDesktopFullscreen(false);
    setActiveTab(next);
    // A reload can return to either chat without opening remote desktop automatically.
    if (next !== 'desktop') {
      setRemoteDraft(undefined);
      try {
        sessionStorage.setItem('agypocket-workbench', next);
      } catch { /* Some WebViews disable storage. */ }
    }
  };

  useDesktopSelection('shell', (_, tab) => {
    setSettingsOpen(false);
    setManualOpen(false);
    setModelPickerOpen(false);
    switchTab(tab);
    return true;
  });

  useLayoutEffect(() => {
    const system = window.matchMedia('(prefers-color-scheme: dark)');
    const syncColor = () => syncTheme(theme, system.matches);
    syncColor();
    if (theme !== 'light dark') return;
    system.addEventListener?.('change', syncColor);
    return () => system.removeEventListener?.('change', syncColor);
  }, [theme]);

  useEffect(() => {
    applyDisplayPrefs(displayPrefs);
  }, [displayPrefs]);

  const handleChangeDisplayPrefs = useCallback((next: DisplayPrefs) => {
    setDisplayPrefs(next);
    saveDisplayPrefs(next);
    applyDisplayPrefs(next);
  }, []);

  const handleChangeRemotePrefs = useCallback((next: RemotePrefs) => {
    setRemotePrefs(next);
    saveRemotePrefs(next);
  }, []);

  const showToast = useCallback((msg: string) => {
    setToast(msg);
  }, []);

  useEffect(() => {
    const onPrompt = (e: Event) => {
      e.preventDefault();
      setInstallPrompt(e as BeforeInstallPromptEvent);
    };
    const onInstalled = () => {
      setInstallPrompt(null);
      showToast('AgyPocket 已成功添加到桌面');
    };
    window.addEventListener('beforeinstallprompt', onPrompt);
    window.addEventListener('appinstalled', onInstalled);
    return () => {
      window.removeEventListener('beforeinstallprompt', onPrompt);
      window.removeEventListener('appinstalled', onInstalled);
    };
  }, [showToast]);

  const handleInstallPwa = async () => {
    if (!installPrompt) return;
    await installPrompt.prompt();
    const choice = await installPrompt.userChoice;
    if (choice.outcome === 'accepted') {
      setInstallPrompt(null);
    }
  };

  useEffect(() => {
    if (!toast) return;
    const t = window.setTimeout(() => setToast(''), 2600);
    return () => window.clearTimeout(t);
  }, [toast]);

  const applyTheme = useCallback((next: ThemeChoice) => {
    setTheme(next);
    try {
      localStorage.setItem(THEME_KEY, next);
    } catch {
      // ignore
    }
  }, []);

  useEffect(() => {
    const fromDesktop = (event: Event) => {
      const choice: unknown = (event as CustomEvent).detail;
      if (isTheme(choice)) applyTheme(choice);
    };
    const fromTab = (event: StorageEvent) => {
      if (event.key === THEME_KEY) setTheme(isTheme(event.newValue) ? event.newValue : 'dark');
    };
    window.addEventListener('agypocket-native-theme', fromDesktop);
    window.addEventListener('storage', fromTab);
    return () => {
      window.removeEventListener('agypocket-native-theme', fromDesktop);
      window.removeEventListener('storage', fromTab);
    };
  }, [applyTheme]);

  const fetchModels = useCallback(async (force = false) => {
    setModelsLoading(true);
    try {
      const cat = await api.listModels(force);
      setModelFamilies(cat.families || []);
      const rawErr = (cat.error || '').trim().replace(/^获取模型列表失败[:：]\s*$/, '');
      setModelsError(rawErr);
    } catch (err) {
      setModelsError(err instanceof Error ? err.message : '拉取模型清单失败');
    } finally {
      setModelsLoading(false);
    }
  }, []);

  const refreshBridge = useCallback(async () => {
    try {
      const b = await api.getBridgeStatus();
      setBridgeStatus(b);
    } catch {
      // ignore
    }
  }, []);

  const refreshProjects = useCallback(async () => {
    try {
      const p = await api.listProjects();
      setProjects(p.projects || []);
      setBoundProjectId(p.bound_project_id || '');
    } catch {
      // ignore
    }
  }, []);

  const refreshAll = useCallback(async () => {
    setConnectFailed(false);
    try {
      const st = await api.authStatus();
      setAuth(st);
      if (st.authenticated) {
        const cfg = await api.getSettings();
        setSettings(cfg.settings);
        setPermissionSpecs(cfg.permission_tiers);
        setBridgeStatus(cfg.bridge || null);
        setProjects(cfg.projects?.projects || []);
        setBoundProjectId(cfg.projects?.bound_project_id || '');
        fetchModels(false);
      } else {
        setCodexPending(0);
        setPendingApprovals([]);
        setDesktopFullscreen(false);
        setRemoteDraft(undefined);
        setActiveTab(lastWorkbench());
      }
    } catch {
      setConnectFailed(true);
    }
  }, [fetchModels]);

  useEffect(() => {
    refreshAll();
  }, [refreshAll]);

  useEffect(() => {
    if (!auth?.authenticated) { setLinks([]); return; }
    let stopped = false;
    let busy = false;
    const load = async () => {
      if (document.hidden || busy) return;
      busy = true;
      try {
        const result = await agentApi.list();
        if (!stopped && Array.isArray(result?.agents)) {
          setLinks(result.agents);
          if (!result.agents.length) setActiveTab(tab => tab === 'agents' ? 'chat' : tab);
        }
      } catch { /* Older gateways can keep serving the built-in tabs. */ }
      finally { busy = false; }
    };
    void load();
    const timer = window.setInterval(load, 15000);
    document.addEventListener('visibilitychange', load);
    return () => {
      stopped = true;
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', load);
    };
  }, [auth?.authenticated]);

  // Sliding session renewal on foreground resume and every 30 minutes
  useEffect(() => {
    if (!auth?.authenticated) return;
    let lastRenewAt = Date.now();
    const maybeRenew = () => {
      const now = Date.now();
      if (now - lastRenewAt < 5 * 60 * 1000) return;
      lastRenewAt = now;
      api.renewSession().catch(() => {});
    };
    const onVisible = () => {
      if (document.visibilityState === 'visible') maybeRenew();
    };
    document.addEventListener('visibilitychange', onVisible);
    const timer = window.setInterval(maybeRenew, 30 * 60 * 1000);
    return () => {
      document.removeEventListener('visibilitychange', onVisible);
      window.clearInterval(timer);
    };
  }, [auth?.authenticated]);

  // Android WebView hardware/gesture Back key bridge: close top overlay first, else let Android show double-tap exit
  useEffect(() => {
    const win = window as unknown as { __agyPocketHandleBack?: () => 'handled' | 'exit' };
    win.__agyPocketHandleBack = () => {
      const questionClose = document.querySelector<HTMLButtonElement>('[data-codex-inbox] dialog[open] header .cx-icon');
      if (questionClose) {
        questionClose.click();
        return 'handled';
      }
      if (manualOpen) {
        setManualOpen(false);
        return 'handled';
      }
      if (!auth?.authenticated) return 'exit';
      if (activeTab === 'chat' && modelPickerOpen) {
        setModelPickerOpen(false);
        return 'handled';
      }
      if (settingsOpen) {
        setSettingsOpen(false);
        return 'handled';
      }
      if (activeTab === 'chat' && chatBackHandlerRef.current?.()) return 'handled';
      if (activeTab === 'codex' && settings?.codex_enabled !== false && codexBackHandlerRef.current?.()) return 'handled';
      if (activeTab === 'desktop' && desktopFullscreen) {
        setDesktopFullscreen(false);
        return 'handled';
      }
      return 'exit';
    };
    return () => {
      delete win.__agyPocketHandleBack;
    };
  }, [auth?.authenticated, activeTab, manualOpen, modelPickerOpen, settingsOpen, desktopFullscreen, settings?.codex_enabled]);

  const handleCyclePermission = async () => {
    if (!settings) return;
    const idx = PERM_CYCLE.indexOf(settings.default_permission_mode);
    const nextTier = PERM_CYCLE[(idx + 1) % PERM_CYCLE.length];
    try {
      const res = await api.updateSettings({ default_permission_mode: nextTier });
      setSettings(res.settings);
      const label = permissionSpecs.find((p) => p.id === nextTier)?.short_label || nextTier;
      showToast(`已切换权限为「${label}」`);
    } catch {
      showToast('切换权限失败');
    }
  };

  const handleCycleApprovalPolicy = async () => {
    if (!settings) return;
    const cur = settings.approval_policy || 'remote_smart';
    const idx = APPROVAL_CYCLE.indexOf(cur);
    const nextPol = APPROVAL_CYCLE[(idx + 1) % APPROVAL_CYCLE.length];
    try {
      const res = await api.updateSettings({ approval_policy: nextPol });
      setSettings(res.settings);
      showToast(`审批策略: ${APPROVAL_LABELS[nextPol]}`);
    } catch {
      showToast('切换审批策略失败');
    }
  };

  const handleDefaultModelChange = async (modelId: string) => {
    try {
      const res = await api.updateSettings({ model: modelId });
      setSettings(res.settings);
    } catch {
      showToast('保存默认模型失败');
    }
  };

  const resolveModelDisplay = (modelId: string) => {
    for (const fam of modelFamilies) {
      if (fam.default_model_id === modelId && fam.efforts.length === 0 && fam.planners.length === 0) {
        return fam.display_name;
      }
      const eff = fam.efforts.find((e) => e.model_id === modelId);
      if (eff) return eff.display_name;
      const pl = fam.planners.find((p) => p.model_id === modelId);
      if (pl) return pl.display_name;
    }
    return modelId;
  };

  if (!auth) {
    return (
      <div className="pocket-connecting" role="status">
        <PocketMark />
        <span>{connectFailed ? '无法连接电脑，请检查 AgyPocket 是否在线' : '正在连接 AgyPocket…'}</span>
        {connectFailed && (
          <button type="button" className="pocket-action" onClick={refreshAll}>
            <RotateCw size={16} /> 重试连接
          </button>
        )}
      </div>
    );
  }

  if (!auth.authenticated) {
    return (
      <>
        <LockScreen status={auth} onUnlocked={refreshAll} onOpenManual={() => setManualOpen(true)} />
        <UserManualModal open={manualOpen} onClose={() => setManualOpen(false)} />
      </>
    );
  }

  const isRemoteFullscreen = activeTab === 'desktop' && desktopFullscreen;
  const codexDisabled = settings?.codex_enabled === false;
  const counts = { chat: pendingApprovals.length, codex: codexDisabled ? 0 : codexPending, desktop: 0, agents: 0 };
  const visibleTabs = TABS.filter(t => t.id !== 'agents' || links.length > 0);
  const alerts = TABS.filter(({ id }) => id !== activeTab && counts[id] > 0);

  return (
    <div className="pocket-shell h-[100dvh] obsidian-bg flex flex-col overflow-hidden">
      {!isRemoteFullscreen && (
        <>
          <header className="pocket-header">
            <div className="pocket-brand" aria-label="AgyPocket">
              <PocketMark />
              <span>AgyPocket</span>
            </div>
            <nav className="pocket-tabs" data-extended={links.length > 0} aria-label="主界面切换">
              {visibleTabs.map(({ id, label, icon: Icon }) => (
                <button
                  key={id}
                  type="button"
                  aria-pressed={activeTab === id}
                  aria-controls={`workspace-${id}`}
                  onClick={() => switchTab(id)}
                >
                  <Icon size={17} aria-hidden="true" />
                  <span>{label}</span>
                  {counts[id] > 0 && (
                    <span className="pocket-badge" aria-label={`${counts[id]} 项待审批`}>
                      {counts[id] > 9 ? '9+' : counts[id]}
                    </span>
                  )}
                </button>
              ))}
            </nav>
            <button
              type="button"
              onClick={() => setSettingsOpen(true)}
              className="pocket-settings"
              aria-label="打开设置"
            >
              <Settings2 size={19} />
            </button>
          </header>
          {alerts.length > 0 && (
            <div className="pocket-alerts" role="status">
              {alerts.map(({ id, label }) => (
                <button type="button" key={id} onClick={() => switchTab(id)}>
                  <ShieldAlert size={16} />
                  <strong>{label} · {counts[id]} 项待审批</strong>
                  <span className="truncate">{id === 'chat' && pendingApprovals[0]?.summary}</span>
                  <span>去审批</span>
                  <ChevronRight size={15} />
                </button>
              ))}
            </div>
          )}
        </>
      )}

      {/* Keep both providers subscribed while the user moves between workspaces. */}
      <main className="flex-1 min-h-0 flex flex-col">
        <div id="workspace-chat" className={activeTab === 'chat' ? 'flex-1 min-h-0 flex flex-col' : 'hidden'}>
          <ChatWorkbench
            active={activeTab === 'chat'}
            permissionMode={settings?.default_permission_mode || 'auto'}
            approvalPolicy={settings?.approval_policy || 'remote_smart'}
            model={settings?.model || ''}
            preventSleep={settings?.prevent_sleep ?? true}
            bridgeStatus={bridgeStatus}
            projects={projects}
            boundProjectId={boundProjectId}
            modelFamilies={modelFamilies}
            modelsLoading={modelsLoading}
            modelsError={modelsError}
            modelPickerOpen={modelPickerOpen}
            onSetModelPickerOpen={setModelPickerOpen}
            onRefreshModels={() => fetchModels(true)}
            onDefaultModelChange={handleDefaultModelChange}
            onCyclePermission={handleCyclePermission}
            onCycleApprovalPolicy={handleCycleApprovalPolicy}
            onRefreshProjects={refreshProjects}
            onPendingApprovalsChange={setPendingApprovals}
            onSwitchToDesktop={() => switchTab('desktop')}
            onOpenSettings={() => setSettingsOpen(true)}
            onToast={showToast}
            registerBackHandler={registerChatBackHandler}
          />
        </div>
        <div id="workspace-codex" className={activeTab === 'codex' ? 'flex-1 min-h-0 flex flex-col' : 'hidden'}>
          {codexDisabled ? (
            <div className="pocket-connecting" role="status">
              <SquareTerminal size={32} />
              <span>电脑端已关闭 Codex 连接</span>
              <button type="button" className="pocket-action" onClick={refreshAll}>
                <RotateCw size={16} /> 刷新状态
              </button>
            </div>
          ) : (settings || connectFailed) ? (
            <CodexBoundary onFailure={() => {
              codexBackHandlerRef.current = null;
              setCodexPending(0);
            }}>
              <CodexWorkbench
                key={auth.codex_cache_scope || 'memory'}
                cache={codexCache}
                active={activeTab === 'codex'}
                quietQuestions={activeTab === 'desktop' || settingsOpen || modelPickerOpen || manualOpen}
                onRemote={draft => { setRemoteDraft(draft); switchTab('desktop'); }}
                onPendingChange={setCodexPending}
                registerBackHandler={registerCodexBackHandler}
                onToast={showToast}
              />
            </CodexBoundary>
          ) : (
            <div className="pocket-connecting" role="status">正在读取电脑端设置…</div>
          )}
        </div>
        {links.length > 0 && <div id="workspace-agents" className={activeTab === 'agents' ? 'flex-1 min-h-0 flex flex-col' : 'hidden'}>
          <AgentWorkbench active={activeTab === 'agents'} links={links} toast={showToast} />
        </div>}
        <div id="workspace-desktop" className={activeTab === 'desktop' ? 'flex-1 min-h-0 flex flex-col' : 'hidden'}>
          {activeTab === 'desktop' && (
            <DesktopRemote
              codexDraft={remoteDraft}
              fullscreen={desktopFullscreen}
              remotePrefs={remotePrefs}
              onChangeRemotePrefs={handleChangeRemotePrefs}
              onFullscreenChange={setDesktopFullscreen}
              onToast={showToast}
            />
          )}
        </div>
      </main>

      <SettingsDrawer
        open={settingsOpen}
        codexCache={codexDisabled ? undefined : codexCache}
        onClose={() => setSettingsOpen(false)}
        settings={settings}
        permissionSpecs={permissionSpecs}
        bridgeStatus={bridgeStatus}
        modelDisplayLabel={resolveModelDisplay(settings?.model || '')}
        totpEnabled={auth.totp_enabled}
        theme={theme}
        displayPrefs={displayPrefs}
        remotePrefs={remotePrefs}
        canInstallPwa={Boolean(installPrompt)}
        onInstallPwa={handleInstallPwa}
        onChangeTheme={applyTheme}
        onChangeDisplayPrefs={handleChangeDisplayPrefs}
        onChangeRemotePrefs={handleChangeRemotePrefs}
        onSettingsUpdated={setSettings}
        onRefreshBridge={refreshBridge}
        onOpenModelPicker={() => {
          switchTab('chat');
          setModelPickerOpen(true);
        }}
        onOpenManual={() => setManualOpen(true)}
        onAuthChanged={refreshAll}
        onToast={showToast}
      />

      <UserManualModal open={manualOpen} onClose={() => setManualOpen(false)} />

      {toast && (
        <div
          role="status"
          className="pocket-toast"
        >
          {toast}
        </div>
      )}
    </div>
  );
}

export default App;
