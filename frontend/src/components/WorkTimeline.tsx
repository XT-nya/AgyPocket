import { useMemo, useState } from 'react';
import {
  Brain,
  ChevronDown,
  ChevronRight,
  Clock,
  Image as ImageIcon,
  Layers,
  Loader2,
  Terminal,
} from 'lucide-react';
import {
  isImageMediaHref,
  withMediaAuthUrl,
  type CardPayload,
  type ChatMessage,
  type MediaItem,
  type TimelineBlock,
} from '../api/client';
import { ToolCallCard, formatToolSummary, type ToolCallData } from '../plugins/builtins/ToolCallCard';

export interface NormalizedWorkGroup {
  kind: 'work_group';
  key: string;
  durationSec: number;
  stepCount: number;
  cards: CardPayload[];
  thought: string;
  media: MediaItem[];
}

export interface NormalizedTextSegment {
  kind: 'text';
  key: string;
  content: string;
  timestamp?: string | number;
  isIntermediate: boolean;
}

export interface NormalizedExtraCardSegment {
  kind: 'card';
  key: string;
  card: CardPayload;
}

export type NormalizedTimelineEntry =
  | NormalizedWorkGroup
  | NormalizedTextSegment
  | NormalizedExtraCardSegment;

export function formatDurationZh(seconds: number): string {
  const s = Math.max(0, Math.round(seconds || 0));
  if (s <= 0) return '';
  if (s < 60) return `${s} 秒`;
  const mins = Math.floor(s / 60);
  const remSec = s % 60;
  if (mins < 60) {
    return remSec > 0 ? `${mins} 分 ${remSec} 秒` : `${mins} 分钟`;
  }
  const hrs = Math.floor(mins / 60);
  const remMin = mins % 60;
  return remMin > 0 ? `${hrs} 小时 ${remMin} 分` : `${hrs} 小时`;
}

export function extractInlineMediaImages(markdown: string): Array<{ url: string; name: string }> {
  if (!markdown) return [];
  const results: Array<{ url: string; name: string }> = [];
  const seen = new Set<string>();

  // Skip already-embedded markdown images ![...](url)
  const embeddedUrls = new Set<string>();
  const imgRe = /!\[[^\]]*\]\(([^)\s]+)\)/g;
  let m: RegExpExecArray | null;
  while ((m = imgRe.exec(markdown)) !== null) {
    embeddedUrls.add(m[1]);
  }

  // Find markdown links [label](/api/media?path=...) pointing to image files
  const linkRe = /(?<!!)\[([^\]]+)\]\(([^)\s]+)\)/g;
  while ((m = linkRe.exec(markdown)) !== null) {
    const label = m[1].trim();
    const href = m[2].trim();
    if (!href.startsWith('/api/media?')) continue;
    if (!isImageMediaHref(href, label)) continue;
    if (embeddedUrls.has(href) || seen.has(href)) continue;
    seen.add(href);
    results.push({ url: href, name: label || '图片' });
  }
  return results;
}

