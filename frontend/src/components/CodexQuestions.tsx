import { useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { Check, ChevronRight, ListPlus, Loader2, MessageCircleQuestion, Monitor, Send } from 'lucide-react';
import { codex, errorMessage, type QuestionPrompt } from '../api/codex';
import { Sheet } from './CodexPanels';

interface Props {
  prompts: QuestionPrompt[];
  connected: boolean;
  canQueue: boolean;
  quiet: boolean;
  title: (tid: string) => string;
  answered: (uid: string) => void;
  refresh: () => void;
  remote: () => void;
  toast: (message: string) => void;
}

type Draft = { option?: number; text?: string };

function valueOf(prompt: QuestionPrompt, draft: Draft[], i: number) {
  const choice = draft[i]?.option;
  return choice === undefined ? draft[i]?.text?.trim() || '' : prompt.questions[i].options[choice]?.label || '';
}

// Render outside the hidden workbench so a background question can be answered
// without leaving Antigravity. Never grab focus from an active remote keyboard.
export function CodexQuestions({ prompts, connected, canQueue, quiet, title, answered, refresh, remote, toast }: Props) {
  const [visible, setVisible] = useState('');
  const [drafts, setDrafts] = useState<Record<string, Draft[]>>({});
  const [error, setError] = useState<{ id: string; message: string } | null>(null);
  const [busy, setBusy] = useState('');
  const [clock, setClock] = useState(() => Date.now());
  const lock = useRef(false);
  const seen = useRef(new Set<string>());
  const pending = prompts.filter(p => p.expires_at * 1000 > clock && p.questions.length);
  const keys = pending.map(p => p.id).join(',');
  const current = pending.find(p => p.id === visible);
  const expiry = Math.min(...pending.map(p => p.expires_at * 1000));

  useEffect(() => {
    if (!Number.isFinite(expiry)) return;
    const timer = window.setTimeout(() => setClock(Date.now()), Math.max(1, expiry - Date.now() + 10));
    return () => window.clearTimeout(timer);
  }, [expiry]);
  useEffect(() => {
    const ids = keys ? keys.split(',') : [];
    const fresh = ids.find(id => !seen.current.has(id));
    seen.current = new Set(ids);
    const typing = document.activeElement?.matches('input, textarea, [contenteditable=true]');
    setVisible(old => ids.includes(old) ? old : !quiet && !typing && fresh ? fresh : '');
    setDrafts(old => Object.fromEntries(Object.entries(old).filter(([id]) => ids.includes(id))));
  }, [keys, quiet]);

  if (!pending.length) return null;
  const draft = drafts[visible] || [];
  const values = current?.questions.map((_, i) => valueOf(current, draft, i)) || [];
  const complete = values.filter(Boolean).length;
  const close = () => setVisible('');
  const update = (index: number, next: Draft) => {
    setError(null);
    setDrafts(old => {
      const updated = [...(old[visible] || [])];
      updated[index] = next;
      return { ...old, [visible]: updated };
    });
  };

  async function submit(prompt: QuestionPrompt) {
    if (!connected || lock.current || !values.length || complete !== values.length) return;
    lock.current = true;
    setBusy(prompt.id);
    setError(null);
    try {
      await codex.answer(prompt, values);
      answered(prompt.id);
      setVisible(pending.find(p => p.id !== prompt.id)?.id || '');
      toast(prompt.external ? '回答已排入电脑端队列' : '已提交回答');
    } catch (e) {
      setError({ id: prompt.id, message: errorMessage(e) });
    } finally {
      setBusy('');
      lock.current = false;
      refresh();
    }
  }

  return createPortal(
    <div className="cx-root cx-inbox" data-codex-inbox="">
      {current ? (
        <Sheet key={visible} title="Codex 等你回答" close={close}>
          <div className="cx-q-head">
            <span>{current.thread_title || title(current.thread_id) || 'Codex 会话'}</span>
            {pending.length > 1 && <button type="button" onClick={() =>
              setVisible(pending[(pending.indexOf(current) + 1) % pending.length].id)}>
              下一组 · {pending.indexOf(current) + 1}/{pending.length}<ChevronRight size={14} />
            </button>}
          </div>
          <div className="cx-q-scroll obsidian-scroll">
            {current.questions.map((q, i) => (
              <fieldset key={i} disabled={!!busy}>
                <legend>
                  <span className="cx-q-index" data-done={!!values[i]}>{values[i] ? <Check size={14} /> : i + 1}</span>
                  <span>{q.header && <small>{q.header}</small>}{q.title}</span>
                </legend>
                {q.options.map((choice, j) => {
                  const selected = draft[i]?.option === j;
                  return <button type="button" className="cx-q-option" key={j} aria-pressed={selected}
                    onClick={() => update(i, { ...draft[i], option: j })}>
                    <span className="cx-q-radio">{selected && <Check size={14} />}</span>
                    <span>{choice.label}{choice.description && <small>{choice.description}</small>}</span>
                  </button>;
                })}
                {q.allow_text && <textarea
                  aria-label={'第 ' + (i + 1) + ' 题自定义回答'} rows={q.options.length ? 1 : 3}
                  maxLength={4000} placeholder={q.options.length ? '或输入自己的回答…' : '输入回答…'}
                  value={draft[i]?.text || ''} data-chosen={draft[i]?.option === undefined && !!values[i]}
                  onFocus={() => { if (draft[i]?.text) update(i, { text: draft[i].text }); }}
                  onChange={e => update(i, { text: e.target.value })} />}
              </fieldset>
            ))}
            {current.external && <div className="cx-q-external">
              <span>{canQueue ? '电脑端正在使用这个会话。排队后，回答会在当前任务结束后送达。' : '电脑正在使用这个会话，请从电脑遥控回答。'}</span>
              <button type="button" onClick={() => { close(); remote(); }}><Monitor size={15} />电脑遥控</button>
            </div>}
          </div>
          <div className="cx-sheet-foot">
            {error?.id === current.id && <p role="alert">{error.message}</p>}
            {!connected && <p role="status">正在重连，回答会保留在这里。</p>}
            <div className="cx-q-toolbar">
              <button type="button" className="cx-q-later" onClick={close}>稍后</button>
              <button type="button" className="cx-primary"
                disabled={!!busy || !connected || complete !== values.length || (current.external && !canQueue)}
                onClick={() => void submit(current)}>
                {busy === current.id ? <Loader2 size={16} className="animate-spin" /> :
                  current.external ? <ListPlus size={17} /> : <Send size={15} />}
                {current.external ? '排队回复' : '提交回答'}
                {values.length > 1 && <span>{complete}/{values.length}</span>}
              </button>
            </div>
          </div>
        </Sheet>
      ) : (
        <button type="button" className="cx-q-float" onClick={() => setVisible(pending[0].id)} aria-live="polite">
          <MessageCircleQuestion size={17} />Codex 有问题等你回答{pending.length > 1 && ' · ' + pending.length}
        </button>
      )}
    </div>,
    document.body,
  );
}
