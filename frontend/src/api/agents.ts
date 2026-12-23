import { request } from './client';
import { requestId } from './codex';

export type Capability = 'send' | 'steer' | 'interrupt';
export interface AgentLink {
  id: string;
  name: string;
  enabled: boolean;
  online: boolean;
  allowed: Capability[];
  capabilities: Capability[];
}
interface Session {
  thread: string;
  project: string;
  title: string;
  updated: number;
  turn: string;
  status: 'running' | 'idle' | 'error';
}
interface Message {
  id: string;
  role: 'user' | 'assistant' | 'notice';
  text: string;
  state: 'published' | 'pending' | 'taken' | 'passed' | 'expired' | 'cancelled' | 'rejected' | 'uncertain';
  action: Capability | 'message';
}
export interface AgentView extends AgentLink {
  sessions: Session[];
  selected: string;
  items: Message[];
}
const base = '/api/agents';
const route = (id: string) => base + '/' + encodeURIComponent(id);

export const agentApi = {
  list: () => request<{ agents: AgentLink[] }>(base),
  read: (id: string, thread: string) => request<AgentView>(route(id) + '?thread=' + encodeURIComponent(thread)),
  send: (id: string, session: Session, action: Capability, text: string) =>
    request<{ ok: boolean; id: string }>(route(id) + '/commands', {
      method: 'POST',
      body: JSON.stringify({ thread: session.thread, turn: session.turn, action, text, request_id: requestId() }),
    }),
  recall: (id: string, thread: string, mid: string) => request<{ ok: boolean }>(
    route(id) + '/commands/' + encodeURIComponent(mid) + '?thread=' + encodeURIComponent(thread), { method: 'DELETE' }),
};
