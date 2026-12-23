import { createContext, memo, useContext, useEffect, useMemo, useRef, useState } from 'react';
import Markdown, { type Components } from 'react-markdown';
import remarkGfm from 'remark-gfm';
import rehypeHighlight from 'rehype-highlight';
import {
  Check, ChevronRight, CircleAlert, CircleMinus, Copy, ExternalLink, ImageIcon,
  ListChecks, LoaderCircle, SquareTerminal, Terminal,
} from 'lucide-react';
import { Gallery, Photo } from './CodexImages';
import { Attachments, FileCards } from './CodexFiles';
import type { Item } from '../api/codex';
import { messageTime } from '../utils/messageTime';
import '../styles/codexTimeline.css';

interface Actions {
  onToast: (msg: string) => void;
  downloadThread: string;
}

interface TimelineProps extends Actions {
  items: Item[];
  running: boolean;
}

const TimelineActions = createContext<Actions | null>(null);

async function copyText(text: string) {
  if (navigator.clipboard?.writeText) {
    await navigator.clipboard.writeText(text);
    return;
  }
  // The asynchronous clipboard API is unavailable on HTTP LAN connections.
  const field = document.createElement('textarea');
  field.readOnly = true;
  field.value = text;
  field.style.cssText = 'position:fixed;top:0;left:0;opacity:0;pointer-events:none';
  const previous = document.activeElement;
  document.body.appendChild(field);
  try {
    field.select();
    if (!document.execCommand('copy')) throw new Error('Clipboard unavailable');
  } finally {
    field.remove();
    if (previous instanceof HTMLElement) previous.focus({ preventScroll: true });
  }
}

function CopyButton({ read, label }: { read: () => string; label: string }) {
  const actions = useContext(TimelineActions);
  const [copied, setCopied] = useState(false);
  useEffect(() => {
    if (!copied) return;
    const id = window.setTimeout(() => setCopied(false), 1600);
    return () => window.clearTimeout(id);
  }, [copied]);
  async function copy() {
    try {
      await copyText(read());
      setCopied(true);
    } catch {
      actions?.onToast('无法访问剪贴板，请长按文本复制');
    }
  }
  return (
    <button type="button" className="cxt-copy" aria-label={copied ? '已复制' : label} onClick={copy}>
      {copied ? <Check size={14} /> : <Copy size={14} />}
      {copied ? '已复制' : '复制'}
    </button>
  );
}

const CodeBlock: Components['pre'] = ({ node, children }) => {
  const pre = useRef<HTMLPreElement>(null);
  const code = node?.children[0];
  const classes = code?.type === 'element' ? code.properties.className : [];
  const language = Array.isArray(classes) && classes.find((c) => String(c).startsWith('language-'));
  return (
    <div className="cxt-code">
      <div>
        <span>{language ? String(language).slice(9) : '代码'}</span>
        <CopyButton label="复制代码" read={() => pre.current?.textContent ?? ''} />
      </div>
      <pre ref={pre} tabIndex={0} className="obsidian-scroll">{children}</pre>
    </div>
  );
};

// Rebuild the local media URL before attaching credentials. Drop any supplied token.
function imagePath(raw: unknown): string | undefined {
  if (typeof raw !== 'string' || !raw.startsWith('/api/media?path=')) return;
  const path = new URLSearchParams(raw.slice('/api/media?'.length)).get('path');
  if (!path || !/^codex-image-[A-Za-z0-9_-]{32}$/.test(path)) return;
  return path;
}

const InlineImage: Components['img'] = ({ src, alt }) => {
  const handle = imagePath(src);
  const label = alt || '图片';
  if (!handle) {
    return <span className="cxt-placeholder"><ImageIcon size={14} />{label} · 无法预览</span>;
  }
  return <Photo key={handle} image={{ handle, label }} />;
};

