import { useCallback, useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore } from 'react';
import {
  codex, errorMessage, type Approval, type Catalog, type CodexEvent,
  type Item, type QuestionPrompt, type Snapshot, type ThreadList,
} from '../api/codex';
import { ManagedWebSocket, type WsState } from '../api/ws';
import { ApiError } from '../api/client';
import { joinHistory, type CodexCache } from '../storage/codexCache';

// The server sends the newest page on each update. Keep older pages only
// when the ranges still overlap, e.g. not after rollback or a long outage.
function mergeSnapshot(old: Snapshot | null, next: Snapshot) {
  if (old?.thread.id !== next.thread.id) return next;
  if (next.thread.sync_seq < old.thread.sync_seq) return old;
  return joinHistory(old, next);
}

function applyDelta(old: Snapshot | null, event: Extract<CodexEvent, { type: 'delta' }>) {
  if (!old || old.thread.id !== event.thread_id || event.sync_seq <= old.thread.sync_seq) return old;
  const i = old.items.findIndex(item => item.id === event.item_id);
  const items = old.items.slice();
  if (i < 0) {
    items.push({ id: event.item_id, role: 'assistant', text: event.text, label: '', status: 'streaming' });
  } else {
    items[i] = { ...items[i], text: items[i].text + event.text };
  }
  return { ...old, thread: { ...old.thread, sync_seq: event.sync_seq }, items };
}

