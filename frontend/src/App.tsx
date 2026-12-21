// ---------------------------------------------------------------------------
// Transfera v2 — App Shell
// Zustand-driven page routing, providers, notification toast, duplicate modal.
// ---------------------------------------------------------------------------

import { Suspense, lazy, useEffect, useRef, useState } from "react";
import {
  QueryClientProvider,
  focusManager,
  useQueryClient,
} from "@tanstack/react-query";
import { queryClient } from "@/lib/query-client";
import { AnimatePresence, motion } from "framer-motion";
import {
  LayoutDashboard,
  Settings,
  ArrowRightLeft,
  Library,
  HardDrive,
  X,
  CheckCircle2,
  ChevronDown,
  AlertCircle,
  AlertTriangle,
  Info,
  ServerCrash,
  RefreshCw,
  Loader2,
} from "lucide-react";
import { useTransferStore, TOAST_AUTO_DISMISS_MS } from "@/store/transfer";
import { StatusStatsDock } from "@/components/StatusStatsDock";
import { cn } from "@/lib/utils";
import {
  isTauri,
  minimizeWindow,
  maximizeWindow,
  closeWindow,
  onBackendDown,
  onBackendStarting,
  onBackendReady,
  getBackendStatus,
} from "@/lib/desktop";
import { API_BASE_URL } from "@/lib/api-client";
import { useHealth } from "@/lib/queries";
import type { UIState } from "@/store/transfer";
import AppUpdateNotification from "@/components/AppUpdateNotification";
import UpdateSettingsModal from "@/components/UpdateSettingsModal";
import { useUpdaterLifecycle } from "@/hooks/use-updater-lifecycle";

const DashboardPage = lazy(() => import("@/pages/DashboardPage"));
const DeviceSetupPage = lazy(() => import("@/pages/DeviceSetupPage"));
const TransferPage = lazy(() => import("@/pages/TransferPage"));
const LibraryPage = lazy(() => import("@/pages/LibraryPage"));
import DuplicateModal from "@/components/DuplicateModal";
import CloseGuardModal from "@/components/CloseGuardModal";
import ThemeToggle from "@/components/ThemeToggle";
import PageErrorBoundary from "@/components/PageErrorBoundary";
import TopRightUpdaterIcon from "@/components/TopRightUpdaterIcon";
import { useDeviceWatcher } from "@/hooks/use-device-watcher";

function DeviceWatcher() {
  useDeviceWatcher();
  return null;
}

function UpdaterWatcher() {
  useUpdaterLifecycle();
  return null;
}

// ---------------------------------------------------------------------------
// Navigation
// ---------------------------------------------------------------------------
const navItems: {
  id: UIState["currentPage"];
  label: string;
  icon: React.ReactNode;
}[] = [
  {
    id: "dashboard",
    label: "Dashboard",
    icon: <LayoutDashboard className="w-4 h-4" />,
  },
  { id: "setup", label: "Setup", icon: <Settings className="w-4 h-4" /> },
  {
    id: "transfer",
    label: "Transfer",
    icon: <ArrowRightLeft className="w-4 h-4" />,
  },
  { id: "library", label: "Library", icon: <Library className="w-4 h-4" /> },
];

function Sidebar() {
  const currentPage = useTransferStore((s) => s.ui.currentPage);
  const setCurrentPage = useTransferStore((s) => s.setCurrentPage);
  const { data: health, isLoading, isError } = useHealth();

  const backendColor = isLoading
    ? "bg-muted-foreground/30 animate-pulse"
    : isError || !health
      ? "bg-red-500"
      : "bg-green-500";
  const backendTitle = isLoading
    ? "Backend: Connecting..."
    : isError || !health
      ? "Backend: Disconnected"
      : "Backend: Connected";

  return (
    <div className="w-12 flex flex-col items-center py-3 gap-1 border-r border-border bg-card/50">
      {/* Nav items */}
      {navItems.map((item) => {
        const isActive = currentPage === item.id;
        return (
          <button
            key={item.id}
            onClick={() => setCurrentPage(item.id)}
            className={cn(
              "no-drag w-9 h-9 rounded-lg flex items-center justify-center transition-colors relative active:scale-[0.95]",
              isActive
                ? "text-primary-foreground"
                : "text-muted-foreground hover:bg-muted hover:text-foreground",
            )}
            title={item.label}
          >
            {isActive && (
              <motion.span
                layoutId="sidebar-active-pill"
                transition={{ type: "spring", stiffness: 500, damping: 35 }}
                className="absolute inset-0 rounded-lg bg-primary"
              />
            )}
            <span className="relative z-10">{item.icon}</span>
          </button>
        );
      })}

      {/* Spacer */}
      <div className="flex-1" />

      {/* Theme Toggle */}
      <ThemeToggle />

      {/* Connection indicator */}
      <div
        className={cn("w-2.5 h-2.5 rounded-full", backendColor)}
        title={backendTitle}
      />
    </div>
  );
}

