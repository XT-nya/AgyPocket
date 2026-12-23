import { useEffect, useState } from 'react';
import { ArrowRight, BookOpen, Eye, EyeOff, KeyRound, LoaderCircle, Monitor, QrCode, Smartphone } from 'lucide-react';
import { api, ApiError, type AuthStatus } from '../api/client';

interface LockScreenProps {
  status: AuthStatus;
  onUnlocked: () => void;
  onOpenManual: () => void;
}

export function PocketMark() {
  return (
    <svg className="pocket-mark" viewBox="0 0 36 36" fill="none" aria-hidden="true">
      <path d="M16.36 4.6a1.8 1.8 0 0 1 3.28 0L32.9 30a1.45 1.45 0 0 1-1.98 1.89L18 25.5 5.08 31.89A1.45 1.45 0 0 1 3.1 30Z" fill="currentColor" />
      <path d="M18 3.55q1.15 0 1.64 1.05L32.9 30a1.45 1.45 0 0 1-1.98 1.89L18 25.5z" fill="#071d2c" opacity=".23" />
      <circle cx="18" cy="18.5" r="3.5" fill="var(--bg-canvas)" />
    </svg>
  );
}

function PocketOrbit() {
  return (
    <div className="pocket-orbit" aria-hidden="true">
      <svg viewBox="0 0 320 120" fill="none" stroke="currentColor" strokeWidth="1">
        <g transform="rotate(-13 160 60)">
          <ellipse cx="160" cy="60" rx="128" ry="42" opacity=".24" strokeDasharray="2 4" />
          <ellipse cx="160" cy="60" rx="105" ry="33" opacity=".38" />
          <ellipse cx="160" cy="60" rx="81" ry="24" opacity=".17" />
          <path d="M91 35A105 33 0 0 1 160 27M265 60a105 33 0 0 1-34 24" opacity=".72" />
          <circle cx="91" cy="35" r="3" fill="currentColor" />
          <circle cx="265" cy="60" r="4" fill="var(--bg-canvas)" strokeWidth="2" />
        </g>
        <path d="M59 41h8m-4-4v8m176 35h8m-4-4v8m-41-62h4m-2-2v4" opacity=".7" />
      </svg>
      <PocketMark />
    </div>
  );
}

