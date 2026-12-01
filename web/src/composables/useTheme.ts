import { ref } from "vue";

export type UiTheme = "day" | "night";

const THEME_KEY = "astrbot_dynamics_v2_theme";

function detectInitialTheme(): UiTheme {
  try {
    const saved = localStorage.getItem(THEME_KEY);
    if (saved === "day" || saved === "night") return saved;
    if (window.matchMedia?.("(prefers-color-scheme: dark)").matches) return "night";
  } catch {
    // ignore storage errors
  }
  return "day";
}

const currentTheme = ref<UiTheme>(detectInitialTheme());

function applyTheme(t: UiTheme) {
  document.documentElement.setAttribute("data-ui-theme", t);
  try {
    localStorage.setItem(THEME_KEY, t);
  } catch {
    // ignore storage errors
  }
}

applyTheme(currentTheme.value);

export function useTheme() {
  function setTheme(t: UiTheme) {
    currentTheme.value = t;
    applyTheme(t);
  }

  function toggleTheme() {
    setTheme(currentTheme.value === "day" ? "night" : "day");
  }

  function exportCssVars(): Record<string, string> {
    const style = getComputedStyle(document.documentElement);
    const keys = [
      "--ds-canvas",
      "--ds-surface",
      "--ds-surface-subtle",
      "--ds-hover",
      "--ds-border",
      "--ds-text",
      "--ds-muted",
      "--ds-accent",
      "--ds-accent-soft",
      "--ds-accent-fg",
      "--ds-warning",
      "--ds-danger",
      "--ds-info",
      "--ds-font",
      "--ds-mono",
    ];
    const out: Record<string, string> = {};
    for (const k of keys) {
      out[k] = style.getPropertyValue(k).trim();
    }
    return out;
  }

  return {
    theme: currentTheme,
    setTheme,
    toggleTheme,
    exportCssVars,
  };
}
