import type { Snapshot } from '../api/codex';

// Updated gateways can hand off to the owner of an exact thread. Old gateways
// still understand send/steer/relay, but must never receive an unknown mode.
export function primaryAction(snapshot: Snapshot | null, override = false): 'auto' | 'send' | 'steer' | 'relay' | 'remote' {
  switch (snapshot?.thread.status) {
    case 'running':
      return 'steer';
    case 'external':
      if (snapshot.steer_turn_id && !snapshot.unverified) return 'steer';
      if (snapshot.relay?.turn_id) return 'relay';
      return snapshot.last_turn_id && !snapshot.unverified ? 'auto' : 'remote';
    default:
      return snapshot?.last_turn_id && !override ? 'auto' : 'send';
  }
}

// Windows remote input maps newline to the Enter key. Never let a draft
// submit a form while moving it from the composer to the remote control field.
export function remoteText(text: string) {
  return text.replace(/[\u0000-\u001f\u007f\u0085\u2028\u2029]+/g, ' ');
}
