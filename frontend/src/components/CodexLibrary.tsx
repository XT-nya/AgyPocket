import { useMemo, useState } from 'react';
import {
  ChevronDown, FileSearch, FolderClosed, FolderOpen, Loader2, MessageSquare,
  Plus, RefreshCw, Search, SquarePen, X, Download, Database,
} from 'lucide-react';
import type { Project, Thread } from '../api/codex';
import type { useThreadList } from './useCodex';

function relativeTime(at: number) {
  const minutes = Math.max(0, Math.floor((Date.now() / 1000 - at) / 60));
  if (minutes < 1) return '刚刚';
  if (minutes < 60) return minutes + ' 分钟';
  if (minutes < 1440) return Math.floor(minutes / 60) + ' 小时';
  return new Date(at * 1000).toLocaleDateString('zh-CN', { month: 'numeric', day: 'numeric' });
}

export function ThreadButton({ thread, open, selected = false, compact = false, saved = false }: {
  thread: Thread; open: (id: string) => void; selected?: boolean; compact?: boolean; saved?: boolean;
}) {
  return (
    <button className="cx-thread" aria-current={selected || undefined} onClick={() => open(thread.id)}>
      {!compact && <MessageSquare size={17} />}
      <div>
        <span>{thread.title || '未命名会话'}</span>
        {!compact && <small>{thread.project_name || '无项目'}</small>}
      </div>
      {saved && <span className="cx-saved">已缓存</span>}
      {thread.status === 'running' ? <Loader2 className="animate-spin" size={15} aria-label="运行中" /> :
        thread.status === 'external' ? <small>电脑端</small> :
          <time dateTime={new Date(thread.updated_at * 1000).toISOString()}>{relativeTime(thread.updated_at)}</time>}
    </button>
  );
}

interface LibraryProps {
  list: ReturnType<typeof useThreadList>;
  projects: Project[];
  selected: string;
  open: (id: string) => void;
  create: (pid: string) => void;
}

export function CodexLibrary({ list, projects, selected, open, create }: LibraryProps) {
  const [folded, setFolded] = useState<Record<string, boolean>>({});
  const [savedOnly, setSavedOnly] = useState(false);
  const { query, setQuery, project, setProject, page, error, loading, load } = list;
  const groups = useMemo(() => {
    const byProject = new Map<string, Thread[]>();
    for (const thread of page.data) {
      if (list.canSave && savedOnly && !list.savedIds.has(thread.id)) continue;
      const key = thread.project_id || '';
      const rows = byProject.get(key) ?? [];
      rows.push(thread);
      byProject.set(key, rows);
    }
    return [...byProject];
  }, [page.data, list.canSave, savedOnly, list.savedIds]);
  const storedCount = page.data.filter(t => list.savedIds.has(t.id)).length;
  return (
    <aside className="cx-library">
      <div className="cx-library-head">
        <h2>会话{list.cached && <small> · 本机缓存</small>}</h2>
        <button className="cx-icon" onClick={() => void load()} disabled={loading} aria-label="刷新会话列表">
          <RefreshCw className={loading ? 'animate-spin' : ''} />
        </button>
        <button className="cx-icon" onClick={() => create(project === '-' ? '' : project)} aria-label="新建会话">
          <SquarePen />
        </button>
      </div>
      <label className="cx-search">
        <Search size={16} />
        <input type="search" value={query} onChange={e => setQuery(e.target.value)}
          placeholder="搜索会话标题" aria-label="搜索会话标题" maxLength={128} />
        {query && <button aria-label="清空搜索" onClick={() => setQuery('')}><X size={15} /></button>}
      </label>
      <label className="cx-filter">
        <FolderOpen size={16} />
        <select value={project} onChange={e => setProject(e.target.value)} aria-label="按项目筛选">
          <option value="">全部项目</option>
          {projects.filter(p => p.id).map(p => <option key={p.id} value={p.id}>{p.name}</option>)}
          <option value="-">无项目</option>
        </select>
        <ChevronDown size={15} />
      </label>
      {list.canSave && <div className="cx-cache-tools">
        <button type="button" aria-pressed={savedOnly} onClick={() => setSavedOnly(!savedOnly)}>
          <Database size={14} />已缓存 {storedCount}
        </button>
        {list.saving ?
          <button type="button" onClick={list.stop}><X size={14} />{list.saving}</button> :
          list.count > 0 && <button type="button" onClick={() => void list.saveRecent()}
            disabled={loading || !list.ready || list.cached}>
            <Download size={14} />缓存最近 {list.count} 个
          </button>}
      </div>}
      {list.canSave && list.cacheError && <p role="status" className="cx-cache-error">本机缓存写入失败，请检查可用空间或浏览器权限。</p>}
      <div className="cx-groups obsidian-scroll">
        {list.canSave && savedOnly && !storedCount && !loading && !!page.data.length &&
          <div className="cx-blank"><p>当前列表还没有缓存</p><button onClick={() => setSavedOnly(false)}>显示全部</button></div>}
        {groups.map(([pid, rows]) => (
          <section key={pid}>
            <header>
              <button onClick={() => setFolded(f => ({ ...f, [pid]: !f[pid] }))} aria-expanded={!folded[pid]}>
                {folded[pid] ? <FolderClosed size={15} /> : <FolderOpen size={15} />}
                <span className="truncate">{rows[0].project_name || '无项目'}</span>
                <small>{rows.length}</small>
              </button>
              {(!pid || projects.some(p => p.id === pid)) &&
                <button aria-label={`在${rows[0].project_name || '无项目'}中新建会话`} onClick={() => create(pid)}>
                  <Plus size={16} />
                </button>}
            </header>
            {!folded[pid] && rows.map(thread =>
              <ThreadButton key={thread.id} thread={thread} open={open} selected={thread.id === selected}
                saved={list.savedIds.has(thread.id)} compact />)}
          </section>
        ))}
        {error ? <div className="cx-blank"><p>{error}</p><button onClick={() => void load()}>重试</button></div> :
          !page.data.length && !loading &&
            <div className="cx-blank"><FileSearch /><p>{query || project ? '没有匹配的会话' : '还没有会话'}</p></div>}
        {(loading || page.next_cursor) && !error && (
          <button className="cx-more" disabled={loading} onClick={() => void load(page.next_cursor || '')}>
            {loading ? <Loader2 size={16} className="animate-spin" /> : '加载更多会话'}
          </button>
        )}
      </div>
    </aside>
  );
}