const MarkdownLink: Components['a'] = ({ href, children, node }) => {
  if (node?.children.some((child) => child.type === 'element' && child.tagName === 'img')) {
    return <>{children}</>;
  }
  const image = imagePath(href);
  if (image) {
    return <Photo image={{ handle: image, label: '图片' }}>{children}</Photo>;
  }
  if (!href || !/^https?:\/\//i.test(href)) return <>{children}</>;
  return (
    <a href={href} target="_blank" rel="noopener noreferrer" className="cxt-link">
      {children}<ExternalLink size={12} />
    </a>
  );
};

const components: Components = { pre: CodeBlock, img: InlineImage, a: MarkdownLink };

// Primitive props let history stay memoized even when a fresh snapshot replaces all item objects.
const Message = memo(function Message({ role, text, label, live, images, files, attachments, received_at, sent_at, delivery }:
  Omit<Item, 'id' | 'status'> & { live: boolean }) {
  const actions = useContext(TimelineActions);
  if (role === 'error') {
    return (
      <article className="cxt-error">
        <CircleAlert size={17} />
        <div><strong>{label || '执行失败'}</strong>{text && <p>{text}</p>}</div>
      </article>
    );
  }
  const progress = label === '进展';
  const highlight = !live && /(?:`{3}|~{3})/.test(text);
  return (
    <article className={role === 'user' ? 'cxt-user' : progress ? 'cxt-progress' : 'cxt-reply'}>
      {role === 'assistant' && !progress && (
        <div className="cxt-author">
          {label === '计划' ? <ListChecks size={16} /> : <SquareTerminal size={16} />}
          {label || 'Codex'}
          {!live && text && <CopyButton read={() => text} label="复制回复" />}
        </div>
      )}
      <Gallery images={images} />
      {role === 'user' && <Attachments files={attachments} />}
      <div className="cxt-prose">
        <Markdown remarkPlugins={[remarkGfm]} rehypePlugins={highlight ? [rehypeHighlight] : []} components={components}>
          {text}
        </Markdown>
      </div>
      {role === 'user' && !!received_at && <div className="cxt-receipt">
        {!!sent_at && sent_at < received_at && <span>{messageTime(sent_at)} 发送 · </span>}
        <time dateTime={new Date(received_at * 1000).toISOString()}>{messageTime(received_at)}</time>
        {delivery === 'relay' ? ' 已交给本轮' : delivery === 'queue' ? ' 已接收' : ''}
      </div>}
      {role === 'assistant' && files?.length ? <FileCards files={files} thread={actions?.downloadThread || ''} /> : null}
    </article>
  );
});

function Tools({ steps, running }: { steps: Item[]; running: boolean }) {
  const [expanded, setExpanded] = useState(false);
  const failed = steps.filter((s) => s.status === 'failed' || s.status === 'declined').length;
  const last = steps[steps.length - 1];
  return (
    <details className="cxt-steps" onToggle={(e) => setExpanded(e.currentTarget.open)}>
      <summary>
        <Terminal size={15} />
        <span>{steps.length} 个步骤</span>
        <span className="cxt-summary">{last.label}</span>
        {failed > 0 && <span className="cxt-warning">{failed} 项未成功</span>}
        <ChevronRight size={15} />
      </summary>
      {expanded && <ol>
        {steps.map((step) => (
          <li key={step.id}>
            {step.status === 'completed' ? <Check size={14} /> :
              step.status === 'inProgress' && running ? <LoaderCircle size={14} className="cxt-spin" /> :
              <CircleMinus size={14} className="cxt-warning" />}
            <div>
              <strong>{step.label}</strong>
              {step.status === 'failed' && <span className="cxt-warning"> · 失败</span>}
              {step.status === 'declined' && <span className="cxt-warning"> · 已拒绝</span>}
              {step.status === 'interrupted' && <span> · 已中断</span>}
              {step.text && <p>{step.text}</p>}
            </div>
          </li>
        ))}
      </ol>}
    </details>
  );
}

export function CodexTimeline({ items, running, onToast, downloadThread }: TimelineProps) {
  const actions = useMemo(() => ({ onToast, downloadThread }), [onToast, downloadThread]);
  const rows = [];
  for (let i = 0; i < items.length; i++) {
    const item = items[i];
    if (item.role === 'tool') {
      const steps = [item];
      while (items[i + 1]?.role === 'tool') steps.push(items[++i]);
      rows.push(<Tools key={item.id} steps={steps} running={running && i === items.length - 1} />);
      const files = steps.flatMap(step => step.files || []);
      if (files.length) rows.push(<FileCards key={'files-' + item.id} files={files} thread={downloadThread} />);
    } else if (item.text || item.images?.length || item.files?.length || item.attachments?.length || item.role === 'error') {
      rows.push(
        <Message
          key={item.id}
          role={item.role}
          text={item.text}
          label={item.label}
          images={item.images}
          files={item.files}
          attachments={item.attachments}
          received_at={item.received_at}
          sent_at={item.sent_at}
          delivery={item.delivery}
          live={running && item.role === 'assistant' && i === items.length - 1}
        />
      );
    }
  }
  return (
    <TimelineActions.Provider value={actions}>
      <div className="cxt-timeline">
        {rows}
        {running && (
          <div className="cxt-live" role="status">
            <span aria-hidden="true"><i /><i /><i /></span>
            {items.at(-1)?.role === 'tool' ? '正在执行' : '正在回复'}
          </div>
        )}
      </div>
    </TimelineActions.Provider>
  );
}