export function normalizeAssistantTimeline(msg: ChatMessage): NormalizedTimelineEntry[] {
  const rawTimeline: TimelineBlock[] = Array.isArray(msg.timeline) ? msg.timeline : [];
  const out: NormalizedTimelineEntry[] = [];

  if (rawTimeline.length > 0) {
    let pendingGroup: NormalizedWorkGroup | null = null;
    const flushGroup = () => {
      if (!pendingGroup) return;
      if (
        pendingGroup.cards.length > 0 ||
        pendingGroup.thought.trim() ||
        pendingGroup.media.length > 0 ||
        pendingGroup.durationSec >= 1
      ) {
        out.push(pendingGroup);
      }
      pendingGroup = null;
    };

    rawTimeline.forEach((blk, idx) => {
      if (blk.type === 'work_group') {
        if (!pendingGroup) {
          pendingGroup = {
            kind: 'work_group',
            key: `${msg.id}-wg-${idx}`,
            durationSec: Number(blk.duration_sec || 0),
            stepCount: Number(blk.step_count || 0),
            cards: [...(blk.cards || [])],
            thought: (blk.thought || '').trim(),
            media: [],
          };
        } else {
          pendingGroup.durationSec += Number(blk.duration_sec || 0);
          pendingGroup.stepCount += Number(blk.step_count || 0);
          if (blk.cards?.length) pendingGroup.cards.push(...blk.cards);
          if (blk.thought?.trim()) {
            pendingGroup.thought = [pendingGroup.thought, blk.thought.trim()].filter(Boolean).join('\n\n');
          }
        }
      } else if (blk.type === 'media') {
        const items = (blk.items || []).filter((it) => it && it.url);
        if (items.length === 0) return;
        if (!pendingGroup) {
          pendingGroup = {
            kind: 'work_group',
            key: `${msg.id}-wg-m-${idx}`,
            durationSec: 0,
            stepCount: 0,
            cards: [],
            thought: '',
            media: [...items],
          };
        } else {
          const existing = new Set(pendingGroup.media.map((m) => m.url));
          for (const it of items) {
            if (!existing.has(it.url)) {
              pendingGroup.media.push(it);
              existing.add(it.url);
            }
          }
        }
      } else if (blk.type === 'text') {
        flushGroup();
        if (blk.content && blk.content.trim()) {
          out.push({
            kind: 'text',
            key: `${msg.id}-txt-${idx}`,
            content: blk.content,
            timestamp: blk.timestamp,
            isIntermediate: Boolean(blk.is_intermediate),
          });
        }
      }
    });
    flushGroup();

    // Also include any non-tool plugin cards (like system-mini / diff) if not already rendered
    for (const card of msg.cards || []) {
      if (card.cardType !== 'core.tool-call') {
        out.push({ kind: 'card', key: `${msg.id}-extra-${card.id}`, card });
      }
    }

    // Ensure final text block isn't mistakenly flagged intermediate if message is done
    if (msg.status !== 'streaming') {
      for (let i = out.length - 1; i >= 0; i--) {
        if (out[i].kind === 'text') {
          (out[i] as NormalizedTextSegment).isIntermediate = false;
          break;
        }
      }
    }
    return out;
  }

  // Fallback for legacy / live-streaming messages without structured timeline
  const toolCards: CardPayload[] = [];
  const nonToolCards: CardPayload[] = [];
  for (const card of msg.cards || []) {
    if (card.cardType === 'core.tool-call') toolCards.push(card);
    else nonToolCards.push(card);
  }

  if (toolCards.length > 0 || (msg.thought && msg.thought.trim()) || (msg.work_duration_sec || 0) >= 1) {
    out.push({
      kind: 'work_group',
      key: `${msg.id}-legacy-wg`,
      durationSec: Number(msg.work_duration_sec || 0),
      stepCount: Number(msg.step_count || toolCards.length),
      cards: toolCards,
      thought: (msg.thought || '').trim(),
      media: (msg.media || []).filter((m) => m && m.url),
    });
  }

  for (const card of nonToolCards) {
    out.push({ kind: 'card', key: `${msg.id}-card-${card.id}`, card });
  }

  if (msg.content && msg.content.trim()) {
    out.push({
      kind: 'text',
      key: `${msg.id}-content`,
      content: msg.content,
      timestamp: msg.timestamp,
      isIntermediate: false,
    });
  }

  return out;
}

const INITIAL_VISIBLE_CARDS = 12;

interface WorkGroupCardProps {
  group: NormalizedWorkGroup;
  isLiveRunning?: boolean;
  onOpenImage: (src: string, alt: string) => void;
}

