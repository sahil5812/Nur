// src/context/ThemeContext.jsx — Persistent Light/Dark Theme Manager
import React, { createContext, useContext, useState, useEffect, useCallback } from 'react';
import { getApiBase } from '../config';

const STORAGE_KEY = 'nur_theme';
const ThemeContext = createContext(null);

function applyThemeToDom(theme) {
  if (typeof document === 'undefined') return;
  document.documentElement.setAttribute('data-theme', theme);
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) {
    meta.setAttribute('content', theme === 'dark' ? '#0d1117' : '#f3efe6');
  }
}

export function ThemeProvider({ children }) {
  const [theme, setThemeState] = useState(() => {
    try {
      const saved = localStorage.getItem(STORAGE_KEY);
      if (saved === 'dark' || saved === 'light') {
        applyThemeToDom(saved);
        return saved;
      }
    } catch {
      // ignore storage errors
    }
    applyThemeToDom('light');
    return 'light';
  });

  // Always sync authoritative user preference persisted on disk across WebView & browser sessions
  useEffect(() => {
    let active = true;

    fetch(`${getApiBase()}/api/preferences/theme`)
      .then((res) => (res.ok ? res.json() : null))
      .then((data) => {
        if (!active || !data) return;
        const remote = data.theme;
        if (remote === 'dark' || remote === 'light') {
          setThemeState(remote);
          applyThemeToDom(remote);
          try {
            localStorage.setItem(STORAGE_KEY, remote);
          } catch {
            // ignore
          }
        }
      })
      .catch(() => {});

    return () => {
      active = false;
    };
  }, []);

  const setTheme = useCallback((nextTheme) => {
    const resolved = nextTheme === 'dark' ? 'dark' : 'light';
    setThemeState(resolved);
    applyThemeToDom(resolved);
    try {
      localStorage.setItem(STORAGE_KEY, resolved);
    } catch {
      // ignore
    }
    fetch(`${getApiBase()}/api/preferences/theme`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ theme: resolved }),
    }).catch(() => {});
  }, []);

  const toggleTheme = useCallback(() => {
    setTheme(theme === 'dark' ? 'light' : 'dark');
  }, [theme, setTheme]);

  return (
    <ThemeContext.Provider value={{ theme, isDark: theme === 'dark', setTheme, toggleTheme }}>
      {children}
    </ThemeContext.Provider>
  );
}

export function useTheme() {
  const ctx = useContext(ThemeContext);
  if (!ctx) throw new Error('useTheme must be used inside ThemeProvider');
  return ctx;
}
