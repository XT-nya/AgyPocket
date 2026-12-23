import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import {
  ArrowDown, ArrowUp, ArrowUpRight, ChevronDown, ChevronRight, CircleAlert, FolderOpen,
  Gauge, History, ListPlus, Loader2, Monitor, MoreHorizontal, PanelLeft, RefreshCw, ShieldAlert,
  SlidersHorizontal, Square, SquarePen, X, Zap, ImagePlus, Database, Paperclip,
} from 'lucide-react';
import { codex, errorMessage, requestId, type CodexImage, type DispatchMode, type ModelChoice, type RemoteDraft, type Thread } from '../api/codex';
import { useCodex, useThreadList } from '../components/useCodex';
import { primaryAction } from '../utils/codexComposer';
import { messageTime } from '../utils/messageTime';
import { useDesktopSelection } from '../utils/desktopSelection';
import { CodexLibrary, ThreadButton } from '../components/CodexLibrary';
import { Approvals, Details, effortLabel, ModelPanel, Projects, Sheet } from '../components/CodexPanels';
import { CodexTimeline } from '../components/CodexTimeline';
import { Attachments, bytes } from '../components/CodexFiles';
import { CodexQuestions } from '../components/CodexQuestions';
import { Gallery, ImageChannel, PictureViewer } from '../components/CodexImages';
import type { CodexCache } from '../storage/codexCache';
import '../styles/codex.css';

interface Props {
  cache: CodexCache;
  active: boolean;
  onRemote: (draft?: RemoteDraft) => void;
  quietQuestions: boolean;
  onPendingChange: (count: number) => void;
  registerBackHandler: (handler: () => boolean) => void;
  onToast: (message: string) => void;
}
type Panel = '会话' | '选择项目' | '模型与思考强度' | '连接与会话' | '待审批';
const statusNames: Record<Thread['status'], string> = {
  running: '运行中', paused: '已暂停', idle: '可续聊', external: '电脑端', error: '上轮出错',
};
const LAST = 'agypocket-codex-thread';
const relayLabels = {
  pending: '等本轮读取', taken: '插件已取走', passed: '已交给本轮',
  expired: '未送达 · 已过期', disconnected: '未确认 · 可撤回', uncertain: '结果未知 · 请核对',
};
function lastThread() {
  try { return sessionStorage.getItem(LAST) || ''; } catch { return ''; }
}

function WelcomeArt() {
  return (
    <svg className="cx-art" viewBox="0 0 182 110" fill="none" stroke="currentColor" aria-hidden>
      <defs><pattern id="cx-dots" width="9" height="9" patternUnits="userSpaceOnUse">
        <circle cx="3" cy="3" r=".85" stroke="none" fill="currentColor" />
      </pattern></defs>
      <rect x="10" y="5" width="162" height="99" rx="36" fill="url(#cx-dots)" stroke="none" opacity=".24" />
      <g strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round">
        <path d="M12 71h38m-24 8h44M152 28h20m-36 8h23" opacity=".38" />
        <rect x="66" y="24" width="76" height="54" rx="10" fill="var(--bg-canvas)" />
        <path d="M66 39h76M75 32h1m5 0h1m5 0h1" opacity=".7" />
        <path d="M87 49l9 8-9 8m16 0h12" strokeWidth="3" />
        <g transform="rotate(-10 60 62)"><rect x="42" y="36" width="33" height="57" rx="7" fill="var(--bg-canvas)" />
          <rect x="45" y="39" width="27" height="51" rx="5" fill="currentColor" opacity=".13" stroke="none" />
          <path d="M55 42h7m-7 45h7m-11-26 5 5 10-11" strokeWidth="2" /></g>
        <path d="M36 23h8m-4-4v8m106 60h10m-5-5v10" />
        <circle cx="20" cy="52" r="2" /><circle cx="163" cy="65" r="1.8" />
      </g>
    </svg>
  );
}

type DraftImage = { src: string; size: number };
function readFile(file: File) {
  return new Promise<DraftImage>((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve({ src: String(reader.result), size: file.size });
    reader.onerror = reader.onabort = () => reject(new Error('读取图片失败，请重新选择'));
    reader.readAsDataURL(file);
  });
}

