import { useMemo, useState } from 'react';
import {
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Eye,
  FileCode2,
  FileEdit,
  Globe,
  ListChecks,
  Loader2,
  Sparkles,
  Terminal,
  XCircle,
} from 'lucide-react';
import type { CardRendererProps } from '../types';

export interface ToolCallData {
  name?: string;
  args?: Record<string, unknown>;
  summary?: string;
  status?: 'running' | 'done' | 'error';
  output?: string;
}

function unwrapValue(val: unknown, depth = 0): unknown {
  if (depth >= 5) return val;
  if (typeof val === 'string') {
    const trimmed = val.trim();
    if (
      (trimmed.startsWith('"') && trimmed.endsWith('"')) ||
      (trimmed.startsWith('{') && trimmed.endsWith('}')) ||
      (trimmed.startsWith('[') && trimmed.endsWith(']'))
    ) {
      try {
        return unwrapValue(JSON.parse(trimmed), depth + 1);
      } catch {
        return val;
      }
    }
    return val;
  }
  if (Array.isArray(val)) return val.map((item) => unwrapValue(item, depth + 1));
  if (val && typeof val === 'object') {
    const out: Record<string, unknown> = {};
    for (const [k, v] of Object.entries(val as Record<string, unknown>)) {
      out[k] = unwrapValue(v, depth + 1);
    }
    return out;
  }
  return val;
}

function baseName(rawPath: string): string {
  const cleaned = rawPath.replace(/\\/g, '/').replace(/\/+$/, '');
  const parts = cleaned.split('/');
  return parts[parts.length - 1] || rawPath;
}

function cleanSnippet(raw: string, maxLen = 72): string {
  const oneLine = raw.replace(/\s+/g, ' ').trim();
  if (oneLine.length <= maxLen) return oneLine;
  return `${oneLine.slice(0, maxLen - 1)}…`;
}

