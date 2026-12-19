import { execFileSync, spawn, spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

function runGit(cwd: string, args: string[]): string {
  return execFileSync("git", args, {
    cwd,
    encoding: "utf8",
    stdio: ["ignore", "pipe", "pipe"],
  }).trim();
}

function tryRunGit(cwd: string, args: string[]): { ok: boolean; stdout: string; stderr: string } {
  const res = spawnSync("git", args, {
    cwd,
    encoding: "utf8",
    stdio: ["ignore", "pipe", "pipe"],
  });
  return {
    ok: res.status === 0,
    stdout: (res.stdout ?? "").trim(),
    stderr: (res.stderr ?? "").trim(),
  };
}

/**
 * Resolve the actual .git directory for a repo or worktree.
 */
export function resolveGitDir(repoRoot: string): string {
  const dotGitPath = path.join(repoRoot, ".git");
  if (!fs.existsSync(dotGitPath)) {
    throw new Error(`Not a git repository: ${repoRoot}`);
  }
  const stat = fs.statSync(dotGitPath);
  if (stat.isDirectory()) {
    return dotGitPath;
  }
  const content = fs.readFileSync(dotGitPath, "utf8");
  const match = content.match(/^gitdir:\s*(.+)$/im);
  if (!match) {
    throw new Error(`Invalid .git file at ${dotGitPath}`);
  }
  return path.resolve(repoRoot, match[1].trim());
}

/**
 * Add `.forge/` to `.git/info/exclude` idempotently without touching `.gitignore`.
 */
export function ensureForgeExcluded(repoRoot: string): { added: boolean; excludePath: string } {
  const gitDir = resolveGitDir(repoRoot);
  const infoDir = path.join(gitDir, "info");
  const excludePath = path.join(infoDir, "exclude");

  fs.mkdirSync(infoDir, { recursive: true });
  const existing = fs.existsSync(excludePath) ? fs.readFileSync(excludePath, "utf8") : "";
  const lines = existing.split(/\r?\n/).map((line) => line.trim());

  if (lines.includes(".forge/") || lines.includes(".forge")) {
    return { added: false, excludePath };
  }

  const prefix = existing.length > 0 && !existing.endsWith("\n") ? "\n" : "";
  fs.writeFileSync(excludePath, `${existing}${prefix}.forge/\n`, "utf8");
  return { added: true, excludePath };
}

export function getCurrentBranch(repoRoot: string): string {
  const res = tryRunGit(repoRoot, ["rev-parse", "--abbrev-ref", "HEAD"]);
  if (res.ok && res.stdout && res.stdout !== "HEAD") {
    return res.stdout;
  }
  return "main";
}

export function ensureWorktree(
  repoRoot: string,
  ticketId: string,
  baseBranch: string,
): { worktreePath: string; branch: string } {
  const branch = `forge/${ticketId}`;
  const worktreePath = path.join(repoRoot, ".forge", "worktrees", ticketId);
  fs.mkdirSync(path.dirname(worktreePath), { recursive: true });

  if (fs.existsSync(worktreePath)) {
    const check = tryRunGit(worktreePath, ["rev-parse", "--is-inside-work-tree"]);
    if (check.ok && check.stdout === "true") {
      return { worktreePath, branch };
    }
    cleanupWorktree(repoRoot, worktreePath);
  }

  const branchExists = tryRunGit(repoRoot, ["show-ref", "--verify", "--quiet", `refs/heads/${branch}`]).ok;
  if (branchExists) {
    runGit(repoRoot, ["worktree", "add", worktreePath, branch]);
  } else {
    runGit(repoRoot, ["worktree", "add", "-b", branch, worktreePath, baseBranch]);
  }

  return { worktreePath, branch };
}

export function getWorktreeDiff(worktreePath: string, baseBranch: string): string {
  const sections: string[] = [];

  const committed = tryRunGit(worktreePath, ["diff", `${baseBranch}...HEAD`]);
  if (committed.ok && committed.stdout) {
    sections.push(committed.stdout);
  }

  const working = tryRunGit(worktreePath, ["diff", "HEAD"]);
  if (working.ok && working.stdout) {
    sections.push(working.stdout);
  }

  const untracked = tryRunGit(worktreePath, ["ls-files", "--others", "--exclude-standard"]);
  if (untracked.ok && untracked.stdout) {
    sections.push(`Untracked files:\n${untracked.stdout}`);
  }

  return sections.join("\n\n").trim();
}

export function commitAll(worktreePath: string, message: string): boolean {
  runGit(worktreePath, ["add", "-A"]);
  const status = runGit(worktreePath, ["status", "--porcelain"]);
  if (!status) {
    return false;
  }
  runGit(worktreePath, ["commit", "-m", message]);
  return true;
}

export function cleanupWorktree(repoRoot: string, worktreePath: string): void {
  tryRunGit(repoRoot, ["worktree", "remove", "--force", worktreePath]);
  if (fs.existsSync(worktreePath)) {
    try {
      fs.rmSync(worktreePath, { recursive: true, force: true });
    } catch {
      // Non-fatal on Windows EPERM/EBUSY file locks
    }
  }
  tryRunGit(repoRoot, ["worktree", "prune"]);
}

export function mergeAndCleanup(
  repoRoot: string,
  worktreePath: string,
  branch: string,
  baseBranch: string,
  options?: { usePr?: boolean; squashMerge?: boolean; title?: string; body?: string },
): void {
  if (options?.usePr) {
    runGit(worktreePath, ["push", "-u", "origin", branch]);
    const prArgs = [
      "pr",
      "create",
      "--base",
      baseBranch,
      "--head",
      branch,
      "--title",
      options.title ?? branch,
      "--body",
      options.body ?? `Automated ticket ${branch}`,
    ];
    const prRes = spawnSync("gh", prArgs, {
      cwd: repoRoot,
      encoding: "utf8",
      stdio: ["ignore", "pipe", "pipe"],
    });
    if (prRes.status !== 0) {
      throw new Error(`gh pr create failed: ${(prRes.stderr ?? "").trim()}`);
    }
    if (options.squashMerge) {
      const mergeRes = spawnSync("gh", ["pr", "merge", branch, "--squash", "--delete-branch"], {
        cwd: repoRoot,
        encoding: "utf8",
        stdio: ["ignore", "pipe", "pipe"],
      });
      if (mergeRes.status !== 0) {
        throw new Error(`gh pr merge failed: ${(mergeRes.stderr ?? "").trim()}`);
      }
    }
    cleanupWorktree(repoRoot, worktreePath);
    return;
  }

  runGit(repoRoot, ["checkout", baseBranch]);
  try {
    if (options?.squashMerge) {
      runGit(repoRoot, ["merge", "--squash", branch]);
      runGit(repoRoot, ["commit", "-m", options.title ?? `forge: ${branch}`]);
    } else {
      runGit(repoRoot, ["merge", "--no-ff", branch, "-m", options?.title ?? `forge: merge ${branch}`]);
    }
  } catch (err) {
    tryRunGit(repoRoot, ["merge", "--abort"]);
    throw err;
  }

  cleanupWorktree(repoRoot, worktreePath);
  tryRunGit(repoRoot, ["branch", "-D", branch]);
}

/**
 * Quote unquoted Go `-run A|B` regex arguments so shells (especially cmd.exe on Windows)
 * do not interpret `|` as a command pipe.
 */
export function normalizeVerifyCommand(command: string): string {
  return command.replace(/(^|\s)(-run(?:=|\s+))([^\s"']+\|[^\s"']*)/g, '$1$2"$3"');
}

export function runVerifyGate(
  worktreePath: string,
  command: string,
  repoRoot?: string,
): Promise<{ ok: boolean; stdout: string; stderr: string; exitCode: number }> {
  let resolvedCommand = normalizeVerifyCommand(command);
  const env = { ...process.env };

  const nodeDir = path.dirname(process.execPath);
  const cargoBin = path.join(os.homedir(), ".cargo", "bin");
  const extraDirs = [nodeDir, ...(fs.existsSync(cargoBin) ? [cargoBin] : [])];
  env.PATH = `${extraDirs.join(path.delimiter)}${path.delimiter}${env.PATH ?? ""}`;

  if (repoRoot) {
    const rootVenvScripts = path.join(repoRoot, ".venv", "Scripts");
    const rootVenvBin = path.join(repoRoot, ".venv", "bin");
    const localVenv = path.join(worktreePath, ".venv");
    if (!fs.existsSync(localVenv)) {
      if (fs.existsSync(rootVenvScripts)) {
        const absPy = path.join(rootVenvScripts, "python.exe");
        resolvedCommand = resolvedCommand.replace(/(^|\s)\.venv[\\/]Scripts[\\/]python(?:\.exe)?(?=\s|$)/gi, `$1"${absPy}"`);
        env.PATH = `${rootVenvScripts}${path.delimiter}${env.PATH ?? ""}`;
      } else if (fs.existsSync(rootVenvBin)) {
        const absPy = path.join(rootVenvBin, "python");
        resolvedCommand = resolvedCommand.replace(/(^|\s)\.venv\/bin\/python(?=\s|$)/g, `$1"${absPy}"`);
        env.PATH = `${rootVenvBin}${path.delimiter}${env.PATH ?? ""}`;
      }
    }
  }

  return new Promise((resolve) => {
    const child = spawn(resolvedCommand, {
      cwd: worktreePath,
      shell: true,
      env,
      stdio: ["ignore", "pipe", "pipe"],
    });

    let stdout = "";
    let stderr = "";
    child.stdout?.setEncoding("utf8");
    child.stderr?.setEncoding("utf8");
    child.stdout?.on("data", (chunk: string) => {
      stdout += chunk;
    });
    child.stderr?.on("data", (chunk: string) => {
      stderr += chunk;
    });

    child.on("error", (err) => {
      resolve({
        ok: false,
        stdout: stdout.trim(),
        stderr: `${stderr}\n${err.message}`.trim(),
        exitCode: 1,
      });
    });

    child.on("close", (code) => {
      resolve({
        ok: code === 0,
        stdout: stdout.trim(),
        stderr: stderr.trim(),
        exitCode: code ?? 1,
      });
    });
  });
}
