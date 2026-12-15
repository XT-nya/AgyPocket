import { useEffect, useMemo, useRef, useState } from 'react';
import ReactMarkdown, { type Components } from 'react-markdown';
import rehypeHighlight from 'rehype-highlight';
import remarkGfm from 'remark-gfm';
import {
  AlertTriangle,
  ArrowDown,
  Check,
  ChevronDown,
  ChevronRight,
  ChevronsDownUp,
  ChevronsUpDown,
  Copy,
  Download,
  FileText,
  FolderClosed,
  FolderGit2,
  FolderOpen,
  HardDriveDownload,
  Image as ImageIcon,
  MessageSquarePlus,
  PanelLeft,
  Pin,
  RefreshCw,
  Search,
  Send,
  Square,
  Trash2,
  X,
} from 'lucide-react';
import {
  api,
  isImageMediaHref,
  withMediaAuthUrl,
  type ApprovalDecision,
  type ApprovalPolicy,
  type BridgeStatus,
  type ChatMessage,
  type ConversationTelemetry,
  type ModelFamily,
  type PendingApproval,
  type PermissionTier,
  type ProjectItem,
  type SessionDetail,
  type SessionSummary,
} from '../api/client';
import { ManagedWebSocket, type WsState } from '../api/ws';
import { ImageLightbox } from '../components/ImageLightbox';
import { ModelEffortPicker } from '../components/ModelEffortPicker';
import { PixelPets } from '../components/PixelPets';
import { PrismHorizonCanvas } from '../components/PrismHorizonCanvas';
import {
  TurnWorkBanner,
  WorkGroupCard,
  extractInlineMediaImages,
  normalizeAssistantTimeline,
} from '../components/WorkTimeline';
import { ApprovalCard } from '../plugins/builtins/ApprovalCard';
import { QuickToolbar } from '../plugins/builtins/QuickToolbar';
import { frontendPluginRegistry, renderPluginCard } from '../plugins/registry';
import {
  getAllCachedSessions,
  getCachedFingerprintMap,
  getCachedSession,
  putCachedSession,
  putCachedSessions,
  removeCachedSession,
} from '../storage/sessionCache';

interface ChatWorkbenchProps {
  permissionMode: PermissionTier;
  approvalPolicy: ApprovalPolicy;
  model: string;
  preventSleep: boolean;
  bridgeStatus: BridgeStatus | null;
  projects: ProjectItem[];
  boundProjectId: string;
  modelFamilies: ModelFamily[];
  modelsLoading: boolean;
  modelsError: string;
  modelPickerOpen: boolean;
  onSetModelPickerOpen: (open: boolean) => void;
  onRefreshModels: () => void;
  onDefaultModelChange: (modelId: string) => void;
  onCyclePermission: () => void;
  onCycleApprovalPolicy: () => void;
  onRefreshProjects: () => void;
  onPendingApprovalsChange: (approvals: PendingApproval[]) => void;
  onSwitchToDesktop: () => void;
  onOpenSettings: () => void;
  onToast: (msg: string) => void;
  registerBackHandler?: (fn: () => boolean) => void;
}

function ChatInlineImage({
  src,
  alt,
  isSticker,
  onOpen,
}: {
  src: string;
  alt: string;
  isSticker: boolean;
  onOpen: (src: string, alt: string) => void;
}) {
  const [errored, setErrored] = useState(false);
  const [retry, setRetry] = useState(0);
  const authed = withMediaAuthUrl(src);
  const finalSrc = retry > 0 ? `${authed}${authed.includes('?') ? '&' : '?'}_r=${retry}` : authed;

  if (errored) {
    return (
      <button
        type="button"
        onClick={() => {
          setErrored(false);
          setRetry((r) => r + 1);
        }}
        className="inline-flex items-center gap-1.5 px-2.5 py-1.5 my-1 rounded-xl bg-white/5 hover:bg-white/10 border border-white/15 text-xs text-slate-300"
      >
        <ImageIcon className="w-3.5 h-3.5 text-sky-400 shrink-0" />
        <span className="truncate max-w-[180px]">{alt || '图片加载失败'}</span>
        <RefreshCw className="w-3 h-3 opacity-75 shrink-0" />
      </button>
    );
  }

  return (
    <img
      src={finalSrc}
      alt={alt}
      loading="lazy"
      onClick={() => onOpen(authed, alt)}
      onError={() => setErrored(true)}
      className={isSticker ? 'chat-sticker-img' : 'chat-media-img'}
    />
  );
}

function CodeBlockPre(props: React.HTMLAttributes<HTMLPreElement>) {
  const preRef = useRef<HTMLPreElement>(null);
  const [copied, setCopied] = useState(false);

  const handleCopy = async () => {
    const text = preRef.current?.innerText || '';
    if (!text) return;
    try {
      await navigator.clipboard.writeText(text);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1600);
    } catch {
      // ignore clipboard denial
    }
  };

  return (
    <div className="relative group my-2">
      <button
        type="button"
        onClick={handleCopy}
        className="absolute right-2 top-2 z-10 inline-flex items-center gap-1 px-2 py-1 rounded-md bg-white/10 hover:bg-white/20 text-[11px] text-slate-200 backdrop-blur"
        aria-label="复制代码"
      >
        {copied ? <Check className="w-3 h-3 text-emerald-400" /> : <Copy className="w-3 h-3" />}
        <span>{copied ? '已复制' : '复制'}</span>
      </button>
      <pre ref={preRef} {...props} />
    </div>
  );
}

const COLLAPSED_PROJECTS_KEY = 'agypocket-collapsed-projects';
const OUTSIDE_GROUP_KEY = '__outside__';

function loadCollapsedGroups(): Record<string, boolean> {
  try {
    const raw = localStorage.getItem(COLLAPSED_PROJECTS_KEY);
    if (!raw) return {};
    const parsed = JSON.parse(raw);
    if (parsed && typeof parsed === 'object') {
      const out: Record<string, boolean> = {};
      for (const [k, v] of Object.entries(parsed as Record<string, unknown>)) {
        out[k] = Boolean(v);
      }
      return out;
    }
  } catch {
    // ignore storage errors
  }
  return {};
}

function saveCollapsedGroups(next: Record<string, boolean>): void {
  try {
    localStorage.setItem(COLLAPSED_PROJECTS_KEY, JSON.stringify(next));
  } catch {
    // ignore storage errors
  }
}

function resolveDisplayLabel(families: ModelFamily[], modelId: string): string {
  const target = (modelId || '').trim();
  if (!target) return '';
  const targetLow = target.toLowerCase();
  for (const fam of families) {
    if (
      (fam.default_model_id.toLowerCase() === targetLow || fam.display_name.toLowerCase() === targetLow) &&
      fam.efforts.length === 0 &&
      fam.planners.length === 0
    ) {
      return fam.display_name;
    }
    const eff = fam.efforts.find(
      (e) => e.model_id.toLowerCase() === targetLow || e.display_name.toLowerCase() === targetLow
    );
    if (eff) return eff.display_name;
    const pl = fam.planners.find(
      (p) => p.model_id.toLowerCase() === targetLow || p.display_name.toLowerCase() === targetLow
    );
    if (pl) return pl.display_name;
  }
  return target;
}

