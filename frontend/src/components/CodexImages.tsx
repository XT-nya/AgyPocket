import { createContext, useContext, useEffect, useRef, useState, type ReactNode } from 'react';
import { ImageIcon, Loader2, RotateCw, X } from 'lucide-react';
import { codex, type CodexImage } from '../api/codex';
import type { CodexCache } from '../storage/codexCache';
import { ImageLightbox } from './ImageLightbox';

interface Media {
  id: string;
  active: boolean;
  cache: CodexCache;
  open: (image: CodexImage) => void;
}
const Channel = createContext<Media | null>(null);
export const ImageChannel = Channel.Provider;

function useBlob(blob?: Blob) {
  const [value, setValue] = useState<{ blob: Blob; url: string }>();
  useEffect(() => {
    if (!blob) { setValue(undefined); return; }
    const url = URL.createObjectURL(blob);
    setValue({ blob, url });
    return () => URL.revokeObjectURL(url);
  }, [blob]);
  return value?.blob === blob ? value?.url : undefined;
}

const valid = (h?: string) => !!h && /^codex-image-[-\w]{32}$/.test(h);

export function Photo({ image, children }: { image: CodexImage; children?: ReactNode }) {
  const context = useContext(Channel);
  const { handle, label, temporary } = image;
  const ctrl = useRef<HTMLButtonElement>(null);
  const [shown, setShown] = useState(false);
  const [retry, setRetry] = useState(0);
  const [failed, setFailed] = useState('');
  const [preview, setPreview] = useState<{ key: string; blob: Blob }>();
  const { active, cache, id } = context || {};
  const key = id + '/' + handle;
  const url = useBlob(preview?.key === key ? preview.blob : undefined);

  useEffect(() => {
    if (children || !active || !ctrl.current || shown) return;
    if (!('IntersectionObserver' in window)) { setShown(true); return; }
    const ob = new IntersectionObserver(entries => {
      if (entries.some(entry => entry.isIntersecting)) { setShown(true); ob.disconnect(); }
    }, { rootMargin: '300px' });
    ob.observe(ctrl.current);
    return () => ob.disconnect();
  }, [children, active, shown, key]);

  useEffect(() => {
    if (!active || !cache || !id || !handle || !valid(handle) || !shown || preview?.key === key || failed === key || children) return;
    const controller = new AbortController();
    const { signal } = controller;
    void (async () => {
      const saved = !temporary && !retry && await cache.thumb(id, handle);
      if (signal.aborted) return;
      const data = saved || await codex.image(id, handle, false, signal);
      if (signal.aborted) return;
      if (!saved && !temporary) cache.preview(id, handle, data);
      setPreview({ key, blob: data });
    })().catch(() => { if (!signal.aborted) setFailed(key); });
    return () => controller.abort();
  }, [active, id, cache, handle, temporary, shown, key, retry, preview, children, failed]);

  if (!context || !valid(handle)) {
    return <span className="cxt-placeholder"><ImageIcon size={14} />{label}</span>;
  }
  if (children) {
    return <button type="button" className="cxt-link" onClick={() => context.open(image)}>
      <ImageIcon size={14} /> {children}
    </button>;
  }
  const error = failed === key;
  return (
    <button type="button" ref={ctrl} className="cxt-image" aria-label={error ? '重新加载图片' : '查看大图 · ' + label}
      onClick={() => {
        if (!error) context.open(image);
        else { setFailed(''); setRetry(n => n + 1); }
      }}>
      {error ? <span className="cx-photo-status"><RotateCw size={15} />轻点重试</span> :
        url ? <img src={url} alt={label} onError={() => { setPreview(undefined); setFailed(key); }} /> :
        <span className="cx-photo-status"><ImageIcon size={18} />加载图片</span>}
    </button>
  );
}

export function Gallery({ images }: { images?: CodexImage[] }) {
  if (!images?.length) return null;
  return <div className="cx-gallery" data-multiple={images.length > 1}>
    {images.map((image, index) => <Photo key={(image.handle || '') + index} image={image} />)}
  </div>;
}

export function PictureViewer({ image, close }: { image: CodexImage; close: () => void }) {
  const context = useContext(Channel)!;
  const { id, cache } = context;
  const [data, setData] = useState<Blob>();
  const [state, setState] = useState<'pending' | 'failed' | 'thumb' | 'ready'>('pending');
  const [retry, setRetry] = useState(0);
  const url = useBlob(data);
  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    const handle = image.handle!;
    void (async () => {
      const thumb = !image.temporary && await cache.thumb(id, handle);
      if (signal.aborted) return;
      if (thumb) setData(thumb);
      try {
        const original = await codex.image(id, handle, true, signal);
        if (!signal.aborted) { setData(original); setState('ready'); }
      } catch { if (!signal.aborted) setState(thumb ? 'thumb' : 'failed'); }
    })();
    return () => controller.abort();
  }, [image.handle, image.temporary, id, cache, retry]);
  const ext = (data?.type.split('/')[1] || 'png').replace('jpeg', 'jpg');
  const again = () => { setState('pending'); setRetry(v => v + 1); };
  return <>
    {url ? <ImageLightbox image={{ src: url, alt: image.label + (state === 'ready' ? '' : ' · 缩略图') }}
      canDownload={state === 'ready'} downloadName={'codex-' + image.handle?.slice(-8) + '.' + ext}
      onClose={close} /> :
      <div className="cx-photo-curtain" role="dialog" aria-label="查看图片">
        <button className="cx-icon" onClick={close} aria-label="关闭图片"><X /></button>
        {state === 'failed' ? <button onClick={again}><RotateCw size={16} /> 原图暂不可用，轻点重试</button> :
          <Loader2 className="animate-spin" size={24} />}
      </div>}
    {url && state !== 'ready' && <div className="cx-photo-hint">
      {state === 'thumb' ? <button onClick={again}>当前为缩略图 · 重试原图</button> : '正在加载原图…'}
    </div>}
  </>;
}
