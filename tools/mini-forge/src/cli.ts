#!/usr/bin/env node
import process from "node:process";
import { ensureForgeExcluded, getCurrentBranch } from "./git.ts";
import { runForgeLoop } from "./loop.ts";
import { computeProgress, formatElapsed, renderProgressBar } from "./progress.ts";
import { loadConfig, loadState, saveConfig, saveState } from "./state.ts";
import {
  DEFAULT_CONCURRENCY,
  DEFAULT_MAX_RETRIES,
  DEFAULT_MODEL,
  DEFAULT_TIMEOUT_SEC,
  type ForgeConfig,
} from "./types.ts";

function printHelp(): void {
  console.log(`mini-forge — Autonomous dev-loop CLI (opencode + git)

Usage:
  mini-forge init --goal "<goal>" [--base <branch>] [--verify "<cmd>"] [--max-retries <n>] [--concurrency <n>] [--timeout <sec>] [--model <model>] [--pr] [--squash]
  mini-forge run [--concurrency <n>] [--timeout <sec>]
  mini-forge status
  mini-forge retry <ticket-id|blocked>
`);
}

function getFlagValue(args: readonly string[], flag: string): string | undefined {
  const idx = args.indexOf(flag);
  if (idx === -1 || idx + 1 >= args.length) return undefined;
  return args[idx + 1];
}

function hasFlag(args: readonly string[], flag: string): boolean {
  return args.includes(flag);
}

function cmdInit(repoRoot: string, args: readonly string[]): void {
  const goalFlag = getFlagValue(args, "--goal");
  const positionalGoal = args.filter((a) => !a.startsWith("-")).join(" ").trim();
  const goal = goalFlag ?? positionalGoal;

  if (!goal) {
    throw new Error('Missing goal. Usage: mini-forge init --goal "Your goal here"');
  }

  const baseBranch = getFlagValue(args, "--base") ?? getCurrentBranch(repoRoot);
  const verifyCommand = getFlagValue(args, "--verify") ?? "";
  const maxRetriesRaw = getFlagValue(args, "--max-retries");
  const maxRetries = maxRetriesRaw ? Number.parseInt(maxRetriesRaw, 10) : DEFAULT_MAX_RETRIES;
  const concurrencyRaw = getFlagValue(args, "--concurrency");
  const concurrency = concurrencyRaw ? Number.parseInt(concurrencyRaw, 10) : DEFAULT_CONCURRENCY;
  const timeoutRaw = getFlagValue(args, "--timeout");
  const timeoutSec = timeoutRaw ? Number.parseInt(timeoutRaw, 10) : DEFAULT_TIMEOUT_SEC;
  const model = getFlagValue(args, "--model") ?? DEFAULT_MODEL;
  const usePr = hasFlag(args, "--pr");
  const squashMerge = hasFlag(args, "--squash");

  if (!Number.isFinite(maxRetries) || maxRetries < 1) {
    throw new Error(`Invalid --max-retries value: ${maxRetriesRaw}`);
  }
  if (!Number.isFinite(concurrency) || concurrency < 1) {
    throw new Error(`Invalid --concurrency value: ${concurrencyRaw}`);
  }
  if (!Number.isFinite(timeoutSec) || timeoutSec < 10) {
    throw new Error(`Invalid --timeout value: ${timeoutRaw}`);
  }

  const config: ForgeConfig = {
    goal,
    baseBranch,
    verifyCommand,
    maxRetries,
    model,
    concurrency,
    timeoutSec,
    usePr,
    squashMerge,
  };

  saveConfig(repoRoot, config);
  const { added, excludePath } = ensureForgeExcluded(repoRoot);

  console.log(`Initialized .forge/config.json`);
  console.log(`  Goal:         ${config.goal}`);
  console.log(`  Base branch:  ${config.baseBranch}`);
  console.log(`  Model:        ${config.model}`);
  console.log(`  Concurrency:  ${config.concurrency}`);
  console.log(`  Timeout:      ${config.timeoutSec}s`);
  console.log(`  Max retries:  ${config.maxRetries}`);
  if (config.verifyCommand) {
    console.log(`  Verify cmd:   ${config.verifyCommand}`);
  }
  console.log(`  Git exclude:  ${excludePath} (${added ? "added .forge/" : "already excluded"})`);
}

function cmdStatus(repoRoot: string): void {
  const config = loadConfig(repoRoot);
  const state = loadState(repoRoot);

  console.log(`Goal:  ${config.goal}`);
  console.log(`Model: ${config.model}`);
  console.log(`Base:  ${config.baseBranch}`);

  if (!state) {
    console.log("State: Not started yet. Run `mini-forge run`.");
    return;
  }

  const stats = computeProgress(state.tickets);
  const elapsed = formatElapsed(Date.parse(state.updatedAt) - Date.parse(state.startedAt));
  console.log(`Progress: ${renderProgressBar(stats)} | Elapsed: ${elapsed}`);
  console.log(`Done: ${stats.done} | Blocked: ${stats.blocked} | In Progress: ${stats.inProgress} | Pending: ${stats.pending}`);
  console.log("");

  for (const ticket of state.tickets) {
    console.log(`- [${ticket.status}] ${ticket.id}: ${ticket.title} (retries: ${ticket.retries}/${config.maxRetries})`);
    if (ticket.notes.length > 0) {
      const lastNote = ticket.notes[ticket.notes.length - 1].split(/\r?\n/)[0];
      console.log(`    last note: ${lastNote}`);
    }
  }
}

async function main(): Promise<void> {
  const [, , command, ...rest] = process.argv;
  const repoRoot = process.cwd();

  if (!command || command === "--help" || command === "-h") {
    printHelp();
    return;
  }

  if (command === "init") {
    cmdInit(repoRoot, rest);
    return;
  }

  if (command === "run") {
    const concurrencyRaw = getFlagValue(rest, "--concurrency");
    const timeoutRaw = getFlagValue(rest, "--timeout");
    await runForgeLoop(repoRoot, {
      concurrency: concurrencyRaw ? Number.parseInt(concurrencyRaw, 10) : undefined,
      timeoutSec: timeoutRaw ? Number.parseInt(timeoutRaw, 10) : undefined,
    });
    return;
  }

  if (command === "status") {
    cmdStatus(repoRoot);
    return;
  }

  if (command === "retry") {
    const target = rest[0] ?? "blocked";
    const state = loadState(repoRoot);
    if (!state) {
      throw new Error("No .forge/state.json found.");
    }
    let resetCount = 0;
    for (const ticket of state.tickets) {
      if ((target === "blocked" && ticket.status === "blocked") || ticket.id === target) {
        ticket.status = "pending";
        ticket.retries = 0;
        resetCount += 1;
      }
    }
    saveState(repoRoot, state);
    console.log(`Reset ${resetCount} ticket(s) to pending (target: ${target}).`);
    return;
  }

  throw new Error(`Unknown command: ${command}`);
}

main().catch((err) => {
  console.error(`mini-forge error: ${err instanceof Error ? err.message : String(err)}`);
  process.exitCode = 1;
});