export function WorkGroupCard({ group, isLiveRunning = false, onOpenImage }: WorkGroupCardProps) {
  const [expanded, setExpanded] = useState(false);
  const [thoughtExpanded, setThoughtExpanded] = useState(false);
  const [showAllCards, setShowAllCards] = useState(false);

  const durationText = formatDurationZh(group.durationSec);
  const toolCount = group.cards.length;
  const imageItems = useMemo(
    () => group.media.filter((item) => item.kind === 'image' || isImageMediaHref(item.url, item.name)),
    [group.media]
  );

  const latestCardHint = useMemo(() => {
    if (!toolCount) return '';
    const last = group.cards[toolCount - 1];
    const data = (last?.data || {}) as ToolCallData;
    const summary = formatToolSummary(data.name || 'tool', data.args || {}, data.summary || '');
    return summary ? `${data.name || 'tool'} · ${summary}` : data.name || '';
  }, [group.cards, toolCount]);

  const canExpand = toolCount > 0 || Boolean(group.thought) || imageItems.length > 0;
  const visibleCards = showAllCards ? group.cards : group.cards.slice(0, INITIAL_VISIBLE_CARDS);
  const hiddenCount = Math.max(0, group.cards.length - visibleCards.length);

  // Build concise desktop-style summary text
  const headerLabel = useMemo(() => {
    const parts: string[] = [];
    if (isLiveRunning) {
      parts.push(durationText ? `正在执行 · 已运行 ${durationText}` : '正在执行中');
    } else if (durationText) {
      parts.push(`已工作 ${durationText}`);
    } else {
      parts.push('执行过程');
    }
    if (toolCount > 0) {
      parts.push(`${toolCount} 条指令`);
    } else if (group.stepCount > 0) {
      parts.push(`${group.stepCount} 步`);
    }
    if (imageItems.length > 0) {
      parts.push(`${imageItems.length} 张过程图`);
    }
    return parts.join(' · ');
  }, [isLiveRunning, durationText, toolCount, group.stepCount, imageItems.length]);

  return (
    <div className="work-group-card">
      <button
        type="button"
        onClick={() => canExpand && setExpanded((v) => !v)}
        disabled={!canExpand}
        className={`work-divider-btn ${expanded ? 'is-open' : ''} ${isLiveRunning ? 'is-running' : ''}`}
      >
        <div className="flex items-center gap-1.5 min-w-0 flex-1">
          {isLiveRunning ? (
            <Loader2 className="w-3.5 h-3.5 text-sky-400 animate-spin shrink-0" />
          ) : (
            <Clock className="w-3.5 h-3.5 text-sky-300/80 shrink-0" />
          )}
          <span className="font-medium text-[11.5px] text-slate-200/90 shrink-0">{headerLabel}</span>
          {!expanded && isLiveRunning && latestCardHint && (
            <span className="text-[11px] opacity-55 truncate min-w-0 font-mono">{latestCardHint}</span>
          )}
        </div>
        <div className="flex items-center gap-1.5 shrink-0 opacity-70">
          {group.thought && !expanded && <Brain className="w-3 h-3 text-violet-300" />}
          {imageItems.length > 0 && !expanded && <ImageIcon className="w-3 h-3 text-emerald-300" />}
          {canExpand &&
            (expanded ? <ChevronDown className="w-3.5 h-3.5" /> : <ChevronRight className="w-3.5 h-3.5" />)}
        </div>
      </button>

      {expanded && canExpand && (
        <div className="mt-1.5 pl-2.5 ml-2 border-l border-white/10 space-y-1.5">
          {group.thought && (
            <div className="rounded-lg bg-violet-500/[0.08] border border-violet-400/20 px-2.5 py-1.5 text-xs">
              <button
                type="button"
                onClick={() => setThoughtExpanded((v) => !v)}
                className="w-full flex items-center justify-between gap-2 text-left text-[11px] text-violet-200/90"
              >
                <span className="inline-flex items-center gap-1.5">
                  <Brain className="w-3.5 h-3.5 text-violet-300 shrink-0" />
                  <span>思考过程</span>
                </span>
                {thoughtExpanded ? <ChevronDown className="w-3.5 h-3.5" /> : <ChevronRight className="w-3.5 h-3.5" />}
              </button>
              {thoughtExpanded && (
                <pre className="mt-1.5 pt-1.5 border-t border-white/10 font-mono text-[11px] opacity-75 whitespace-pre-wrap break-words max-h-56 overflow-y-auto obsidian-scroll">
                  {group.thought}
                </pre>
              )}
            </div>
          )}

          {visibleCards.length > 0 && (
            <div className="space-y-1">
              {visibleCards.map((card, idx) => (
                <ToolCallCard
                  key={card.id || `${group.key}-c-${idx}`}
                  payload={card as CardPayload<ToolCallData>}
                  compact
                />
              ))}
              {hiddenCount > 0 && (
                <button
                  type="button"
                  onClick={() => setShowAllCards(true)}
                  className="w-full py-1.5 rounded-lg bg-white/[0.04] hover:bg-white/[0.08] border border-white/10 text-[11px] text-sky-300 flex items-center justify-center gap-1 transition"
                >
                  <Terminal className="w-3 h-3" />
                  <span>展开其余 {hiddenCount} 条指令</span>
                </button>
              )}
            </div>
          )}

          {imageItems.length > 0 && (
            <div className="pt-0.5">
              <div className="text-[10.5px] opacity-60 mb-1 flex items-center gap-1">
                <ImageIcon className="w-3 h-3 text-emerald-300" />
                <span>过程截图（点击查看大图）</span>
              </div>
              <div className="flex gap-2 overflow-x-auto pb-1 obsidian-scroll">
                {imageItems.map((item, idx) => {
                  const authedUrl = withMediaAuthUrl(item.url);
                  return (
                    <button
                      key={`${item.url}-${idx}`}
                      type="button"
                      onClick={() => onOpenImage(authedUrl, item.name || `过程截图 ${idx + 1}`)}
                      className="shrink-0 w-24 h-20 rounded-lg overflow-hidden border border-white/15 bg-black/35 relative group"
                    >
                      <img
                        src={authedUrl}
                        alt={item.name || '过程截图'}
                        loading="lazy"
                        className="w-full h-full object-cover"
                      />
                      <span className="absolute bottom-0 inset-x-0 bg-black/65 text-[9.5px] px-1 py-0.5 truncate text-slate-200">
                        {item.name || `图 ${idx + 1}`}
                      </span>
                    </button>
                  );
                })}
              </div>
            </div>
          )}
        </div>
      )}
    </div>
  );
}

