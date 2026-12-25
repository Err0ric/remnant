import { useSyncExternalStore } from "react";

// The rail collapsed to its icons (D305): a choice from 1100px up, remembered in this browser
// like the theme. Below 1100px the rail is icons only, or the phone menu, whatever is stored.
const STORAGE_KEY = "app.rail";
const listeners = new Set<() => void>();

function subscribe(callback: () => void) {
  listeners.add(callback);
  return () => void listeners.delete(callback);
}

export function railCollapsed(): boolean {
  return document.documentElement.dataset.rail === "icons";
}

export function useRailCollapsed(): boolean {
  return useSyncExternalStore(subscribe, railCollapsed);
}

function apply(collapsed: boolean): void {
  if (collapsed) document.documentElement.dataset.rail = "icons";
  else delete document.documentElement.dataset.rail;
  for (const callback of listeners) callback();
}

/** Before the first paint, so a collapsed rail never opens first and then shrinks. */
export function applyStoredRail(): void {
  try {
    apply(window.localStorage.getItem(STORAGE_KEY) === "icons");
  } catch {
    apply(false);
  }
}

export function setRailCollapsed(collapsed: boolean): void {
  apply(collapsed);
  try {
    if (collapsed) window.localStorage.setItem(STORAGE_KEY, "icons");
    else window.localStorage.removeItem(STORAGE_KEY);
  } catch {
    // Storage can be unavailable; the choice still applies for this session.
  }
}
