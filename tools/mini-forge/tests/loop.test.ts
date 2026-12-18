import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterEach, describe, it } from "node:test";
import { ensureForgeExcluded } from "../src/git.ts";
import { runForgeLoop } from "../src/loop.ts";
import { loadState, saveConfig, saveState } from "../src/state.ts";
import { DEFAULT_MODEL, type ForgeState, type PlanOutput, type ReviewResult } from "../src/types.ts";

const tempDirs: string[] = [];

function git(cwd: string, args: string[]): string {
  return execFileSync("git", args, { cwd, encoding: "utf8", stdio: ["ignore", "pipe", "pipe"] }).trim();
}

function makeTempGitRepo(): string {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "mini-forge-loop-"));
  tempDirs.push(dir);

  git(dir, ["init", "-b", "main"]);
  git(dir, ["config", "user.name", "Forge Test"]);
  git(dir, ["config", "user.email", "forge@test.local"]);
  fs.writeFileSync(path.join(dir, "README.md"), "# Test Repo\n", "utf8");
  git(dir, ["add", "README.md"]);
  git(dir, ["commit", "-m", "init"]);
  ensureForgeExcluded(dir);
  return dir;
}

afterEach(() => {
  while (tempDirs.length > 0) {
    const dir = tempDirs.pop()!;
    try {
      fs.rmSync(dir, { recursive: true, force: true });
    } catch {
      // Non-fatal on Windows
    }
  }
});

