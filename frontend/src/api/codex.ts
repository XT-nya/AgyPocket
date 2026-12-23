import { ApiError, getCookie, getStoredDeviceToken, request } from './client';
import { clearCodexCache } from '../storage/codexCache';

export type ModelChoice = { model: string; effort: string };
export type RemoteDraft = { threadId: string; title: string; text: string };
export type CodexModel = { id: string; name: string; efforts: string[]; default_effort: string; is_default: boolean };
export type Project = { id: string; name: string; cwd: string };
export interface Catalog {
  source: string;
  version: string;
  mode: 'stdio' | 'proxy' | 'direct';
  follow_desktop?: boolean;
  models: CodexModel[];
  projects: Project[];
  queue_supported: boolean;
  visible_threads?: string[];
  image_input?: boolean;
  file_input?: { max_count: number; max_bytes: number; hours: number };
}

export interface Thread extends ModelChoice {
  id: string;
  title: string;
  project_id: string;
  project_name: string;
  cwd: string;
  status: 'idle' | 'running' | 'paused' | 'error' | 'external';
  updated_at: number;
  sync_seq: number;
}

export interface CodexImage { handle?: string; label: string; temporary?: boolean }
export interface CodexFile { handle: string; turn: string; name: string; size: number }
export interface PhoneFile { name: string; size: number; expires_at?: number }
export interface Item {
  id: string;
  role: 'user' | 'assistant' | 'tool' | 'error';
  text: string;
  label: string;
  status: string;
  received_at?: number;
  sent_at?: number;
  delivery?: 'relay' | 'queue';
  images?: CodexImage[];
  files?: CodexFile[];
  attachments?: PhoneFile[];
}
export interface Snapshot {
  thread: Thread;
  items: Item[];
  questions?: QuestionPrompt[];
  unverified?: boolean;
  next_cursor: string | null;
  queue: { id: string; text: string; attachments?: PhoneFile[]; handoff?: boolean; request_id?: string; has_images?: boolean; sent_at?: number }[];
  last_turn_id?: string | null;
  writer_held?: boolean;
  steer_turn_id?: string | null;
  relay?: {
    turn_id: string | null;
    kind: 'hook' | 'session' | null;
    items: { id: string; turn_id: string; text: string; via: string; images?: CodexImage[]; attachments?: PhoneFile[];
      created_at?: number; changed_at?: number;
      state: 'pending' | 'passed' | 'taken' | 'expired' | 'disconnected' | 'uncertain' }[];
  } | null;
  telemetry: { input: number; cached: number; output: number; context: number; limit: number } | null;
}
export interface QuestionPrompt {
  id: string;
  thread_id: string;
  thread_title?: string;
  kind: 'async' | 'tool';
  external: boolean;
  expires_at: number;
  questions: {
    title: string;
    header: string;
    options: { label: string; description: string }[];
    allow_text: boolean;
  }[];
}
export interface Approval {
  id: string;
  thread_id: string;
  kind: string;
  summary: string;
  detail: string;
  expires_at: number;
}
export type CodexEvent =
  | { type: 'approvals'; data: Approval[] }
  | { type: 'questions'; data: QuestionPrompt[] }
  | { type: 'background_questions'; data: QuestionPrompt[] }
  | { type: 'thread_questions'; data: { thread_id: string; questions: QuestionPrompt[] } }
  | { type: 'snapshot'; data: Snapshot }
  | { type: 'delta'; thread_id: string; item_id: string; text: string; sync_seq: number }
  | { type: 'changed'; thread_id: string }
  | { type: 'error'; message: string };

export type DispatchMode = 'auto' | 'send' | 'queue' | 'steer' | 'relay';
type Sent = { ok: true; delivery?: 'handoff' | 'send' | 'steer' | 'relay' };
export type ThreadList = { data: Thread[]; next_cursor: string | null };
const base = '/api/codex';
const threadPath = (id: string) => `${base}/threads/${encodeURIComponent(id)}`;
const post = <T = { ok: true }>(path: string, data: object) =>
  request<T>(path, { method: 'POST', body: JSON.stringify(data) });

// crypto.randomUUID is unavailable on some WebViews and plain-HTTP LAN setups.
export function requestId() {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 15) | 64;
  bytes[8] = (bytes[8] & 63) | 128;
  return Array.from(bytes, (v, i) =>
    ([4, 6, 8, 10].includes(i) ? '-' : '') + v.toString(16).padStart(2, '0')
  ).join('');
}

type FileTransfer = { files: File[]; progress: (percent: number) => void; signal: AbortSignal };