export function ChatWorkbench({
  permissionMode,
  approvalPolicy,
  model,
  preventSleep,
  bridgeStatus,
  projects,
  boundProjectId,
  modelFamilies,
  modelsLoading,
  modelsError,
  modelPickerOpen,
  onSetModelPickerOpen,
  onRefreshModels,
  onDefaultModelChange,
  onCyclePermission,
  onCycleApprovalPolicy,
  onRefreshProjects,
  onPendingApprovalsChange,
  onSwitchToDesktop,
  onOpenSettings,
  onToast,
  registerBackHandler,
}: ChatWorkbenchProps) {
  const [sessions, setSessions] = useState<SessionSummary[]>([]);
  const [activeSession, setActiveSession] = useState<SessionDetail | null>(null);
  const [telemetry, setTelemetry] = useState<ConversationTelemetry | null>(null);
  const [wsState, setWsState] = useState<WsState>('connecting');
  const [agentStatus, setAgentStatus] = useState<'idle' | 'thinking' | 'running' | 'error' | 'aborted'>('idle');
  const [prompt, setPrompt] = useState('');
  const [attachScreenshot, setAttachScreenshot] = useState(false);
  const [showJumpBottom, setShowJumpBottom] = useState(false);
  const [syncingLocal, setSyncingLocal] = useState(false);
  const [syncSummary, setSyncSummary] = useState('');
  const [cachedIds, setCachedIds] = useState<Set<string>>(new Set());
  const [pendingApprovals, setPendingApprovals] = useState<PendingApproval[]>([]);
  const [dismissedBridgeBanner, setDismissedBridgeBanner] = useState(false);
  const [lightbox, setLightbox] = useState<{ src: string; alt: string } | null>(null);
  const [collapsedGroups, setCollapsedGroups] = useState<Record<string, boolean>>(loadCollapsedGroups);
  const [drawerSearch, setDrawerSearch] = useState('');

  const wsRef = useRef<ManagedWebSocket | null>(null);
  const scrollRef = useRef<HTMLDivElement>(null);
  const drawerRef = useRef<HTMLDialogElement>(null);
  const activeSessionIdRef = useRef<string>('');
  const activeSessionRef = useRef<SessionDetail | null>(null);
  const lightboxRefState = useRef<{ src: string; alt: string } | null>(null);

  useEffect(() => {
    lightboxRefState.current = lightbox;
  }, [lightbox]);

  useEffect(() => {
    if (!registerBackHandler) return;
    registerBackHandler(() => {
      if (lightboxRefState.current) {
        setLightbox(null);
        return true;
      }
      if (drawerRef.current?.open) {
        drawerRef.current.close();
        return true;
      }
      return false;
    });
  }, [registerBackHandler]);

  const openLightbox = (src: string, alt: string) => {
    setLightbox({ src: withMediaAuthUrl(src), alt: alt || '图片' });
  };

  const markdownComponents = useMemo<Components>(
    () => ({
      pre: CodeBlockPre,
      img: ({ src, alt }) => {
        if (!src) return null;
        const label = alt || '图片';
        const isSticker = label.includes('agy-meme') || src.includes('agy-meme') || src.includes('meme-packs');
        return <ChatInlineImage src={src} alt={label} isSticker={isSticker} onOpen={openLightbox} />;
      },
      a: ({ href, children }) => {
        if (!href) return <span>{children}</span>;
        const textHint = typeof children === 'string' ? children : Array.isArray(children) ? children.join('') : '';
        if (href.startsWith('/api/media?') && isImageMediaHref(href, textHint)) {
          const authed = withMediaAuthUrl(href);
          const label = textHint.trim() || '查看图片';
          return (
            <button
              type="button"
              onClick={() => openLightbox(authed, label)}
              className="inline-flex items-center gap-1 px-2 py-0.5 my-0.5 rounded-lg bg-sky-500/15 hover:bg-sky-500/25 border border-sky-400/35 text-sky-200 text-xs no-underline align-middle max-w-full cursor-zoom-in"
            >
              <ImageIcon className="w-3.5 h-3.5 text-sky-300 shrink-0" />
              <span className="truncate max-w-[200px]">{children}</span>
            </button>
          );
        }
        if (href.startsWith('/api/media?')) {
          const authed = withMediaAuthUrl(href);
          return (
            <a
              href={authed}
              target="_blank"
              rel="noopener noreferrer"
              className="inline-flex items-center gap-1 px-2 py-0.5 my-0.5 rounded-lg bg-sky-500/15 hover:bg-sky-500/25 border border-sky-400/35 text-sky-200 text-xs no-underline align-middle max-w-full"
            >
              <FileText className="w-3.5 h-3.5 shrink-0" />
              <span className="truncate max-w-[220px]">{children}</span>
              <Download className="w-3 h-3 opacity-75 shrink-0" />
            </a>
          );
        }
        return (
          <a
            href={href}
            target="_blank"
            rel="noopener noreferrer"
            className="text-sky-300 underline underline-offset-2"
          >
            {children}
          </a>
        );
      },
    }),
    []
  );

  useEffect(() => {
    activeSessionIdRef.current = activeSession?.id || '';
    activeSessionRef.current = activeSession;
  }, [activeSession]);

  useEffect(() => {
    onPendingApprovalsChange(pendingApprovals);
  }, [pendingApprovals, onPendingApprovalsChange]);

  const toSummary = (d: SessionDetail): SessionSummary => ({
    id: d.id,
    title: d.title,
    agy_conversation_id: d.agy_conversation_id,
    project_id: d.project_id,
    workspace_dir: d.workspace_dir,
    permission_mode: d.permission_mode,
    model: d.model,
    active_model: d.active_model,
    app_status: d.app_status,
    created_at: d.created_at,
    updated_at: d.updated_at,
    message_count: d.messages.length,
    source: d.source,
    sync_fingerprint: d.sync_fingerprint,
    last_synced_at: d.last_synced_at,
    step_count: d.step_count,
  });

  const loadSessionDetail = async (id: string, summaryHint?: SessionSummary) => {
    const cached = await getCachedSession(id);
    const hintRunning = Boolean(summaryHint?.running || summaryHint?.app_status === 'running');
    if (cached) {
      setActiveSession(cached);
      const cachedHasStreaming = cached.messages.some((m) => m.role === 'assistant' && m.status === 'streaming');
      const cachedHasTimeline =
        cached.source !== 'antigravity_local' ||
        cached.messages.every((m) => m.role !== 'assistant' || Array.isArray(m.timeline));
      if (
        summaryHint?.source === 'antigravity_local' &&
        summaryHint.sync_fingerprint &&
        cached.sync_fingerprint === summaryHint.sync_fingerprint &&
        !hintRunning &&
        !cachedHasStreaming &&
        cachedHasTimeline
      ) {
        setAgentStatus('idle');
        if (cached.agy_conversation_id) {
          api
            .getSessionTelemetry(id)
            .then((t) => setTelemetry(t.telemetry))
            .catch(() => {});
        } else {
          setTelemetry(null);
        }
        return;
      }
    }
    const res = await api.getSession(id);
    const isSessionRunning = Boolean(res.running || res.session.app_status === 'running');
    setActiveSession(res.session);
    setTelemetry(res.telemetry || null);
    setAgentStatus(isSessionRunning ? 'running' : 'idle');
    await putCachedSession(res.session);
    setCachedIds((prev) => new Set(prev).add(res.session.id));
    if (isSessionRunning) {
      wsRef.current?.sendJson({ type: 'watch_session', session_id: res.session.id });
    }
  };

  const reconcileActiveSession = async () => {
    const activeId = activeSessionIdRef.current;
    if (!activeId) return;
    try {
      const res = await api.getSession(activeId);
      if (activeSessionIdRef.current !== activeId) return;
      const isSessionRunning = Boolean(res.running || res.session.app_status === 'running');
      setActiveSession(res.session);
      setTelemetry(res.telemetry || null);
      setAgentStatus(isSessionRunning ? 'running' : 'idle');
      putCachedSession(res.session).catch(() => {});
      setSessions((prev) =>
        prev.map((item) => (item.id === res.session.id ? toSummary(res.session) : item))
      );
      if (isSessionRunning) {
        wsRef.current?.sendJson({ type: 'watch_session', session_id: res.session.id });
      }
    } catch {
      // ignore transient network errors during background/resume
    }
  };

  const refreshSessions = async (selectId?: string) => {
    const res = await api.listSessions();
    setSessions(res.sessions);
    const targetId = selectId || activeSessionIdRef.current || res.sessions[0]?.id;
    if (targetId) {
      const hint = res.sessions.find((x) => x.id === targetId);
      await loadSessionDetail(targetId, hint);
    }
  };

  const syncLocalAntigravity = async (manual = false) => {
    if (syncingLocal) return;
    setSyncingLocal(true);
    try {
      const fpMap = await getCachedFingerprintMap();
      const alignRes = await api.alignLocalSessions(fpMap);
      const prunedIds = alignRes.pruned_session_ids || [];
      if (prunedIds.length > 0) {
        await Promise.all(prunedIds.map((id) => removeCachedSession(id).catch(() => {})));
        setCachedIds((prev) => {
          const next = new Set(prev);
          for (const id of prunedIds) next.delete(id);
          return next;
        });
      }
      const changed = alignRes.items.filter((x) => x.status !== 'up_to_date');

      if (changed.length > 0) {
        const pullRes = await api.pullLocalSessions(
          changed.map((x) => x.conversation_id),
          fpMap
        );
        await putCachedSessions(pullRes.synced_sessions);
        setCachedIds((prev) => {
          const next = new Set(prev);
          for (const s of pullRes.synced_sessions) next.add(s.id);
          return next;
        });
        setSyncSummary(`已增量更新 ${pullRes.synced_sessions.length} 个桌面版会话并缓存`);
        if (manual) onToast(`已对齐并更新 ${pullRes.synced_sessions.length} 个本地反重力会话`);
      } else {
        setSyncSummary(`已对齐（${alignRes.counts.total} 个桌面会话全部最新）`);
        if (manual) onToast('全部本地会话已与手机缓存一致');
      }

      await refreshSessions();
    } catch {
      setSyncSummary('对齐本地反重力失败');
      if (manual) onToast('对齐本地反重力会话失败');
    } finally {
      setSyncingLocal(false);
    }
  };

  useEffect(() => {
    let cancelled = false;
    (async () => {
      const cached = await getAllCachedSessions();
      if (!cancelled && cached.length > 0) {
        cached.sort((a, b) => b.updated_at - a.updated_at);
        setCachedIds(new Set(cached.map((c) => c.id)));
        setSessions(cached.map(toSummary));
        setActiveSession(cached[0]);
      }
      if (!cancelled) {
        await syncLocalAntigravity(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  // Reconcile active session status whenever phone wakes up or returns to foreground
  useEffect(() => {
    let lastWakeSync = 0;
    const handleWake = () => {
      if (document.visibilityState === 'hidden') return;
      const now = Date.now();
      if (now - lastWakeSync < 2500) return;
      lastWakeSync = now;
      wsRef.current?.sendJson({ type: 'hello' });
      reconcileActiveSession();
    };
    document.addEventListener('visibilitychange', handleWake);
    window.addEventListener('focus', handleWake);
    window.addEventListener('online', handleWake);
    return () => {
      document.removeEventListener('visibilitychange', handleWake);
      window.removeEventListener('focus', handleWake);
      window.removeEventListener('online', handleWake);
    };
  }, []);

  useEffect(() => {
    const ws = new ManagedWebSocket({
      path: '/ws/chat',
      onState: (nextState) => {
        setWsState(nextState);
        if (nextState === 'open') {
          ws.sendJson({ type: 'hello' });
          if (activeSessionIdRef.current) {
            ws.sendJson({ type: 'watch_session', session_id: activeSessionIdRef.current });
          }
          api
            .listPendingApprovals()
            .then((r) => setPendingApprovals(r.pending || []))
            .catch(() => {});
          reconcileActiveSession();
        }
      },
      onJson: (ev) => {
        const type = String(ev.type || '');

        if (type === 'session_snapshot') {
          const snapList = (ev.sessions as SessionSummary[]) || [];
          if (snapList.length > 0) {
            setSessions(snapList);
            const curId = activeSessionIdRef.current;
            const curSnap = curId ? snapList.find((s) => s.id === curId) : undefined;
            if (curSnap) {
              const snapRunning = Boolean(curSnap.running || curSnap.app_status === 'running');
              setAgentStatus(snapRunning ? 'running' : 'idle');
              const localCur = activeSessionRef.current;
              const localStreaming = Boolean(
                localCur?.messages.some((m) => m.role === 'assistant' && m.status === 'streaming')
              );
              const fpChanged =
                Boolean(curSnap.sync_fingerprint) &&
                localCur?.sync_fingerprint !== curSnap.sync_fingerprint;
              const countChanged =
                localCur != null && curSnap.message_count !== localCur.messages.length;
              if ((!snapRunning && localStreaming) || fpChanged || countChanged) {
                reconcileActiveSession();
              }
            }
          }
          return;
        }

        if (type === 'pending_approvals') {
          const arr = (ev.approvals as PendingApproval[]) || [];
          setPendingApprovals(arr);
          return;
        }
        if (type === 'approval_request') {
          const apr = ev.approval as PendingApproval | undefined;
          if (!apr) return;
          setPendingApprovals((prev) => {
            const exists = prev.some((p) => p.approval_id === apr.approval_id);
            return exists ? prev : [apr, ...prev];
          });
          return;
        }
        if (type === 'approval_resolved') {
          const aid = String(ev.approval_id || '');
          setPendingApprovals((prev) => prev.filter((p) => p.approval_id !== aid));
          return;
        }
        if (type === 'active_model') {
          const convId = String(ev.conversation_id || '');
          const mName = String(ev.model_name || '');
          if (convId && mName) {
            setActiveSession((prev) =>
              prev && prev.agy_conversation_id === convId ? { ...prev, active_model: mName } : prev
            );
          }
          return;
        }
        if (type === 'session_synced') {
          const synced = ev.session as SessionDetail | undefined;
          const appStatus = String(ev.app_status || synced?.app_status || 'idle');
          const isSyncedRunning =
            typeof ev.running === 'boolean' ? ev.running : appStatus === 'running';
          const tel = (ev.telemetry as ConversationTelemetry | null | undefined) || null;
          if (!synced) return;

          putCachedSession(synced).catch(() => {});
          setCachedIds((prev) => new Set(prev).add(synced.id));

          setSessions((prev) => {
            const sum = toSummary(synced);
            const idx = prev.findIndex((x) => x.id === synced.id);
            if (idx >= 0) {
              const copy = [...prev];
              copy[idx] = sum;
              return copy;
            }
            return [sum, ...prev];
          });

          if (synced.id === activeSessionIdRef.current) {
            setActiveSession(synced);
            if (tel) setTelemetry(tel);
            setAgentStatus(isSyncedRunning ? 'running' : 'idle');
          }
          return;
        }

        const sid = String(ev.session_id || '');
        const mid = String(ev.message_id || '');
        if (!sid || sid !== activeSessionIdRef.current) return;

        if (type === 'run_start') {
          setAgentStatus('running');
          setActiveSession((prev) => {
            if (!prev) return prev;
            const exists = prev.messages.some((m) => m.id === mid);
            if (exists) return prev;
            const nextMsg: ChatMessage = {
              id: mid,
              role: 'assistant',
              content: '',
              thought: '',
              cards: [],
              timestamp: Date.now() / 1000,
              status: 'streaming',
            };
            return { ...prev, messages: [...prev.messages, nextMsg] };
          });
        } else if (type === 'card_emit') {
          const card = ev.card as ChatMessage['cards'][number];
          if (!card) return;
          setActiveSession((prev) => {
            if (!prev) return prev;
            return {
              ...prev,
              messages: prev.messages.map((m) => {
                if (m.id !== mid) return m;
                const idx = m.cards.findIndex((c) => c.id === card.id);
                const nextCards = [...m.cards];
                if (idx >= 0) nextCards[idx] = card;
                else nextCards.push(card);
                return { ...m, cards: nextCards };
              }),
            };
          });
        } else if (type === 'run_error') {
          setAgentStatus('error');
          const msg = String(ev.message || '执行失败');
          setActiveSession((prev) =>
            prev
              ? {
                  ...prev,
                  messages: prev.messages.map((m) =>
                    m.id === mid ? { ...m, content: m.content || `执行出错：${msg}`, status: 'error' } : m
                  ),
                }
              : prev
          );
        } else if (type === 'run_done') {
          const finalSt = String(ev.status || 'done') as ChatMessage['status'];
          setAgentStatus(finalSt === 'error' ? 'error' : finalSt === 'aborted' ? 'aborted' : 'idle');
          setActiveSession((prev) => {
            if (!prev) return prev;
            const nextSession: SessionDetail = {
              ...prev,
              messages: prev.messages.map((m) => (m.id === mid ? { ...m, status: finalSt } : m)),
            };
            putCachedSession(nextSession).catch(() => {});
            return nextSession;
          });
          api.listSessions().then((r) => setSessions(r.sessions)).catch(() => {});
        }
      },
    });
    ws.connect();
    wsRef.current = ws;
    return () => ws.close();
  }, []);

  useEffect(() => {
    const el = scrollRef.current;
    if (!el || showJumpBottom) return;
    el.scrollTo({ top: el.scrollHeight, behavior: 'smooth' });
  }, [activeSession?.messages, showJumpBottom]);

  const handleScroll = () => {
    const el = scrollRef.current;
    if (!el) return;
    const distanceFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
    setShowJumpBottom(distanceFromBottom > 140);
  };

  const scrollToBottom = () => {
    scrollRef.current?.scrollTo({ top: scrollRef.current.scrollHeight, behavior: 'smooth' });
    setShowJumpBottom(false);
  };

  const effectiveModelId = useMemo(() => {
    if (activeSession?.agy_conversation_id) {
      return activeSession.model || activeSession.active_model || model;
    }
    return activeSession?.model || model;
  }, [activeSession, model]);

  const effectiveModelLabel = useMemo(
    () => resolveDisplayLabel(modelFamilies, effectiveModelId) || effectiveModelId || '选择模型',
    [modelFamilies, effectiveModelId]
  );

  const activeProjectName = useMemo(() => {
    const pid = activeSession?.project_id || boundProjectId;
    const match = projects.find((p) => p.id === pid);
    return match?.name || '';
  }, [projects, activeSession?.project_id, boundProjectId]);

  const handleSend = () => {
    const trimmed = prompt.trim();
    if (!trimmed || !activeSession || agentStatus === 'running' || agentStatus === 'thinking') return;
    const modelForDispatch = activeSession.agy_conversation_id
      ? activeSession.model || ''
      : activeSession.model || model;
    const sent = wsRef.current?.sendJson({
      type: 'send_prompt',
      session_id: activeSession.id,
      prompt: trimmed,
      model: modelForDispatch,
      project_id: activeSession.project_id || boundProjectId,
      attach_screenshot: attachScreenshot,
    });
    if (!sent) {
      onToast('WebSocket 尚未连上，请稍候重试');
      return;
    }
    const localUserMsg: ChatMessage = {
      id: `local-${Date.now()}`,
      role: 'user',
      content: trimmed,
      thought: '',
      cards: [],
      timestamp: Date.now() / 1000,
      status: 'done',
    };
    setActiveSession((prev) => (prev ? { ...prev, messages: [...prev.messages, localUserMsg] } : prev));
    setAgentStatus('running');
    setPrompt('');
    setAttachScreenshot(false);
    setShowJumpBottom(false);
  };

  const handleAbort = () => {
    if (!activeSession) return;
    wsRef.current?.sendJson({ type: 'abort', session_id: activeSession.id });
    setAgentStatus('idle');
    onToast('已停止手机端监听（如需强行中断桌面生成，请去 Tab 2 点 Esc 急停）');
  };

  const handleCreateSession = async (project?: ProjectItem) => {
    const targetPid = project?.id || boundProjectId;
    const res = await api.createSession({
      permission_mode: permissionMode,
      project_id: targetPid,
      workspace_dir: project?.primary_folder || undefined,
      model: model || undefined,
    });
    await refreshSessions(res.session.id);
    drawerRef.current?.close();
  };

  const handleSetDefaultProject = async (project: ProjectItem) => {
    try {
      await api.setDefaultProject(project.id);
      onRefreshProjects();
      onToast(`已设「${project.name}」为新建对话默认项目（重启桌面版后完全生效）`);
    } catch (err) {
      onToast(err instanceof Error ? err.message : '设置默认项目失败');
    }
  };

  const handleForkWithModel = async (newModelId: string) => {
    if (!activeSession) return;
    try {
      const res = await api.forkSessionWithModel(activeSession.id, newModelId, prompt.trim());
      if (prompt.trim()) setPrompt('');
      await refreshSessions(res.session.id);
      onToast(`已使用 ${resolveDisplayLabel(modelFamilies, newModelId)} 在同项目新开续聊`);
    } catch (err) {
      onToast(err instanceof Error ? err.message : '新开续聊失败');
    }
  };

  const handleSwitchModelInPlace = async (newModelId: string) => {
    if (!activeSession) return;
    try {
      const res = await api.patchSession(activeSession.id, { model: newModelId });
      setActiveSession(res.session);
      await putCachedSession(res.session);
      setSessions((prev) => prev.map((item) => (item.id === res.session.id ? toSummary(res.session) : item)));
      onToast(`已原地切为 ${resolveDisplayLabel(modelFamilies, newModelId)}（下条消息生效）`);
    } catch (err) {
      onToast(err instanceof Error ? err.message : '原地切换模型失败');
    }
  };

  const handleConfirmModelForNew = async (newModelId: string) => {
    onDefaultModelChange(newModelId);
    if (activeSession && !activeSession.agy_conversation_id) {
      try {
        const res = await api.patchSession(activeSession.id, { model: newModelId, active_model: newModelId });
        setActiveSession(res.session);
      } catch {
        // ignore
      }
    }
    onToast(`已选择 ${resolveDisplayLabel(modelFamilies, newModelId)}`);
  };

  const handleDeleteSession = async (id: string) => {
    try {
      await api.deleteSession(id);
      await removeCachedSession(id);
      setCachedIds((prev) => {
        const next = new Set(prev);
        next.delete(id);
        return next;
      });
      await refreshSessions();
    } catch (err) {
      onToast(err instanceof Error ? err.message : '无法删除会话');
    }
  };

  const handleApprovalDecision = async (approvalId: string, decision: ApprovalDecision) => {
    try {
      await api.decideApproval(approvalId, decision);
      setPendingApprovals((prev) => prev.filter((p) => p.approval_id !== approvalId));
      onToast(
        decision === 'auto_approve'
          ? '已发送允许执行指令'
          : decision === 'deny'
            ? '已拒绝该工具执行'
            : '已转交电脑桌面端确认'
      );
    } catch (err) {
      onToast(err instanceof Error ? err.message : '审批操作失败');
    }
  };

  const handlePluginAction = async (pluginId: string, actionId: string, data?: Record<string, unknown>) => {
    try {
      const res = await api.dispatchPluginAction(pluginId, actionId, data || {});
      if (res.emit_card && activeSession) {
        const card = res.emit_card as ChatMessage['cards'][number];
        const sysMsg: ChatMessage = {
          id: `sys-${Date.now()}`,
          role: 'assistant',
          content: '',
          thought: '',
          cards: [card],
          timestamp: Date.now() / 1000,
          status: 'done',
        };
        setActiveSession((prev) => (prev ? { ...prev, messages: [...prev.messages, sysMsg] } : prev));
      } else if (actionId === 'system.refresh' && res.data && activeSession) {
        setActiveSession((prev) => {
          if (!prev) return prev;
          return {
            ...prev,
            messages: prev.messages.map((m) => ({
              ...m,
              cards: m.cards.map((c) =>
                c.cardType === 'core.system-mini' ? { ...c, data: res.data as Record<string, unknown> } : c
              ),
            })),
          };
        });
      }
    } catch {
      onToast('插件动作执行失败');
    }
  };

  const groupedSessions = useMemo(() => {
    const knownProjectIds = new Set(projects.map((p) => p.id));
    const projectNameById = new Map(projects.map((p) => [p.id, p.name.toLowerCase()]));
    const byProject = new Map<string, SessionSummary[]>();
    for (const p of projects) byProject.set(p.id, []);
    const outside: SessionSummary[] = [];
    const q = drawerSearch.trim().toLowerCase();

    for (const s of sessions) {
      const pid = (s.project_id || '').trim();
      const inKnown = Boolean(pid && knownProjectIds.has(pid));
      if (q) {
        const projName = inKnown ? projectNameById.get(pid) || '' : '项目外对话';
        const mLabel = resolveDisplayLabel(modelFamilies, s.model || s.active_model || '').toLowerCase();
        const haystack = `${s.title} ${s.workspace_dir} ${s.active_model || ''} ${s.model || ''} ${mLabel} ${projName}`.toLowerCase();
        if (!haystack.includes(q)) continue;
      }
      if (inKnown) {
        byProject.get(pid)!.push(s);
      } else {
        outside.push(s);
      }
    }
    return { byProject, outside };
  }, [projects, sessions, drawerSearch, modelFamilies]);

  const toggleGroupCollapsed = (groupKey: string) => {
    setCollapsedGroups((prev) => {
      const next = { ...prev, [groupKey]: !prev[groupKey] };
      saveCollapsedGroups(next);
      return next;
    });
  };

  const allDrawerGroupKeys = useMemo(() => {
    const keys = projects.map((p) => p.id);
    if (groupedSessions.outside.length > 0) keys.push(OUTSIDE_GROUP_KEY);
    return keys;
  }, [projects, groupedSessions.outside.length]);

  const allGroupsCollapsed = useMemo(
    () => allDrawerGroupKeys.length > 0 && allDrawerGroupKeys.every((k) => Boolean(collapsedGroups[k])),
    [allDrawerGroupKeys, collapsedGroups]
  );

  const handleToggleAllGroups = () => {
    const targetCollapsed = !allGroupsCollapsed;
    const next: Record<string, boolean> = { ...collapsedGroups };
    for (const key of allDrawerGroupKeys) {
      next[key] = targetCollapsed;
    }
    setCollapsedGroups(next);
    saveCollapsedGroups(next);
  };

  const CapsuleSlot = useMemo(() => frontendPluginRegistry.getCapsuleComponent(), []);
  const isBusy = agentStatus === 'thinking' || agentStatus === 'running';
  const isExistingConv = Boolean(activeSession?.agy_conversation_id);

  return (
    <div className="flex-1 min-h-0 flex flex-col relative overflow-hidden">
      <PrismHorizonCanvas status={agentStatus} awaitingApproval={pendingApprovals.length > 0} />

      {/* Compact Session Strip */}
      <div className="relative z-10 px-3 py-1.5 flex items-center justify-between gap-2 border-b border-white/10 text-xs">
        <button
          type="button"
          onClick={() => drawerRef.current?.showModal()}
          className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-xl glass-panel hover:bg-white/10 min-w-0 max-w-[65%]"
        >
          <PanelLeft className="w-3.5 h-3.5 text-sky-400 shrink-0" />
          <span className="truncate font-medium">{activeSession?.title || '主工作台'}</span>
          {activeProjectName && (
            <span className="hidden sm:inline px-1.5 py-0.5 rounded bg-sky-500/15 text-sky-300 text-[10px] shrink-0">
              {activeProjectName}
            </span>
          )}
        </button>

        <div className="flex items-center gap-2 shrink-0">
          <span className="hidden md:inline-flex items-center gap-1 opacity-65 max-w-[180px] truncate">
            <FolderGit2 className="w-3.5 h-3.5" />
            <span className="truncate">{activeSession?.workspace_dir || ''}</span>
          </span>
          <span
            className={`w-2 h-2 rounded-full ${wsState === 'open' ? 'bg-emerald-400' : 'bg-amber-400'}`}
            title={wsState === 'open' ? '实时通道已连接' : '重连中'}
          />
          <button
            type="button"
            onClick={() => handleCreateSession()}
            className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-xl glass-panel hover:bg-white/10"
            aria-label="新建会话"
          >
            <MessageSquarePlus className="w-3.5 h-3.5 text-sky-400" />
            <span className="hidden sm:inline">新对话</span>
          </button>
        </div>
      </div>

      {/* Bridge Restart Hint Banner */}
      {bridgeStatus && !bridgeStatus.sidecar_running && !dismissedBridgeBanner && (
        <div className="relative z-10 mx-3 mt-2 rounded-2xl bg-amber-500/15 border border-amber-400/35 px-3 py-2 text-xs flex items-center justify-between gap-2">
          <div className="flex items-center gap-2 min-w-0">
            <AlertTriangle className="w-4 h-4 text-amber-300 shrink-0" />
            <span className="truncate">
              {bridgeStatus.needs_app_restart
                ? '官方联动插件已启用，请重启一次电脑端 Antigravity 桌面版以激活发消息与审批联动'
                : bridgeStatus.detail || '桌面版联动 Sidecar 尚未启动'}
            </span>
          </div>
          <button
            type="button"
            onClick={() => setDismissedBridgeBanner(true)}
            className="p-1 rounded-lg hover:bg-white/10 shrink-0"
            aria-label="关闭提示"
          >
            <X className="w-3.5 h-3.5" />
          </button>
        </div>
      )}

      {/* Live Remote Tool Approvals Floating Stack */}
      {pendingApprovals.length > 0 && (
        <div className="relative z-10 px-3 pt-2 space-y-2 max-h-60 overflow-y-auto obsidian-scroll border-b border-amber-400/20 bg-amber-950/20">
          {pendingApprovals.map((apr) => (
            <ApprovalCard
              key={apr.approval_id}
              payload={{
                cardType: 'core.approval',
                id: apr.approval_id,
                data: {
                  approval_id: apr.approval_id,
                  tool_name: apr.tool_name,
                  summary: apr.summary,
                  detail: apr.detail,
                  model_name: apr.model_name,
                  expires_at: apr.expires_at,
                },
              }}
              onAction={(_pid, _aid, d) => {
                const dec = (d?.decision as ApprovalDecision) || 'allow';
                handleApprovalDecision(apr.approval_id, dec);
              }}
            />
          ))}
        </div>
      )}

      {/* Message Stream */}
      <div
        ref={scrollRef}
        onScroll={handleScroll}
        className="relative z-10 flex-1 min-h-0 overflow-y-auto obsidian-scroll chat-stream"
      >
        {(!activeSession || activeSession.messages.length === 0) && (
          <div className="max-w-lg mx-auto my-8 glass-panel prism-border rounded-3xl p-5 space-y-3 text-center">
            <div className="text-base font-semibold">桌面版 Antigravity 口袋联动已就绪</div>
            <p className="text-xs opacity-75 leading-relaxed">
              新发送的指令将直接同步进电脑桌面版 Antigravity 窗口，点击底部胶囊的{' '}
              <span className="text-sky-300 font-medium">{effectiveModelLabel}</span>{' '}
              即可自由点选账号真实模型与思考强度滑条。
            </p>
            <div className="flex flex-wrap justify-center gap-2 pt-1 text-xs">
              {['检查当前项目最近改动并汇报', '运行项目测试确认状态', '/plan 设计一个新功能'].map((sample) => (
                <button
                  key={sample}
                  type="button"
                  onClick={() => setPrompt(sample)}
                  className="px-3 py-1.5 rounded-full bg-white/5 hover:bg-white/10 border border-white/10 transition"
                >
                  {sample}
                </button>
              ))}
            </div>
          </div>
        )}

        {activeSession?.messages.map((msg, msgIdx) => {
          if (msg.role === 'user') {
            return (
              <div key={msg.id} className="flex justify-end">
                <div className="chat-bubble-user rounded-2xl rounded-tr-sm bg-gradient-to-br from-sky-500/25 to-indigo-500/25 border border-sky-400/30 agy-prose">
                  <ReactMarkdown remarkPlugins={[remarkGfm]} components={markdownComponents}>
                    {msg.content}
                  </ReactMarkdown>
                </div>
              </div>
            );
          }

          const isLastMsg = msgIdx === (activeSession.messages.length - 1);
          const isMsgStreaming = msg.status === 'streaming' && isBusy && isLastMsg;
          const entries = normalizeAssistantTimeline(msg);
          const workDurationSec = Number(msg.work_duration_sec || 0);
          const stepCount = Number(msg.step_count || 0);
          const toolCount = Number(msg.tool_count || 0);
          const hasMultiplePhases =
            entries.filter((e) => e.kind === 'work_group').length > 1 ||
            entries.filter((e) => e.kind === 'text').length > 1;

          return (
            <div key={msg.id} className="max-w-3xl mx-auto w-full space-y-2">
              {(hasMultiplePhases || workDurationSec >= 1 || isMsgStreaming) && (
                <TurnWorkBanner
                  durationSec={workDurationSec}
                  stepCount={stepCount}
                  toolCount={toolCount}
                  isStreaming={isMsgStreaming}
                />
              )}

              {entries.map((entry, eIdx) => {
                if (entry.kind === 'work_group') {
                  const isTailLive = isMsgStreaming && eIdx === entries.length - 1;
                  return (
                    <WorkGroupCard
                      key={entry.key}
                      group={entry}
                      isLiveRunning={isTailLive}
                      onOpenImage={openLightbox}
                    />
                  );
                }

                if (entry.kind === 'card') {
                  return <div key={entry.key}>{renderPluginCard(entry.card, handlePluginAction)}</div>;
                }

                const linkedImages = extractInlineMediaImages(entry.content);
                return (
                  <div
                    key={entry.key}
                    className={`glass-panel rounded-2xl rounded-tl-sm agy-prose ${
                      entry.isIntermediate ? 'chat-bubble-intermediate opacity-90' : 'chat-bubble-ai'
                    }`}
                  >
                    <ReactMarkdown
                      remarkPlugins={[remarkGfm]}
                      rehypePlugins={[rehypeHighlight]}
                      components={markdownComponents}
                    >
                      {entry.content}
                    </ReactMarkdown>

                    {linkedImages.length > 0 && (
                      <div className="media-thumb-grid">
                        {linkedImages.map((img) => {
                          const authedUrl = withMediaAuthUrl(img.url);
                          return (
                            <button
                              key={img.url}
                              type="button"
                              onClick={() => openLightbox(authedUrl, img.name)}
                              className="media-thumb-card text-left"
                            >
                              <img
                                src={authedUrl}
                                alt={img.name}
                                loading="lazy"
                                className="w-full max-h-48 object-cover bg-black/40"
                              />
                              <div className="px-2.5 py-1.5 text-[11px] text-slate-200/90 flex items-center gap-1.5 border-t border-white/10">
                                <ImageIcon className="w-3 h-3 text-sky-400 shrink-0" />
                                <span className="truncate">{img.name}</span>
                              </div>
                            </button>
                          );
                        })}
                      </div>
                    )}
                  </div>
                );
              })}

              {entries.length === 0 && isMsgStreaming && (
                <div className="glass-panel chat-bubble-ai rounded-2xl rounded-tl-sm agy-prose">
                  <div className="flex items-center gap-2 text-xs opacity-70">
                    <span className="inline-block w-2 h-2 rounded-full bg-sky-400 prism-pulse" />
                    <span>桌面版 Antigravity 正在处理并回传步骤...</span>
                  </div>
                </div>
              )}
            </div>
          );
        })}
      </div>

      {showJumpBottom && (
        <button
          type="button"
          onClick={scrollToBottom}
          className="absolute right-4 bottom-40 z-20 w-10 h-10 rounded-full glass-elevated prism-border flex items-center justify-center shadow-lg"
          aria-label="滚动到最新消息"
        >
          <ArrowDown className="w-4 h-4" />
        </button>
      )}

      {/* Sticky Bottom Composer + Capsule Slot + Pixel Pets */}
      <div className="relative z-20 px-3 pt-1.5 pb-[calc(0.65rem+env(safe-area-inset-bottom))] space-y-2 glass-panel">
        <PixelPets busy={isBusy} awaitingApproval={pendingApprovals.length > 0} />
        <div
          className="prism-rainbow-rail -mx-3 -mt-1.5 mb-1.5"
          data-busy={isBusy ? 'true' : 'false'}
          aria-hidden="true"
        />
        <QuickToolbar
          attachScreenshot={attachScreenshot}
          onToggleScreenshot={() => setAttachScreenshot((v) => !v)}
          onInsertCommand={(text) => setPrompt((prev) => (prev ? `${prev} ${text}` : text))}
          onSnapshotSystemCard={() => handlePluginAction('core.toolbar', 'system.snapshot_card')}
        />

        {CapsuleSlot && (
          <CapsuleSlot
            model={effectiveModelId}
            modelDisplayLabel={effectiveModelLabel}
            permissionMode={permissionMode}
            approvalPolicy={approvalPolicy}
            bridgeStatus={bridgeStatus}
            telemetry={telemetry}
            agentStatus={agentStatus}
            preventSleep={preventSleep}
            onCyclePermission={onCyclePermission}
            onCycleApprovalPolicy={onCycleApprovalPolicy}
            onAbort={handleAbort}
            onOpenSettings={onOpenSettings}
            onOpenModelPicker={() => onSetModelPickerOpen(true)}
          />
        )}

        <div className="flex items-end gap-2">
          <textarea
            rows={1}
            value={prompt}
            onChange={(e) => setPrompt(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && !e.shiftKey && window.innerWidth >= 768) {
                e.preventDefault();
                handleSend();
              }
            }}
            placeholder="输入指令同步发送到远程桌面版 Antigravity..."
            className="flex-1 min-h-[46px] max-h-36 rounded-2xl bg-black/25 border border-white/15 px-3.5 py-2.5 text-sm resize-none focus:outline-none focus:border-sky-400 obsidian-scroll"
          />
          {isBusy ? (
            <button
              type="button"
              onClick={handleAbort}
              className="w-12 h-[46px] shrink-0 rounded-2xl bg-rose-500/30 border border-rose-400/50 text-rose-100 flex items-center justify-center active:scale-95 transition"
              aria-label="停止监听"
            >
              <Square className="w-4 h-4 fill-current" />
            </button>
          ) : (
            <button
              type="button"
              onClick={handleSend}
              disabled={!prompt.trim()}
              className="w-12 h-[46px] shrink-0 rounded-2xl bg-gradient-to-br from-sky-500 to-indigo-500 text-white flex items-center justify-center disabled:opacity-40 active:scale-95 transition shadow-md shadow-sky-500/20"
              aria-label="发送指令"
            >
              <Send className="w-4 h-4" />
            </button>
          )}
        </div>
      </div>

      {/* IDE Model & Thinking Effort Picker Modal */}
      <ModelEffortPicker
        open={modelPickerOpen}
        onClose={() => onSetModelPickerOpen(false)}
        families={modelFamilies}
        loading={modelsLoading}
        error={modelsError}
        currentModelId={effectiveModelId}
        isExistingConversation={isExistingConv}
        supportsInPlaceModelSwitch={Boolean(bridgeStatus?.supports_as_user && bridgeStatus?.supports_send_model)}
        onRefresh={onRefreshModels}
        onConfirmNewModel={handleConfirmModelForNew}
        onSwitchModelInPlace={handleSwitchModelInPlace}
        onForkWithModel={handleForkWithModel}
        onSwitchToDesktop={onSwitchToDesktop}
      />

      {/* Project-Grouped Session History Drawer */}
      <dialog
        ref={drawerRef}
        aria-labelledby="session-drawer-title"
        onClick={(e) => {
          if (e.target === drawerRef.current) drawerRef.current?.close();
        }}
        className="w-[min(23rem,90dvw)] h-[100dvh] rounded-r-3xl"
      >
        <div className="h-full glass-elevated border-r border-white/15 flex flex-col p-4 space-y-3">
          <div className="flex items-center justify-between gap-2">
            <div className="flex items-center gap-2 min-w-0">
              <h2 id="session-drawer-title" className="text-base font-bold truncate">
                共享项目与会话
              </h2>
              <span className="px-1.5 py-0.5 rounded-md bg-white/10 text-[10px] font-mono opacity-75 shrink-0">
                {sessions.length}
              </span>
            </div>
            <div className="flex items-center gap-1 shrink-0">
              <button
                type="button"
                onClick={handleToggleAllGroups}
                className="inline-flex items-center gap-1 px-2 py-1.5 rounded-xl bg-white/5 hover:bg-white/10 text-[11px] opacity-85 hover:opacity-100"
                title={allGroupsCollapsed ? '展开全部项目会话' : '折叠全部项目会话'}
              >
                {allGroupsCollapsed ? (
                  <>
                    <ChevronsUpDown className="w-3.5 h-3.5 text-sky-300" />
                    <span>全展</span>
                  </>
                ) : (
                  <>
                    <ChevronsDownUp className="w-3.5 h-3.5 text-sky-300" />
                    <span>全折</span>
                  </>
                )}
              </button>
              <button
                type="button"
                onClick={() => drawerRef.current?.close()}
                className="w-9 h-9 rounded-xl hover:bg-white/10 flex items-center justify-center"
                aria-label="关闭会话列表"
                autoFocus
              >
                <X className="w-5 h-5" />
              </button>
            </div>
          </div>

          <div className="grid grid-cols-2 gap-2">
            <button
              type="button"
              onClick={() => handleCreateSession()}
              className="min-h-[40px] rounded-xl bg-sky-500/20 border border-sky-400/40 text-sky-200 font-medium text-xs flex items-center justify-center gap-1.5"
            >
              <MessageSquarePlus className="w-4 h-4" />
              <span>新建对话</span>
            </button>
            <button
              type="button"
              onClick={() => syncLocalAntigravity(true)}
              disabled={syncingLocal}
              className="min-h-[40px] rounded-xl bg-emerald-500/20 border border-emerald-400/40 text-emerald-200 font-medium text-xs flex items-center justify-center gap-1.5 disabled:opacity-50"
            >
              <RefreshCw className={`w-3.5 h-3.5 ${syncingLocal ? 'animate-spin' : ''}`} />
              <span>{syncingLocal ? '对齐中...' : '对齐桌面会话'}</span>
            </button>
          </div>

          {/* Search box */}
          <div className="relative">
            <Search className="w-3.5 h-3.5 opacity-55 absolute left-3 top-1/2 -translate-y-1/2 pointer-events-none" />
            <input
              type="search"
              value={drawerSearch}
              onChange={(e) => setDrawerSearch(e.target.value)}
              placeholder="搜索会话标题、项目或模型..."
              className="w-full min-h-[36px] rounded-xl bg-black/25 border border-white/15 pl-8 pr-8 text-xs focus:outline-none focus:border-sky-400"
            />
            {drawerSearch && (
              <button
                type="button"
                onClick={() => setDrawerSearch('')}
                className="w-6 h-6 rounded-lg hover:bg-white/10 flex items-center justify-center absolute right-1.5 top-1/2 -translate-y-1/2"
                aria-label="清空搜索"
              >
                <X className="w-3.5 h-3.5 opacity-75" />
              </button>
            )}
          </div>

          {syncSummary && (
            <div className="rounded-xl bg-white/5 border border-white/10 px-2.5 py-1.5 text-[11px] opacity-80 flex items-center gap-1.5">
              <HardDriveDownload className="w-3.5 h-3.5 text-emerald-400 shrink-0" />
              <span className="truncate">{syncSummary}</span>
            </div>
          )}

          <div className="flex-1 overflow-y-auto obsidian-scroll space-y-2.5 pr-0.5">
            {projects.map((proj) => {
              const list = groupedSessions.byProject.get(proj.id) || [];
              const searching = Boolean(drawerSearch.trim());
              if (searching && list.length === 0) return null;
              const isCollapsed = !searching && Boolean(collapsedGroups[proj.id]);
              const runningCount = list.filter((s) => s.app_status === 'running').length;
              const hasActiveSession = list.some((s) => s.id === activeSession?.id);
              return (
                <div
                  key={proj.id}
                  className="rounded-2xl bg-white/[0.03] border border-white/10 overflow-hidden"
                >
                  <div className="flex items-center justify-between gap-1 px-2 py-2 bg-white/[0.03]">
                    <button
                      type="button"
                      onClick={() => toggleGroupCollapsed(proj.id)}
                      aria-expanded={!isCollapsed}
                      className="flex-1 min-w-0 flex items-start gap-1.5 text-left rounded-lg px-1 py-0.5 hover:bg-white/5 transition"
                    >
                      {isCollapsed ? (
                        <ChevronRight className="w-4 h-4 shrink-0 mt-0.5 opacity-75" />
                      ) : (
                        <ChevronDown className="w-4 h-4 shrink-0 mt-0.5 text-sky-300" />
                      )}
                      {isCollapsed ? (
                        <FolderClosed className="w-3.5 h-3.5 shrink-0 mt-0.5 text-sky-400/80" />
                      ) : (
                        <FolderOpen className="w-3.5 h-3.5 shrink-0 mt-0.5 text-sky-400" />
                      )}
                      <div className="min-w-0 flex-1">
                        <div className="flex items-center gap-1.5 font-semibold text-xs text-sky-200">
                          <span className="truncate">{proj.name}</span>
                          <span className="px-1.5 py-0.2 rounded-full bg-white/10 text-[10px] font-mono text-slate-200 shrink-0">
                            {list.length}
                          </span>
                          {runningCount > 0 && (
                            <span
                              className="inline-flex items-center gap-1 px-1.5 py-0.2 rounded-full bg-sky-500/25 text-sky-200 text-[10px] shrink-0"
                              title={`${runningCount} 个会话运行中`}
                            >
                              <span className="w-1.5 h-1.5 rounded-full bg-sky-300 prism-pulse" />
                              {runningCount}
                            </span>
                          )}
                          {proj.is_bound && (
                            <span className="px-1.5 py-0.2 rounded bg-emerald-500/20 text-emerald-300 text-[10px] shrink-0">
                              默认
                            </span>
                          )}
                          {isCollapsed && hasActiveSession && (
                            <span className="w-1.5 h-1.5 rounded-full bg-emerald-400 shrink-0" title="包含当前会话" />
                          )}
                        </div>
                        {!isCollapsed && proj.primary_folder && (
                          <div className="text-[10px] opacity-55 font-mono truncate mt-0.5">{proj.primary_folder}</div>
                        )}
                      </div>
                    </button>
                    <div className="flex items-center gap-0.5 shrink-0">
                      {!proj.is_bound && (
                        <button
                          type="button"
                          onClick={(e) => {
                            e.stopPropagation();
                            handleSetDefaultProject(proj);
                          }}
                          className="p-1.5 rounded-lg hover:bg-white/10 opacity-70 hover:opacity-100"
                          title="设为默认新建项目"
                        >
                          <Pin className="w-3.5 h-3.5" />
                        </button>
                      )}
                      <button
                        type="button"
                        onClick={(e) => {
                          e.stopPropagation();
                          handleCreateSession(proj);
                        }}
                        className="p-1.5 rounded-lg bg-sky-500/15 hover:bg-sky-500/25 text-sky-300"
                        title="在此项目新建对话"
                      >
                        <MessageSquarePlus className="w-3.5 h-3.5" />
                      </button>
                    </div>
                  </div>

                  {!isCollapsed && (
                    <div className="p-1.5 space-y-1.5 border-t border-white/5">
                      {list.length === 0 ? (
                        <div className="text-[11px] opacity-50 px-2 py-1.5">暂无会话</div>
                      ) : (
                        list.map((s) => {
                          const selected = s.id === activeSession?.id;
                          const isCached = cachedIds.has(s.id);
                          const mLabel = resolveDisplayLabel(modelFamilies, s.model || s.active_model || '');
                          return (
                            <div
                              key={s.id}
                              className={`flex items-center justify-between gap-2 rounded-xl px-2.5 py-2 text-xs border transition ${
                                selected
                                  ? 'bg-sky-500/20 border-sky-400/40'
                                  : 'bg-white/[0.04] border-transparent hover:bg-white/10'
                              }`}
                            >
                              <button
                                type="button"
                                onClick={async () => {
                                  await loadSessionDetail(s.id, s);
                                  drawerRef.current?.close();
                                }}
                                className="flex-1 min-w-0 text-left space-y-1"
                              >
                                <div className="font-medium truncate text-[13px]">{s.title}</div>
                                <div className="flex items-center gap-1.5 flex-wrap text-[10px]">
                                  {s.app_status === 'running' && (
                                    <span className="px-1.5 py-0.5 rounded bg-sky-500/25 text-sky-200">运行中</span>
                                  )}
                                  {mLabel && (
                                    <span className="px-1.5 py-0.5 rounded bg-violet-500/20 text-violet-200 truncate max-w-[140px]">
                                      {mLabel}
                                    </span>
                                  )}
                                  {isCached && (
                                    <span className="px-1.5 py-0.5 rounded bg-emerald-500/20 text-emerald-200">已缓存</span>
                                  )}
                                  <span className="opacity-60">{s.message_count} 条</span>
                                </div>
                              </button>
                              <button
                                type="button"
                                onClick={() => handleDeleteSession(s.id)}
                                className="w-8 h-8 rounded-lg hover:bg-rose-500/20 text-rose-300 flex items-center justify-center shrink-0"
                                aria-label="删除会话"
                              >
                                <Trash2 className="w-3.5 h-3.5" />
                              </button>
                            </div>
                          );
                        })
                      )}
                    </div>
                  )}
                </div>
              );
            })}

            {groupedSessions.outside.length > 0 && (() => {
              const searching = Boolean(drawerSearch.trim());
              const isCollapsed = !searching && Boolean(collapsedGroups[OUTSIDE_GROUP_KEY]);
              const runningCount = groupedSessions.outside.filter((s) => s.app_status === 'running').length;
              const hasActiveSession = groupedSessions.outside.some((s) => s.id === activeSession?.id);
              return (
                <div className="rounded-2xl bg-white/[0.03] border border-white/10 overflow-hidden">
                  <button
                    type="button"
                    onClick={() => toggleGroupCollapsed(OUTSIDE_GROUP_KEY)}
                    aria-expanded={!isCollapsed}
                    className="w-full flex items-center justify-between gap-2 px-3 py-2.5 bg-white/[0.03] hover:bg-white/[0.06] transition text-left"
                  >
                    <div className="flex items-center gap-1.5 min-w-0 text-xs font-semibold opacity-80">
                      {isCollapsed ? (
                        <ChevronRight className="w-4 h-4 shrink-0" />
                      ) : (
                        <ChevronDown className="w-4 h-4 shrink-0 text-sky-300" />
                      )}
                      <span className="truncate">项目外对话 / 待发送</span>
                      <span className="px-1.5 py-0.2 rounded-full bg-white/10 text-[10px] font-mono shrink-0">
                        {groupedSessions.outside.length}
                      </span>
                      {runningCount > 0 && (
                        <span className="inline-flex items-center gap-1 px-1.5 py-0.2 rounded-full bg-sky-500/25 text-sky-200 text-[10px] shrink-0">
                          <span className="w-1.5 h-1.5 rounded-full bg-sky-300 prism-pulse" />
                          {runningCount}
                        </span>
                      )}
                      {isCollapsed && hasActiveSession && (
                        <span className="w-1.5 h-1.5 rounded-full bg-emerald-400 shrink-0" title="包含当前会话" />
                      )}
                    </div>
                  </button>

                  {!isCollapsed && (
                    <div className="p-1.5 space-y-1.5 border-t border-white/5">
                      {groupedSessions.outside.map((s) => {
                        const selected = s.id === activeSession?.id;
                        const isLocal = s.source === 'antigravity_local';
                        const isCached = cachedIds.has(s.id);
                        const mLabel = resolveDisplayLabel(modelFamilies, s.model || s.active_model || '');
                        return (
                          <div
                            key={s.id}
                            className={`flex items-center justify-between gap-2 rounded-xl px-2.5 py-2 text-xs border transition ${
                              selected
                                ? 'bg-sky-500/20 border-sky-400/40'
                                : 'bg-white/[0.04] border-transparent hover:bg-white/10'
                            }`}
                          >
                            <button
                              type="button"
                              onClick={async () => {
                                await loadSessionDetail(s.id, s);
                                drawerRef.current?.close();
                              }}
                              className="flex-1 min-w-0 text-left space-y-1"
                            >
                              <div className="font-medium truncate text-[13px]">{s.title}</div>
                              <div className="flex items-center gap-1.5 flex-wrap text-[10px]">
                                <span
                                  className={`px-1.5 py-0.5 rounded ${
                                    isLocal ? 'bg-violet-500/25 text-violet-200' : 'bg-sky-500/20 text-sky-200'
                                  }`}
                                >
                                  {isLocal ? '桌面版' : '手机新建'}
                                </span>
                                {mLabel && (
                                  <span className="px-1.5 py-0.5 rounded bg-violet-500/20 text-violet-200 truncate max-w-[120px]">
                                    {mLabel}
                                  </span>
                                )}
                                {isCached && (
                                  <span className="px-1.5 py-0.5 rounded bg-emerald-500/20 text-emerald-200">已缓存</span>
                                )}
                                <span className="opacity-60">{s.message_count} 条</span>
                              </div>
                            </button>
                            <button
                              type="button"
                              onClick={() => handleDeleteSession(s.id)}
                              className="w-8 h-8 rounded-lg hover:bg-rose-500/20 text-rose-300 flex items-center justify-center shrink-0"
                              aria-label="删除会话"
                            >
                              <Trash2 className="w-3.5 h-3.5" />
                            </button>
                          </div>
                        );
                      })}
                    </div>
                  )}
                </div>
              );
            })()}

            {drawerSearch.trim() &&
              groupedSessions.outside.length === 0 &&
              projects.every((p) => (groupedSessions.byProject.get(p.id) || []).length === 0) && (
                <div className="py-8 text-center text-xs opacity-60">没有匹配「{drawerSearch.trim()}」的会话</div>
              )}
          </div>
        </div>
      </dialog>

      {/* Fullscreen Zoomable Lightbox for Images & Stickers */}
      <ImageLightbox image={lightbox} onClose={() => setLightbox(null)} />
    </div>
  );
}