// ---------------------------------------------------------------------------
// Notification Toast
// ---------------------------------------------------------------------------
const notifIcons: Record<
  "success" | "error" | "warning" | "info",
  React.ReactNode
> = {
  success: <CheckCircle2 className="w-4 h-4 text-green-500" />,
  error: <AlertCircle className="w-4 h-4 text-red-500" />,
  warning: <AlertTriangle className="w-4 h-4 text-amber-500" />,
  info: <Info className="w-4 h-4 text-blue-500" />,
};

function NotificationToast() {
  const notifications = useTransferStore((s) => s.ui.notifications);

  return (
    <div className="fixed bottom-16 right-4 z-50 flex flex-col gap-2 items-end pointer-events-none">
      <AnimatePresence mode="popLayout">
        {notifications.map((n) => (
          <NotificationCard key={n.id} notification={n} />
        ))}
      </AnimatePresence>
    </div>
  );
}

function NotificationCard({
  notification,
}: {
  notification: {
    id: string;
    type: "success" | "error" | "warning" | "info";
    message: string;
    actions?: { id: string; label: string; primary?: boolean }[];
  };
}) {
  const dismissNotification = useTransferStore((s) => s.dismissNotification);
  const [expanded, setExpanded] = useState(false);
  const [hovered, setHovered] = useState(false);
  const barRef = useRef<HTMLDivElement>(null);
  const barAnimRef = useRef<Animation | null>(null);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const remainingRef = useRef<number>(TOAST_AUTO_DISMISS_MS[notification.type]);
  const startedAtRef = useRef<number>(0);

  const delay = TOAST_AUTO_DISMISS_MS[notification.type] ?? 4_000;
  // Hovering (or expanding a long toast to read it) pauses the countdown
  // so the toast never vanishes mid-read.
  const paused = hovered || expanded;

  // Reset the countdown when a new toast arrives.
  useEffect(() => {
    remainingRef.current = TOAST_AUTO_DISMISS_MS[notification.type] ?? 4_000;
  }, [notification.id, notification.type]);

  // Each toast owns its timer: a new arrival never resets or kills others.
  // Hover / expand pauses; leaving resumes with the time left.
  useEffect(() => {
    if (paused) {
      if (timerRef.current) {
        clearTimeout(timerRef.current);
        timerRef.current = null;
        remainingRef.current = Math.max(
          0,
          remainingRef.current - (Date.now() - startedAtRef.current),
        );
      }
      barAnimRef.current?.pause();
      return;
    }
    startedAtRef.current = Date.now();
    barAnimRef.current?.play();
    timerRef.current = setTimeout(
      () => dismissNotification(notification.id),
      remainingRef.current,
    );
    return () => {
      if (timerRef.current) {
        clearTimeout(timerRef.current);
        timerRef.current = null;
      }
    };
  }, [paused, notification.id, dismissNotification]);

  // Subtle bottom progress bar: shrinks 1 → 0 over the toast lifetime via
  // the Web Animations API (no CSS file changes, no layout shift). Pauses
  // in lockstep with the dismiss timer above.
  useEffect(() => {
    const el = barRef.current;
    if (!el) return;
    if (
      typeof window !== "undefined" &&
      typeof window.matchMedia === "function" &&
      window.matchMedia("(prefers-reduced-motion: reduce)").matches
    ) {
      el.style.opacity = "0";
      return;
    }
    const anim = el.animate(
      [{ transform: "scaleX(1)" }, { transform: "scaleX(0)" }],
      { duration: delay, easing: "linear", fill: "forwards" },
    );
    barAnimRef.current = anim;
    if (paused) anim.pause();
    return () => {
      anim.cancel();
      if (barAnimRef.current === anim) barAnimRef.current = null;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [notification.id, delay]);

  const message = notification.message;
  const long = message.length > 180;

  return (
    <motion.div
      layout
      initial={{ opacity: 0, y: 16, scale: 0.96 }}
      animate={{ opacity: 1, y: 0, scale: 1 }}
      exit={{ opacity: 0, y: 8, scale: 0.96 }}
      transition={{ duration: 0.2 }}
      onClick={() => {
        if (long) setExpanded((e) => !e);
      }}
      onMouseEnter={() => setHovered(true)}
      onMouseLeave={() => setHovered(false)}
      onFocus={() => setHovered(true)}
      onBlur={() => setHovered(false)}
      title={
        long ? (expanded ? "Click to collapse" : "Click to expand") : undefined
      }
      className={cn(
        "group pointer-events-auto relative overflow-hidden glass rounded-lg p-3 flex items-center gap-3 w-[min(28rem,calc(100vw-2rem))]",
        long && "cursor-pointer",
      )}
    >
      {notifIcons[notification.type]}
      <p
        className={cn(
          "text-sm text-foreground flex-1 break-words [overflow-wrap:anywhere]",
          !expanded && "line-clamp-3",
          expanded && "max-h-[40vh] overflow-y-auto",
        )}
      >
        {message}
      </p>
      {notification.actions && notification.actions.length > 0 && (
        <div className="flex items-center gap-1.5 shrink-0">
          {notification.actions.map((action) => (
            <button
              key={action.id}
              type="button"
              onClick={(e) => {
                e.stopPropagation();
                window.dispatchEvent(
                  new CustomEvent("transfera:notification-action", {
                    detail: { id: action.id },
                  }),
                );
                dismissNotification(notification.id);
              }}
              className={cn(
                "px-3 py-1 rounded-pill text-xs font-normal active:scale-[0.95] transition-all",
                action.primary
                  ? "bg-primary text-primary-foreground hover:bg-primary/90"
                  : "border border-border text-foreground hover:bg-muted",
              )}
            >
              {action.label}
            </button>
          ))}
        </div>
      )}
      {long && (
        <ChevronDown
          className={cn(
            "w-3.5 h-3.5 shrink-0 text-muted-foreground transition-transform",
            expanded && "rotate-180",
          )}
        />
      )}
      <button
        onClick={(e) => {
          e.stopPropagation();
          dismissNotification(notification.id);
        }}
        aria-label="Dismiss notification"
        className="p-1 rounded hover:bg-muted text-muted-foreground shrink-0"
      >
        <X className="w-3 h-3" />
      </button>
      {/* Auto-dismiss progress: 2px bottom bar, type-tinted, shrinks to zero.
          Absolute + aria-hidden so layout and hierarchy are untouched. */}
      <div
        aria-hidden
        className="absolute bottom-0 left-0 right-0 h-[2px] bg-transparent"
      >
        <div
          ref={barRef}
          className={cn(
            "h-full w-full origin-left",
            notification.type === "success" && "bg-green-500/70",
            notification.type === "info" && "bg-blue-500/70",
            notification.type === "warning" && "bg-amber-500/70",
            notification.type === "error" && "bg-red-500/70",
          )}
        />
      </div>
    </motion.div>
  );
}

// ---------------------------------------------------------------------------
// Window Controls (min / max / close) — Tauri frameless window only.
// Rendered solely in the packaged shell; under `vite dev` there is no
// frameless window to control, so nothing renders.
// ---------------------------------------------------------------------------
function WindowControls() {
  if (!isTauri) return null;
  return (
    <div className="no-drag flex items-center gap-1">
      <button
        onClick={() => minimizeWindow()}
        title="Minimize to Tray"
        className="h-6 w-6 flex items-center justify-center rounded hover:bg-muted text-muted-foreground"
      >
        <svg width="10" height="1" viewBox="0 0 10 1" fill="currentColor">
          <rect width="10" height="1" />
        </svg>
      </button>
      <button
        onClick={() => maximizeWindow()}
        title="Maximize"
        className="h-6 w-6 flex items-center justify-center rounded hover:bg-muted text-muted-foreground"
      >
        <svg
          width="10"
          height="10"
          viewBox="0 0 10 10"
          fill="none"
          stroke="currentColor"
          strokeWidth="1"
        >
          <rect x="0.5" y="0.5" width="9" height="9" />
        </svg>
      </button>
      <button
        onClick={() => closeWindow()}
        title="Close"
        className="h-6 w-6 flex items-center justify-center rounded hover:bg-red-500 hover:text-white text-muted-foreground"
      >
        <svg
          width="10"
          height="10"
          viewBox="0 0 10 10"
          fill="none"
          stroke="currentColor"
          strokeWidth="1.5"
        >
          <path d="M1 1L9 9M9 1L1 9" />
        </svg>
      </button>
    </div>
  );
}

// ---------------------------------------------------------------------------
// Title Bar
// ---------------------------------------------------------------------------
function TitleBar() {
  return (
    <div
      data-tauri-drag-region
      className="drag-region glass-bar h-10 flex items-center justify-between px-4 border-b border-border bg-card/80 shrink-0"
    >
      <div className="flex items-center gap-2">
        <div className="w-6 h-6 rounded-md bg-primary flex items-center justify-center">
          <HardDrive className="w-3.5 h-3.5 text-primary-foreground" />
        </div>
        <span className="text-sm font-semibold text-foreground">Transfera</span>
      </div>
      <div className="flex items-center gap-2">
        <TopRightUpdaterIcon />
        <WindowControls />
      </div>
    </div>
  );
}

// ---------------------------------------------------------------------------
// Page Router
// ---------------------------------------------------------------------------
function PageRouter() {
  const currentPage = useTransferStore((s) => s.ui.currentPage);

  return (
    <div className="flex-1 flex flex-col min-h-0 relative overflow-hidden">
      <Suspense
        fallback={
          <div className="absolute inset-0 flex items-center justify-center text-sm text-muted-foreground">
            Loading…
          </div>
        }
      >
        {/* NOTE: intentionally no AnimatePresence exit here. mode="sync"
          exits left fully-opaque ghost pages stacked over the new page
          (transparent page backgrounds made every exit failure visible).
          Enter-only animation: old page unmounts instantly, new page fades
          in. Zero overlap possible by construction. */}
        {currentPage === "dashboard" && (
          <motion.div
            key="dashboard"
            initial={{ opacity: 0, y: 6 }}
            animate={{ opacity: 1, y: 0 }}
            transition={{ duration: 0.15 }}
            className="absolute inset-0 overflow-y-auto bg-background px-6 py-5"
          >
            <PageErrorBoundary key="dashboard" pageName="Dashboard">
              <DashboardPage />
            </PageErrorBoundary>
          </motion.div>
        )}
        {currentPage === "setup" && (
          <motion.div
            key="setup"
            initial={{ opacity: 0, y: 6 }}
            animate={{ opacity: 1, y: 0 }}
            transition={{ duration: 0.15 }}
            className="absolute inset-0 overflow-y-auto bg-background px-6 py-5"
          >
            <PageErrorBoundary key="setup" pageName="Setup">
              <DeviceSetupPage />
            </PageErrorBoundary>
          </motion.div>
        )}
        {currentPage === "transfer" && (
          <motion.div
            key="transfer"
            initial={{ opacity: 0, y: 6 }}
            animate={{ opacity: 1, y: 0 }}
            transition={{ duration: 0.15 }}
            className="absolute inset-0 overflow-y-auto bg-background px-6 py-5"
          >
            <PageErrorBoundary key="transfer" pageName="Transfer">
              <TransferPage />
            </PageErrorBoundary>
          </motion.div>
        )}
        {currentPage === "library" && (
          <motion.div
            key="library"
            initial={{ opacity: 0, y: 6 }}
            animate={{ opacity: 1, y: 0 }}
            transition={{ duration: 0.15 }}
            className="absolute inset-0 overflow-y-auto bg-background px-6 py-5"
          >
            <PageErrorBoundary key="library" pageName="Library">
              <LibraryPage />
            </PageErrorBoundary>
          </motion.div>
        )}
      </Suspense>
    </div>
  );
}

// ---------------------------------------------------------------------------
// Background polling throttle (Alt+Tab / system-saturation guard)
// TanStack pauses interval refetching while focusManager reports unfocused
// (refetchIntervalInBackground defaults to false), but a Tauri window that
// is Alt+Tabbed away or minimized-to-tray does not always flip
// document.visibilityState on its own. Mirror visibility + window blur/focus
// into focusManager so the 10s health / 5s sessions / 3s session polls back
// off when the app is in the background. No visual change.
// NOTE: BackendRecoveryWatcher below is already a no-op while healthy — its
// guarded reads skip invalidation and state writes when health is "ok".
// ---------------------------------------------------------------------------
function useBackgroundPollingThrottle() {
  useEffect(() => {
    const sync = () => {
      const visible = document.visibilityState !== "hidden";
      const focused =
        typeof document.hasFocus === "function" ? document.hasFocus() : true;
      focusManager.setFocused(visible && focused);
    };
    sync();
    document.addEventListener("visibilitychange", sync);
    window.addEventListener("blur", sync);
    window.addEventListener("focus", sync);
    return () => {
      document.removeEventListener("visibilitychange", sync);
      window.removeEventListener("blur", sync);
      window.removeEventListener("focus", sync);
    };
  }, []);
}

// ---------------------------------------------------------------------------
// Backend Down Screen + non-blocking startup pill
// The Tauri shell ships the frozen sidecar — there is no first-run Python
// install. backend:down therefore always means "engine failed", answered
// with Retry (health probe) rather than a setup wizard.
// The transient backend:starting state is deliberately NON-blocking: the
// app shell stays visible with page-level skeletons and a small
// bottom-left status pill. Only genuine failures take over the screen.
// ---------------------------------------------------------------------------
function BackendDownScreen() {
  const serverDown = useTransferStore((s) => s.ui.serverDown);
  const [retrying, setRetrying] = useState(false);
  const [isStarting, setIsStarting] = useState(false);
  const [elapsed, setElapsed] = useState(0);
  const { data: health } = useHealth();

  // Initial probe on mount — if backend is already healthy, never show starting/down screen
  useEffect(() => {
    fetch(`${API_BASE_URL}/api/health`)
      .then((res) => {
        if (res.ok) {
          setIsStarting(false);
          if (useTransferStore.getState().ui.serverDown) {
            useTransferStore.getState().setServerDown(false);
          }
        }
      })
      .catch(() => {});
  }, []);

  // Listen for backend:starting — only show loading if backend isn't already responding
  useEffect(() => {
    const unsub = onBackendStarting(async () => {
      try {
        const res = await fetch(`${API_BASE_URL}/api/health`);
        if (res.ok) {
          setIsStarting(false);
          useTransferStore.getState().setServerDown(false);
          return;
        }
      } catch {
        // Backend not yet ready
      }
      setIsStarting(true);
    });
    return unsub;
  }, []);

  // Listen for backend:ready — clear the starting/error state
  useEffect(() => {
    const unsub = onBackendReady(() => {
      setIsStarting(false);
      useTransferStore.getState().setServerDown(false);
    });
    return unsub;
  }, []);

  // Rapid health polling while starting or down (every 300ms) so the loading screen
  // dismisses the instant the backend is ready — never waits for slow TanStack intervals
  useEffect(() => {
    if (!isStarting && !serverDown) return;
    let cancelled = false;
    const interval = setInterval(async () => {
      // Skip probes while the window is backgrounded — the 300ms rapid poll
      // must not saturate CPU/disk when the user is in another app.
      if (document.hidden) return;
      try {
        const res = await fetch(`${API_BASE_URL}/api/health`);
        if (res.ok && !cancelled) {
          setIsStarting(false);
          if (useTransferStore.getState().ui.serverDown) {
            useTransferStore.getState().setServerDown(false);
          }
        }
      } catch {
        // Still booting
      }
    }, 300);
    return () => {
      cancelled = true;
      clearInterval(interval);
    };
  }, [isStarting, serverDown]);

  // Elapsed-seconds timer for the starting splash (display only — the
  // retry/health-poll logic below is untouched).
  useEffect(() => {
    if (!isStarting || serverDown) return;
    setElapsed(0);
    const t = setInterval(() => setElapsed((s) => s + 1), 1000);
    return () => clearInterval(t);
  }, [isStarting, serverDown]);

  // Clear starting/down as soon as TanStack useHealth sees "ok"
  useEffect(() => {
    if (health?.status === "ok") {
      setIsStarting(false);
      if (useTransferStore.getState().ui.serverDown) {
        useTransferStore.getState().setServerDown(false);
      }
    }
  }, [health]);

  // Shortened staged copy for the non-blocking status pill (display only).
  // The full app shell stays interactive underneath — the pill is the only
  // startup chrome, and it dismisses the moment health reports "ok".
  const stageShort =
    elapsed < 15
      ? "Starting engine…"
      : elapsed < 45
        ? "Warming metadata…"
        : "Almost ready…";

  // Background task progress from health endpoint (display-only).
  const bgTask = health?.background_task;

  // Non-blocking startup state: the real app (TitleBar + Sidebar + pages
  // with their own skeleton/loading states) stays visible and navigable
  // underneath. Only genuine failures (serverDown) take over the screen.
  const showPill = isStarting && !serverDown;

  const handleRetry = async () => {
    setRetrying(true);
    try {
      const status = await getBackendStatus();
      if (status.running) {
        useTransferStore.getState().setServerDown(false);
        setRetrying(false);
        return;
      }
      // Backend is still launching — show starting state
      if (status.starting) {
        setIsStarting(true);
        setRetrying(false);
        return;
      }
    } catch {
      // ignore
    }
    // Direct health-endpoint probe as a second chance. Absolute backend
    // URL: a relative fetch would hit the Tauri page origin, which serves
    // no API (404) in the packaged app.
    try {
      const res = await fetch(`${API_BASE_URL}/api/health`);
      if (res.ok) {
        useTransferStore.getState().setServerDown(false);
        setRetrying(false);
        return;
      }
    } catch {
      // ignore
    }
    setTimeout(() => setRetrying(false), 2000);
  };

  return (
    <>
      {/* Non-blocking engine-startup pill (bottom-left liquid-glass floater,
          opposite the bottom-right notification toast). The app shell renders
          underneath with page-level skeletons; this pill is the only startup
          chrome. AnimatePresence gives it a graceful exit the moment health
          reports "ok". */}
      <AnimatePresence>
        {showPill && (
          <motion.div
            key="engine-starting-pill"
            initial={{ opacity: 0, y: 12 }}
            animate={{ opacity: 1, y: 0 }}
            exit={{ opacity: 0, y: 8 }}
            transition={{ duration: 0.2 }}
            role="status"
            aria-live="polite"
            className="fixed bottom-4 left-4 z-50 glass rounded-lg pl-3 pr-4 py-2.5 flex items-center gap-2.5 max-w-[320px]"
          >
            <Loader2 className="w-4 h-4 text-primary animate-spin shrink-0" />
            <div className="min-w-0">
              <div className="flex items-baseline gap-2">
                <p className="text-xs font-semibold text-foreground whitespace-nowrap">
                  {stageShort}
                </p>
                <span className="text-[11px] text-muted-foreground tabular-nums">
                  {elapsed}s
                </span>
              </div>
              {/* Background-task progress from the health endpoint (display-only). */}
              {bgTask && (
                <div className="mt-1.5">
                  <div className="w-44 h-1 rounded-full bg-muted overflow-hidden">
                    <div
                      className="h-full bg-primary rounded-full transition-all duration-300"
                      style={{
                        width: `${Math.min(100, Math.max(0, bgTask.progress_percent))}%`,
                      }}
                    />
                  </div>
                  <p className="text-[11px] text-muted-foreground truncate max-w-44 mt-1">
                    {bgTask.label}
                  </p>
                </div>
              )}
            </div>
          </motion.div>
        )}
      </AnimatePresence>
      {/* Genuine-failure screen — unchanged. Only serverDown takes over. */}
      {serverDown && (
        <motion.div
          initial={{ opacity: 0 }}
          animate={{ opacity: 1 }}
          className="fixed inset-0 z-100 bg-background flex items-center justify-center drag-region"
        >
          <div className="absolute top-3 right-3">
            <WindowControls />
          </div>
          <div className="text-center space-y-4 max-w-sm mx-auto px-6">
            <div className="w-16 h-16 rounded-full bg-red-100 dark:bg-red-900/30 flex items-center justify-center mx-auto">
              <ServerCrash className="w-8 h-8 text-red-500" />
            </div>
            <h1 className="text-xl font-bold text-foreground">
              Engine Unavailable
            </h1>
            <p className="text-sm text-muted-foreground">
              Transfera couldn&apos;t start its engine. Try clicking Retry, or
              close and reopen the app.
            </p>
            <button
              onClick={handleRetry}
              disabled={retrying}
              className="no-drag inline-flex items-center gap-2 px-5 py-2.5 bg-primary text-primary-foreground rounded-pill text-sm font-normal hover:bg-primary/90 active:scale-[0.95] transition-colors disabled:opacity-50"
            >
              <RefreshCw
                className={cn("w-4 h-4", retrying && "animate-spin")}
              />
              {retrying ? "Retrying..." : "Retry"}
            </button>
          </div>
        </motion.div>
      )}
    </>
  );
}

// ---------------------------------------------------------------------------
// Backend Recovery Watcher
// Monitors backend health. When the backend comes back after being down,
// invalidates all stale queries so pages auto-recover without a reload.
// ---------------------------------------------------------------------------
function BackendRecoveryWatcher() {
  const qc = useQueryClient();
  const { data: health, isError } = useHealth();
  const [wasDown, setWasDown] = useState(false);
  // Only escalate to "Engine Unavailable" if the backend was previously
  // confirmed healthy this session. Cold-start probe failures (while the
  // backend is still booting) should not trigger the error screen.
  const [wasEverUp, setWasEverUp] = useState(false);

  useEffect(() => {
    if (isError) {
      setWasDown(true);
      // Mid-run engine death (kill -9, crash, port stolen): the shell only
      // emits backend:down for startup failures, so flip into the Engine
      // Unavailable screen from here. useHealth retries 3x with backoff
      // before isError, so this is a genuine outage — but only if we've
      // confirmed the backend was healthy at least once this session.
      if (wasEverUp) {
        useTransferStore.getState().setServerDown(true);
      }
    } else if (health?.status === "ok") {
      // Backend healthy: always clear a stale down screen, whatever set it
      // (missed backend:ready race, or a backend:down that fired before a
      // slow cold boot finished). Guarded reads keep a healthy poll a
      // complete no-op — no render churn, no query invalidation.
      setWasEverUp(true);
      if (wasDown) {
        // Backend just came back — refetch everything
        qc.invalidateQueries();
        setWasDown(false);
      }
      if (useTransferStore.getState().ui.serverDown) {
        useTransferStore.getState().setServerDown(false);
      }
    }
  }, [isError, health, wasDown, wasEverUp, qc]);

  return null;
}

// ---------------------------------------------------------------------------
// App
// ---------------------------------------------------------------------------
export default function App() {
  // Throttle TanStack interval polling while the window is unfocused so
  // background health/session polls don't saturate the system (Alt+Tab guard).
  useBackgroundPollingThrottle();
  // Listen for backend:down from the Tauri shell — flip into the
  // Engine Unavailable screen (BackendRecoveryWatcher clears it on return).
  useEffect(() => {
    const unsub = onBackendDown(() => {
      useTransferStore.getState().setServerDown(true);
    });
    return unsub;
  }, []);

  return (
    <QueryClientProvider client={queryClient}>
      <div className="h-screen flex flex-col bg-background">
        <TitleBar />
        <div className="flex-1 flex min-h-0">
          <Sidebar />
          <PageRouter />
        </div>
      </div>
      <PageErrorBoundary pageName="DuplicateModal">
        <DuplicateModal />
      </PageErrorBoundary>
      <CloseGuardModal />
      <NotificationToast />
      <StatusStatsDock />
      <AppUpdateNotification />
      <UpdateSettingsModal />
      <BackendDownScreen />
      <BackendRecoveryWatcher />
      <DeviceWatcher />
      <UpdaterWatcher />
    </QueryClientProvider>
  );
}
