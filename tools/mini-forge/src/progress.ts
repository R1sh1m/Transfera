import type { ProgressStats, Ticket } from "./types.ts";

export function computeProgress(tickets: readonly Ticket[]): ProgressStats {
  let done = 0;
  let blocked = 0;
  let inProgress = 0;
  let pending = 0;

  for (const ticket of tickets) {
    if (ticket.status === "done") done += 1;
    else if (ticket.status === "blocked") blocked += 1;
    else if (ticket.status === "in_progress") inProgress += 1;
    else pending += 1;
  }

  const total = tickets.length;
  const completedOrBlocked = done + blocked;
  const percent = total === 0 ? 0 : Math.round((completedOrBlocked / total) * 100);

  return {
    total,
    done,
    blocked,
    inProgress,
    pending,
    completedOrBlocked,
    percent,
  };
}

export function formatElapsed(ms: number): string {
  const totalSeconds = Math.max(0, Math.floor(ms / 1000));
  const hours = Math.floor(totalSeconds / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const seconds = totalSeconds % 60;

  const mm = String(minutes).padStart(2, "0");
  const ss = String(seconds).padStart(2, "0");
  if (hours > 0) {
    return `${hours}:${mm}:${ss}`;
  }
  return `${mm}:${ss}`;
}

export function renderProgressBar(stats: ProgressStats, width = 20): string {
  const safeWidth = Math.max(4, width);
  const ratio = stats.total === 0 ? 0 : stats.completedOrBlocked / stats.total;
  const filled = Math.min(safeWidth, Math.max(0, Math.round(ratio * safeWidth)));
  const empty = safeWidth - filled;
  const bar = `${"#".repeat(filled)}${"-".repeat(empty)}`;
  return `[${bar}] ${stats.completedOrBlocked}/${stats.total} (${stats.percent}%)`;
}

export class ProgressDisplay {
  private readonly startedAt: number;
  private timer: NodeJS.Timeout | null = null;
  private currentStats: ProgressStats = computeProgress([]);
  private currentLabel = "Starting...";
  private lastPrintedWidth = 0;

  constructor(startedAt = Date.now()) {
    this.startedAt = startedAt;
  }

  start(stats: ProgressStats, label: string): void {
    this.currentStats = stats;
    this.currentLabel = label;
    this.render();

    if (process.stdout.isTTY && !this.timer) {
      this.timer = setInterval(() => {
        this.render();
      }, 1000);
      this.timer.unref();
    }
  }

  update(stats: ProgressStats, label: string): void {
    this.currentStats = stats;
    this.currentLabel = label;
    if (process.stdout.isTTY) {
      this.render();
    } else {
      this.logLine(label);
    }
  }

  log(message: string): void {
    if (process.stdout.isTTY && this.lastPrintedWidth > 0) {
      process.stdout.write(`\r${" ".repeat(this.lastPrintedWidth)}\r`);
      this.lastPrintedWidth = 0;
    }
    process.stdout.write(`${message}\n`);
    if (process.stdout.isTTY) {
      this.render();
    }
  }

  stop(finalMessage?: string): void {
    if (this.timer) {
      clearInterval(this.timer);
      this.timer = null;
    }
    if (process.stdout.isTTY && this.lastPrintedWidth > 0) {
      process.stdout.write(`\r${" ".repeat(this.lastPrintedWidth)}\r`);
      this.lastPrintedWidth = 0;
    }
    if (finalMessage) {
      process.stdout.write(`${finalMessage}\n`);
    }
  }

  private render(): void {
    const raw = `${renderProgressBar(this.currentStats)} | ${formatElapsed(Date.now() - this.startedAt)} | ${this.currentLabel}`;
    if (process.stdout.isTTY) {
      const maxCols = Math.max(40, (process.stdout.columns || 100) - 1);
      const line = raw.length > maxCols ? `${raw.slice(0, maxCols - 3)}...` : raw;
      const padded = line.length < this.lastPrintedWidth ? `${line}${" ".repeat(this.lastPrintedWidth - line.length)}` : line;
      this.lastPrintedWidth = line.length;
      process.stdout.write(`\r${padded}`);
    } else {
      process.stdout.write(`${raw}\n`);
    }
  }

  private logLine(label: string): void {
    const line = `${renderProgressBar(this.currentStats)} | ${formatElapsed(Date.now() - this.startedAt)} | ${label}`;
    process.stdout.write(`${line}\n`);
  }
}
