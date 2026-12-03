"use client";

import { useCallback, useEffect, useSyncExternalStore } from "react";
import { fetchBillingStatus, type CpWalletStatus } from "@/lib/api";
import {
  peekWallet,
  setSettingsCacheScope,
  writeWallet,
} from "@/lib/settings/settingsCache";

/**
 * One CP wallet status shared by every surface that shows the balance
 * (sidebar card, low-balance banner), so they agree and poll once.
 */

type WalletState = {
  scope: string;
  status: CpWalletStatus | null;
  refreshing: boolean;
};

const POLL_MS = 60_000;
const SERVER_STATE: WalletState = { scope: "", status: null, refreshing: false };

let state: WalletState = SERVER_STATE;
const listeners = new Set<() => void>();
let inflight: { scope: string; promise: Promise<void> } | null = null;
let pollers = 0;
let timer: number | null = null;

function emit(next: WalletState) {
  state = next;
  for (const listener of listeners) listener();
}

function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

/** Switch to a user's wallet, painting the cached status until the network answers. */
function adopt(scope: string) {
  if (state.scope === scope) return;
  setSettingsCacheScope(scope);
  emit({ scope, status: peekWallet(), refreshing: false });
}

export function refreshCpWallet(scope: string): Promise<void> {
  adopt(scope);
  if (inflight?.scope === scope) return inflight.promise;
  emit({ ...state, refreshing: true });
  const request = { scope, promise: Promise.resolve() };
  request.promise = (async () => {
    try {
      const status = await fetchBillingStatus();
      if (state.scope !== scope) return;
      emit({ scope, status, refreshing: false });
      void writeWallet(status);
    } catch {
      // Keep the last known balance rather than blanking it.
      if (state.scope === scope) emit({ ...state, refreshing: false });
    } finally {
      if (inflight === request) inflight = null;
    }
  })();
  inflight = request;
  return request.promise;
}

/** Another surface fetched the status itself (e.g. the billing page). */
export function primeCpWallet(scope: string, status: CpWalletStatus) {
  adopt(scope);
  emit({ scope, status, refreshing: state.refreshing });
}

/**
 * The CP wallet for `scope`, refreshed on mount and every minute while any
 * caller is mounted. `active` false (signed out, auth not ready) reads nothing.
 */
export function useCpWallet(scope: string, active: boolean) {
  const snapshot = useSyncExternalStore(subscribe, () => state, () => SERVER_STATE);

  useEffect(() => {
    if (!active) return;
    void refreshCpWallet(scope);
    pollers += 1;
    if (timer == null) {
      timer = window.setInterval(() => {
        if (state.scope) void refreshCpWallet(state.scope);
      }, POLL_MS);
    }
    return () => {
      pollers -= 1;
      if (pollers === 0 && timer != null) {
        window.clearInterval(timer);
        timer = null;
      }
    };
  }, [scope, active]);

  const refresh = useCallback(() => refreshCpWallet(scope), [scope]);
  const mine = active && snapshot.scope === scope;
  return {
    status: mine ? snapshot.status : null,
    refreshing: mine && snapshot.refreshing,
    refresh,
  };
}
