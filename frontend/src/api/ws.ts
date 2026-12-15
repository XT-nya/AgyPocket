import { getStoredDeviceToken } from './client';

export type WsState = 'connecting' | 'open' | 'closed';

export class ManagedWebSocket {
  private path: string;
  private ws: WebSocket | null = null;
  private closedManually = false;
  private reconnectTimer: number | null = null;
  private heartbeatTimer: number | null = null;
  private reconnectDelayMs = 1000;
  private lastActivityAt = 0;
  private onJson: (data: Record<string, unknown>) => void;
  private onBinary?: (buf: Blob) => void;
  private onState?: (state: WsState) => void;

  private readonly handleOnline = () => {
    if (!this.closedManually && this.ws?.readyState !== WebSocket.OPEN) {
      this.reconnectNow();
    }
  };

  private readonly handleVisibility = () => {
    if (this.closedManually || document.visibilityState !== 'visible') return;
    if (!this.ws || this.ws.readyState !== WebSocket.OPEN) {
      this.reconnectNow();
      return;
    }
    // Probe liveness immediately upon returning to foreground
    const stale = Date.now() - this.lastActivityAt > 20_000;
    if (!this.sendJson({ type: 'ping' }) || stale) {
      this.sendJson({ type: 'hello' });
    }
  };

  constructor(opts: {
    path: string;
    onJson: (data: Record<string, unknown>) => void;
    onBinary?: (buf: Blob) => void;
    onState?: (state: WsState) => void;
  }) {
    this.path = opts.path;
    this.onJson = opts.onJson;
    this.onBinary = opts.onBinary;
    this.onState = opts.onState;
  }

  connect() {
    this.closedManually = false;
    window.addEventListener('online', this.handleOnline);
    document.addEventListener('visibilitychange', this.handleVisibility);
    this.openSocket();
  }

  reconnectNow() {
    if (this.closedManually) return;
    if (this.reconnectTimer) {
      window.clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    this.reconnectDelayMs = 1000;
    if (this.ws && (this.ws.readyState === WebSocket.OPEN || this.ws.readyState === WebSocket.CONNECTING)) {
      try {
        this.ws.close();
      } catch {
        // ignore
      }
    }
    this.openSocket();
  }

  private buildUrl(): string {
    const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const token = getStoredDeviceToken();
    const base = `${proto}//${window.location.host}${this.path}`;
    if (!token || /[?&]token=/.test(this.path)) return base;
    const sep = this.path.includes('?') ? '&' : '?';
    return `${base}${sep}token=${encodeURIComponent(token)}`;
  }

  private clearTimers() {
    if (this.reconnectTimer) {
      window.clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    if (this.heartbeatTimer) {
      window.clearInterval(this.heartbeatTimer);
      this.heartbeatTimer = null;
    }
  }

  private openSocket() {
    if (this.closedManually) return;
    this.clearTimers();
    this.onState?.('connecting');
    const socket = new WebSocket(this.buildUrl());
    this.ws = socket;
    this.lastActivityAt = Date.now();

    socket.onopen = () => {
      if (this.ws !== socket) return;
      this.reconnectDelayMs = 1000;
      this.lastActivityAt = Date.now();
      this.onState?.('open');
      this.heartbeatTimer = window.setInterval(() => {
        if (this.ws !== socket) return;
        if (socket.readyState !== WebSocket.OPEN) return;
        if (Date.now() - this.lastActivityAt > 50_000) {
          // Half-open mobile socket detected; force reconnect cleanly
          socket.close();
          return;
        }
        this.sendJson({ type: 'ping' });
      }, 20_000);
    };

    socket.onmessage = (event) => {
      if (this.ws !== socket) return;
      this.lastActivityAt = Date.now();
      if (typeof event.data === 'string') {
        try {
          const parsed = JSON.parse(event.data) as Record<string, unknown>;
          if (parsed.type === 'ping') {
            this.sendJson({ type: 'pong' });
            return;
          }
          if (parsed.type === 'pong') {
            return;
          }
          this.onJson(parsed);
        } catch {
          // ignore malformed messages
        }
      } else if (event.data instanceof Blob) {
        this.onBinary?.(event.data);
      }
    };

    socket.onclose = (ev) => {
      if (this.ws !== socket) return;
      this.onState?.('closed');
      if (this.heartbeatTimer) {
        window.clearInterval(this.heartbeatTimer);
        this.heartbeatTimer = null;
      }
      if (!this.closedManually && ev.code !== 4401) {
        const wait = this.reconnectDelayMs;
        this.reconnectDelayMs = Math.min(8000, Math.round(this.reconnectDelayMs * 1.6));
        this.reconnectTimer = window.setTimeout(() => this.openSocket(), wait);
      }
    };

    socket.onerror = () => {
      if (this.ws === socket) {
        socket.close();
      }
    };
  }

  sendJson(payload: Record<string, unknown>) {
    if (this.ws?.readyState === WebSocket.OPEN) {
      this.ws.send(JSON.stringify(payload));
      return true;
    }
    return false;
  }

  close() {
    this.closedManually = true;
    window.removeEventListener('online', this.handleOnline);
    document.removeEventListener('visibilitychange', this.handleVisibility);
    this.clearTimers();
    const cur = this.ws;
    this.ws = null;
    cur?.close();
  }
}
