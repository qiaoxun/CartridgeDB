// Lightweight zero-dependency i18n runtime for CartridgeDB Web Console.
// Supports offline ES module usage with synchronous lookup and live switching.
import zhCN from "./locales/zh-CN.js";
import en from "./locales/en.js";

const STORAGE_KEY = "sa-lang";
const DEFAULT_LOCALE = "zh-CN";

const DICTIONARIES = {
  "zh-CN": zhCN,
  en,
};

export const LOCALES = [
  { code: "zh-CN", label: "中文", intl: "zh-CN" },
  { code: "en", label: "English", intl: "en-US" },
];

const listeners = new Set();

function normalizeLocale(raw) {
  if (!raw) return null;
  const value = String(raw).trim();
  if (DICTIONARIES[value]) return value;
  const lower = value.toLowerCase();
  if (lower.startsWith("zh")) return "zh-CN";
  if (lower.startsWith("en")) return "en";
  return null;
}

function detectLocale() {
  try {
    const saved = normalizeLocale(localStorage.getItem(STORAGE_KEY));
    if (saved) return saved;
  } catch {
    // Ignore storage access errors (private mode / restricted context).
  }
  const candidates = Array.isArray(navigator.languages) && navigator.languages.length
    ? navigator.languages
    : [navigator.language];
  for (const candidate of candidates) {
    const match = normalizeLocale(candidate);
    if (match) return match;
  }
  return DEFAULT_LOCALE;
}

let currentLocale = typeof window !== "undefined" ? detectLocale() : DEFAULT_LOCALE;

function applyDocumentLang(locale) {
  if (typeof document !== "undefined" && document.documentElement) {
    document.documentElement.lang = locale;
  }
}

export function getLocale() {
  return currentLocale;
}

export function intlLocale() {
  const entry = LOCALES.find((item) => item.code === currentLocale);
  return entry ? entry.intl : "en-US";
}

export function setLocale(locale) {
  const resolved = normalizeLocale(locale) || DEFAULT_LOCALE;
  currentLocale = resolved;
  try {
    localStorage.setItem(STORAGE_KEY, resolved);
  } catch {
    // Ignore storage access errors.
  }
  applyDocumentLang(resolved);
  for (const listener of listeners) {
    try { listener(resolved); } catch { /* ignore listener errors */ }
  }
  return resolved;
}

export function initI18n() {
  currentLocale = detectLocale();
  applyDocumentLang(currentLocale);
  return currentLocale;
}

export function onLocaleChange(listener) {
  if (typeof listener !== "function") return () => {};
  listeners.add(listener);
  return () => listeners.delete(listener);
}

function formatTemplate(template, vars) {
  if (!vars) return template;
  return String(template).replace(/\{(\w+)\}/g, (match, name) => (
    Object.prototype.hasOwnProperty.call(vars, name) && vars[name] !== undefined && vars[name] !== null
      ? String(vars[name])
      : match
  ));
}

export function t(key, vars = null) {
  const primary = DICTIONARIES[currentLocale];
  const fallback = DICTIONARIES[DEFAULT_LOCALE];
  const enDict = DICTIONARIES.en;
  const raw = (primary && Object.prototype.hasOwnProperty.call(primary, key) && primary[key])
    || (fallback && Object.prototype.hasOwnProperty.call(fallback, key) && fallback[key])
    || (enDict && Object.prototype.hasOwnProperty.call(enDict, key) && enDict[key])
    || key;
  return formatTemplate(raw, vars);
}
