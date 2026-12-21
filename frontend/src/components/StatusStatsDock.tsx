import { useEffect, useRef, useState } from "react";
import { AnimatePresence, motion } from "framer-motion";
import { Activity, Database, RefreshCw, Sparkles, X } from "lucide-react";
import { useHealth, useSessionList } from "@/lib/queries";
import { useTransferStore } from "@/store/transfer";
import { useUpdaterStore } from "@/store/updater";
import { APP_VERSION } from "@/version";
import { cn } from "@/lib/utils";
import type { SessionInfo } from "@/types/api";

function formatBytes(bytes: number): string {
  if (bytes === 0) return "0 B";
  const k = 1024;
  const sizes = ["B", "KB", "MB", "GB", "TB"];
  const i = Math.floor(Math.log(bytes) / Math.log(k));
  return `${parseFloat((bytes / Math.pow(k, i)).toFixed(1))} ${sizes[i]}`;
}

type DockPanel = "status" | "stats" | null;

export function StatusStatsDock() {
  const [openPanel, setOpenPanel] = useState<DockPanel>(null);
  const dockRef = useRef<HTMLDivElement>(null);

  const {
    data: health,
    isLoading: healthLoading,
    isError: healthError,
    refetch: refetchHealth,
  } = useHealth();
  const { data: sessionList } = useSessionList();

  const wsConnected = useTransferStore((s) => s.wsConnected);
  const sessionId = useTransferStore((s) => s.transfer.sessionId);

  const updaterStatus = useUpdaterStore((s) => s.status);
  const updateInfo = useUpdaterStore((s) => s.updateInfo);
  const downloadProgress = useUpdaterStore((s) => s.downloadProgress);
  const checkForUpdates = useUpdaterStore((s) => s.checkForUpdates);
  const installAndRestart = useUpdaterStore((s) => s.installAndRestart);
  const currentStoreVersion = useUpdaterStore((s) => s.currentVersion);
  const setCurrentVersion = useUpdaterStore((s) => s.setCurrentVersion);

  const [appVersion, setAppVersion] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    import("@tauri-apps/api/app")
      .then(({ getVersion }) => getVersion())
      .then((v) => {
        if (!cancelled) {
          setAppVersion(v);
          setCurrentVersion(v);
        }
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, [setCurrentVersion]);

  useEffect(() => {
    if (health?.version) {
      setCurrentVersion(health.version);
    }
  }, [health?.version, setCurrentVersion]);

  useEffect(() => {
    if (!openPanel) return;
    const onDown = (e: MouseEvent) => {
      if (dockRef.current && !dockRef.current.contains(e.target as Node)) {
        setOpenPanel(null);
      }
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setOpenPanel(null);
    };
    document.addEventListener("mousedown", onDown);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onDown);
      document.removeEventListener("keydown", onKey);
    };
  }, [openPanel]);

  const displayVersion =
    appVersion || health?.version || currentStoreVersion || APP_VERSION;
  const restOnline = !healthLoading && !healthError && health?.status === "ok";
  const restColor = healthLoading
    ? "bg-muted-foreground/40"
    : restOnline
      ? "bg-green-500"
      : "bg-red-500";
  const wsColor = wsConnected
    ? "bg-green-500"
    : sessionId !== null
      ? "bg-red-500"
      : "bg-muted-foreground/40";

  const sessions: SessionInfo[] = sessionList?.sessions ?? [];
  const totalSessions = sessions.length;
  const totalFiles = sessions.reduce((sum, s) => sum + s.completed_items, 0);
  const totalVolume = sessions.reduce(
    (sum, s) => sum + (s.total_bytes_volume ?? 0),
    0,
  );
  const activeCount = sessions.filter(
    (s) => s.status === "running" || s.status === "paused",
  ).length;

  return (
    <div ref={dockRef} className="fixed bottom-4 right-4 z-40 no-drag">
      <AnimatePresence>
        {openPanel === "status" && (
          <motion.div
            key="dock-status"
            initial={{ opacity: 0, y: 10, scale: 0.94 }}
            animate={{ opacity: 1, y: 0, scale: 1 }}
            exit={{ opacity: 0, y: 8, scale: 0.94 }}
            transition={{ type: "spring", stiffness: 450, damping: 30 }}
            className="absolute bottom-12 right-0 w-64 glass bg-card/95 border border-border rounded-xl p-3.5 shadow-lg space-y-2.5"
          >
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-2">
              <Activity className="w-3.5 h-3.5 text-primary" />
              <span className="text-xs font-semibold text-foreground">
                Backend Status
              </span>
            </div>
            <div className="flex items-center gap-1">
              <span className="text-[10px] text-muted-foreground bg-muted px-1.5 py-0.5 rounded-pill">
                v{displayVersion}
              </span>
              <button
                type="button"
                onClick={() => setOpenPanel(null)}
                className="p-0.5 rounded text-muted-foreground hover:text-foreground"
                aria-label="Close status"
              >
                <X className="w-3.5 h-3.5" />
              </button>
            </div>
          </div>

          <div className="flex items-center justify-between text-xs pt-0.5">
            <div className="flex items-center gap-3">
              <span className="flex items-center gap-1.5 text-muted-foreground">
                <span className={cn("w-2 h-2 rounded-full", restColor)} />
                REST
              </span>
              <span className="flex items-center gap-1.5 text-muted-foreground">
                <span className={cn("w-2 h-2 rounded-full", wsColor)} />
                WS
              </span>
            </div>
            <button
              type="button"
              onClick={() => {
                refetchHealth();
                checkForUpdates(true);
              }}
              disabled={updaterStatus === "checking"}
              className="p-1 rounded-md text-muted-foreground hover:text-foreground hover:bg-muted transition-colors disabled:opacity-50"
              title="Refresh health & check updates"
            >
              <RefreshCw
                className={cn(
                  "w-3.5 h-3.5",
                  updaterStatus === "checking" && "animate-spin",
                )}
              />
            </button>
          </div>

          {updaterStatus === "downloaded" && (
            <button
              type="button"
              onClick={() => installAndRestart()}
              className="w-full inline-flex items-center justify-center gap-1.5 px-2.5 py-1.5 rounded-pill bg-action text-white text-[11px] font-semibold hover:bg-action/90 active:scale-[0.95] transition-all"
            >
              <Sparkles className="w-3 h-3" />
              <span>Restart to Update</span>
            </button>
          )}
          {updaterStatus === "downloading" && (
            <p className="text-[11px] text-muted-foreground">
              Downloading update… {Math.round(downloadProgress ?? 0)}%
            </p>
          )}
          {updaterStatus === "available" && updateInfo && (
            <p className="text-[11px] text-primary">
              Update v{updateInfo.version} available
            </p>
          )}
          </motion.div>
        )}

        {openPanel === "stats" && (
          <motion.div
            key="dock-stats"
            initial={{ opacity: 0, y: 10, scale: 0.94 }}
            animate={{ opacity: 1, y: 0, scale: 1 }}
            exit={{ opacity: 0, y: 8, scale: 0.94 }}
            transition={{ type: "spring", stiffness: 450, damping: 30 }}
            className="absolute bottom-12 right-0 w-64 glass bg-card/95 border border-border rounded-xl p-3.5 shadow-lg space-y-2.5"
          >
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-2">
              <Database className="w-3.5 h-3.5 text-primary" />
              <span className="text-xs font-semibold text-foreground">
                Aggregate Stats
              </span>
            </div>
            <button
              type="button"
              onClick={() => setOpenPanel(null)}
              className="p-0.5 rounded text-muted-foreground hover:text-foreground"
              aria-label="Close stats"
            >
              <X className="w-3.5 h-3.5" />
            </button>
          </div>

          <div className="grid grid-cols-2 gap-x-4 gap-y-1.5 text-[11px]">
            <div className="text-muted-foreground">
              <span className="font-semibold text-foreground tabular-nums">
                {totalSessions}
              </span>{" "}
              sessions
            </div>
            <div className="text-muted-foreground">
              <span className="font-semibold text-foreground tabular-nums">
                {totalFiles.toLocaleString()}
              </span>{" "}
              files
            </div>
            <div className="text-muted-foreground">
              <span className="font-semibold text-foreground tabular-nums">
                {formatBytes(totalVolume)}
              </span>{" "}
              vol.
            </div>
            <div className="text-muted-foreground">
              {activeCount > 0 ? (
                <span className="text-primary font-semibold">
                  {activeCount} active
                </span>
              ) : (
                "No active"
              )}
            </div>
          </div>
          </motion.div>
        )}
      </AnimatePresence>

      <div className="glass bg-card/90 border border-border rounded-pill px-1.5 py-1 flex items-center gap-1 shadow-sm">
        <motion.button
          type="button"
          whileHover={{ scale: 1.06 }}
          whileTap={{ scale: 0.92 }}
          onClick={() =>
            setOpenPanel((p) => (p === "status" ? null : "status"))
          }
          className={cn(
            "relative p-2 rounded-pill transition-colors",
            openPanel === "status"
              ? "bg-primary/15 text-primary"
              : "text-muted-foreground hover:text-foreground hover:bg-muted/70",
          )}
          title="Backend Status"
          aria-label="Backend Status"
        >
          <Activity className="w-4 h-4" />
          <span
            className={cn(
              "absolute top-1.5 right-1.5 w-1.5 h-1.5 rounded-full",
              restColor,
              restOnline && "animate-pulse",
            )}
          />
        </motion.button>

        <motion.button
          type="button"
          whileHover={{ scale: 1.06 }}
          whileTap={{ scale: 0.92 }}
          onClick={() => setOpenPanel((p) => (p === "stats" ? null : "stats"))}
          className={cn(
            "relative p-2 rounded-pill transition-colors",
            openPanel === "stats"
              ? "bg-primary/15 text-primary"
              : "text-muted-foreground hover:text-foreground hover:bg-muted/70",
          )}
          title="Aggregate Stats"
          aria-label="Aggregate Stats"
        >
          <Database className="w-4 h-4" />
          {activeCount > 0 && (
            <span className="absolute top-1.5 right-1.5 w-1.5 h-1.5 rounded-full bg-primary animate-pulse" />
          )}
        </motion.button>
      </div>
    </div>
  );
}
