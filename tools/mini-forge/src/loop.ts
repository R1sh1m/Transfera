import { execFileSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import {
  commitAll,
  ensureForgeExcluded,
  ensureWorktree,
  getWorktreeDiff,
  mergeAndCleanup,
  runVerifyGate,
} from "./git.ts";
import { runOpenCode, runOpenCodeJson } from "./opencode.ts";
import { computeProgress, ProgressDisplay } from "./progress.ts";
import { buildImplementPrompt, buildPlanPrompt, buildReviewPrompt, preloadFilesHead } from "./prompts.ts";
import { loadConfig, loadState, saveState } from "./state.ts";
import {
  DEFAULT_CONCURRENCY,
  DEFAULT_MODEL,
  DEFAULT_TIMEOUT_SEC,
  type ForgeConfig,
  type ForgeState,
  type PlanOutput,
  type ReviewResult,
  type Ticket,
} from "./types.ts";

const PLAN_SCHEMA_HINT = `{
  "tickets": [
    {
      "id": "t1-slug",
      "title": "Short title",
      "description": "What to do",
      "acceptanceCriteria": ["Criterion 1"],
      "filesHint": ["file1.ts"],
      "testsHint": ["Test 1"],
      "verifyCommand": "npm test"
    }
  ]
}`;

const REVIEW_SCHEMA_HINT = `{
  "approved": true,
  "summary": "Brief summary",
  "issues": []
}`;

class AsyncMutex {
  private chain: Promise<void> = Promise.resolve();

  async runExclusive<T>(fn: () => Promise<T> | T): Promise<T> {
    let release!: () => void;
    const next = new Promise<void>((resolve) => {
      release = resolve;
    });
    const prev = this.chain;
    this.chain = prev.then(() => next);
    await prev;
    try {
      return await fn();
    } finally {
      release();
    }
  }
}

function isPlanOutput(value: unknown): value is PlanOutput {
  if (!value || typeof value !== "object") return false;
  const obj = value as Record<string, unknown>;
  if (!Array.isArray(obj.tickets) || obj.tickets.length === 0) return false;
  return obj.tickets.every(
    (t) =>
      t &&
      typeof t === "object" &&
      typeof (t as Record<string, unknown>).id === "string" &&
      typeof (t as Record<string, unknown>).title === "string",
  );
}

function isReviewResult(value: unknown): value is ReviewResult {
  if (!value || typeof value !== "object") return false;
  const obj = value as Record<string, unknown>;
  return typeof obj.approved === "boolean" && typeof obj.summary === "string" && Array.isArray(obj.issues);
}

function readPackageScripts(pkgPath: string): string | null {
  if (!fs.existsSync(pkgPath)) return null;
  try {
    const pkg = JSON.parse(fs.readFileSync(pkgPath, "utf8")) as { scripts?: Record<string, string> };
    if (pkg.scripts) {
      return JSON.stringify(pkg.scripts);
    }
  } catch {
    // Ignore invalid package.json
  }
  return null;
}

function gatherRepoSummary(repoRoot: string): string {
  const entries = fs
    .readdirSync(repoRoot, { withFileTypes: true })
    .map((d) => (d.isDirectory() ? `${d.name}/` : d.name));
  const lines = [`Top-level entries: ${entries.slice(0, 40).join(", ")}`];

  for (const rel of ["package.json", "frontend/package.json", "tools/mini-forge/package.json"]) {
    const scripts = readPackageScripts(path.join(repoRoot, rel));
    if (scripts) {
      lines.push(`${rel} scripts: ${scripts}`);
    }
  }

  const pyprojPath = path.join(repoRoot, "pyproject.toml");
  if (fs.existsSync(pyprojPath)) {
    lines.push("pyproject.toml: present (pytest / ruff)");
  }

  try {
    const status = execFileSync("git", ["status", "--short"], {
      cwd: repoRoot,
      encoding: "utf8",
      stdio: ["ignore", "pipe", "pipe"],
    }).trim();
    if (status) {
      lines.push(`git status --short:\n${status.split(/\r?\n/).slice(0, 25).join("\n")}`);
    }
  } catch {
    // Ignore git status failures
  }

  return lines.join("\n");
}

function normalizeTicket(raw: PlanOutput["tickets"][number], fallbackVerify: string): Ticket {
  const safeId =
    raw.id
      .toLowerCase()
      .replace(/[^a-z0-9-_]+/g, "-")
      .replace(/^-+|-+$/g, "") || "ticket";

  return {
    id: safeId,
    title: raw.title,
    description: raw.description ?? raw.title,
    acceptanceCriteria: Array.isArray(raw.acceptanceCriteria) ? raw.acceptanceCriteria : [raw.title],
    filesHint: Array.isArray(raw.filesHint) ? raw.filesHint.slice(0, 3) : [],
    testsHint: Array.isArray(raw.testsHint) ? raw.testsHint.slice(0, 2) : [],
    dependsOn: Array.isArray(raw.dependsOn) ? raw.dependsOn.filter((d): d is string => typeof d === "string") : [],
    verifyCommand: raw.verifyCommand?.trim() || fallbackVerify,
    status: "pending",
    retries: 0,
    notes: [],
  };
}

function normalizeHintPath(p: string): string {
  const normalized = p.replace(/\\/g, "/").replace(/^\.\//, "");
  return process.platform === "win32" ? normalized.toLowerCase() : normalized;
}

export function ticketsConflict(a: Ticket, b: Ticket): boolean {
  if (a.filesHint.length === 0 || b.filesHint.length === 0) {
    return true;
  }
  const setA = new Set(a.filesHint.map(normalizeHintPath));
  return b.filesHint.some((file) => setA.has(normalizeHintPath(file)));
}

export interface LoopDeps {
  runOpenCode?: typeof runOpenCode;
  runOpenCodeJson?: typeof runOpenCodeJson;
  concurrency?: number;
  timeoutSec?: number;
}

export async function runForgeLoop(repoRoot: string, deps: LoopDeps = {}): Promise<ForgeState> {
  const execOpenCode = deps.runOpenCode ?? runOpenCode;
  const execOpenCodeJson = deps.runOpenCodeJson ?? runOpenCodeJson;
  const config: ForgeConfig = loadConfig(repoRoot);
  const model = config.model || DEFAULT_MODEL;
  const concurrency = Math.max(1, deps.concurrency ?? config.concurrency ?? DEFAULT_CONCURRENCY);
  const timeoutMs = Math.max(10, deps.timeoutSec ?? config.timeoutSec ?? DEFAULT_TIMEOUT_SEC) * 1000;
  ensureForgeExcluded(repoRoot);

  let state = loadState(repoRoot);
  if (!state) {
    state = {
      version: 1,
      goal: config.goal,
      model,
      planCompleted: false,
      startedAt: new Date().toISOString(),
      updatedAt: new Date().toISOString(),
      tickets: [],
    };
    saveState(repoRoot, state);
  }

  const stateMutex = new AsyncMutex();
  const mergeMutex = new AsyncMutex();
  const activeLabels = new Map<string, string>();
  const display = new ProgressDisplay(Date.parse(state.startedAt) || Date.now());

  const updateActiveDisplay = (): void => {
    const label =
      activeLabels.size === 0
        ? "Idle"
        : Array.from(activeLabels.entries())
            .map(([id, phase]) => `${id}(${phase})`)
            .join(", ");
    display.update(computeProgress(state!.tickets), label);
  };

  display.start(computeProgress(state.tickets), "Initializing forge loop...");

  try {
    if (!state.planCompleted) {
      let planActivity = `Planning with ${model}...`;
      display.update(computeProgress(state.tickets), planActivity);

      const plan = await execOpenCodeJson<PlanOutput>(
        {
          cwd: repoRoot,
          model,
          timeoutMs,
          onStatus: (activity) => {
            planActivity = `Planning (${activity})`;
            display.update(computeProgress(state!.tickets), planActivity);
          },
          prompt: buildPlanPrompt(config.goal, config.verifyCommand, gatherRepoSummary(repoRoot)),
        },
        PLAN_SCHEMA_HINT,
        isPlanOutput,
      );

      state.tickets = plan.tickets.map((t) => normalizeTicket(t, config.verifyCommand));
      state.planCompleted = true;
      state.model = model;
      saveState(repoRoot, state);
      display.log(`Planned ${state.tickets.length} ticket(s) using ${model} (concurrency: ${concurrency}).`);
    }

    const markBlocked = async (ticket: Ticket, reason: string): Promise<void> => {
      await stateMutex.runExclusive(() => {
        ticket.notes.push(reason);
        ticket.status = "blocked";
        saveState(repoRoot, state!);
      });
      display.log(`[BLOCKED] ${ticket.id}: ${reason} (WIP branch preserved: ${ticket.branch ?? `forge/${ticket.id}`})`);
    };

    const processTicket = async (ticket: Ticket): Promise<void> => {
      const { worktreePath, branch } = ensureWorktree(repoRoot, ticket.id, config.baseBranch);
      await stateMutex.runExclusive(() => {
        ticket.status = "in_progress";
        ticket.branch = branch;
        saveState(repoRoot, state!);
      });

      try {
        while (ticket.status === "in_progress") {
          const attempt = ticket.retries + 1;
          activeLabels.set(ticket.id, `impl ${attempt}/${config.maxRetries}`);
          updateActiveDisplay();

          const preloaded = preloadFilesHead(worktreePath, ticket.filesHint);
          let implResult: Awaited<ReturnType<typeof execOpenCode>>;
          try {
            implResult = await execOpenCode({
              cwd: worktreePath,
              model,
              timeoutMs,
              onStatus: (activity) => {
                activeLabels.set(ticket.id, `impl:${activity}`);
                updateActiveDisplay();
              },
              prompt: buildImplementPrompt(ticket, preloaded),
            });
          } catch (err) {
            const errMsg = `Implementer error: ${err instanceof Error ? err.message : String(err)}`.slice(0, 1000);
            ticket.retries += 1;
            if (ticket.retries >= config.maxRetries) {
              await markBlocked(ticket, errMsg);
              break;
            }
            await stateMutex.runExclusive(() => {
              ticket.notes.push(errMsg);
              saveState(repoRoot, state!);
            });
            display.log(`[RETRY] ${ticket.id} ${errMsg} (${ticket.retries}/${config.maxRetries}).`);
            continue;
          }

          if (implResult.exitCode !== 0) {
            const errMsg = `Implementer exited ${implResult.exitCode}: ${implResult.stderr || implResult.text}`.slice(0, 1000);
            ticket.retries += 1;
            if (ticket.retries >= config.maxRetries) {
              await markBlocked(ticket, errMsg);
              break;
            }
            await stateMutex.runExclusive(() => {
              ticket.notes.push(errMsg);
              saveState(repoRoot, state!);
            });
            continue;
          }

          const verifyCmd = ticket.verifyCommand || config.verifyCommand;
          if (verifyCmd) {
            activeLabels.set(ticket.id, "verify");
            updateActiveDisplay();
            const gate = await runVerifyGate(worktreePath, verifyCmd, repoRoot);
            if (!gate.ok) {
              const failureOutput = (gate.stderr || gate.stdout || `Exit code ${gate.exitCode}`).slice(-1500);
              const note = `Verify gate failed (${verifyCmd}):\n${failureOutput}`;
              ticket.retries += 1;
              if (ticket.retries >= config.maxRetries) {
                await markBlocked(ticket, note);
                break;
              }
              await stateMutex.runExclusive(() => {
                ticket.notes.push(note);
                saveState(repoRoot, state!);
              });
              display.log(`[RETRY] ${ticket.id} verify gate failed (${ticket.retries}/${config.maxRetries}).`);
              continue;
            }
          }

          activeLabels.set(ticket.id, "review");
          updateActiveDisplay();
          const diff = getWorktreeDiff(worktreePath, config.baseBranch);
          let review: ReviewResult;
          try {
            review = await execOpenCodeJson<ReviewResult>(
              {
                cwd: worktreePath,
                model,
                timeoutMs,
                onStatus: (activity) => {
                  activeLabels.set(ticket.id, `review:${activity}`);
                  updateActiveDisplay();
                },
                prompt: buildReviewPrompt(ticket, diff),
              },
              REVIEW_SCHEMA_HINT,
              isReviewResult,
            );
          } catch (err) {
            const errMsg = `Reviewer error: ${err instanceof Error ? err.message : String(err)}`.slice(0, 1000);
            ticket.retries += 1;
            if (ticket.retries >= config.maxRetries) {
              await markBlocked(ticket, errMsg);
              break;
            }
            await stateMutex.runExclusive(() => {
              ticket.notes.push(errMsg);
              saveState(repoRoot, state!);
            });
            display.log(`[RETRY] ${ticket.id} ${errMsg} (${ticket.retries}/${config.maxRetries}).`);
            continue;
          }

          if (!review.approved) {
            const issuesText = review.issues.length > 0 ? review.issues.join("; ") : review.summary;
            const note = `Review rejected: ${issuesText}`.slice(0, 1500);
            ticket.retries += 1;
            if (ticket.retries >= config.maxRetries) {
              await markBlocked(ticket, note);
              break;
            }
            await stateMutex.runExclusive(() => {
              ticket.notes.push(note);
              saveState(repoRoot, state!);
            });
            display.log(`[RETRY] ${ticket.id} review rejected (${ticket.retries}/${config.maxRetries}).`);
            continue;
          }

          activeLabels.set(ticket.id, "merging");
          updateActiveDisplay();
          try {
            await mergeMutex.runExclusive(() => {
              commitAll(worktreePath, `forge(${ticket.id}): ${ticket.title}`);
              mergeAndCleanup(repoRoot, worktreePath, branch, config.baseBranch, {
                usePr: config.usePr,
                squashMerge: config.squashMerge,
                title: `forge(${ticket.id}): ${ticket.title}`,
                body: review.summary,
              });
            });
          } catch (err) {
            const errMsg = `Merge failed: ${err instanceof Error ? err.message : String(err)}`.slice(0, 1000);
            ticket.retries += 1;
            if (ticket.retries >= config.maxRetries) {
              await markBlocked(ticket, errMsg);
              break;
            }
            await stateMutex.runExclusive(() => {
              ticket.notes.push(errMsg);
              saveState(repoRoot, state!);
            });
            display.log(`[RETRY] ${ticket.id} ${errMsg} (${ticket.retries}/${config.maxRetries}).`);
            continue;
          }

          await stateMutex.runExclusive(() => {
            ticket.status = "done";
            saveState(repoRoot, state!);
          });
          display.log(`[DONE] ${ticket.id}: ${ticket.title}`);
        }
      } finally {
        activeLabels.delete(ticket.id);
        updateActiveDisplay();
      }
    };

    const inFlight = new Map<string, { ticket: Ticket; promise: Promise<void> }>();
    const claimed = new Set<string>();

    while (true) {
      const candidates = state.tickets.filter(
        (t) => (t.status === "pending" || t.status === "in_progress") && !claimed.has(t.id),
      );

      for (const candidate of candidates) {
        if (inFlight.size >= concurrency) break;
        const depsReady = (candidate.dependsOn ?? []).every((depId) => {
          const dep = state!.tickets.find((t) => t.id === depId);
          return !dep || dep.status === "done";
        });
        if (!depsReady) continue;
        const conflicts = Array.from(inFlight.values()).some((active) => ticketsConflict(candidate, active.ticket));
        if (conflicts) continue;

        claimed.add(candidate.id);
        const promise = processTicket(candidate).finally(() => {
          inFlight.delete(candidate.id);
        });
        inFlight.set(candidate.id, { ticket: candidate, promise });
      }

      if (inFlight.size === 0) {
        break;
      }

      await Promise.race(Array.from(inFlight.values(), (entry) => entry.promise));
    }

    const finalStats = computeProgress(state.tickets);
    display.stop(
      `Forge finished: ${finalStats.done} done, ${finalStats.blocked} blocked, ${finalStats.pending} pending (model: ${model}).`,
    );
    return state;
  } catch (err) {
    display.stop();
    throw err;
  }
}