function upload(id: string, message: object, { files, progress, signal }: FileTransfer) {
  const form = new FormData();
  const meta = { ...message, files: files.map(({ name, size }) => ({ name, size })) };
  form.append('message', new Blob([JSON.stringify(meta)], { type: 'application/json' }), 'message.json');
  for (const file of files) form.append('file', file, 'attachment');
  return new Promise<Sent>((resolve, reject) => {
    // XHR provides upload progress without reading the selected files into JS.
    const xhr = new XMLHttpRequest();
    xhr.open('POST', threadPath(id) + '/send-files');
    xhr.responseType = 'json';
    const token = getStoredDeviceToken();
    const csrf = getCookie('agypocket_csrf');
    if (token) xhr.setRequestHeader('X-Agy-Token', token);
    if (csrf) xhr.setRequestHeader('X-CSRF-Token', csrf);
    const abort = () => xhr.abort();
    xhr.upload.onprogress = event => {
      if (event.lengthComputable) progress(Math.floor(100 * event.loaded / event.total));
    };
    xhr.upload.onload = () => progress(100);
    xhr.onload = () => {
      if (xhr.status === 200 && xhr.response?.ok === true) return resolve(xhr.response);
      if (xhr.status === 401) void clearCodexCache();
      const detail = xhr.response?.detail;
      reject(new ApiError(xhr.status, typeof detail === 'string' ? detail :
        xhr.status === 413 ? '文件过大，请分批发送。' : '附件发送结果未确认，请核对会话后再试。'));
    };
    xhr.onerror = xhr.ontimeout = () => reject(new Error('上传连接中断，草稿已保留。请核对会话后再试。'));
    xhr.onabort = () => reject(new Error('已停止上传，草稿已保留。'));
    xhr.onloadend = () => signal.removeEventListener('abort', abort);
    if (signal.aborted) return reject(new Error('已停止上传，草稿已保留。'));
    signal.addEventListener('abort', abort, { once: true });
    xhr.send(form);
  });
}

export const codex = {
  catalog: () => request<Catalog>(base + '/catalog'),
  list(q = '', projectId = '', cursor = '') {
    const params = new URLSearchParams();
    if (q) params.set('q', q);
    if (projectId) params.set('project_id', projectId);
    if (cursor) params.set('cursor', cursor);
    return request<ThreadList>(`${base}/threads?${params}`);
  },
  read: (id: string, cursor?: string) =>
    request<Snapshot>(threadPath(id) + (cursor ? '?cursor=' + encodeURIComponent(cursor) : '')),
  create: (project_id: string, model: string) => post<Thread>(base + '/threads', { project_id, model }),
  send(id: string, text: string, choice: ModelChoice, mode: DispatchMode, expectedTurnId?: string | null,
    images?: string[], request_id = requestId(), transfer?: FileTransfer) {
    const message = { text, ...choice, mode, request_id,
      ...(images?.length ? { images } : {}),
      ...((mode === 'auto' || mode === 'steer' || mode === 'relay') && expectedTurnId ? { expected_turn_id: expectedTurnId } : {}) };
    return transfer?.files.length ? upload(id, message, transfer) : post<Sent>(threadPath(id) + '/send', message);
  },
  async prepareFile(id: string, file: CodexFile, signal: AbortSignal) {
    if (!/^[a-f0-9]{40}$/.test(file.handle) || !/^[-\w]{1,128}$/.test(file.turn)) {
      throw new Error('文件记录无效，请重新同步会话。');
    }
    const native = (window as Window & { AgyPocketNative?: { isNativeApp?: () => boolean } }).AgyPocketNative;
    const android = !!native?.isNativeApp?.();
    const path = threadPath(id);
    const result = await request<{ ticket: string }>(path + '/files/' + file.handle + '/prepare', {
      method: 'POST', body: JSON.stringify({ turn: file.turn, android }),
      signal, cache: 'no-store', redirect: 'error',
    });
    if (!/^[-\w]{32}$/.test(result.ticket)) throw new Error('下载凭证无效，请重试。');
    return { url: path + '/downloads/' + result.ticket, android };
  },
  async image(id: string, handle: string, original: boolean, signal: AbortSignal) {
    if (!/^codex-image-[-\w]{32}$/.test(handle)) throw new Error('图片记录无效');
    const token = getStoredDeviceToken();
    const res = await fetch(threadPath(id) + '/images/' + handle + (original ? '?original=true' : ''), {
      headers: token ? { 'X-Agy-Token': token } : {}, cache: 'no-store', credentials: 'same-origin',
      redirect: 'error', signal,
    });
    if (!res.ok) throw new Error('无法读取图片');
    const data = await res.blob();
    if (!/^image\/(png|jpeg|webp|gif|avif|bmp|x-icon)$/.test(data.type)) throw new Error('无效的图片格式');
    return data;
  },
  cancelRelay: (id: string, mid: string) =>
    request<{ ok: true }>(threadPath(id) + '/relay/' + encodeURIComponent(mid), { method: 'DELETE' }),
  interrupt: (id: string) => post(threadPath(id) + '/interrupt', {}),
  open: (id: string) => post(threadPath(id) + '/open', {}),
  startQueued: (id: string, qid: string, turn?: string | null) =>
    post<Sent>(`${threadPath(id)}/queue/${encodeURIComponent(qid)}/start` +
      (turn ? '?expected_turn_id=' + encodeURIComponent(turn) : ''), {}),
  cancelQueued: (id: string, qid: string) =>
    request<{ ok: true }>(`${threadPath(id)}/queue/${encodeURIComponent(qid)}`, { method: 'DELETE' }),
  decide: (id: string, allow: boolean) => post(`${base}/approvals/${encodeURIComponent(id)}`, { allow }),
  answer: (prompt: QuestionPrompt, answers: string[]) =>
    post(`${threadPath(prompt.thread_id)}/questions/${encodeURIComponent(prompt.id)}`, {
      answers, delivery: prompt.external ? 'queue' : 'reply', request_id: requestId(),
    }),
};

export function errorMessage(error: unknown) {
  return error instanceof Error && error.message && !/failed to fetch/i.test(error.message)
    ? error.message
    : '无法连接 Codex，请检查网络和电脑端服务。';
}
