import { useEffect, useRef, useState, type ReactNode } from 'react';
import { CodexCacheSettings } from './CodexCacheSettings';
import type { CodexCache } from '../storage/codexCache';
import {
  Check, ChevronRight, CircleCheck, Folder, FolderOpen, Loader2, Monitor,
  RefreshCw, ShieldAlert, SlidersHorizontal, X,
} from 'lucide-react';
import {
  codex, errorMessage, type Approval, type Catalog, type ModelChoice, type Project, type Snapshot,
} from '../api/codex';

export function Sheet({ title, close, children, drawer = false }: {
  title: string; close: () => void; children: ReactNode; drawer?: boolean;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const dialog = ref.current!;
    dialog.showModal();
    return () => dialog.close();
  }, []);
  return (
    <dialog ref={ref} className={`cx-sheet${drawer ? ' cx-drawer' : ''}`}
      onCancel={close} onClick={e => { if (e.target === ref.current) close(); }}
      aria-label={title}>
      <div className="cx-sheet-inner">
        <header><h2>{title}</h2><button className="cx-icon" aria-label="关闭" onClick={close}><X /></button></header>
        {children}
      </div>
    </dialog>
  );
}

export function Projects({ projects, selected, onPick }: {
  projects: Project[]; selected: string; onPick: (id: string) => void;
}) {
  return (
    <div className="cx-choices obsidian-scroll">
      {[{ id: '', name: '无项目', cwd: '在独立工作区发起会话' }, ...projects.filter(p => p.id)].map(p => (
        <button key={p.id} className="cx-choice" aria-pressed={selected === p.id} onClick={() => onPick(p.id)}>
          {p.id ? <Folder /> : <FolderOpen />}
          <span><strong>{p.name}</strong><small>{p.cwd}</small></span>
          {selected === p.id && <Check />}
        </button>
      ))}
    </div>
  );
}

export function effortLabel(value: string) {
  const labels: Record<string, string> = {
    none: '关闭', minimal: '极低', low: '低', medium: '中', high: '高',
    xhigh: '极高', max: '最高', ultra: '超高', persistent: '持续',
  };
  return labels[value] || value || '默认';
}

export function ModelPanel({ catalog, choice, apply, refresh }: {
  catalog: Catalog; choice: ModelChoice; apply: (choice: ModelChoice) => void; refresh: () => void;
}) {
  const [draft, setDraft] = useState(choice);
  const selected = catalog.models.find(m => m.id === draft.model);
  const valid = selected && (selected.efforts.length ? selected.efforts.includes(draft.effort) : !draft.effort);
  return (
    <>
      <div className="cx-choices obsidian-scroll">
        {!catalog.models.length && <p className="cx-note">暂无可用模型，可以尝试刷新。</p>}
        {catalog.models.map(m => (
          <button key={m.id} className="cx-choice" aria-pressed={m.id === draft.model}
            onClick={() => setDraft({ model: m.id, effort: m.id === draft.model && valid
              ? draft.effort : m.efforts.length ? m.default_effort : '' })}>
            <span><strong>{m.name || m.id}</strong>
              {m.name && m.name !== m.id && <small>{m.id}</small>}
            </span>
            {m.is_default && <small>默认</small>}
            {m.id === draft.model && <Check />}
          </button>
        ))}
      </div>
      <section className="cx-sheet-foot">
        <div className="cx-row">
          <span><SlidersHorizontal size={15} /> 思考强度</span>
          <button onClick={refresh}><RefreshCw size={14} /> 刷新模型</button>
        </div>
        {!selected ? <p className="cx-note">请从电脑端返回的列表中选一个模型。</p> :
          !selected.efforts.length ? <p className="cx-note">当前模型未提供可调档位</p> :
            <div className="cx-efforts">
              {selected.efforts.map(e => (
                <button key={e} aria-pressed={e === draft.effort} onClick={() => setDraft({ ...draft, effort: e })}>
                  {effortLabel(e)}{effortLabel(e) !== e && <small>{e}</small>}
                </button>
              ))}
            </div>}
        <button className="cx-primary" disabled={!valid} onClick={() => apply(draft)}>
          {valid ? '应用到下一条消息' : '选择模型与强度'}
        </button>
      </section>
    </>
  );
}