export function useCodex(active: boolean, id: string, onToast: (message: string) => void, cache: CodexCache) {
  const [connection, setConnection] = useState<WsState>('connecting');
  const [approvals, setApprovals] = useState<Approval[]>([]);
  const [requests, setRequests] = useState<QuestionPrompt[]>([]);
  const [others, setOthers] = useState<QuestionPrompt[]>([]);
  const [threadQuestions, setThreadQuestions] = useState<QuestionPrompt[]>([]);
  const selected = useRef(id);
  const [page, setPage] = useState<Snapshot | null>(null);
  const [stored, setStored] = useState<ReturnType<CodexCache['peek']>>(null);
  const [verified, setVerified] = useState(false);
  const [catalog, setCatalog] = useState<Catalog | null>(null);
  const [loadError, setLoadError] = useState('');
  const [loadingOlder, setLoadingOlder] = useState(false);
  const [reconnect, setReconnect] = useState(0);
  const [revision, setRevision] = useState(0);
  const [listRevision, setListRevision] = useState(0);
  const current = useRef('');
  const ws = useRef<ManagedWebSocket | null>(null);
  const epoch = useRef(0);
  const seen = useRef(false);
  const activeId = active ? id : '';
  const catalogRevision = revision + Math.max(reconnect - 1, 0);

  useEffect(cache.start, [cache]);
  useEffect(() => cache.onReset(() => setStored(null)), [cache]);
  useLayoutEffect(() => {
    setStored(cache.peek(activeId));
    setVerified(false);
    return () => { if (activeId) cache.flush(activeId); };
  }, [cache, activeId]);

  useEffect(() => {
    if (!activeId) return;
    let stale = false;
    void cache.restore(activeId).then(saved => {
      if (stale || !saved) return;
      setStored(saved);
      setPage(p => p?.thread.id === activeId ? joinHistory(saved.value, p) : p);
    });
    return () => { stale = true; };
  }, [cache, activeId, catalog]);

  useEffect(() => {
    if (verified && page && page.thread.id === activeId) cache.remember(page);
  }, [cache, activeId, page, verified]);

  useLayoutEffect(() => {
    selected.current = id;
    current.current = activeId;
    epoch.current++;
    seen.current = false;
  }, [activeId, id]);

  useEffect(() => {
    let timer: number | undefined;
    let flushTimer: number | undefined;
    let pending: Extract<CodexEvent, { type: 'delta' }>[] = [];
    // Coalesce token bursts so a phone doesn't parse Markdown for every token.
    function flush() {
      window.clearTimeout(flushTimer);
      flushTimer = undefined;
      if (!pending.length) return;
      const batch = pending;
      pending = [];
      setPage(previous => batch.reduce(applyDelta, previous));
    }
    const socket = new ManagedWebSocket({
      path: '/ws/codex',
      onState(state) {
        setConnection(state);
        if (state !== 'open') setVerified(false);
        if (state === 'open') {
          pending = [];
          socket.sendJson({ type: 'hello' });
          setReconnect(n => n + 1);
        }
      },
      onJson(raw) {
        const e = raw as CodexEvent;
        switch (e.type) {
          case 'approvals':
            setApprovals(e.data);
            break;
          case 'questions':
            setRequests(e.data);
            break;
          case 'background_questions':
            setOthers(e.data);
            break;
          case 'thread_questions':
            if (!current.current && e.data.thread_id === selected.current) setThreadQuestions(e.data.questions);
            break;
          case 'snapshot':
            if (e.data.thread.id === current.current) {
              flush();
              const initial = !seen.current;
              seen.current = true;
              setLoadError('');
              setThreadQuestions(e.data.questions || []);
              const prior = cache.peek(e.data.thread.id)?.value;
              setPage(p => initial ? joinHistory(p?.thread.id === e.data.thread.id ? p : prior, e.data) : mergeSnapshot(p, e.data));
              setVerified(true);
            }
            break;
          case 'delta':
            if (e.thread_id === current.current) {
              pending.push(e);
              if (pending.length >= 40) flush();
              else if (flushTimer === undefined) flushTimer = window.setTimeout(flush, 40);
            }
            break;
          case 'changed':
            if (timer === undefined) {
              timer = window.setTimeout(() => {
                setListRevision(n => n + 1);
                timer = undefined;
              }, 1300);
            }
            break;
          case 'error':
            if (current.current) setLoadError(e.message);
            else onToast(e.message);
        }
      },
    });
    ws.current = socket;
    socket.connect();
    return () => {
      window.clearTimeout(timer);
      window.clearTimeout(flushTimer);
      socket.close();
      ws.current = null;
    };
  }, [onToast, cache]);

  const refresh = useCallback(() => {
    if (connection !== 'open') ws.current?.reconnectNow();
    setRevision(n => n + 1);
  }, [connection]);

  useEffect(() => {
    if (!active) return;
    const refocus = () => {
      if (document.visibilityState === 'visible') refresh();
    };
    document.addEventListener('visibilitychange', refocus);
    return () => document.removeEventListener('visibilitychange', refocus);
  }, [active, refresh]);

  const read = useCallback(async () => {
    const target = current.current;
    if (!target) return;
    const guard = epoch.current;
    try {
      const snapshot = await codex.read(target);
      if (guard !== epoch.current || snapshot.thread.id !== target) return;
      const initial = !seen.current;
      seen.current = true;
      const prior = cache.peek(target)?.value;
      setPage(p => initial ? joinHistory(p?.thread.id === target ? p : prior, snapshot) : mergeSnapshot(p, snapshot));
      setVerified(true);
      setThreadQuestions(snapshot.questions || []);
      setLoadError('');
    } catch (e) {
      if (guard === epoch.current && !seen.current) {
        if (e instanceof ApiError && [401, 403, 404].includes(e.status)) {
          cache.forget(target);
          setStored(null);
          setPage(null);
          setVerified(false);
        }
        setLoadError(errorMessage(e));
      }
    }
  }, [cache]);

  useEffect(() => {
    epoch.current++;
    seen.current = false;
    setVerified(false);
    setLoadError('');
    setLoadingOlder(false);
    setPage(prev => prev?.thread.id === activeId ? prev : null);
    const sent = ws.current?.sendJson({
      type: 'watch', thread_id: id, questions_only: !active, observe_questions: active || !!id,
    });
    if (!activeId) return;
    // A working push stream avoids a duplicate full hydration on every open.
    const timer = window.setTimeout(() => { if (!seen.current) void read(); }, sent ? 1200 : 0);
    return () => {
      epoch.current++;
      window.clearTimeout(timer);
    };
  }, [active, activeId, id, reconnect, revision, read]);

  const live = page?.thread.id === activeId ? page : null;
  const archived = stored?.value.thread.id === activeId ? stored : null;
  const fromCache = Boolean(!live && archived);
  const snapshot = live || archived?.value || null;
  const older = async (onPrepend: () => void) => {
    if (!snapshot?.next_cursor || loadingOlder || !verified || fromCache || connection !== 'open') return;
    const guard = epoch.current;
    setLoadingOlder(true);
    try {
      const previous = await codex.read(id, snapshot.next_cursor);
      if (guard !== epoch.current || previous.thread.id !== id) return;
      onPrepend();
      setPage(latest => {
        if (!latest || latest.thread.id !== id) return latest;
        const known = new Set(latest.items.map(item => item.id));
        const extra: Item[] = previous.items.filter(item => !known.has(item.id));
        return { ...latest, items: [...extra, ...latest.items], next_cursor: previous.next_cursor };
      });
    } catch (e) {
      if (guard === epoch.current) onToast(errorMessage(e));
    } finally {
      if (guard === epoch.current) setLoadingOlder(false);
    }
  };

  const [catalogError, setCatalogError] = useState('');
  useEffect(() => {
    if (!active) return;
    let stopped = false;
    setCatalogError('');
    codex.catalog().then(result => {
      if (stopped) return;
      if (result.visible_threads) {
        cache.authorize(result.visible_threads);
        if (!result.visible_threads.includes(current.current)) setStored(null);
      }
      setCatalog(result);
    }).catch(e => {
      if (stopped) return;
      if (e instanceof ApiError && [401, 403].includes(e.status)) {
        cache.authorize([]);
        setStored(null);
        setPage(null);
        setCatalog(null);
        setVerified(false);
      }
      setCatalogError(errorMessage(e));
    });
    return () => { stopped = true; };
  }, [active, catalogRevision, cache]);

  return {
    catalog, catalogError, connection, approvals, setApprovals, snapshot, loadError, verified,
    cachedAt: fromCache ? archived?.saved : undefined,
    questions: [...requests, ...threadQuestions.filter(p => p.thread_id === id), ...others.filter(p => p.thread_id !== id)],
    answered: (uid: string) => {
      setRequests(prev => prev.filter(p => p.id !== uid));
      setThreadQuestions(prev => prev.filter(p => p.id !== uid));
      setOthers(prev => prev.filter(p => p.id !== uid));
    },
    loadingOlder, older, refresh, read, listRevision: listRevision + catalogRevision,
  };
}

