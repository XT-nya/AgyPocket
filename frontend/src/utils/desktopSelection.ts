import { useEffect } from 'react';

// Desktop → loopback preview, navigation only. No JS-to-native commands or URL parameters.
type Section = 'chat' | 'codex' | 'agents';
type Target = { source: string; id: string };

export function useDesktopSelection(section: Section | 'shell', pick: (t: Target, tab: Section) => boolean) {
  useEffect(() => {
    if (location.hostname !== '127.0.0.1' || window !== window.top || !navigator.userAgent.includes('AgyPocketDesktop/')) return;
    function receive(raw: Event) {
      const e = raw as CustomEvent<Target>;
      const { source, id } = e.detail || {};
      if (typeof source !== 'string' || typeof id !== 'string' || !id.length || id.length > 128) return;
      const tab = source === 'agy' ? 'chat' : source === 'codex' ? 'codex' : /^[a-f0-9]{32}$/.test(source) ? 'agents' : null;
      if (!tab || (section !== 'shell' && section !== tab)) return;
      if (pick({ source, id }, tab) && section !== 'shell') {
        e.preventDefault();
        window.dispatchEvent(new CustomEvent('agypocket-session-selected', { detail: { source, id } }));
      }
    }
    const name = section === 'shell' ? 'agypocket-session-selected' : 'agypocket-select-session';
    window.addEventListener(name, receive);
    return () => window.removeEventListener(name, receive);
  }, [section, pick]);
}
