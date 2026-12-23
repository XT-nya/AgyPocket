import { useEffect, useRef, useState } from 'react';
import { ArrowDownToLine, Check, FileArchive, FileAudio, FileCode2, FileSpreadsheet,
  FileText, FileVideo, LoaderCircle, Presentation, RotateCw, X } from 'lucide-react';
import { codex, errorMessage, type CodexFile, type PhoneFile } from '../api/codex';

function icon(ext: string) {
  if (/^(zip|7z|tar|gz|rar|tgz|bz2|xz|zst)$/.test(ext)) return FileArchive;
  if (/^(xlsx?|ods|csv|tsv|parquet)$/.test(ext)) return FileSpreadsheet;
  if (/^(pptx?|odp)$/.test(ext)) return Presentation;
  if (/^(mp4|mov|m4v|webm|mkv|avi)$/.test(ext)) return FileVideo;
  if (/^(mp3|wav|m4a|ogg|flac|aac)$/.test(ext)) return FileAudio;
  if (/^(py|html?|jsx?|tsx?|css|json|xml|ipynb|vue|rs|sql)$/.test(ext)) return FileCode2;
  return FileText;
}

export function bytes(size: number) {
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let i = 0;
  while (size >= 1024 && i < units.length - 1) { size /= 1024; i++; }
  return Number(size.toFixed(1)) + ' ' + units[i];
}

export function Attachments({ files, remove, disabled }: {
  files?: PhoneFile[]; remove?: (index: number) => void; disabled?: boolean;
}) {
  if (!files?.length) return null;
  return <ul className={'cx-uploads obsidian-scroll' + (remove ? ' is-draft' : '')}
    aria-label={remove ? '待发送文件' : '手机附件'}>
    {files.map((file, i) => {
      const Icon = icon(file.name.split('.').pop()?.toLowerCase() || '');
      const expired = file.expires_at && file.expires_at * 1000 <= Date.now();
      return <li key={i}>
        <Icon size={20} aria-hidden="true" />
        <div><strong dir="auto">{file.name}</strong>
          <small>{bytes(file.size)}{expired ? ' · 暂存已过期' : file.expires_at ? ' · 电脑暂存' : ''}</small>
        </div>
        {remove && <button type="button" onClick={() => remove(i)} disabled={disabled}
          aria-label={'移除文件 ' + file.name}><X size={16} /></button>}
      </li>;
    })}
  </ul>;
}

function FileCard({ file, thread }: { file: CodexFile; thread: string }) {
  const ext = file.name.split('.').pop()?.toLowerCase() || '';
  const Icon = icon(ext);
  const [state, setState] = useState<'idle' | 'busy' | 'sent' | 'failed'>('idle');
  const [error, setError] = useState('');
  const controller = useRef<AbortController | null>(null);
  const done = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  useEffect(() => () => { controller.current?.abort(); clearTimeout(done.current); }, []);

  async function download() {
    if (!thread || controller.current || state === 'sent') return;
    const action = new AbortController();
    controller.current = action;
    setState('busy');
    setError('');
    try {
      // No href in history, DOM or cache until the user taps this card.
      const { url, android } = await codex.prepareFile(thread, file, action.signal);
      if (action.signal.aborted) return;
      const link = document.createElement('a');
      // Android's existing DownloadListener needs the attachment response
      // before it opens the URL a second time with HttpURLConnection.
      if (!android) link.download = file.name;
      link.href = url;
      link.referrerPolicy = 'no-referrer';
      link.hidden = true;
      document.body.appendChild(link);
      try { link.click(); } finally { link.remove(); }
      setState('sent');
      done.current = setTimeout(() => setState('idle'), 2800);
    } catch (e) {
      if (!action.signal.aborted) {
        setState('failed');
        setError(errorMessage(e));
      }
    } finally { controller.current = null; }
  }

  return (
    <li className="cxt-file">
      <div className="cxt-file-icon"><Icon size={21} /></div>
      <div className="cxt-file-info">
        <strong dir="auto">{file.name}</strong>
        <small>{ext.toUpperCase()} · {bytes(file.size)}{!thread ? ' · 等待同步' : ''}</small>
      </div>
      <button type="button" aria-label={'下载 ' + file.name} aria-busy={state === 'busy'}
        disabled={!thread || state === 'busy' || state === 'sent'} onClick={() => void download()}>
        {state === 'busy' ? <><LoaderCircle size={16} className="animate-spin" />核对中</> :
          state === 'sent' ? <><Check size={16} />已请求</> :
            state === 'failed' ? <><RotateCw size={16} />重试</> : <><ArrowDownToLine size={16} />下载</>}
      </button>
      {error && <span role="alert">{error}</span>}
    </li>
  );
}

export function FileCards({ files, thread }: { files: CodexFile[]; thread: string }) {
  return (
    <ul className="cxt-files" aria-label="输出文件">
      {files.map(file => <FileCard key={thread + file.handle} file={file} thread={thread} />)}
    </ul>
  );
}
