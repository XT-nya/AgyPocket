import { useEffect, useState, useSyncExternalStore } from 'react';
import { Check, ChevronDown, Database, Trash2 } from 'lucide-react';
import {
  clearCodexCache, countToRemove, DEFAULT_POLICY, describePolicy, MAX_SETTING, validSetting,
  type CacheInventory, type CodexCache,
} from '../storage/codexCache';
import '../styles/codexCache.css';

function parse(value: string | null) {
  return value === null ? null : /^\d{1,6}$/.test(value) ? Number(value) : NaN;
}

function amount(bytes: number) {
  if (bytes < 1024) return bytes + ' B';
  if (bytes < 1024 ** 2) return Math.ceil(bytes / 1024) + ' KB';
  if (bytes < 1024 ** 3) return (bytes / 1024 ** 2).toFixed(1) + ' MB';
  return (bytes / 1024 ** 3).toFixed(1) + ' GB';
}

function Rule({ label, unit, unlimited, presets, value, change, disabled }: {
  label: string; unit: string; unlimited: string; presets: number[];
  value: string | null; change: (next: string | null) => void; disabled: boolean;
}) {
  return (
    <fieldset disabled={disabled}>
      <legend>{label}</legend>
      <div className="cx-rule">
        <label>
          <input aria-label={label} type="text" inputMode="numeric" pattern="[0-9]*" autoComplete="off"
            maxLength={12} placeholder="自定义" value={value ?? ''} aria-invalid={!validSetting(parse(value))}
            onChange={e => change(e.target.value)} />
          <span>{unit}</span>
        </label>
        {presets.map(n => <button type="button" key={n} aria-pressed={value === String(n)}
          onClick={() => change(String(n))}>{n}</button>)}
        <button type="button" aria-pressed={value === null}
          onClick={() => change(null)}>{unlimited}</button>
      </div>
    </fieldset>
  );
}

export function CodexCacheSettings({ cache, expanded = false }: { cache: CodexCache; expanded?: boolean }) {
  const policy = useSyncExternalStore(cache.subscribe, cache.preferences);
  const enabled = useSyncExternalStore(cache.subscribe, cache.persistent);
  const failed = useSyncExternalStore(cache.subscribe, cache.storageError);
  const saved = useSyncExternalStore(cache.subscribe, cache.savedIds);
  const [opened, setOpened] = useState(expanded);
  const [inventory, setInventory] = useState<CacheInventory | null>(null);
  const [count, setCount] = useState<string | null>(null);
  const [days, setDays] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState('');
  function fill(next: typeof policy) {
    setCount(next.count === null ? null : String(next.count));
    setDays(next.days === null ? null : String(next.days));
  }
  useEffect(() => { fill(policy); }, [policy, enabled]);

  useEffect(() => {
    if (!opened || !enabled || busy) return;
    let stale = false;
    void cache.inventory().then(result => { if (!stale) setInventory(result); });
    return () => { stale = true; };
  }, [cache, opened, enabled, busy, saved]);

  const next = { count: parse(count), days: parse(days) };
  const valid = validSetting(next.count) && validSetting(next.days);
  const dirty = next.count !== policy.count || next.days !== policy.days;
  const shorter = (next.count ?? Infinity) < (policy.count ?? Infinity) ||
    (next.days ?? Infinity) < (policy.days ?? Infinity);
  const removing = valid && inventory ? countToRemove(inventory, next) : null;

  async function update(action: 'apply' | 'clear' | 'toggle') {
    if (busy) return;
    setBusy(true);
    setNotice('');
    try {
      if (action === 'apply') {
        const ok = valid && await cache.configure(next);
        setNotice(ok ? '已保存到本机' : '未能保存，请检查浏览器存储权限。');
      } else if (action === 'toggle') {
        const ok = await cache.optIn(!enabled);
        setNotice(ok ? enabled ? '已关闭并清除本机缓存' : '已开启本机缓存' : '操作未完成，请检查存储权限。');
      } else {
        setNotice(await clearCodexCache() ? '本机缓存已清除' : '已清除内存记录，浏览器存储不可用。');
      }
    } finally { setBusy(false); }
  }

  return (
    <details className="cx-cache-settings" open={opened} onToggle={e => setOpened(e.currentTarget.open)}>
      <summary>
        <Database size={18} />
        <span><strong>Codex 会话缓存</strong><small>{enabled ? describePolicy(policy) :
          cache.available() ? '已关闭' : '仅在本页临时保留'}</small></span>
        <ChevronDown size={17} />
      </summary>
      <div className="cx-cache-body">
        {enabled && <>
          {inventory && <div className="cx-cache-usage">
            <span>已缓存 {inventory.saved.length} 个会话</span><span>约 {amount(inventory.bytes)}</span>
          </div>}
          <Rule label="会话数量" unit="个" unlimited="不限数量" presets={[40, 100]} disabled={busy}
            value={count} change={v => { setCount(v); setNotice(''); }} />
          <Rule label="保留时间" unit="天" unlimited="永久保留" presets={[7, 30]} disabled={busy}
            value={days} change={v => { setDays(v); setNotice(''); }} />
          <p>{next.days === null && next.count === null ? '不会按数量或时间自动清理，请留意本机剩余空间。' :
            next.days === null ? '永久保留不设到期日。达到数量上限时，仍会移除最早同步的会话。' :
              '从最近一次同步起计算天数。超过数量上限时，先移除最早同步的会话。'}</p>
          {!valid ? <small className="cx-cache-error" role="alert">请输入 1 到 {MAX_SETTING} 之间的整数，或选择右侧选项。</small> :
            dirty && shorter && removing !== 0 && <small className="cx-cache-error" role="status">
              {removing === null ? '保存后会立即清理超出新范围的缓存。' : `保存后会移除 ${removing} 个会话的本机缓存，电脑上的记录保留。`}
            </small>}
          <div className="cx-cache-actions">
            <button type="button" disabled={busy} onClick={() => { fill(DEFAULT_POLICY); setNotice(''); }}>恢复默认</button>
            <button type="button" className="cx-cache-save" disabled={busy || !dirty || !valid}
              onClick={() => void update('apply')}><Check size={15} />保存缓存设置</button>
          </div>
          {failed && <small className="cx-cache-error" role="alert">写入失败，请检查本机可用空间或存储权限。</small>}
        </>}
        <p>只影响当前设备。退出登录、手动清除或系统回收空间会移除缓存。缩略图最多占 32 MB，文件只在点下载时传输。</p>
        {cache.available() && <div className="cx-cache-actions">
          {enabled && <button type="button" disabled={busy} onClick={() => void update('clear')}>
            <Trash2 size={14} />清除本机 Codex 缓存</button>}
          <button type="button" disabled={busy} onClick={() => void update('toggle')}>
            {enabled ? '关闭并清除缓存' : '开启本机缓存'}
          </button>
        </div>}
        {notice && <small role="status">{notice}</small>}
      </div>
    </details>
  );
}