interface TurnWorkBannerProps {
  durationSec: number;
  stepCount: number;
  toolCount: number;
  isStreaming: boolean;
}

export function TurnWorkBanner({ durationSec, stepCount, toolCount, isStreaming }: TurnWorkBannerProps) {
  const dur = formatDurationZh(durationSec);
  if (!dur && !isStreaming && toolCount === 0) return null;
  const parts: string[] = [];
  if (isStreaming) {
    parts.push(dur ? `运行中 · 已耗时 ${dur}` : '正在运行中');
  } else if (dur) {
    parts.push(`本轮已运行 ${dur}`);
  } else {
    parts.push('已完成');
  }
  if (toolCount > 0) parts.push(`${toolCount} 条指令`);
  else if (stepCount > 0) parts.push(`${stepCount} 步`);

  return (
    <div className="flex items-center gap-2 py-0.5 px-1 text-[11px] opacity-65 select-none">
      <div className="h-px flex-1 bg-white/10" />
      <span className="inline-flex items-center gap-1.5 whitespace-nowrap">
        {isStreaming ? (
          <Loader2 className="w-3 h-3 text-sky-400 animate-spin" />
        ) : (
          <Layers className="w-3 h-3 text-sky-300/80" />
        )}
        <span>{parts.join(' · ')}</span>
      </span>
      <div className="h-px flex-1 bg-white/10" />
    </div>
  );
}
