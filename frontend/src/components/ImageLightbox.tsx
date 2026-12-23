import { useEffect, useRef, useState } from 'react';
import { Download, Loader2, RefreshCw, RotateCcw, X, ZoomIn, ZoomOut } from 'lucide-react';
import { withMediaAuthUrl } from '../api/client';

interface ImageLightboxProps {
  image: { src: string; alt: string } | null;
  onClose: () => void;
  downloadName?: string;
  canDownload?: boolean;
}

export function ImageLightbox({ image, onClose, downloadName, canDownload = true }: ImageLightboxProps) {
  const [scale, setScale] = useState(1);
  const [loading, setLoading] = useState(true);
  const [errored, setErrored] = useState(false);
  const [retryKey, setRetryKey] = useState(0);
  const lastTapRef = useRef(0);

  useEffect(() => {
    setScale(1);
    setLoading(true);
    setErrored(false);
    setRetryKey(0);
  }, [image?.src]);

  useEffect(() => {
    if (!image) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [image, onClose]);

  if (!image) return null;

  const authedSrc = withMediaAuthUrl(image.src);
  const imgSrc =
    retryKey > 0 && !authedSrc.startsWith('blob:')
      ? `${authedSrc}${authedSrc.includes('?') ? '&' : '?'}_r=${retryKey}`
      : authedSrc;
  const downloadHref =
    authedSrc.startsWith('/api/media?') && !authedSrc.includes('download=1')
      ? `${authedSrc}&download=1`
      : authedSrc;

  const handleImageTap = () => {
    const now = Date.now();
    if (now - lastTapRef.current < 320) {
      setScale((prev) => (prev > 1.2 ? 1 : 2.2));
      lastTapRef.current = 0;
    } else {
      lastTapRef.current = now;
    }
  };

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label={image.alt || '图片预览'}
      className="fixed inset-0 z-[100] bg-black/88 backdrop-blur-md flex flex-col"
      onClick={onClose}
    >
      {/* Top Action Bar */}
      <div
        className="px-3 pt-[max(0.65rem,env(safe-area-inset-top))] pb-2 flex items-center justify-between gap-2 bg-gradient-to-b from-black/75 to-transparent shrink-0"
        onClick={(e) => e.stopPropagation()}
      >
        <span className="text-xs font-medium text-slate-200 truncate min-w-0 flex-1">
          {image.alt || '图片预览'}
        </span>
        <div className="flex items-center gap-1.5 shrink-0">
          <button
            type="button"
            onClick={() => setScale((s) => Math.max(0.75, +(s - 0.5).toFixed(2)))}
            className="w-8 h-8 rounded-xl bg-white/10 hover:bg-white/20 text-white flex items-center justify-center"
            aria-label="缩小"
          >
            <ZoomOut className="w-4 h-4" />
          </button>
          <button
            type="button"
            onClick={() => setScale(1)}
            className="px-2 h-8 rounded-xl bg-white/10 hover:bg-white/20 text-white text-[11px] font-mono inline-flex items-center gap-1"
            aria-label="重置缩放"
          >
            <RotateCcw className="w-3 h-3" />
            <span>{Math.round(scale * 100)}%</span>
          </button>
          <button
            type="button"
            onClick={() => setScale((s) => Math.min(4, +(s + 0.5).toFixed(2)))}
            className="w-8 h-8 rounded-xl bg-white/10 hover:bg-white/20 text-white flex items-center justify-center"
            aria-label="放大"
          >
            <ZoomIn className="w-4 h-4" />
          </button>
          {canDownload && <a
            href={downloadHref}
            download={downloadName || image.alt || 'image'}
            className="h-8 px-2.5 rounded-xl bg-sky-500/25 border border-sky-400/40 text-sky-100 text-xs inline-flex items-center gap-1"
          >
            <Download className="w-3.5 h-3.5" />
            <span>原图</span>
          </a>}
          <button
            type="button"
            onClick={onClose}
            className="w-8 h-8 rounded-xl bg-white/15 hover:bg-white/25 text-white flex items-center justify-center"
            aria-label="关闭大图预览"
          >
            <X className="w-4 h-4" />
          </button>
        </div>
      </div>

      {/* Scrollable Zoomable Viewport */}
      <div
        className="flex-1 min-h-0 overflow-auto flex items-center justify-center p-3"
        onClick={onClose}
      >
        <div
          className="relative flex items-center justify-center"
          onClick={(e) => e.stopPropagation()}
        >
          {loading && !errored && (
            <div className="absolute inset-0 flex items-center justify-center pointer-events-none">
              <Loader2 className="w-7 h-7 text-sky-400 animate-spin" />
            </div>
          )}

          {errored ? (
            <div className="glass-elevated rounded-2xl p-5 text-center space-y-3 max-w-xs">
              <div className="text-sm font-medium text-rose-200">图片加载失败</div>
              <div className="text-[11px] opacity-70 break-all">{image.alt || image.src}</div>
              <button
                type="button"
                onClick={() => {
                  setErrored(false);
                  setLoading(true);
                  setRetryKey((k) => k + 1);
                }}
                className="px-4 py-2 rounded-xl bg-sky-500/25 border border-sky-400/40 text-sky-100 text-xs inline-flex items-center gap-1.5"
              >
                <RefreshCw className="w-3.5 h-3.5" />
                <span>重新加载</span>
              </button>
            </div>
          ) : (
            <img
              src={imgSrc}
              alt={image.alt}
              onClick={handleImageTap}
              onLoad={() => setLoading(false)}
              onError={() => {
                setLoading(false);
                setErrored(true);
              }}
              style={{
                transform: `scale(${scale})`,
                transformOrigin: 'center center',
                transition: 'transform 160ms ease-out',
              }}
              className="max-w-[94dvw] max-h-[80dvh] object-contain rounded-xl shadow-2xl select-none cursor-zoom-in"
            />
          )}
        </div>
      </div>

      <div className="pb-[max(0.5rem,env(safe-area-inset-bottom))] text-center text-[11px] text-slate-400/80 pointer-events-none">
        双击图片可快速缩放 · 点击空白处或按返回键关闭
      </div>
    </div>
  );
}