export function Details({ catalog, snapshot, connected, refresh, onOpen, cache }: {
  catalog: Catalog | null; snapshot: Snapshot | null; connected: boolean; refresh: () => void;
  onOpen: () => void;
  cache: CodexCache;
}) {
  const usage = snapshot?.telemetry;
  const source = { desktop: '桌面版内置程序', cli: '本机 CLI', configured: '自定义程序' };
  return (
    <div className="cx-details obsidian-scroll">
      <h3><Monitor /> 电脑端同步</h3>
      <p>点「追加」补充当前任务，点「排队」留到下一轮。桌面插件在工具完成或本轮准备结束时读取消息。电脑端任务仍由电脑审批。</p>
      <p>两端共享本机历史记录。若电脑端没有显示最新消息，请重新打开会话。</p>
      <dl>
        <dt>消息通道</dt><dd>{connected ? '已连接' : '正在重连'}</dd>
        {catalog && <>
          <dt>Codex</dt><dd>{source[catalog.source as keyof typeof source] || catalog.source} {catalog.version}</dd>
          <dt>接入方式</dt><dd>{catalog.mode === 'direct' ? '桌面直连 · 共用进程' :
            catalog.mode === 'proxy' ? '本地守护进程' : '本地独立进程 · stdio'}</dd>
          <dt>待发队列</dt><dd>{catalog.queue_supported ? '可用' : '当前版本不支持'}</dd>
        </>}
        {snapshot && <>
          <dt>文件夹</dt><dd>{snapshot.thread.cwd || '无项目'}</dd>
          <dt>会话模型</dt><dd>{snapshot.thread.model || '跟随电脑'}</dd>
          <dt>思考强度</dt><dd>{snapshot.thread.effort || '默认'}</dd>
        </>}
      </dl>
      {snapshot && <>
        <h3>上下文用量</h3>
        {usage ? <dl>
          <dt>已用 / 窗口</dt><dd>{usage.context.toLocaleString()} / {usage.limit ? usage.limit.toLocaleString() : '未知'}</dd>
          <dt>输入</dt><dd>{usage.input.toLocaleString()}</dd>
          <dt>缓存</dt><dd>{usage.cached.toLocaleString()}</dd>
          <dt>输出</dt><dd>{usage.output.toLocaleString()}</dd>
        </dl> : <p>当前会话暂无用量信息。</p>}
      </>}
      {snapshot && <button className="cx-primary" onClick={onOpen}><Monitor size={16} /> 在电脑上打开</button>}
      <button className="cx-choice" onClick={refresh}><RefreshCw size={16} /> 重新同步</button>
      <CodexCacheSettings cache={cache} expanded />
    </div>
  );
}

function ApprovalCard({ item, threadTitle, onResolved, onJump }: {
  item: Approval; threadTitle: string; onResolved: (id: string) => void; onJump: () => void;
}) {
  const [now, setNow] = useState(Date.now);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, []);
  const remaining = Math.max(0, Math.ceil(item.expires_at - now / 1000));
  async function decide(allow: boolean) {
    setBusy(true);
    setError('');
    try {
      await codex.decide(item.id, allow);
      onResolved(item.id);
    } catch (e) {
      setError(errorMessage(e));
    } finally {
      setBusy(false);
    }
  }
  return (
    <article>
      <div className="cx-row">
        <strong><ShieldAlert size={15} />{item.kind === 'permissions' ? '授予权限' : item.kind === 'file' ? '修改文件' : '执行命令'}</strong>
        <span>{remaining ? remaining + ' 秒' : '已超时'}</span>
      </div>
      <h3>{item.summary}</h3>
      <button className="cx-jump" onClick={onJump}>
        <span className="truncate">{threadTitle || item.thread_id}</span><ChevronRight size={16} />
      </button>
      {item.detail && <pre className="obsidian-scroll">{item.detail}</pre>}
      {error && <p role="alert">{error}</p>}
      <div className="cx-actions">
        <button disabled={busy || !remaining} onClick={() => decide(false)}><X size={16} /> 拒绝</button>
        <button className="cx-primary" disabled={busy || !remaining} onClick={() => decide(true)}>
          {busy ? <Loader2 className="animate-spin" size={16} /> : <CircleCheck size={16} />} {item.kind === 'permissions' ? '允许本回合' : '允许本次'}
        </button>
      </div>
    </article>
  );
}

export function Approvals({ approvals, title, resolve, open }: {
  approvals: Approval[]; title: (id: string) => string; resolve: (id: string) => void; open: (id: string) => void;
}) {
  return (
    <section className="cx-approvals obsidian-scroll">
      {approvals.map(item => (
        <ApprovalCard key={item.id} item={item} threadTitle={title(item.thread_id)}
          onResolved={resolve} onJump={() => open(item.thread_id)} />
      ))}
    </section>
  );
}