export function CodexWorkbench({ active, cache, onPendingChange, registerBackHandler, onToast, onRemote, quietQuestions }: Props) {
  const [id, setId] = useState(lastThread);
  const [projectId, setProjectId] = useState('');
  const [panel, setPanel] = useState<Panel | null>(null);
  const [image, setImage] = useState<CodexImage | null>(null);
  const [pictures, setPictures] = useState<Record<string, DraftImage[]>>({});
  const [reading, setReading] = useState(false);
  const picker = useRef<HTMLInputElement>(null);
  const filePicker = useRef<HTMLInputElement>(null);
  const [documents, setDocuments] = useState<Record<string, File[]>>({});
  const [progress, setProgress] = useState<number | null>(null);
  const uploading = useRef<AbortController | null>(null);
  useEffect(() => () => uploading.current?.abort(), []);
  const imageChannel = useMemo(() => ({ cache, active, id, open: setImage }), [cache, active, id]);
  const [drafts, setDrafts] = useState<Record<string, string>>({});
  const [selection, setSelection] = useState<ModelChoice | null>(null);
  const [busy, setBusy] = useState('');
  const [showLatest, setShowLatest] = useState(false);
  const scroll = useRef<HTMLDivElement>(null);
  const textarea = useRef<HTMLTextAreaElement>(null);
  const follow = useRef(true);
  const anchor = useRef<number | null>(null);
  const locked = useRef(false);
  // Undo can restore an unclaimed upload on the sending device. Never persist it.
  const undo = useRef(new Map<string, { thread: string; text: string; photos: DraftImage[]; files: File[]; at: number }>());

  const session = useCodex(active, id, onToast, cache);
  const { snapshot, catalog, catalogError, connection, loadError, approvals, refresh } = session;
  const list = useThreadList(active, session.listRevision, cache, catalog, onToast);
  const thread = snapshot?.thread;
  const running = thread?.status === 'running';
  const external = thread?.status === 'external';
  const held = Boolean(snapshot?.writer_held);
  const override = !!selection && (selection.model !== thread?.model || selection.effort !== thread?.effort);
  const nativeInput = catalog?.mode === 'direct' && catalog.follow_desktop;
  const action = nativeInput && id && (!override || running || external) ? 'auto' : primaryAction(snapshot, override);
  const canSteer = action === 'steer' || action === 'relay' || !!(nativeInput && (running || external));
  const relayItems = (snapshot?.relay?.items || []).filter(item => item.state !== 'passed');
  const waiting = snapshot?.queue.filter(q => q.handoff) || [];
  const queued = snapshot?.queue.filter(q => !q.handoff) || [];
  useEffect(() => {
    for (const [mid, data] of undo.current) {
      const status = data.thread === id && snapshot?.relay?.items.find(item => item.id === mid)?.state;
      if ((status && !['pending', 'disconnected'].includes(status)) || Date.now() - data.at > 600000) {
        undo.current.delete(mid);
      }
    }
  }, [id, snapshot?.relay]);
  const remoteOnly = action === 'remote';
  const canQueue = Boolean(catalog?.queue_supported);
  const ready = Boolean(catalog && connection === 'open' && !loadError && !catalogError &&
    (!id || (snapshot && session.verified && !session.cachedAt)));
  const key = id || 'new:' + projectId;
  const draft = drafts[key] || '';
  const attached = pictures[key] || [];
  const files = documents[key] || [];
  const limits = catalog?.file_input;
  const hasInput = Boolean(draft.trim() || attached.length || files.length);
  function addFiles(selected: File[]) {
    if (!selected.length || busy || !limits) return;
    const next = [...files, ...selected];
    if (selected.some(file => !file.size)) return onToast('不能发送空文件，请重新选择');
    if (next.length > limits.max_count || next.reduce((sum, f) => sum + f.size, 0) > limits.max_bytes)
      return onToast(`一次最多 ${limits.max_count} 个文件，合计不超过 ${bytes(limits.max_bytes)}`);
    setDocuments(prev => ({ ...prev, [key]: next }));
  }
  async function attach(files: File[]) {
    if (!files.length || reading || busy) return;
    if (!catalog?.image_input || remoteOnly) return onToast('当前连接不支持带图输入');
    if (files.some(f => !/^image\/(png|jpeg|webp)$/.test(f.type) || !f.size))
      return onToast('请选择 PNG、JPEG 或 WebP 图片');
    const total = [...attached, ...files].reduce((n, f) => n + f.size, 0);
    if (attached.length + files.length > 4 || total > 8 * 1024 * 1024)
      return onToast('一次最多 4 张图片，合计不超过 8 MB');
    setReading(true);
    try {
      const additions = await Promise.all(files.map(readFile));
      setPictures(old => ({ ...old, [key]: [...(old[key] || []), ...additions] }));
    } catch (e) { onToast(errorMessage(e)); }
    finally { setReading(false); }
  }
  const projects = catalog?.projects || [];
  const projectName = (id ? thread?.project_name : projects.find(p => p.id === projectId)?.name) || '无项目';
  const defaultModel = catalog?.models.find(m => m.is_default);
  const choice = (!running && !external && selection) || (id
    ? { model: thread?.model || '', effort: thread?.effort || '' }
    : { model: defaultModel?.id || '', effort: defaultModel?.efforts.length ? defaultModel.default_effort : '' });
  const model = catalog?.models.find(m => m.id === choice.model);
  const invalid = Boolean((choice.model || choice.effort) && catalog &&
    (!model || (choice.effort && !model.efforts.includes(choice.effort))));
  const modelName = model?.name || choice.model || '跟随电脑';
  const usage = snapshot?.telemetry;
  const percent = usage?.limit ? Math.round(usage.context / usage.limit * 100) : null;
  const disabled = Boolean(busy || reading || !hasInput || !ready || (attached.length && (remoteOnly || !catalog?.image_input)));
  const directWaiting = catalog?.mode === 'direct' && !nativeInput && external && !canSteer;
  const primaryDisabled = disabled || directWaiting || (action === 'send' && invalid) || !!(files.length && (remoteOnly || !limits));
  const close = () => setPanel(null);

  useEffect(() => {
    onPendingChange(approvals.length);
    if (!approvals.length && panel === '待审批') close();
  }, [approvals.length, onPendingChange, panel]);
  useEffect(() => {
    if (!active) {
      close();
      setImage(null);
    }
  }, [active]);
  useEffect(() => {
    registerBackHandler(() => {
      if (image) { setImage(null); return true; }
      if (panel) { close(); return true; }
      return false;
    });
  }, [registerBackHandler, image, panel]);
  useEffect(() => {
    try {
      if (id) sessionStorage.setItem(LAST, id);
      else sessionStorage.removeItem(LAST);
    } catch { /* storage disabled */ }
  }, [id]);

  const jump = useCallback(() => {
    follow.current = true;
    setShowLatest(false);
    if (scroll.current) scroll.current.scrollTop = scroll.current.scrollHeight;
  }, []);
  useLayoutEffect(() => {
    follow.current = true;
    setImage(null);
    anchor.current = null;
    setShowLatest(false);
    if (scroll.current) scroll.current.scrollTop = 0;
  }, [id, active]);
  useLayoutEffect(() => {
    const el = scroll.current;
    if (!active || !el || !id) return;
    if (anchor.current !== null) {
      el.scrollTop = el.scrollHeight - anchor.current;
      anchor.current = null;
    } else if (follow.current) jump();
  }, [snapshot, jump, id, active]);
  useLayoutEffect(() => {
    const content = scroll.current?.querySelector('.cx-history');
    if (!active || !content || typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(() => { if (follow.current && anchor.current === null) jump(); });
    observer.observe(content);
    return () => observer.disconnect();
  }, [active, id, !!snapshot, jump]);
  useLayoutEffect(() => {
    const input = textarea.current;
    if (!active || !input) return;
    input.style.height = 'auto';
    input.style.height = input.scrollHeight + 'px';
    if (id && follow.current) jump();
  }, [active, id, draft, external, jump]);

  function openThread(target: string, pid = '') {
    if (locked.current) return;
    setId(target);
    setProjectId(pid);
    setSelection(null);
    close();
    if (id && id === target) refresh();
  }
  useDesktopSelection('codex', ({ id: target }) => {
    if (locked.current || !/^[a-f0-9-]{36}$/i.test(target)) return false;
    openThread(target);
    return true;
  });
  function getTitle(tid: string) {
    return thread?.id === tid ? thread.title : list.page.data.find(t => t.id === tid)?.title || '';
  }
  async function execute(action: string, run: () => Promise<void>) {
    if (locked.current) return;
    locked.current = true;
    setBusy(action);
    try {
      await run();
    } catch (e) {
      onToast(errorMessage(e));
    } finally {
      locked.current = false;
      setBusy('');
      if (action !== 'open') void session.read();
    }
  }
  function transferDraft() {
    if (!thread || disabled || files.length || attached.length) return;
    // Moving a draft between phone tabs doesn't type or submit it on the PC.
    onRemote({ threadId: thread.id, title: thread.title, text: draft });
  }
  function primary() {
    if (primaryDisabled) return;
    if (directWaiting) return;
    if (action === 'remote') return transferDraft();
    submit(action);
  }
  function submit(mode: DispatchMode) {
    if (disabled || (mode === 'queue' && (!canQueue || attached.length)) || (mode !== 'queue' && action !== mode)
      || (mode === 'send' && (external || running || invalid))) return;
    void execute(mode, async () => {
      let target = id;
      if (!target) {
        const created = await codex.create(projectId, choice.model);
        target = created.id;
        setDrafts(prev => ({ ...prev, [key]: '', [target]: draft }));
        setPictures(prev => ({ ...prev, [key]: [], [target]: attached }));
        setDocuments(prev => ({ ...prev, [key]: [], [target]: files }));
        setId(target);
        setSelection(choice);
      }
      // The queue and steering APIs inherit the active model. Never silently
      // substitute a different effort or retry an uncertain write.
      const mid = requestId();
      const ctrl = files.length ? new AbortController() : null;
      uploading.current = ctrl;
      if (ctrl) setProgress(0);
      let delivery: DispatchMode | 'handoff' = mode;
      try {
        const result = await codex.send(target, draft.trim(), mode === 'send' ? choice : { model: '', effort: '' }, mode,
          mode === 'auto' ? snapshot?.last_turn_id : mode === 'relay' ? snapshot?.relay?.turn_id : snapshot?.steer_turn_id,
          attached.map(photo => photo.src), mid,
          ctrl ? { files, progress: setProgress, signal: ctrl.signal } : undefined);
        delivery = result.delivery || mode;
      } finally {
        uploading.current = null;
        setProgress(null);
      }
      if (delivery === 'handoff' || (delivery === 'relay' && (attached.length || files.length))) {
        undo.current.set(mid, { thread: target, text: draft, photos: attached, files, at: Date.now() });
        while (undo.current.size > 3) undo.current.delete(undo.current.keys().next().value!);
      }
      setDrafts(prev => ({ ...prev, [target]: '' }));
      setPictures(prev => ({ ...prev, [target]: [] }));
      setDocuments(prev => ({ ...prev, [target]: [] }));
      setSelection(null);
      if (mode === 'queue') onToast(external || held ? '已加入电脑端队列' : '已加入待发队列');
      else {
        if (nativeInput) onToast('Codex 已接收');
        else if (delivery === 'steer') onToast('已追加到当前回合');
        if (delivery === 'relay') onToast('已送到电脑，等本轮读取');
        if (delivery === 'handoff') onToast('正在等桌面接收，无需重复发送');
        jump();
      }
    });
  }
  function sendNow(qid: string) {
    void execute('start', async () => {
      const result = await codex.startQueued(id, qid, snapshot?.steer_turn_id || snapshot?.relay?.turn_id);
      if (result.delivery === 'handoff') onToast('桌面仍在占用。可撤回到草稿，或在电脑设置中启用桌面直连。');
      if (result.delivery === 'relay') onToast('已交给插件，等本轮读取');
    });
  }
  const library = <CodexLibrary list={list} selected={id} projects={projects} open={openThread}
    create={pid => openThread('', pid)} />;
  const warning = loadError || catalogError;
  const state = session.cachedAt ? '缓存' : connection !== 'open' ? '重连中' : warning ? '同步失败' :
    (!catalog || (id && !snapshot)) ? '同步中' : thread ? statusNames[thread.status] : '已连接';
  const recent = list.page.data.filter(row => !projectId || row.project_id === projectId).slice(0, 3);

  return (
    <ImageChannel value={imageChannel}>
    <div className="cx-root">
      <div className="cx-sidebar">{library}</div>
      <section className="cx-space" aria-label="Codex 工作台">
        <header className="cx-top">
          <button className="cx-icon cx-mobile" onClick={() => setPanel('会话')} aria-label="会话列表"><PanelLeft /></button>
          <button className="cx-title" onClick={() => setPanel(id ? '连接与会话' : '选择项目')}>
            <strong>{id ? getTitle(id) || 'Codex 会话' : '新会话'}</strong>
            <small><FolderOpen size={12} /><span className="truncate">{projectName}</span>{!id && <ChevronDown size={12} />}</small>
          </button>
          <button className="cx-state" data-warn={Boolean(warning || external || connection !== 'open')}
            onClick={() => setPanel('连接与会话')}>
            <i />{state}
          </button>
          <button className="cx-icon" aria-label="连接与会话详情" onClick={() => setPanel('连接与会话')}>
            <MoreHorizontal />
          </button>
          <button className="cx-icon" aria-label="新建会话" onClick={() => openThread('', thread?.project_id || '')}>
            <SquarePen />
          </button>
        </header>
        {approvals.length > 0 && <button className="cx-approval-bar" onClick={() => setPanel('待审批')}>
          <ShieldAlert size={17} /><strong>{approvals.length} 项待审批</strong>
          <span className="truncate">{approvals[0].summary}</span><ChevronRight size={16} />
        </button>}
        {session.cachedAt && <div className="cx-cached" role="status"><Database size={13} />
          <span>本机缓存 · {new Date(session.cachedAt).toLocaleString('zh-CN', { month: 'numeric', day: 'numeric',
            hour: '2-digit', minute: '2-digit' })}</span>
          <span>{connection === 'open' && !warning ? '同步中' : '只读'}</span>
        </div>}
        {warning && <div className="cx-warning" role="alert">
          <CircleAlert size={16} /><span>{warning}</span><button onClick={refresh}><RefreshCw size={13} /> 重试</button>
        </div>}
        <div className="cx-feed">
          <div className="cx-scroll obsidian-scroll" ref={scroll} onScroll={e => {
            if (!id) return;
            const el = e.currentTarget;
            follow.current = el.scrollHeight - el.clientHeight - el.scrollTop < 60;
            setShowLatest(!follow.current);
          }}>
            {!id ? <div className="cx-welcome">
              <WelcomeArt />
              <h1>让 Codex 在电脑上工作</h1>
              <button className="cx-location" onClick={() => setPanel('选择项目')}>
                <FolderOpen size={16} /><span className="truncate">{projectId ? projectName : '选择项目'}</span>
                <ChevronDown size={15} />
              </button>
              <div className="cx-recents">
                <div className="cx-row">
                  <span><History size={15} />{list.query || list.project ? '筛选结果' : '最近会话'}</span>
                  <button className="cx-mobile" onClick={() => setPanel('会话')}>全部会话 <ChevronRight size={14} /></button>
                </div>
                {recent.map(t => <ThreadButton key={t.id} thread={t} open={openThread} saved={list.savedIds.has(t.id)} />)}
                {!recent.length && <p className="cx-note">{list.error || (list.loading ? '正在同步会话…' :
                  projectId ? '可从下方发送第一条消息，或在会话列表中继续之前的工作。' :
                    '发送消息即可开始。未选择项目时，Codex 将使用独立工作区。')}</p>}
              </div>
            </div> : snapshot ? <div className="cx-history">
              {snapshot.next_cursor && <button className="cx-more" disabled={session.loadingOlder || !ready} onClick={() => {
                void session.older(() => {
                  const el = scroll.current;
                  if (el) anchor.current = el.scrollHeight - el.scrollTop;
                  follow.current = false;
                });
              }}>{session.loadingOlder ? '加载中…' : '查看更早消息'}</button>}
              <CodexTimeline items={snapshot.items} running={running} onToast={onToast}
                downloadThread={active && session.verified && !session.cachedAt && connection === 'open' ? id : ''} />
              {(relayItems.length > 0 || waiting.length > 0) && <section className="cx-additions" aria-label="待确认的手机消息">
                {waiting.map(q => <article key={q.id} className="cx-addition">
                  <Attachments files={q.attachments} />
                  <details><summary>{q.text}</summary><p>{q.text}</p></details>
                  <div><span>{q.sent_at ? messageTime(q.sent_at) + ' · ' : ''}等待桌面接收</span>
                    {(!external || canSteer) && <button disabled={!!busy || !ready}
                      onClick={() => sendNow(q.id)}>{canSteer ? '追加本轮' : '立即发送'}</button>}
                    <button disabled={!!busy || !ready} onClick={() => void execute('cancel', async () => {
                      await codex.cancelQueued(id, q.id);
                      // A positive cancellation is required before restoring
                      // input. If the desktop claimed it, never create a duplicate.
                      const saved = q.request_id ? undo.current.get(q.request_id) : undefined;
                      const original = saved?.thread === id ? saved : undefined;
                      if (q.request_id) undo.current.delete(q.request_id);
                      const text = original?.text ?? (q.has_images ? q.text.replace(/^［图片］/, '') : q.text);
                      setDrafts(prev => ({ ...prev, [key]: [prev[key], text].filter(Boolean).join('\n') }));
                      const restore = original && !attached.length && !files.length;
                      if (restore && original.photos.length) setPictures(prev => ({ ...prev, [key]: original.photos }));
                      if (restore && original.files.length) setDocuments(prev => ({ ...prev, [key]: original.files }));
                      onToast(!restore && (q.attachments?.length || q.has_images)
                        ? '已撤回，文字已放回草稿，请重新选择附件' : '已撤回到草稿');
                    })}>撤回到草稿</button>
                  </div>
                  {!canSteer && <small>一直没收到？先撤回，再到电脑 AgyPocket 的「设置」启用桌面直连。</small>}
                </article>)}
                {relayItems.map(m => <article key={m.id} className="cx-addition">
                  <Gallery images={m.images} />
                  <Attachments files={m.attachments} />
                  <details><summary>{m.text}</summary><p>{m.text}</p></details>
                  <div><span data-state={m.state}>{m.created_at ? messageTime(m.created_at) + ' · ' : ''}{relayLabels[m.state]}</span>
                    {(m.state === 'pending' || m.state === 'disconnected') &&
                      <button disabled={!!busy || !ready} onClick={() => void execute('recall', async () => {
                        await codex.cancelRelay(id, m.id);
                        const original = undo.current.get(m.id);
                        undo.current.delete(m.id);
                        const photos = original?.thread === id ? original.photos : [];
                        const canRestore = photos.length && photos.length + attached.length <= 4 &&
                          [...photos, ...attached].reduce((size, pic) => size + pic.size, 0) <= 8 * 1024 * 1024;
                        if (canRestore) setPictures(prev => ({ ...prev, [key]: [...attached, ...photos] }));
                        const restored = original?.thread === id ? original.files : [];
                        const merged = [...files, ...restored];
                        const canRestoreFiles = limits && restored.length && merged.length <= limits.max_count &&
                          merged.reduce((sum, f) => sum + f.size, 0) <= limits.max_bytes;
                        if (canRestoreFiles) setDocuments(prev => ({ ...prev, [key]: merged }));
                        setDrafts(prev => ({ ...prev, [key]: [prev[key], original?.text ?? m.text].filter(Boolean).join('\n') }));
                        onToast((m.images?.length && !canRestore) || (m.attachments?.length && !canRestoreFiles) ?
                          '已撤回，缺少的附件请重新选择' : '已撤回，草稿已放回输入框');
                      })}>撤回</button>}
                  </div>
                </article>)}
              </section>}
              {!snapshot.items.length && !running && <p className="cx-note">还没有消息</p>}
            </div> : <div className="cx-blank">
              {warning ? <button onClick={() => openThread('')}>返回新会话</button> :
                <><Loader2 className="animate-spin" /><p>正在读取会话…</p></>}
            </div>}
          </div>
          {showLatest && <button className="cx-latest cx-icon" onClick={jump} aria-label="回到最新消息"><ArrowDown /></button>}
        </div>
        <footer className="cx-bottom">
          {snapshot && queued.length > 0 && <div className="cx-queue obsidian-scroll">
            {queued.map((q, i) => <div key={q.id}>
              <span>{i + 1}</span>
              <details><summary>{q.attachments?.length ? `📎 ${q.attachments.length} · ` : ''}{q.text}</summary>
                <Attachments files={q.attachments} /><p>{q.text}</p></details>
              {(!external || canSteer) && <button disabled={!!busy || !ready} onClick={() => sendNow(q.id)}>
                <Zap size={14} /> 立即发送
              </button>}
              <button className="cx-icon" aria-label="取消排队" disabled={!!busy || !ready} onClick={() =>
                void execute('cancel', async () => { await codex.cancelQueued(id, q.id); })}><X /></button>
            </div>)}
          </div>}
          {action === 'relay' && <div className="cx-relay-status" role="status">
            <Zap size={14} />{snapshot?.relay?.kind === 'session' ? '当前会话已接入' : '桌面插件在线'}
            <span>追加到本轮 · 无需遥控</span>
          </div>}
          {catalog?.mode === 'direct' && connection === 'open' && ready && <div className="cx-relay-status" role="status">
            <Zap size={14} />桌面直连<span>{nativeInput ? '权限跟随电脑' : canSteer ? '追加到当前回合' : external ? '等待桌面可接收消息' : '与电脑共用会话'}</span>
          </div>}
          {catalog?.mode !== 'direct' && action === 'auto' && external && <div className="cx-relay-status" role="status">
            <Monitor size={14} />桌面正在处理<span>插件尚未接入，可能在本轮结束后接收</span>
          </div>}
          {(remoteOnly || (held && override)) && <div className="cx-readonly" role="status">
            <Monitor size={18} /><p>{held && override
              ? '桌面接收时会沿用原模型，切回原设置即可发送。'
              : '正在核对接收回合，草稿会保留。'}</p>
            {held && override && <button className="cx-to-remote" onClick={() => setSelection(null)}>沿用原设置</button>}
            <button className="cx-icon" onClick={refresh} aria-label="刷新"><RefreshCw /></button>
          </div>}
          <>
            {thread && action === 'send' && invalid && <p className="cx-hint">
              当前模型或思考强度不可用，请重新选择。
            </p>}
            <div className="cx-composer">
              {!!files.length && <>
                <Attachments files={files} disabled={!!busy} remove={index =>
                  setDocuments(old => ({ ...old, [key]: files.filter((_, i) => i !== index) }))} />
                {progress !== null ? <div className="cx-upload-progress" role="status">
                  <progress max={100} value={progress} />
                  {progress < 100 ? <>上传 {progress}%<button type="button"
                    onClick={() => uploading.current?.abort()}>取消</button></> : '正在交给 Codex…'}
                </div> : <p className="cx-photo-note">{remoteOnly ?
                  (canQueue ? '当前只能排队发送附件，或等待插件连接。' : '请等待桌面插件连接或本轮结束。') :
                  `发送后在电脑暂存 ${limits?.hours ?? 24} 小时 · 合计 ${bytes(files.reduce((n, f) => n + f.size, 0))}`}</p>}
              </>}
              {!!attached.length && <>
                <div className="cx-drafts" aria-label="待发送图片">
                  {attached.map((p, i) => <div key={i}>
                    <img src={p.src} alt={'待发送图片 ' + (i + 1)} />
                    <button type="button" aria-label={'移除图片 ' + (i + 1)} disabled={!!busy || reading}
                      onClick={() => setPictures(old => ({ ...old, [key]: attached.filter((_, n) => n !== i) }))}>
                      <X size={13} />
                    </button>
                  </div>)}
                </div>
                {action === 'relay' && <p className="cx-photo-note">追加图片会在电脑暂存 24 小时，供当前任务读取。</p>}
                {remoteOnly && <p className="cx-photo-note">电脑输入只支持文字。请等待插件连接或移除图片。</p>}
              </>}
              <textarea ref={textarea} rows={1} maxLength={100000} className="obsidian-scroll" aria-label="发送给 Codex"
                value={draft} readOnly={!!busy} placeholder={remoteOnly ? '给电脑端写一条消息…' : canSteer ? '追加到当前回合…' :
                  id ? '继续这段会话…' : `给 Codex 布置任务${projectId ? '' : ' · 无项目'}`}
                onChange={e => setDrafts({ ...drafts, [key]: e.target.value })}
                onPaste={e => {
                  const pasted = Array.from(e.clipboardData.files);
                  if (!pasted.length) return;
                  e.preventDefault();
                  const pictures = pasted.filter(f => /^image\/(png|jpeg|webp)$/.test(f.type));
                  addFiles(pasted.filter(f => !pictures.includes(f)));
                  void attach(pictures);
                }}
                onKeyDown={e => {
                  if (e.key === 'Enter' && !e.nativeEvent.isComposing && (e.metaKey || e.ctrlKey)) {
                    e.preventDefault();
                    primary();
                  }
                }} />
              <div className="cx-controls">
                {limits && <>
                  <input type="file" hidden ref={filePicker} multiple aria-label="选择要发送的文件" onChange={e => {
                    addFiles(Array.from(e.currentTarget.files || []));
                    e.currentTarget.value = '';
                  }} />
                  <button type="button" className="cx-icon cx-pick" aria-label="添加文件" title="添加文件"
                    onClick={() => filePicker.current?.click()} disabled={!!busy || reading || files.length >= limits.max_count}>
                    <Paperclip size={18} />
                  </button>
                </>}
                {catalog?.image_input && <>
                  <input type="file" hidden ref={picker} multiple accept="image/png,image/jpeg,image/webp"
                    aria-label="选择要发送的图片" onChange={e => {
                      void attach(Array.from(e.currentTarget.files || []));
                      e.currentTarget.value = '';
                    }} />
                  <button type="button" className="cx-icon cx-pick" aria-label="添加图片"
                    onClick={() => picker.current?.click()} disabled={!!busy || reading || remoteOnly || attached.length >= 4}>
                    {reading ? <Loader2 className="animate-spin" size={17} /> : <ImagePlus size={17} />}
                  </button>
                </>}
                <button className="cx-model" onClick={() => setPanel('模型与思考强度')} disabled={!catalog || running || external || !!busy}
                  aria-label={`模型与思考强度，${modelName}，${choice.effort || '默认'}`}>
                  <SlidersHorizontal size={14} /><span>{modelName}</span>
                  {choice.effort && <small>{effortLabel(choice.effort)}</small>}
                  {!running && !external && <ChevronDown size={13} />}
                </button>
                {percent !== null && <button className="cx-meter" onClick={() => setPanel('连接与会话')}
                  aria-label={`上下文已用 ${percent}%`}><Gauge size={14} />{percent}%</button>}
                {running &&
                  <button className="cx-stop cx-icon" onClick={() =>
                    void execute('interrupt', async () => { await codex.interrupt(id); })}
                    disabled={!!busy || !ready} aria-label="中断本轮"><Square size={12} fill="currentColor" /></button>}
                {(running || external || held) && canQueue && !attached.length && hasInput &&
                  <button className="cx-enqueue" disabled={disabled} aria-label="加入队列" onClick={() => submit('queue')}>
                    {busy === 'queue' ? <Loader2 className="animate-spin" size={15} /> : <ListPlus size={15} />}排队
                  </button>}
                {(!running || hasInput) &&
                  <button className="cx-send" disabled={primaryDisabled} onClick={primary}
                    aria-label={remoteOnly ? '带草稿去电脑输入' : canSteer ? '追加到当前回合' : '发送'}>
                    {busy === 'send' || busy === 'auto' || busy === 'steer' || busy === 'relay' ? <Loader2 className="animate-spin" size={17} /> :
                      remoteOnly ? <><Monitor size={15} />电脑输入</> :
                      canSteer ? <><ArrowUpRight size={16} />追加</> :
                      <ArrowUp size={19} strokeWidth={2.5} />}
                  </button>}
              </div>
            </div>
          </>
        </footer>
      </section>
      {active && panel && <Sheet key={panel} title={panel} close={close} drawer={panel === '会话'}>
        {panel === '会话' && library}
        {panel === '选择项目' && <Projects projects={projects} selected={projectId}
          onPick={pid => { setProjectId(pid); close(); }} />}
        {panel === '模型与思考强度' && catalog &&
          <ModelPanel catalog={catalog} choice={choice} apply={m => { setSelection(m); close(); }} refresh={refresh} />}
        {panel === '连接与会话' && <Details snapshot={snapshot} connected={connection === 'open'} catalog={catalog}
          cache={cache}
          refresh={() => { refresh(); close(); }} onOpen={() => {
            close();
            void execute('open', async () => {
              await codex.open(id);
              onToast('已请求桌面版打开这段会话');
            });
          }} />}
        {panel === '待审批' && <Approvals approvals={approvals} title={getTitle} open={openThread}
          resolve={aid => session.setApprovals(prev => prev.filter(a => a.id !== aid))} />}
      </Sheet>}
      {active && image && <PictureViewer image={image} close={() => setImage(null)} />}
      <CodexQuestions prompts={session.questions} connected={connection === 'open'} canQueue={catalog?.queue_supported !== false}
        quiet={quietQuestions || !!panel || !!image} title={getTitle} answered={session.answered}
        refresh={refresh} remote={onRemote} toast={onToast} />
    </div>
    </ImageChannel>
  );
}
