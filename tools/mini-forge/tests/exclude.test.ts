import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterEach, describe, it } from "node:test";
import { ensureForgeExcluded, normalizeVerifyCommand } from "../src/git.ts";

const tempDirs: string[] = [];

function makeTempDir(): string {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "mini-forge-test-"));
  tempDirs.push(dir);
  return dir;
}

afterEach(() => {
  while (tempDirs.length > 0) {
    const dir = tempDirs.pop()!;
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

describe(".git/info/exclude hygiene", () => {
  it("adds .forge/ to .git/info/exclude idempotently without touching .gitignore", () => {
    const repo = makeTempDir();
    fs.mkdirSync(path.join(repo, ".git", "info"), { recursive: true });
    fs.writeFileSync(path.join(repo, ".gitignore"), "node_modules/\n", "utf8");
    fs.writeFileSync(path.join(repo, ".git", "info", "exclude"), "# git exclude\n", "utf8");

    const first = ensureForgeExcluded(repo);
    assert.equal(first.added, true);

    const second = ensureForgeExcluded(repo);
    assert.equal(second.added, false);

    const excludeContent = fs.readFileSync(path.join(repo, ".git", "info", "exclude"), "utf8");
    const matches = excludeContent.match(/^\.forge\/$/gm) ?? [];
    assert.equal(matches.length, 1);

    const gitignoreContent = fs.readFileSync(path.join(repo, ".gitignore"), "utf8");
    assert.equal(gitignoreContent, "node_modules/\n");
  });

  it("resolves .git file pointers used by git worktrees", () => {
    const root = makeTempDir();
    const actualGitDir = path.join(root, "actual-git");
    const worktree = path.join(root, "wt");
    fs.mkdirSync(actualGitDir, { recursive: true });
    fs.mkdirSync(worktree, { recursive: true });
    fs.writeFileSync(path.join(worktree, ".git"), `gitdir: ${actualGitDir}\n`, "utf8");

    const res = ensureForgeExcluded(worktree);
    assert.equal(res.added, true);
    assert.equal(res.excludePath, path.join(actualGitDir, "info", "exclude"));
    assert.match(fs.readFileSync(res.excludePath, "utf8"), /\.forge\//);
  });

  it("quotes unquoted Go -run A|B regexes", () => {
    assert.equal(normalizeVerifyCommand("go test ./... -run TestFoo|TestBar"), 'go test ./... -run "TestFoo|TestBar"');
    assert.equal(normalizeVerifyCommand('go test ./... -run "TestFoo|TestBar"'), 'go test ./... -run "TestFoo|TestBar"');
  });
});