export function formatToolSummary(name: string, args: Record<string, unknown>, fallbackSummary = ''): string {
  const lower = (name || '').toLowerCase();
  const str = (key: string) => {
    const v = args[key];
    return typeof v === 'string' ? v.trim() : v != null ? String(v).trim() : '';
  };

  if (lower === 'read_file' || lower === 'edit_file' || lower === 'write_file') {
    const p = str('Path') || str('path') || str('file_path');
    if (p) {
      const start = str('StartLine');
      const end = str('EndLine');
      const range = start && end ? ` L${start}-${end}` : start ? ` L${start}+` : '';
      return `${baseName(p)}${range}`;
    }
  }
  if (lower === 'run_command' || lower === 'bash' || lower === 'shell') {
    const title = str('toolSummary');
    const cmd = str('CommandLine') || str('command') || str('cmd');
    return cleanSnippet(title || cmd, 68);
  }
  if (lower === 'search_web' || lower === 'web_search') {
    const q = str('query') || str('q');
    if (q) return cleanSnippet(q, 64);
  }
  if (lower === 'update_focus') {
    const focus = str('focus');
    if (focus) return cleanSnippet(focus, 64);
  }
  if (lower === 'update_steps') {
    const steps = args.steps;
    if (Array.isArray(steps)) {
      const done = steps.filter((s) => s && typeof s === 'object' && (s as Record<string, unknown>).status === 'done').length;
      return `${done}/${steps.length} 步`;
    }
  }
  if (lower === 'tool_summary') {
    const omitted = str('omitted_calls');
    return omitted ? `另有 ${omitted} 条指令已汇总` : '指令汇总';
  }
  if (lower === 'call_mcp_tool') {
    const toolName = str('ToolName');
    const srv = str('ServerName');
    if (toolName) return srv ? `${srv} · ${toolName}` : toolName;
  }

  for (const key of ['toolSummary', 'summary', 'query', 'focus', 'Path', 'path', 'CommandLine', 'command', 'url', 'Title', 'title']) {
    const v = str(key);
    if (v) return cleanSnippet(key.toLowerCase().includes('path') ? baseName(v) : v, 68);
  }

  if (fallbackSummary) {
    return cleanSnippet(fallbackSummary.replace(/\\"/g, '"').replace(/\\\\/g, '\\'), 68);
  }

  const entries = Object.entries(args);
  if (entries.length === 0) return '';
  const [firstK, firstV] = entries[0];
  const valStr = typeof firstV === 'string' ? firstV : JSON.stringify(firstV);
  return cleanSnippet(`${firstK}: ${valStr}`, 64);
}

function getToolIcon(name: string) {
  const lower = (name || '').toLowerCase();
  if (lower.includes('read')) return <Eye className="w-3.5 h-3.5 text-sky-400 shrink-0" />;
  if (lower.includes('edit') || lower.includes('write')) return <FileEdit className="w-3.5 h-3.5 text-amber-300 shrink-0" />;
  if (lower.includes('search') || lower.includes('web') || lower.includes('browser')) {
    return <Globe className="w-3.5 h-3.5 text-emerald-400 shrink-0" />;
  }
  if (lower.includes('step')) return <ListChecks className="w-3.5 h-3.5 text-violet-300 shrink-0" />;
  if (lower.includes('focus') || lower.includes('mcp')) return <Sparkles className="w-3.5 h-3.5 text-indigo-300 shrink-0" />;
  if (lower.includes('file') || lower.includes('code')) return <FileCode2 className="w-3.5 h-3.5 text-sky-300 shrink-0" />;
  return <Terminal className="w-3.5 h-3.5 text-sky-400 shrink-0" />;
}

interface ExtendedToolCallProps {
  payload: CardRendererProps<ToolCallData>['payload'];
  onAction?: CardRendererProps<ToolCallData>['onAction'];
  compact?: boolean;
}

export function ToolCallCard({ payload, compact = false }: ExtendedToolCallProps) {
  const [expanded, setExpanded] = useState(false);
  const { name = 'tool', args = {}, summary = '', status = 'done', output = '' } = payload.data || {};

  const cleanedArgs = useMemo(
    () => (args && typeof args === 'object' ? (unwrapValue(args) as Record<string, unknown>) : {}),
    [args]
  );

  const preview = useMemo(
    () => formatToolSummary(name, cleanedArgs, summary),
    [name, cleanedArgs, summary]
  );

  const hasDetail = Object.keys(cleanedArgs).length > 0 || Boolean(output);

  return (
    <div
      className={
        compact
          ? 'rounded-lg bg-white/[0.03] border border-white/[0.06] px-2.5 py-1.5 text-xs'
          : 'glass-panel rounded-xl px-3 py-2 my-1 text-xs'
      }
    >
      <button
        type="button"
        onClick={() => hasDetail && setExpanded((v) => !v)}
        className={`w-full flex items-center justify-between gap-2 text-left ${compact ? 'min-h-[26px]' : 'min-h-[30px]'}`}
      >
        <div className="flex items-center gap-1.5 min-w-0 flex-1">
          {getToolIcon(name)}
          <span className="font-mono font-semibold text-[11.5px] shrink-0 text-slate-200">{name}</span>
          {preview && (
            <span className="opacity-65 text-[11px] truncate min-w-0">{preview}</span>
          )}
        </div>
        <div className="flex items-center gap-1 shrink-0">
          {status === 'running' && <Loader2 className="w-3 h-3 text-sky-400 animate-spin" />}
          {status === 'done' && <CheckCircle2 className="w-3 h-3 text-emerald-400/90" />}
          {status === 'error' && <XCircle className="w-3 h-3 text-rose-400" />}
          {hasDetail &&
            (expanded ? (
              <ChevronDown className="w-3.5 h-3.5 opacity-60" />
            ) : (
              <ChevronRight className="w-3.5 h-3.5 opacity-60" />
            ))}
        </div>
      </button>

      {expanded && hasDetail && (
        <div className="mt-1.5 pt-1.5 border-t border-white/10 space-y-2">
          {Object.keys(cleanedArgs).length > 0 && (
            <div>
              <div className="text-[10.5px] opacity-55 mb-1">参数</div>
              <pre className="p-2 rounded-lg bg-black/35 overflow-x-auto font-mono text-[11px] whitespace-pre-wrap break-all max-h-48 obsidian-scroll">
                {JSON.stringify(cleanedArgs, null, 2)}
              </pre>
            </div>
          )}
          {output && (
            <div>
              <div className="text-[10.5px] opacity-55 mb-1">输出</div>
              <pre className="p-2 rounded-lg bg-black/35 overflow-x-auto font-mono text-[11px] max-h-52 whitespace-pre-wrap break-all obsidian-scroll">
                {output}
              </pre>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