export function useThreadList(active: boolean, revision: number, cache: CodexCache, catalog: Catalog | null,
                              toast: (text: string) => void) {
  const [query, setQuery] = useState('');
  const [project, setProject] = useState('');
  const [page, setPage] = useState<ThreadList>({ data: [], next_cursor: null });
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(false);
  const [cached, setCached] = useState(false);
  const fresh = useRef(false);
  const savedIds = useSyncExternalStore(cache.subscribe, cache.savedIds);
  const policy = useSyncExternalStore(cache.subscribe, cache.preferences);
  const [saving, setSaving] = useState('');
  const job = useRef(0);
  const candidates = page.data.slice(0, policy.count ?? Infinity).filter(r => !savedIds.has(r.id)).slice(0, 10);
  function stop() { job.current++; setSaving(''); }
  useEffect(() => {
    stop();
    return () => { job.current++; };
  }, [active, cache, project, query, policy]);
  useEffect(() => cache.onReset(stop), [cache]);
  async function saveRecent() {
    if (saving || !active || !cache.persistent()) return;
    const ticket = ++job.current;
    let count = 0;
    for (let i = 0; i < candidates.length; i++) {
      if (ticket !== job.current) return;
      setSaving(`缓存中 ${i + 1}/${candidates.length}`);
      try {
        const result = await codex.read(candidates[i].id);
        if (ticket !== job.current || result.thread.id !== candidates[i].id) return;
        if (await cache.saveRecent(result)) count++;
      } catch (error) {
        if (error instanceof ApiError && [401, 403, 429].includes(error.status)) break;
      }
    }
    if (ticket !== job.current) return;
    setSaving('');
    toast(`已缓存 ${count}/${candidates.length} 个会话的最近消息`);
  }
  const sequence = useRef(0);
  const load = useCallback(async (cursor = '', quiet = false) => {
    const seq = ++sequence.current;
    if (!quiet) setLoading(true);
    try {
      const next = await codex.list(query.trim(), project, cursor);
      if (seq !== sequence.current) return;
      const hadFresh = fresh.current;
      fresh.current = true;
      setCached(false);
      setError('');
      setPage(previous => {
        if (cursor) {
          const known = new Set(previous.data.map(t => t.id));
          return { ...next, data: [...previous.data, ...next.data.filter(t => !known.has(t.id))] };
        }
        if (!next.next_cursor || previous.data.length <= next.data.length || !hadFresh) return next;
        const fresh = new Set(next.data.map(t => t.id));
        return { ...previous, data: [...next.data, ...previous.data.filter(t => !fresh.has(t.id))] };
      });
    } catch (e) {
      if (!quiet && seq === sequence.current) setError(errorMessage(e));
    } finally {
      if (seq === sequence.current) setLoading(false);
    }
  }, [query, project]);
  useEffect(() => {
    fresh.current = false;
    setCached(false);
    setPage({ data: [], next_cursor: null });
  }, [query, project]);
  useEffect(() => {
    if (!active || fresh.current) return;
    let stale = false;
    void cache.search(query, project).then(previous => {
      if (previous && !fresh.current && !stale) {
        setPage(previous);
        setCached(true);
      }
    });
    return () => { stale = true; };
  }, [active, cache, catalog, query, project]);
  useEffect(() => {
    if (!cached && !query && !project && fresh.current) cache.index(page.data);
  }, [cached, cache, query, project, page]);
  useEffect(() => {
    if (!active) return;
    const timer = window.setTimeout(() => void load(), query ? 280 : 0);
    return () => {
      ++sequence.current;
      window.clearTimeout(timer);
    };
  }, [active, load, query, revision]);
  useEffect(() => {
    if (!active || query || loading) return;
    const timer = window.setInterval(() => {
      if (document.visibilityState === 'visible') void load('', true);
    }, 10_000);
    return () => window.clearInterval(timer);
  }, [active, load, query, loading]);
  return { query, setQuery, project, setProject, page, error, loading, load, cached,
    savedIds, saving, stop, saveRecent, count: candidates.length, canSave: cache.persistent(),
    cacheError: cache.storageError(), ready: !!catalog?.visible_threads };
}
