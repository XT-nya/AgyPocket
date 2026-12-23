import { useEffect, useMemo, useRef, useState } from 'react';
import { useDesktopSelection } from '../utils/desktopSelection';
import { messageTime } from '../utils/messageTime';
import ReactMarkdown, { type Components } from 'react-markdown';
import rehypeHighlight from 'rehype-highlight';
import remarkGfm from 'remark-gfm';
import {
  AlertTriangle,
  ArrowDown,
  ArrowUpRight,
  ArrowUp,
  CheckCheck,
  Check,
  ChevronDown,
  ChevronRight,
  ChevronsDownUp,
  ChevronsUpDown,
  Clock3,
  Copy,
  Download,
  FileText,
  GitPullRequest,
  ListPlus,
  FolderClosed,
  FolderGit2,
  FolderOpen,
  HardDriveDownload,
  Image as ImageIcon,
  MessageSquarePlus,
  PanelLeft,
  Pencil,
  Pin,
  RefreshCw,
  Search,
  Send,
  SlidersHorizontal,
  Square,
  Trash2,
  X,
} from 'lucide-react';
import {
  api,
  ApiError,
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
  type QueuedMessageItem,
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

const PULL_BATCH_SIZE = 20;
type SyncStage = '对齐索引' | '拉取会话' | '刷新列表' | '载入详情';

function syncError(stage: SyncStage, error: unknown): string {
  if (!(error instanceof ApiError)) {
    return error instanceof TypeError || (error instanceof DOMException && error.name === 'TimeoutError')
      ? `${stage}时连接中断，请检查网络后重试`
      : `${stage}未完成，请稍后重试`;
  }
  const code = error.status;
  const reason =
    code === 401 || code === 403 ? '请重新登录' :
    code === 503 && (stage === '对齐索引' || stage === '拉取会话') ? '桌面索引暂不可读，请稍后重试' :
    code === 404 && stage === '载入详情' ? '会话已变更，请刷新列表' :
    code === 408 || code === 504 ? '连接超时，请重试' :
    code >= 500 ? '网关暂不可用，请稍后重试' : '请求未完成，请重试';
  return `${stage}（${code}）· ${reason}`;
}

interface ChatWorkbenchProps {
  active?: boolean;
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

function isSameSessionView(a: SessionDetail | null, b: SessionDetail): boolean {
  if (!a || a.id !== b.id) return false;
  if (
    a.title !== b.title ||
    a.app_status !== b.app_status ||
    a.active_model !== b.active_model ||
    a.model !== b.model ||
    a.sync_fingerprint !== b.sync_fingerprint ||
    a.messages.length !== b.messages.length
  ) {
    return false;
  }
  const lastA = a.messages[a.messages.length - 1];
  const lastB = b.messages[b.messages.length - 1];
  if (a.messages.some((msg, i) => msg.id !== b.messages[i].id ||
    (msg.role === 'user' && (msg.timestamp !== b.messages[i].timestamp || msg.content !== b.messages[i].content)))) return false;
  if (!lastA && !lastB) return true;
  if (!lastA || !lastB) return false;
  return (
    lastA.id === lastB.id &&
    lastA.role === lastB.role &&
    lastA.status === lastB.status &&
    lastA.content === lastB.content &&
    lastA.thought === lastB.thought &&
    lastA.cards.length === lastB.cards.length &&
    (lastA.timeline?.length || 0) === (lastB.timeline?.length || 0)
  );
}

function WelcomeOrbit() {
  return (
    <svg className="agy-orbit" viewBox="0 0 174 94" fill="none" stroke="currentColor" strokeWidth="1.5" aria-hidden="true">
      <defs>
        <pattern id="agy-stars" width="9" height="9" patternUnits="userSpaceOnUse">
          <circle cx="3" cy="3" r=".8" fill="currentColor" stroke="none" />
        </pattern>
      </defs>
      <rect x="9" y="4" width="156" height="86" rx="38" fill="url(#agy-stars)" stroke="none" opacity=".28" />
      <g transform="rotate(-18 87 47)">
        <ellipse cx="87" cy="47" rx="63" ry="14" opacity=".5" />
        <circle cx="87" cy="47" r="31" fill="var(--bg-canvas)" />
        <circle cx="87" cy="47" r="26" fill="currentColor" stroke="none" opacity=".1" />
        <path d="M24 47a63 14 0 0 0 126 0M74 32q10-10 23-3M79 68q10 4 19-1" strokeLinecap="round" />
        <circle cx="140" cy="54.5" r="3" fill="var(--bg-canvas)" />
      </g>
      <path d="M32 22h10m-5-5v10m91 43h9m-4.5-4.5v9m-101-1h5m-2.5-2.5v5" strokeLinecap="round" />
    </svg>
  );
}

export function ChatWorkbench({
  active = true,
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
  // A native board selection can change sessions while an old send is in
  // flight. Each callback updates only the draft it was created for.
  const draftKey = activeSession?.id || '';
  const [drafts, setDrafts] = useState<Record<string, string>>({});
  const [screenshots, setScreenshots] = useState<Record<string, boolean>>({});
  const prompt = drafts[draftKey] || '';
  const attachScreenshot = !!screenshots[draftKey];
  const setPrompt = (value: string | ((s: string) => string)) => setDrafts(prev => ({
    ...prev, [draftKey]: typeof value === 'function' ? value(prev[draftKey] || '') : value,
  }));
  const setAttachScreenshot = (value: boolean | ((s: boolean) => boolean)) => setScreenshots(prev => ({
    ...prev, [draftKey]: typeof value === 'function' ? value(!!prev[draftKey]) : value,
  }));
  const [showJumpBottom, setShowJumpBottom] = useState(false);
  const [syncingLocal, setSyncingLocal] = useState(false);
  const [syncSummary, setSyncSummary] = useState('');
  const [cachedIds, setCachedIds] = useState<Set<string>>(new Set());
  const [pendingApprovals, setPendingApprovals] = useState<PendingApproval[]>([]);
  const [dismissedBridgeBanner, setDismissedBridgeBanner] = useState(false);
  const [lightbox, setLightbox] = useState<{ src: string; alt: string } | null>(null);
  const [collapsedGroups, setCollapsedGroups] = useState<Record<string, boolean>>(loadCollapsedGroups);
  const [drawerSearch, setDrawerSearch] = useState('');
  const [queuedBySession, setQueuedBySession] = useState<Record<string, QueuedMessageItem[]>>({});

  const wsRef = useRef<ManagedWebSocket | null>(null);
  const scrollRef = useRef<HTMLDivElement>(null);
  const drawerRef = useRef<HTMLDialogElement>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const activeSessionIdRef = useRef<string>('');
  const activeSessionRef = useRef<SessionDetail | null>(null);
  const lightboxRefState = useRef<{ src: string; alt: string } | null>(null);
  const syncSeqBySessionRef = useRef<Record<string, number>>({});
  const pauseGuardRef = useRef<{ sessionId: string; until: number } | null>(null);
  const optimisticSendRef = useRef<{ sessionId: string; until: number } | null>(null);
  const loadReqIdRef = useRef<number>(0);
  const selectionVersionRef = useRef(0);
  const listReqIdRef = useRef(0);
  const syncRef = useRef<AbortController | null>(null);
  const openingRef = useRef(0);
  const reconcilingSessionRef = useRef<string>('');

  const isPauseGuarded = (sid: string): boolean => {
    const guard = pauseGuardRef.current;
    if (!guard || guard.sessionId !== sid) return false;
    if (Date.now() > guard.until) {
      pauseGuardRef.current = null;
      return false;
    }
    return true;
  };

  const acceptSyncSeq = (sid: string, rawSeq: unknown): boolean => {
    if (!sid || typeof rawSeq !== 'number' || !Number.isFinite(rawSeq) || rawSeq <= 0) {
      return true;
    }
    const prev = syncSeqBySessionRef.current[sid] || 0;
    if (rawSeq < prev) {
      return false;
    }
    syncSeqBySessionRef.current[sid] = rawSeq;
    return true;
  };

  const applyQueueUpdate = (sid: string, list: unknown) => {
    if (!sid || !Array.isArray(list)) return;
    const normalized = list as QueuedMessageItem[];
    setQueuedBySession((prev) => {
      const cur = prev[sid] || [];
      if (
        cur.length === normalized.length &&
        cur.every((item, idx) => item.id === normalized[idx]?.id && item.content === normalized[idx]?.content)
      ) {
        return prev;
      }
      return { ...prev, [sid]: normalized };
    });
  };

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
    const reqId = ++loadReqIdRef.current;
    const cached = await getCachedSession(id).catch(() => null);
    if (reqId !== loadReqIdRef.current) return;
    const hintRunning = Boolean(summaryHint?.running || summaryHint?.app_status === 'running') && !summaryHint?.paused;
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
        !(summaryHint.queued_count && summaryHint.queued_count > 0) &&
        !cachedHasStreaming &&
        cachedHasTimeline
      ) {
        setAgentStatus(summaryHint.paused ? 'aborted' : 'idle');
        wsRef.current?.sendJson({ type: 'watch_session', session_id: id });
        if (cached.agy_conversation_id) {
          api
            .getSessionTelemetry(id)
            .then((t) => {
              if (activeSessionIdRef.current === id) setTelemetry(t.telemetry);
            })
            .catch(() => {});
        } else {
          setTelemetry(null);
        }
        return;
      }
    }
    const res = await api.getSession(id);
    if (reqId !== loadReqIdRef.current) return;
    if (!acceptSyncSeq(id, res.sync_seq)) return;
    const guarded = isPauseGuarded(id);
    const isSessionRunning = !guarded && !res.paused && Boolean(res.running || res.session.app_status === 'running');
    setActiveSession(res.session);
    setTelemetry(res.telemetry || null);
    applyQueueUpdate(id, res.queued_messages);
    setAgentStatus(isSessionRunning ? 'running' : res.paused || guarded ? 'aborted' : 'idle');
    wsRef.current?.sendJson({ type: 'watch_session', session_id: res.session.id });
    if (await putCachedSession(res.session).catch(() => false)) {
      setCachedIds((prev) => new Set(prev).add(res.session.id));
    }
  };

  useDesktopSelection('chat', ({ id }) => {
    if (!/^[a-zA-Z0-9_-]{1,128}$/.test(id)) return false;
    const version = ++selectionVersionRef.current;
    openingRef.current = version;
    drawerRef.current?.close();
    void loadSessionDetail(id, sessions.find(item => item.id === id)).catch(error => {
      if (version === selectionVersionRef.current) onToast(syncError('载入详情', error));
    }).finally(() => {
      if (openingRef.current === version) openingRef.current = 0;
    });
    return true;
  });

  const openFromDrawer = async (session: SessionSummary) => {
    const version = ++selectionVersionRef.current;
    openingRef.current = version;
    try {
      await loadSessionDetail(session.id, session);
      if (version === selectionVersionRef.current) drawerRef.current?.close();
    } catch (error) {
      if (version === selectionVersionRef.current) onToast(syncError('载入详情', error));
    } finally {
      if (openingRef.current === version) openingRef.current = 0;
    }
  };

  const reconcileActiveSession = async () => {
    const activeId = activeSessionIdRef.current;
    if (!activeId || openingRef.current || reconcilingSessionRef.current === activeId) return;
    reconcilingSessionRef.current = activeId;
    const reqId = ++loadReqIdRef.current;
    try {
      const res = await api.getSession(activeId);
      if (reqId !== loadReqIdRef.current || activeSessionIdRef.current !== activeId) return;
      if (!acceptSyncSeq(activeId, res.sync_seq)) return;

      const opt = optimisticSendRef.current;
      const inOptimisticWindow = Boolean(opt && opt.sessionId === activeId && Date.now() < opt.until);
      const localCur = activeSessionRef.current;
      const localHasPendingBubble = Boolean(localCur?.messages.some((m) => m.id.startsWith('local-')));
      if (inOptimisticWindow && localHasPendingBubble && res.session.messages.length < (localCur?.messages.length || 0)) {
        // Wait for the backend's session_synced echo rather than rolling back a freshly sent local bubble
        return;
      }

      const guarded = isPauseGuarded(activeId);
      const isSessionRunning = !guarded && !res.paused && Boolean(res.running || res.session.app_status === 'running');
      applyQueueUpdate(activeId, res.queued_messages);
      if (!guarded || !res.running) {
        setActiveSession((prev) => (isSameSessionView(prev, res.session) ? prev : res.session));
      }
      setTelemetry(res.telemetry || null);
      setAgentStatus(isSessionRunning ? 'running' : res.paused || guarded ? 'aborted' : 'idle');
      putCachedSession(res.session).catch(() => {});
      setSessions((prev) =>
        prev.map((item) => (item.id === res.session.id ? toSummary(res.session) : item))
      );
      if (isSessionRunning) {
        wsRef.current?.sendJson({ type: 'watch_session', session_id: res.session.id });
      }
    } catch {
      // ignore transient network errors during background/resume
    } finally {
      if (reconcilingSessionRef.current === activeId) {
        reconcilingSessionRef.current = '';
      }
    }
  };

  const refreshSessions = async (
    selectId?: string,
    sync?: { selection: number; setStage: (step: SyncStage) => void }
  ) => {
    const selection = sync?.selection ?? ++selectionVersionRef.current;
    const requestId = sync ? listReqIdRef.current : ++listReqIdRef.current;
    sync?.setStage('刷新列表');
    const res = await api.listSessions();
    if (requestId !== listReqIdRef.current) return;
    setSessions(res.sessions);
    // A drawer click during a slow sync takes precedence, including a pending detail request.
    if (selection !== selectionVersionRef.current || (sync && openingRef.current)) return;
    const active = activeSessionRef.current;
    const hint = res.sessions.find((item) => item.id === (selectId || active?.id))
      ?? (active?.agy_conversation_id ? res.sessions.find((item) => item.agy_conversation_id === active.agy_conversation_id) : undefined)
      ?? res.sessions[0];
    if (!hint) {
      ++loadReqIdRef.current;
      setActiveSession(null);
      setTelemetry(null);
      setAgentStatus('idle');
      return;
    }
    sync?.setStage('载入详情');
    await loadSessionDetail(hint.id, hint);
  };

  const syncLocalAntigravity = async (manual = false, initialCache?: SessionDetail[]) => {
    if (syncRef.current) return;
    const controller = new AbortController();
    const { signal } = controller;
    syncRef.current = controller;
    const selection = selectionVersionRef.current;
    let stage: SyncStage = '对齐索引';
    let received = 0;
    let cacheUnavailable = false;
    setSyncingLocal(true);
    setSyncSummary('正在对齐桌面索引…');
    try {
      const fpMap = await getCachedFingerprintMap(initialCache).catch((): Record<string, string> => ({}));
      if (signal.aborted) return;
      const alignRes = await api.alignLocalSessions(fpMap, signal);
      if (signal.aborted) return;
      const prunedIds = alignRes.pruned_session_ids || [];
      if (prunedIds.length > 0) {
        await Promise.all(prunedIds.map((id) => removeCachedSession(id).catch(() => {})));
        if (signal.aborted) return;
        const removed = new Set(prunedIds);
        setSessions((prev) => prev.filter((s) => !removed.has(s.id)));
        setCachedIds((prev) => {
          const next = new Set(prev);
          for (const id of prunedIds) next.delete(id);
          return next;
        });
      }
      // A matching phone fingerprint cannot restore a missing gateway cache by itself.
      const current = activeSessionRef.current?.agy_conversation_id;
      const changed = alignRes.items
        .filter((item) => item.status !== 'up_to_date' || item.server_cached === false)
        .sort((a, b) => Number(b.conversation_id === current) - Number(a.conversation_id === current) || b.updated_at - a.updated_at);
      stage = '拉取会话';
      for (let start = 0; start < changed.length; start += PULL_BATCH_SIZE) {
        if (signal.aborted) return;
        const ids = changed.slice(start, start + PULL_BATCH_SIZE).map((item) => item.conversation_id);
        const fingerprints = Object.fromEntries(ids.filter((id) => fpMap[id]).map((id) => [id, fpMap[id]]));
        setSyncSummary(`正在拉取会话 · 已检查 ${start}/${changed.length}，已更新 ${received}`);
        const { synced_sessions: batch } = await api.pullLocalSessions(ids, fingerprints, signal);
        if (signal.aborted) return;
        received += batch.length;
        if (!batch.length) continue;
        // Show the available summaries even if a later batch or offline storage fails.
        const updates = batch.map(toSummary);
        setSessions((prev) => {
          const merged = new Map(prev.map((item) => [item.id, item]));
          for (const update of updates) {
            const existing = merged.get(update.id);
            if (!existing || existing.updated_at <= update.updated_at) {
              merged.set(update.id, { ...existing, ...update });
            }
          }
          return [...merged.values()].sort((a, b) => b.updated_at - a.updated_at);
        });
        if (await putCachedSessions(batch).catch(() => false)) {
          setCachedIds((prev) => new Set([...prev, ...updates.map((item) => item.id)]));
        } else {
          cacheUnavailable = true;
        }
      }
      if (signal.aborted) return;
      await refreshSessions(undefined, {
        selection,
        setStage(step) {
          stage = step;
          setSyncSummary(`正在${step}…`);
        },
      });
      if (signal.aborted) return;
      const remaining = changed.length - received;
      const summary = (changed.length ? `已更新 ${received} 个桌面会话` : `已对齐，${alignRes.counts.total} 个桌面会话均为最新`)
        + (remaining > 0 ? `，${remaining} 个待下次刷新` : '')
        + (cacheUnavailable ? '，部分内容未能离线缓存' : '');
      setSyncSummary(summary);
      if (manual) onToast(summary);
    } catch (error) {
      if (signal.aborted) return;
      const summary = (received ? `已更新 ${received} 个 · ` : '') + syncError(stage, error);
      setSyncSummary(summary);
      if (manual) onToast(summary);
    } finally {
      if (syncRef.current === controller) {
        syncRef.current = null;
        setSyncingLocal(false);
      }
    }
  };

  useEffect(() => {
    let cancelled = false;
    (async () => {
      const cached = await getAllCachedSessions().catch(() => []);
      if (!cancelled && cached.length > 0 && !selectionVersionRef.current && !syncRef.current) {
        cached.sort((a, b) => b.updated_at - a.updated_at);
        setCachedIds(new Set(cached.map((c) => c.id)));
        setSessions((prev) => prev.length ? prev : cached.map(toSummary));
        setActiveSession(cached[0]);
      }
      if (!cancelled) {
        await syncLocalAntigravity(false, cached);
      }
    })();
    return () => {
      cancelled = true;
      syncRef.current?.abort();
      syncRef.current = null;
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
          // The gateway numbers events in memory. After a desktop restart
          // the new stream may start at 1 even for an existing conversation.
          syncSeqBySessionRef.current = {};
          if (reconcilingSessionRef.current && !openingRef.current) loadReqIdRef.current++;
          reconcilingSessionRef.current = '';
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

        if (type === 'queue_updated') {
          const qsid = String(ev.session_id || '');
          if (qsid && acceptSyncSeq(qsid, ev.sync_seq)) {
            applyQueueUpdate(qsid, ev.queue);
          }
          return;
        }

        if (type === 'session_snapshot') {
          const snapList = (ev.sessions as SessionSummary[]) || [];
          if (snapList.length > 0) {
            setSessions(snapList);
            const curId = activeSessionIdRef.current;
            const curSnap = curId ? snapList.find((s) => s.id === curId) : undefined;
            if (curSnap) {
              if (!acceptSyncSeq(curId, curSnap.sync_seq)) {
                return;
              }
              const guarded = isPauseGuarded(curId);
              const snapRunning = !guarded && !curSnap.paused && Boolean(curSnap.running || curSnap.app_status === 'running');
              if (!guarded || !curSnap.running) {
                setAgentStatus(snapRunning ? 'running' : curSnap.paused || guarded ? 'aborted' : 'idle');
              }
              const localCur = activeSessionRef.current;
              const opt = optimisticSendRef.current;
              const inOptimistic = Boolean(opt && opt.sessionId === curId && Date.now() < opt.until);
              const localStreaming = Boolean(
                localCur?.messages.some((m) => m.role === 'assistant' && m.status === 'streaming')
              );
              const fpChanged =
                Boolean(curSnap.sync_fingerprint) &&
                localCur?.sync_fingerprint !== curSnap.sync_fingerprint;
              const countGrew =
                localCur != null && curSnap.message_count > localCur.messages.length;
              const countDiverged =
                !inOptimistic && localCur != null && curSnap.message_count !== localCur.messages.length;
              if ((!snapRunning && localStreaming) || fpChanged || countGrew || countDiverged) {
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
          const isPausedEv = Boolean(ev.paused);
          const rawRunning = typeof ev.running === 'boolean' ? ev.running : appStatus === 'running';
          const tel = (ev.telemetry as ConversationTelemetry | null | undefined) || null;
          if (!synced) return;

          if (!acceptSyncSeq(synced.id, ev.sync_seq)) {
            return;
          }
          if (Array.isArray(ev.queued_messages)) {
            applyQueueUpdate(synced.id, ev.queued_messages);
          }

          const guarded = isPauseGuarded(synced.id);
          if (guarded && rawRunning) {
            // Drop stale running broadcast while pause guard is active
            return;
          }
          const isSyncedRunning = !guarded && !isPausedEv && rawRunning;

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
            setActiveSession((prev) => (isSameSessionView(prev, synced) ? prev : synced));
            if (tel) setTelemetry(tel);
            setAgentStatus(isSyncedRunning ? 'running' : isPausedEv || guarded ? 'aborted' : 'idle');
          }
          return;
        }

        const sid = String(ev.session_id || '');
        const mid = String(ev.message_id || '');
        if (!sid || sid !== activeSessionIdRef.current) return;

        if (!acceptSyncSeq(sid, ev.sync_seq)) return;

        if (type === 'run_start') {
          if (isPauseGuarded(sid)) return;
          applyQueueUpdate(sid, ev.queued_messages);
          const user = ev.user_message as ChatMessage | undefined;
          setAgentStatus('running');
          setActiveSession((prev) => {
            if (!prev || prev.id !== sid) return prev;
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
            const messages = [...prev.messages];
            if (user?.role === 'user' && !messages.some(m => m.id === user.id)) {
              if (messages.at(-1)?.id.startsWith('local-')) messages.pop();
              messages.push(user);
            }
            return { ...prev, messages: [...messages, nextMsg] };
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
          const msg = String(ev.message || '执行失败');
          onToast(`发送失败：${msg}`);
          setActiveSession((prev) =>
            prev
              ? {
                  ...prev,
                  messages: prev.messages.map((m) =>
                    m.id === ev.failed_user_id ? { ...m, status: 'error' } :
                      m.id === mid ? { ...m, content: m.content || `执行出错：${msg}`, status: 'error' } : m
                  ),
                }
              : prev
          );
        } else if (type === 'run_done') {
          const finalSt = String(ev.status || 'done') as ChatMessage['status'];
          const nextAgentStatus =
            finalSt === 'error' ? 'error' : finalSt === 'aborted' || Boolean(ev.paused) ? 'aborted' : 'idle';
          setAgentStatus(nextAgentStatus);
          setActiveSession((prev) => {
            if (!prev) return prev;
            const nextSession: SessionDetail = {
              ...prev,
              app_status: finalSt === 'error' ? 'error' : 'idle',
              messages: prev.messages.map((m) =>
                m.id === ev.failed_user_id ? { ...m, status: 'error' } :
                  m.id === mid || m.status === 'streaming' ? { ...m, status: finalSt } : m
              ),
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

  const canAppend = Boolean(bridgeStatus?.sidecar_running && bridgeStatus.supports_as_user && activeSession?.agy_conversation_id);
  const handleSend = () => {
    const trimmed = prompt.trim();
    if (!trimmed || !activeSession) return;
    const live = agentStatus === 'running' || agentStatus === 'thinking';
    if (live && !canAppend) return handleQueuePrompt();
    pauseGuardRef.current = null;
    optimisticSendRef.current = { sessionId: activeSession.id, until: Date.now() + 3500 };
    const modelForDispatch = activeSession.agy_conversation_id
      ? activeSession.model || ''
      : activeSession.model || model;
    const sent = wsRef.current?.sendJson({
      type: 'send_prompt',
      inject_live: live,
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

  const handleQueuePrompt = () => {
    const trimmed = prompt.trim();
    if (!trimmed || !activeSession) return;
    const sid = activeSession.id;
    const modelForDispatch = activeSession.agy_conversation_id
      ? activeSession.model || ''
      : activeSession.model || model;
    const projId = activeSession.project_id || boundProjectId;
    const withShot = attachScreenshot;
    const queueId = `q-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 6)}`;

    const optimisticItem: QueuedMessageItem = {
      id: queueId,
      content: trimmed,
      model: modelForDispatch,
      project_id: projId,
      has_screenshot: withShot,
      created_at: Date.now() / 1000,
    };
    setQueuedBySession((prev) => ({
      ...prev,
      [sid]: [...(prev[sid] || []), optimisticItem],
    }));
    setPrompt('');
    setAttachScreenshot(false);

    const sent = wsRef.current?.sendJson({
      type: 'queue_message',
      session_id: sid,
      queue_id: queueId,
      prompt: trimmed,
      model: modelForDispatch,
      project_id: projId,
      attach_screenshot: withShot,
    });
    if (!sent) {
      api
        .queueSessionMessage(sid, {
          queue_id: queueId,
          prompt: trimmed,
          model: modelForDispatch,
          project_id: projId,
          attach_screenshot: withShot,
        })
        .then((res) => {
          if (acceptSyncSeq(sid, res.sync_seq)) applyQueueUpdate(sid, res.queue);
        })
        .catch(() => {
          setQueuedBySession((prev) => ({
            ...prev,
            [sid]: (prev[sid] || []).filter((x) => x.id !== queueId),
          }));
          setPrompt(trimmed);
          onToast('加入待发送失败，请重试');
        });
    }
  };

  const handleSendQueuedNow = (item: QueuedMessageItem) => {
    if (!activeSession) return;
    const sid = activeSession.id;
    pauseGuardRef.current = null;
    optimisticSendRef.current = { sessionId: sid, until: Date.now() + 3500 };

    setQueuedBySession((prev) => ({
      ...prev,
      [sid]: (prev[sid] || []).filter((q) => q.id !== item.id),
    }));

    // Only insert the message after the server wins the race with auto-flush.
    // Both paths publish the same user bubble via run_start/session_synced.
    setShowJumpBottom(false);

    const sent = wsRef.current?.sendJson({
      type: 'send_queued_now',
      session_id: sid,
      queue_id: item.id,
    });
    if (!sent) {
      api
        .sendQueuedNow(sid, item.id)
        .then((res) => { if (acceptSyncSeq(sid, res.sync_seq)) applyQueueUpdate(sid, res.queue); })
        .catch(() => { void reconcileActiveSession(); onToast('未确认发送，正在同步队列'); });
    }
  };

  const handleCancelQueued = (item: QueuedMessageItem) => {
    if (!activeSession) return;
    const sid = activeSession.id;
    setQueuedBySession((prev) => ({
      ...prev,
      [sid]: (prev[sid] || []).filter((q) => q.id !== item.id),
    }));
    const sent = wsRef.current?.sendJson({
      type: 'cancel_queued',
      session_id: sid,
      queue_id: item.id,
    });
    if (!sent) {
      api.cancelQueuedMessage(sid, item.id).then(res => {
        if (acceptSyncSeq(sid, res.sync_seq)) applyQueueUpdate(sid, res.queue);
      }).catch(() => void reconcileActiveSession());
    }
  };

  const handleEditQueued = (item: QueuedMessageItem) => {
    handleCancelQueued(item);
    setPrompt((prev) => (prev.trim() ? `${item.content}\n${prev}` : item.content));
    window.setTimeout(() => textareaRef.current?.focus(), 20);
  };

  const handleAbort = () => {
    if (!activeSession) return;
    const sid = activeSession.id;
    pauseGuardRef.current = { sessionId: sid, until: Date.now() + 5000 };
    setAgentStatus('aborted');
    setActiveSession((prev) => {
      if (!prev || prev.id !== sid) return prev;
      return {
        ...prev,
        app_status: 'idle',
        messages: prev.messages.map((m) => (m.status === 'streaming' ? { ...m, status: 'aborted' } : m)),
      };
    });
    const sent = wsRef.current?.sendJson({ type: 'abort', session_id: sid });
    if (!sent) {
      api
        .pauseSession(sid)
        .then((res) => {
          if (acceptSyncSeq(sid, res.sync_seq)) applyQueueUpdate(sid, res.queued_messages);
        })
        .catch(() => {});
    }
    onToast('已发送暂停指令');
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
  const hasDraft = Boolean(prompt.trim());
  const activeQueue = activeSession ? queuedBySession[activeSession.id] || [] : [];
  const isExistingConv = Boolean(activeSession?.agy_conversation_id);

  return (
    <div className="flex-1 min-h-0 flex flex-col relative overflow-hidden">
      {active && <PrismHorizonCanvas status={agentStatus} awaitingApproval={pendingApprovals.length > 0} />}

      {/* Compact Session Strip */}
      <div className="agy-session-strip relative z-10 px-3 py-1.5 flex items-center justify-between gap-2 text-xs">
        <button
          type="button"
          onClick={() => drawerRef.current?.showModal()}
          aria-label={`打开会话列表，当前为${activeSession?.title || '主工作台'}`}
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
          {activeSession?.workspace_dir && (
            <span className="hidden md:inline-flex items-center gap-1 opacity-65 max-w-[180px] truncate">
              <FolderGit2 className="w-3.5 h-3.5" />
              <span className="truncate">{activeSession.workspace_dir}</span>
            </span>
          )}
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
            <span className="leading-relaxed [overflow-wrap:anywhere]">
              {bridgeStatus.needs_app_restart
                ? '联动插件已启用。请重启电脑上的 Antigravity，启用消息同步和审批。'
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
          <div className="agy-welcome">
            <WelcomeOrbit />
            <h2>Antigravity</h2>
            <button type="button" className="agy-welcome-model" onClick={() => onSetModelPickerOpen(true)}>
              <SlidersHorizontal size={14} />
              <span className="truncate">{effectiveModelLabel || '选择模型与思考强度'}</span>
            </button>
            <div className="agy-suggestions">
              {[
                { icon: GitPullRequest, sample: '检查当前项目最近改动并汇报' },
                { icon: CheckCheck, sample: '运行项目测试确认状态' },
                { icon: Pencil, sample: '/plan 设计一个新功能' },
              ].map(({ icon: Icon, sample }) => (
                <button
                  key={sample}
                  type="button"
                  onClick={() => {
                    setPrompt(sample);
                    textareaRef.current?.focus();
                  }}
                >
                  <Icon size={16} />
                  <span>{sample}</span>
                  <ArrowUpRight size={15} />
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
                  {msg.timestamp > 0 && <div className="agy-message-time">
                    {messageTime(msg.timestamp)}
                    {msg.status === 'error' ? ' 发送失败' :
                      /^(local-|phone-)/.test(msg.id) ? ' 待桌面确认' : ''}
                  </div>}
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
      <div className="agy-composer relative z-20 px-3 pt-1.5 pb-[calc(0.65rem+env(safe-area-inset-bottom))] space-y-2 glass-panel">
        {active && <PixelPets busy={isBusy} awaitingApproval={pendingApprovals.length > 0} />}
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

        {activeQueue.length > 0 && (
          <div className="rounded-2xl bg-sky-500/[0.08] border border-sky-400/25 px-2.5 py-2 space-y-1.5">
            <div className="flex items-center justify-between text-[11px] text-sky-200/85">
              <span className="inline-flex items-center gap-1.5 font-medium">
                <Clock3 className="w-3.5 h-3.5 text-sky-400 shrink-0" />
                <span>待发送 ({activeQueue.length})</span>
              </span>
              <span className="opacity-70 truncate">
                {isBusy ? '点「发送」立即发给当前任务，不中断进程' : '点击发送或编辑'}
              </span>
            </div>
            <div className="space-y-1 max-h-32 overflow-y-auto obsidian-scroll">
              {activeQueue.map((item) => (
                <div
                  key={item.id}
                  className="flex items-center gap-2 rounded-xl bg-black/30 border border-white/10 px-2.5 py-1.5 text-xs"
                >
                  <div className="flex-1 min-w-0">
                    <div className="line-clamp-2 text-slate-100/95 break-words leading-snug">
                      {item.content}
                    </div>
                    {item.has_screenshot && (
                      <span className="inline-block mt-0.5 px-1.5 py-0.2 rounded bg-sky-500/20 text-sky-300 text-[10px]">
                        附带截图
                      </span>
                    )}
                  </div>
                  <div className="flex items-center gap-1 shrink-0">
                    <button
                      type="button"
                      onClick={() => handleSendQueuedNow(item)}
                      className="inline-flex items-center gap-1 px-2.5 min-h-[30px] rounded-lg bg-gradient-to-br from-sky-500 to-indigo-500 text-white font-medium text-[11px] active:scale-95 transition shadow-sm shadow-sky-500/20"
                      title={isBusy ? '立即发送给正在运行的任务（不中断进程）' : '立即发送'}
                    >
                      <Send className="w-3 h-3" />
                      <span>发送</span>
                    </button>
                    <button
                      type="button"
                      onClick={() => handleEditQueued(item)}
                      className="w-7 h-[30px] rounded-lg bg-white/5 hover:bg-white/15 text-slate-200 flex items-center justify-center active:scale-95 transition"
                      aria-label="放回输入框编辑"
                      title="编辑"
                    >
                      <Pencil className="w-3.5 h-3.5" />
                    </button>
                    <button
                      type="button"
                      onClick={() => handleCancelQueued(item)}
                      className="w-7 h-[30px] rounded-lg bg-white/5 hover:bg-rose-500/25 text-slate-300 hover:text-rose-200 flex items-center justify-center active:scale-95 transition"
                      aria-label="删除待发送"
                      title="删除"
                    >
                      <X className="w-3.5 h-3.5" />
                    </button>
                  </div>
                </div>
              ))}
            </div>
          </div>
        )}

        <div className="agy-compose-row flex items-end gap-2">
          <textarea
            ref={textareaRef}
            aria-label="给 Antigravity 的指令"
            rows={1}
            value={prompt}
            onChange={(e) => setPrompt(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && !e.nativeEvent.isComposing && !e.shiftKey && window.innerWidth >= 768) {
                e.preventDefault();
                handleSend();
              }
            }}
            placeholder={
              isBusy
                ? (canAppend ? '追加到当前任务…' : '输入消息，点箭头加入队列')
                : '给 Antigravity 发送指令'
            }
            className="flex-1 min-h-[46px] max-h-36 rounded-2xl bg-black/25 border border-white/15 px-3.5 py-2.5 text-sm resize-none focus:outline-none focus:border-sky-400 obsidian-scroll"
          />
          {isBusy && !hasDraft ? (
            <button
              type="button"
              onClick={handleAbort}
              className="w-12 h-[46px] shrink-0 rounded-2xl bg-rose-500/30 border border-rose-400/50 text-rose-100 flex items-center justify-center active:scale-95 transition"
              aria-label="暂停当前任务"
              title="暂停当前任务"
            >
              <Square className="w-4 h-4 fill-current" />
            </button>
          ) : isBusy && hasDraft && !canAppend ? (
            <button
              type="button"
              onClick={handleQueuePrompt}
              className="w-12 h-[46px] shrink-0 rounded-2xl bg-gradient-to-br from-sky-500 to-indigo-500 border border-sky-300/40 text-white flex items-center justify-center active:scale-95 transition shadow-md shadow-sky-500/25"
              aria-label="加入待发送"
              title="加入待发送队列（随后可在待发送条上点「发送」立即插队）"
            >
              <ArrowUp className="w-5 h-5" />
            </button>
          ) : (<>
            {isBusy && canAppend && <button type="button" onClick={handleQueuePrompt}
              className="agy-queue-extra" aria-label="加入待发送" title="当前任务结束后发送">
              <ListPlus size={18} />排队
            </button>}
            <button
              type="button"
              onClick={handleSend}
              disabled={!hasDraft}
              className="w-12 h-[46px] shrink-0 rounded-2xl bg-gradient-to-br from-sky-500 to-indigo-500 text-white flex items-center justify-center disabled:opacity-40 active:scale-95 transition shadow-md shadow-sky-500/20"
              aria-label={isBusy ? '追加到当前任务' : '发送指令'}
              title={isBusy ? '追加到当前任务' : '发送指令'}
            >
              <ArrowUp className="w-5 h-5" />
            </button>
          </>)}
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
              <span role="status" className="min-w-0 break-words">{syncSummary}</span>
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
                                onClick={() => openFromDrawer(s)}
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
                              onClick={() => openFromDrawer(s)}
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
