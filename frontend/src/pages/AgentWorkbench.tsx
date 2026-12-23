import { useEffect, useRef, useState } from 'react';
import { ArrowUp, ArrowUpRight, Cable, ChevronDown, RefreshCw, Square } from 'lucide-react';
import { agentApi, type AgentLink, type AgentView, type Capability } from '../api/agents';
import '../styles/agents.css';
import { useDesktopSelection } from '../utils/desktopSelection';

const stateLabels = {
  pending: '等待接收', taken: '已取走，等待确认', passed: '已接收', published: '',
  cancelled: '已撤回', expired: '已过期', rejected: '未接受', uncertain: '未确认，请核对后再发',
};
type Props = { active: boolean; links: AgentLink[]; toast: (message: string) => void };

export function AgentWorkbench({ active, links, toast }: Props) {
  const [chosen, setChosen] = useState('');
  const [selected, setSelected] = useState('');
  const [view, setView] = useState<AgentView | null>(null);
  const [revision, setRevision] = useState(0);
  const [failed, setFailed] = useState(false);
  const [drafts, setDrafts] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState(false);
  const [confirmStop, setConfirmStop] = useState('');
  const lock = useRef(false);
  const selection = useRef<{ source: string; id: string } | null>(null);
  const scroll = useRef<HTMLDivElement>(null);
  const follow = useRef(true);
  const id = links.find(l => l.id === chosen)?.id || links[0]?.id || '';
  const data = view?.id === id && (!selected || view.selected === selected) ? view : null;
  const thread = data?.sessions.find(s => s.thread === data.selected);
  const draftKey = JSON.stringify([id, thread?.thread]);
  const draft = drafts[draftKey] || '';
  const action = thread?.status === 'running' ? 'steer' : 'send';
  const ready = Boolean(thread?.updated && thread.status !== 'error' && data?.online && !failed && !busy);
  const canWrite = Boolean(data?.capabilities.includes(action));
  const last = data?.items.at(-1);
  const refresh = () => setRevision(n => n + 1);

  useDesktopSelection('agents', target => {
    if (lock.current || !links.some(link => link.id === target.source)) return false;
    if (target.source === id) setSelected(target.id);
    else {
      selection.current = target;
      setChosen(target.source);
    }
    return true;
  });
  useEffect(() => {
    const next = selection.current;
    selection.current = null;
    setSelected(next?.source === id ? next.id : '');
    setView(null);
  }, [id]);

  useEffect(() => {
    follow.current = true;
    setConfirmStop('');
  }, [draftKey, thread?.turn, active]);

  useEffect(() => {
    if (!confirmStop) return;
    const timer = window.setTimeout(() => setConfirmStop(''), 5000);
    return () => window.clearTimeout(timer);
  }, [confirmStop]);

  useEffect(() => {
    if (!id || !active) return;
    let ended = false;
    let timer = 0;
    async function poll() {
      if (ended) return;
      if (!document.hidden) {
        try {
          const next = await agentApi.read(id, selected);
          if (ended) return;
          setFailed(false);
          setView(next);
          if (!selected && next.selected) setSelected(next.selected);
        } catch { if (!ended) setFailed(true); }
      }
      if (!ended) timer = window.setTimeout(poll, 1800);
    }
    void poll();
    document.addEventListener('visibilitychange', refresh);
    return () => {
      ended = true;
      window.clearTimeout(timer);
      document.removeEventListener('visibilitychange', refresh);
    };
  }, [id, selected, active, revision]);

  useEffect(() => {
    const node = scroll.current;
    if (node && follow.current) node.scrollTop = node.scrollHeight;
  }, [active, draftKey, last?.id, last?.text, last?.state]);

  async function run(command: Capability | 'recall', mid = '') {
    if (!thread || (command === 'recall' ? failed || busy : !ready) || lock.current) return;
    if (command !== 'recall' && !data?.capabilities.includes(command)) return;
    if (command === 'interrupt' && thread.turn !== confirmStop) {
      setConfirmStop(thread.turn);
      return;
    }
    if ((command === 'send' || command === 'steer') && (!draft.trim() || draft.length > 32000)) return;
    lock.current = true;
    setBusy(true);
    try {
      if (command === 'recall') {
        const item = data?.items.find(m => m.id === mid && m.state === 'pending');
        await agentApi.recall(id, thread.thread, mid);
        if (item?.text) {
          setDrafts(prev => ({ ...prev, [draftKey]: [item.text, prev[draftKey]].filter(Boolean).join('\n') }));
        }
        toast(item?.text ? '已撤回并放回草稿。' : '已撤回。');
      } else {
        await agentApi.send(id, thread, command, command === 'interrupt' ? '' : draft);
        if (command !== 'interrupt') setDrafts(prev => ({ ...prev, [draftKey]: '' }));
        follow.current = true;
      }
    } catch (e) {
      toast(e instanceof Error ? e.message : '暂时无法确认，请先核对会话。');
    } finally {
      lock.current = false;
      setBusy(false);
      setConfirmStop('');
      refresh();
    }
  }

  return <section className="agent-shell" aria-label="自定义 Agent">
    <div className="agent-top">
      <Cable size={20} />
      <label className="agent-picker">
        <select aria-label="切换 Agent" value={id} disabled={busy} onChange={e => setChosen(e.target.value)}>
          {links.map(l => <option key={l.id} value={l.id}>{l.name}</option>)}
        </select><ChevronDown size={15} />
      </label>
      <span className="agent-state" data-online={!failed && !!data?.online}>
        {failed ? '连接异常' : !data ? '同步中' : !data.online ? '未连接' : thread?.status === 'running' ? '运行中' : '已连接'}
      </span>
      <button aria-label="刷新 Agent" onClick={refresh}><RefreshCw size={17} /></button>
    </div>
    {data && data.sessions.length > 0 && <label className="agent-picker agent-session">
      <select aria-label="切换 Agent 会话" disabled={busy} value={selected} onChange={e => setSelected(e.target.value)}>
        {data.sessions.map(s => <option key={s.thread} value={s.thread}>{s.project || '无项目'} · {s.title}</option>)}
      </select><ChevronDown size={15} />
    </label>}
    <div className="agent-feed obsidian-scroll" ref={scroll} onScroll={e => {
      const el = e.currentTarget;
      follow.current = el.scrollHeight - el.clientHeight - el.scrollTop < 72;
    }}>
      {(!data || !thread || !data.items.length) && <div className="agent-empty">
        <Cable size={32} />
        <strong>{failed ? '连接暂时中断' : !data ? '正在同步…' : !thread ? '等待接入会话' : '还没有公开消息'}</strong>
        <p>{failed ? '请检查电脑端连接后刷新。' : !thread && data ?
          '在电脑客户端打开「Agent」，复制接入提示词给目标 Agent。它上报会话后，这里会自动更新。' : data?.name}</p>
      </div>}
      {data?.items.map(m => <article key={m.action + ':' + m.id} data-role={m.role}>
        <div>{m.role === 'user' ? '我' : m.role === 'notice' ? '提示' : data.name}
          {m.state !== 'published' && <span>{stateLabels[m.state]}</span>}
          {m.state === 'pending' && <button disabled={busy || failed} onClick={() => void run('recall', m.id)}>撤回</button>}
        </div>
        <p>{m.action === 'interrupt' ? '请求中断当前任务' : m.text}</p>
      </article>)}
    </div>
    {thread && <footer className="agent-compose">
      {(!data?.online || !thread.updated || thread.status === 'error' || !canWrite || draft.length > 32000) &&
        <p>{!data?.online ? '适配器未连接，暂时不能发送。' : !thread.updated ? '等待适配器重新确认这个会话。' :
        thread.status === 'error' ? '会话异常，请检查电脑端。' : draft.length > 32000 ? '请分段发送，每段不超过 32000 字符。' :
        action === 'steer' ? '此 Agent 未提供运行中追加，请等当前回合结束。' : '此连接为只读，或未开启空闲发送。'}</p>}
      {canWrite && <textarea value={draft} readOnly={busy} rows={2} maxLength={32000}
        aria-label="发送给自定义 Agent" placeholder={action === 'steer' ? '补充当前任务…' : '输入消息…'}
        onChange={e => setDrafts({ ...drafts, [draftKey]: e.target.value })}
        onKeyDown={e => {
          if (e.key === 'Enter' && !e.nativeEvent.isComposing && (e.metaKey || e.ctrlKey)) {
            e.preventDefault();
            void run(action);
          }
        }}/>}
      <div>
        {thread.status === 'running' && data?.capabilities.includes('interrupt') &&
          <button className="agent-stop" disabled={!ready} onClick={() => void run('interrupt')}>
            <Square size={12} fill="currentColor" />{confirmStop === thread.turn ? '确认中断' : '中断'}</button>}
        {canWrite && <button className="agent-go" disabled={!ready || !draft.trim() || draft.length > 32000} onClick={() => void run(action)}>
          {action === 'steer' ? <><ArrowUpRight size={16} />追加</> : <><ArrowUp size={16} />发送</>}
        </button>}
      </div>
    </footer>}
  </section>;
}
