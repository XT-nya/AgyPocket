export const THEMES = [
  ['dark', '黑曜深色'],
  ['mint', '薄荷绿'],
  ['light', '霜白浅色'],
  ['light dark', '跟随系统'],
] as const;

export type ThemeChoice = (typeof THEMES)[number][0];

export const THEME_KEY = 'agypocket-color-scheme';

export function isTheme(value: unknown): value is ThemeChoice {
  return THEMES.some(([key]) => key === value);
}

export function readInitialTheme(): ThemeChoice {
  try {
    const saved = localStorage.getItem(THEME_KEY);
    if (isTheme(saved)) return saved;
  } catch {
    // Private storage can be unavailable.
  }
  return 'dark';
}

// Keep the palette distinct from the CSS color scheme (both obsidian and mint are dark).
export function syncTheme(choice: ThemeChoice, systemDark: boolean) {
  const system = choice === 'light dark';
  const light = system ? !systemDark : choice === 'light';
  const { dataset } = document.documentElement;
  dataset.theme = system ? 'system' : choice;
  dataset.appearance = light ? 'light' : 'dark';
  document.querySelector('meta[name="color-scheme"]')?.setAttribute('content', system ? choice : dataset.appearance);
  document.querySelector('meta[name="theme-color"]')?.setAttribute(
    'content', light ? '#eef2f8' : choice === 'mint' ? '#0b111a' : '#090b10',
  );
}