export function LockScreen({ status, onUnlocked, onOpenManual }: LockScreenProps) {
  const native = (window as Window & {
    AgyPocketNative?: { isNativeApp?: () => boolean; openQrScanner?: () => void };
  }).AgyPocketNative;
  const needsLocalSetup = status.needs_setup && !status.is_loopback;
  const [passphrase, setPassphrase] = useState('');
  const [confirmPassphrase, setConfirmPassphrase] = useState('');
  const [totpCode, setTotpCode] = useState('');
  const [needsTotp, setNeedsTotp] = useState(status.totp_enabled);
  const [showPass, setShowPass] = useState(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [lockSeconds, setLockSeconds] = useState(0);

  useEffect(() => {
    setNeedsTotp(status.totp_enabled);
  }, [status.totp_enabled]);

  useEffect(() => {
    if (lockSeconds <= 0) return;
    const timer = window.setInterval(() => {
      setLockSeconds((s) => (s > 1 ? s - 1 : 0));
    }, 1000);
    return () => window.clearInterval(timer);
  }, [lockSeconds]);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (lockSeconds > 0 || loading || needsLocalSetup) return;
    setError('');

    if (status.needs_setup) {
      if (passphrase.length < 6) {
        setError('访问口令至少需要 6 个字符');
        return;
      }
      if (passphrase !== confirmPassphrase) {
        setError('两次输入的访问口令不一致');
        return;
      }
      setLoading(true);
      try {
        await api.setupAuth(passphrase);
        onUnlocked();
      } catch (err) {
        setError(err instanceof Error ? err.message : '初始化口令失败');
      } finally {
        setLoading(false);
      }
      return;
    }

    setLoading(true);
    try {
      await api.login(passphrase, totpCode);
      onUnlocked();
    } catch (err) {
      if (err instanceof ApiError) {
        if (err.detail === 'TOTP_REQUIRED') {
          setNeedsTotp(true);
          setError('请输入手机验证器中的 6 位动态码');
        } else {
          setError(err.detail);
        }
        if (err.status === 429 && err.retryAfter) {
          setLockSeconds(err.retryAfter);
        }
      } else {
        setError('连接失败，请确认远程电脑服务或穿透隧道是否在线');
      }
    } finally {
      setLoading(false);
    }
  };

  return (
    <main className="pocket-login obsidian-scroll">
      <div className="pocket-login-body">
        <header>
          <PocketOrbit />
          <h1>AgyPocket</h1>
          <p>
            {status.needs_setup ? (
              needsLocalSetup ? '请先在电脑上设置访问口令' : '首次连接，为工作台设置访问口令'
            ) : (
              <><Monitor size={15} /> {status.device_name || '远程工作台'}</>
            )}
          </p>
        </header>

        {needsLocalSetup ? (
          <div className="pocket-login-notice">
            在电脑上运行 <code>start.bat</code>，通过本机浏览器设置口令，再回到这里刷新页面。
            <button type="button" className="pocket-action" onClick={onUnlocked}>刷新状态</button>
          </div>
        ) : (
          <form onSubmit={handleSubmit}>
            <div>
              <label htmlFor="agy-passphrase">访问口令</label>
              <div className="pocket-pass">
                <KeyRound size={17} />
                <input
                  id="agy-passphrase"
                  type={showPass ? 'text' : 'password'}
                  autoComplete={status.needs_setup ? 'new-password' : 'current-password'}
                  value={passphrase}
                  onChange={(e) => setPassphrase(e.target.value)}
                  placeholder={status.needs_setup ? '至少 6 个字符' : '输入电脑端设置的口令'}
                  required
                />
                <button
                  type="button"
                  onClick={() => setShowPass((v) => !v)}
                  aria-label={showPass ? '隐藏口令' : '显示口令'}
                >
                  {showPass ? <EyeOff size={18} /> : <Eye size={18} />}
                </button>
              </div>
            </div>

            {status.needs_setup && (
              <div>
                <label htmlFor="agy-passphrase-confirm">确认访问口令</label>
                <input
                  id="agy-passphrase-confirm"
                  type={showPass ? 'text' : 'password'}
                  autoComplete="new-password"
                  value={confirmPassphrase}
                  onChange={(e) => setConfirmPassphrase(e.target.value)}
                  placeholder="再次输入口令"
                  required
                />
              </div>
            )}

            {!status.needs_setup && needsTotp && (
              <div>
                <label htmlFor="agy-totp"><Smartphone size={15} />6 位动态验证码（TOTP）</label>
                <input
                  id="agy-totp"
                  type="text"
                  inputMode="numeric"
                  autoComplete="one-time-code"
                  maxLength={6}
                  pattern="[0-9]{6}"
                  value={totpCode}
                  onChange={(e) => setTotpCode(e.target.value.replace(/\D/g, '').slice(0, 6))}
                  placeholder="000000"
                  required
                />
              </div>
            )}

            {error && (
              <div className="pocket-login-error" role="alert">
                {error}
                {lockSeconds > 0 && <span className="ml-1 font-mono">({lockSeconds}s)</span>}
              </div>
            )}

            <button type="submit" disabled={loading || lockSeconds > 0} className="pocket-action">
              {loading ? '正在验证…' : status.needs_setup ? '设置口令并进入' : '解锁工作台'}
              {loading ? <LoaderCircle className="animate-spin" size={18} /> : <ArrowRight size={18} />}
            </button>
          </form>
        )}

        <footer>
          {!needsLocalSetup && <p>连续输错 5 次将锁定 15 分钟</p>}
          <div>
            {native?.isNativeApp?.() && native.openQrScanner && (
              <button type="button" onClick={() => native.openQrScanner?.()}>
                <QrCode size={16} />扫码连接电脑
              </button>
            )}
            <button type="button" onClick={onOpenManual}>
              <BookOpen size={16} />使用说明
            </button>
          </div>
        </footer>
      </div>
    </main>
  );
}