describe("dev loop integration", () => {
  it("runs plan -> implement -> verify -> review -> merge using only the pinned 1214 model", async () => {
    const repo = makeTempGitRepo();
    const modelsUsed: string[] = [];

    saveConfig(repo, {
      goal: "Add hello.txt",
      baseBranch: "main",
      verifyCommand: 'node -e "const fs=require(\'fs\'); if(!fs.existsSync(\'hello.txt\')) process.exit(1)"',
      maxRetries: 3,
      model: DEFAULT_MODEL,
    });

    const state = await runForgeLoop(repo, {
      runOpenCodeJson: async <T>(opts: { model: string; prompt: string }) => {
        modelsUsed.push(opts.model);
        if (opts.prompt.includes("/to-spec")) {
          const plan: PlanOutput = {
            tickets: [
              {
                id: "t1-hello",
                title: "Create hello.txt",
                description: "Write hello.txt",
                acceptanceCriteria: ["hello.txt exists"],
                filesHint: ["hello.txt"],
                testsHint: ["Check hello.txt exists"],
              },
            ],
          };
          return plan as T;
        }
        const review: ReviewResult = { approved: true, summary: "LGTM", issues: [] };
        return review as T;
      },
      runOpenCode: async (opts) => {
        modelsUsed.push(opts.model);
        fs.writeFileSync(path.join(opts.cwd, "hello.txt"), "hello world\n", "utf8");
        return { exitCode: 0, stdout: "", stderr: "", text: "done" };
      },
    });

    assert.equal(state.tickets.length, 1);
    assert.equal(state.tickets[0].status, "done");
    assert.equal(fs.existsSync(path.join(repo, "hello.txt")), true);
    assert.ok(modelsUsed.length >= 3);
    assert.ok(modelsUsed.every((m) => m === "warp/deepseek-v4.1-flash-free#max"));

    const branches = git(repo, ["branch"]);
    assert.doesNotMatch(branches, /forge\/t1-hello/);
  });

  it("retries with stderr in ticket.notes when verify gate fails, then succeeds", async () => {
    const repo = makeTempGitRepo();
    let implAttempt = 0;

    saveConfig(repo, {
      goal: "Create verified file",
      baseBranch: "main",
      verifyCommand: 'node -e "const fs=require(\'fs\'); if(!fs.existsSync(\'ok.txt\')) { console.error(\'MISSING_OK_TXT\'); process.exit(1); }"',
      maxRetries: 3,
      model: DEFAULT_MODEL,
    });

    const state = await runForgeLoop(repo, {
      runOpenCodeJson: async <T>(opts: { prompt: string }) => {
        if (opts.prompt.includes("/to-spec")) {
          return {
            tickets: [
              {
                id: "t1-retry",
                title: "Create ok.txt",
                description: "Write ok.txt",
                acceptanceCriteria: ["ok.txt exists"],
                filesHint: ["ok.txt"],
              },
            ],
          } as T;
        }
        return { approved: true, summary: "ok", issues: [] } as T;
      },
      runOpenCode: async (opts) => {
        implAttempt += 1;
        if (implAttempt === 1) {
          assert.equal(opts.prompt.includes("PREVIOUS ATTEMPT NOTES"), false);
        } else {
          assert.match(opts.prompt, /PREVIOUS ATTEMPT NOTES[\s\S]*MISSING_OK_TXT/);
          fs.writeFileSync(path.join(opts.cwd, "ok.txt"), "ok\n", "utf8");
        }
        return { exitCode: 0, stdout: "", stderr: "", text: "done" };
      },
    });

    assert.equal(implAttempt, 2);
    assert.equal(state.tickets[0].status, "done");
    assert.equal(state.tickets[0].retries, 1);
    assert.match(state.tickets[0].notes[0], /MISSING_OK_TXT/);
  });

  it("marks ticket blocked and preserves forge/<id> WIP branch after maxRetries", async () => {
    const repo = makeTempGitRepo();

    saveConfig(repo, {
      goal: "Failing ticket",
      baseBranch: "main",
      verifyCommand: 'node -e "console.error(\'ALWAYS_FAIL\'); process.exit(1)"',
      maxRetries: 2,
      model: DEFAULT_MODEL,
    });

    const state = await runForgeLoop(repo, {
      runOpenCodeJson: async <T>() =>
        ({
          tickets: [
            {
              id: "t1-fail",
              title: "Always fails",
              description: "Fails gate",
              acceptanceCriteria: ["pass"],
              filesHint: [],
            },
          ],
        }) as T,
      runOpenCode: async () => ({ exitCode: 0, stdout: "", stderr: "", text: "tried" }),
    });

    assert.equal(state.tickets[0].status, "blocked");
    assert.equal(state.tickets[0].retries, 2);
    const branches = git(repo, ["branch"]);
    assert.match(branches, /forge\/t1-fail/);
  });

  it("resumes from .forge/state.json skipping completed plan and done tickets", async () => {
    const repo = makeTempGitRepo();
    let planCalled = false;
    const implementedIds: string[] = [];

    saveConfig(repo, {
      goal: "Resume test",
      baseBranch: "main",
      verifyCommand: 'node -e "process.exit(0)"',
      maxRetries: 3,
      model: DEFAULT_MODEL,
    });

    const initialState: ForgeState = {
      version: 1,
      goal: "Resume test",
      model: DEFAULT_MODEL,
      planCompleted: true,
      startedAt: new Date().toISOString(),
      updatedAt: new Date().toISOString(),
      tickets: [
        {
          id: "t1-done",
          title: "Already done",
          description: "Done",
          acceptanceCriteria: [],
          filesHint: [],
          testsHint: [],
          verifyCommand: 'node -e "process.exit(0)"',
          status: "done",
          retries: 0,
          notes: [],
        },
        {
          id: "t2-next",
          title: "Remaining ticket",
          description: "Do t2",
          acceptanceCriteria: ["t2.txt exists"],
          filesHint: ["t2.txt"],
          testsHint: [],
          verifyCommand: 'node -e "process.exit(0)"',
          status: "pending",
          retries: 0,
          notes: [],
        },
      ],
    };
    saveState(repo, initialState);

    await runForgeLoop(repo, {
      runOpenCodeJson: async <T>(opts: { prompt: string }) => {
        if (opts.prompt.includes("/to-spec")) {
          planCalled = true;
        }
        return { approved: true, summary: "ok", issues: [] } as T;
      },
      runOpenCode: async (opts) => {
        implementedIds.push(opts.prompt);
        fs.writeFileSync(path.join(opts.cwd, "t2.txt"), "done\n", "utf8");
        return { exitCode: 0, stdout: "", stderr: "", text: "ok" };
      },
    });

    assert.equal(planCalled, false);
    assert.equal(implementedIds.length, 1);
    assert.match(implementedIds[0], /t2-next/);
    const reloaded = loadState(repo)!;
    assert.equal(reloaded.tickets[1].status, "done");
  });

  it("runs disjoint tickets concurrently and serializes overlapping filesHint tickets", async () => {
    const repo = makeTempGitRepo();
    let activeDisjoint = 0;
    let maxDisjoint = 0;

    saveConfig(repo, {
      goal: "Concurrent disjoint",
      baseBranch: "main",
      verifyCommand: 'node -e "process.exit(0)"',
      maxRetries: 2,
      model: DEFAULT_MODEL,
      concurrency: 2,
    });

    await runForgeLoop(repo, {
      runOpenCodeJson: async <T>(opts: { prompt: string }) => {
        if (opts.prompt.includes("/to-spec")) {
          return {
            tickets: [
              { id: "t1-a", title: "A", description: "A", acceptanceCriteria: ["a"], filesHint: ["a.txt"] },
              { id: "t2-b", title: "B", description: "B", acceptanceCriteria: ["b"], filesHint: ["b.txt"] },
            ],
          } as T;
        }
        return { approved: true, summary: "ok", issues: [] } as T;
      },
      runOpenCode: async (opts) => {
        activeDisjoint += 1;
        maxDisjoint = Math.max(maxDisjoint, activeDisjoint);
        await new Promise((r) => setTimeout(r, 120));
        const target = opts.prompt.includes("t1-a") ? "a.txt" : "b.txt";
        fs.writeFileSync(path.join(opts.cwd, target), "ok\n", "utf8");
        activeDisjoint -= 1;
        return { exitCode: 0, stdout: "", stderr: "", text: "ok" };
      },
    });

    assert.equal(maxDisjoint, 2);
    assert.equal(fs.existsSync(path.join(repo, "a.txt")), true);
    assert.equal(fs.existsSync(path.join(repo, "b.txt")), true);

    const repo2 = makeTempGitRepo();
    let activeOverlap = 0;
    let maxOverlap = 0;

    saveConfig(repo2, {
      goal: "Serial overlap",
      baseBranch: "main",
      verifyCommand: 'node -e "process.exit(0)"',
      maxRetries: 2,
      model: DEFAULT_MODEL,
      concurrency: 2,
    });

    await runForgeLoop(repo2, {
      runOpenCodeJson: async <T>(opts: { prompt: string }) => {
        if (opts.prompt.includes("/to-spec")) {
          return {
            tickets: [
              { id: "t1-s", title: "S1", description: "S1", acceptanceCriteria: ["s1"], filesHint: ["shared.txt"] },
              { id: "t2-s", title: "S2", description: "S2", acceptanceCriteria: ["s2"], filesHint: ["shared.txt"] },
            ],
          } as T;
        }
        return { approved: true, summary: "ok", issues: [] } as T;
      },
      runOpenCode: async (opts) => {
        activeOverlap += 1;
        maxOverlap = Math.max(maxOverlap, activeOverlap);
        await new Promise((r) => setTimeout(r, 60));
        fs.appendFileSync(path.join(opts.cwd, "shared.txt"), "line\n", "utf8");
        activeOverlap -= 1;
        return { exitCode: 0, stdout: "", stderr: "", text: "ok" };
      },
    });

    assert.equal(maxOverlap, 1);
  });

  it("isolates implementer timeout errors per ticket instead of aborting the whole run", async () => {
    const repo = makeTempGitRepo();

    saveConfig(repo, {
      goal: "Timeout isolation",
      baseBranch: "main",
      verifyCommand: 'node -e "process.exit(0)"',
      maxRetries: 2,
      model: DEFAULT_MODEL,
      concurrency: 2,
    });

    const state = await runForgeLoop(repo, {
      runOpenCodeJson: async <T>(opts: { prompt: string }) => {
        if (opts.prompt.includes("/to-spec")) {
          return {
            tickets: [
              { id: "t1-timeout", title: "Times out", description: "Timeout", acceptanceCriteria: ["a"], filesHint: ["a.txt"] },
              { id: "t2-ok", title: "Succeeds", description: "Ok", acceptanceCriteria: ["b"], filesHint: ["b.txt"] },
            ],
          } as T;
        }
        return { approved: true, summary: "ok", issues: [] } as T;
      },
      runOpenCode: async (opts) => {
        if (opts.prompt.includes("t1-timeout")) {
          throw new Error("opencode timed out after 600s");
        }
        fs.writeFileSync(path.join(opts.cwd, "b.txt"), "ok\n", "utf8");
        return { exitCode: 0, stdout: "", stderr: "", text: "ok" };
      },
    });

    assert.equal(state.tickets[0].status, "blocked");
    assert.equal(state.tickets[0].retries, 2);
    assert.match(state.tickets[0].notes[0], /timed out/i);
    assert.equal(state.tickets[1].status, "done");
    assert.equal(fs.existsSync(path.join(repo, "b.txt")), true);
  });

  it("respects dependsOn ordering even when filesHint are disjoint", async () => {
    const repo = makeTempGitRepo();
    const order: string[] = [];

    saveConfig(repo, {
      goal: "Dependency order",
      baseBranch: "main",
      verifyCommand: 'node -e "process.exit(0)"',
      maxRetries: 2,
      model: DEFAULT_MODEL,
      concurrency: 2,
    });

    const state = await runForgeLoop(repo, {
      runOpenCodeJson: async <T>(opts: { prompt: string }) => {
        if (opts.prompt.includes("/to-spec")) {
          return {
            tickets: [
              { id: "t1-base", title: "Base", description: "Base", acceptanceCriteria: ["a"], filesHint: ["a.txt"] },
              {
                id: "t2-child",
                title: "Child",
                description: "Child",
                acceptanceCriteria: ["b"],
                filesHint: ["b.txt"],
                dependsOn: ["t1-base"],
              },
            ],
          } as T;
        }
        return { approved: true, summary: "ok", issues: [] } as T;
      },
      runOpenCode: async (opts) => {
        const id = opts.prompt.includes("t1-base") ? "t1-base" : "t2-child";
        order.push(id);
        fs.writeFileSync(path.join(opts.cwd, id === "t1-base" ? "a.txt" : "b.txt"), "ok\n", "utf8");
        return { exitCode: 0, stdout: "", stderr: "", text: "ok" };
      },
    });

    assert.deepEqual(order, ["t1-base", "t2-child"]);
    assert.equal(state.tickets[0].status, "done");
    assert.equal(state.tickets[1].status, "done");
  });
});
