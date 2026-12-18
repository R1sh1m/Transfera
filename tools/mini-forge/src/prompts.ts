import fs from "node:fs";
import path from "node:path";
import type { Ticket } from "./types.ts";

export interface PreloadedFile {
  path: string;
  head: string;
}

export function preloadFilesHead(worktreePath: string, filesHint: readonly string[], maxLines = 60): PreloadedFile[] {
  const loaded: PreloadedFile[] = [];
  for (const relPath of filesHint) {
    const absPath = path.resolve(worktreePath, relPath);
    if (!fs.existsSync(absPath)) continue;
    try {
      const stat = fs.statSync(absPath);
      if (!stat.isFile()) continue;
      const content = fs.readFileSync(absPath, "utf8");
      const lines = content.split(/\r?\n/).slice(0, maxLines).join("\n");
      loaded.push({ path: relPath, head: lines });
    } catch {
      // Ignore unreadable files
    }
  }
  return loaded;
}

export function buildPlanPrompt(goal: string, defaultVerifyCommand: string, repoSummary: string): string {
  return [
    "You are planning an autonomous development loop using /to-spec and /to-tickets principles.",
    "",
    `GOAL: ${goal}`,
    `DEFAULT_VERIFY_COMMAND: ${defaultVerifyCommand || "(none provided — detect from repo)"}`,
    "",
    "REPO CONTEXT:",
    repoSummary,
    "",
    "RULES:",
    "1. Use the REPO CONTEXT below to see which test runners and scripts actually exist. Do NOT run full test suites or modify files during planning.",
    "2. Keep planning fast: only do minimal targeted reads if needed, then output the ticket plan immediately.",
    "3. Break the goal into small, atomic, dependency-ordered tickets.",
    "4. Each ticket MUST touch <= 3 files in filesHint and require <= 2 TDD tests in testsHint.",
    "5. Each ticket MUST have 1 fast verifyCommand using ONLY test runners that actually exist in this repo.",
    "6. Output ONLY valid JSON matching this exact schema (no prose, no markdown outside JSON):",
    "",
    `{
  "tickets": [
    {
      "id": "t1-short-slug",
      "title": "Short imperative title",
      "description": "What to build and why",
      "acceptanceCriteria": ["Concrete verifiable criterion 1"],
      "filesHint": ["path/to/file1.ts"],
      "testsHint": ["Test case 1", "Test case 2"],
      "dependsOn": [],
      "verifyCommand": "fast test command"
    }
  ]
}`,
  ].join("\n");
}

export function buildImplementPrompt(ticket: Ticket, preloaded: readonly PreloadedFile[]): string {
  const sections = [
    "Run /implement with strict TDD (red -> green -> refactor) for this single ticket.",
    "",
    `TICKET: ${ticket.id} — ${ticket.title}`,
    `DESCRIPTION: ${ticket.description}`,
    "",
    "ACCEPTANCE CRITERIA:",
    ...ticket.acceptanceCriteria.map((c, i) => `${i + 1}. ${c}`),
    "",
    "FILES HINT (stay within these files unless strictly required):",
    ...(ticket.filesHint.length > 0 ? ticket.filesHint.map((f) => `- ${f}`) : ["- (none)"]),
    "",
    "TDD TESTS HINT (<= 2 focused tests):",
    ...(ticket.testsHint.length > 0 ? ticket.testsHint.map((t) => `- ${t}`) : ["- Add focused unit tests for acceptance criteria"]),
    "",
    `VERIFY COMMAND: ${ticket.verifyCommand}`,
  ];

  if (ticket.notes.length > 0) {
    sections.push("", "PREVIOUS ATTEMPT NOTES / FAILURES TO FIX:", ...ticket.notes.map((n) => `- ${n}`));
  }

  if (preloaded.length > 0) {
    sections.push("", "PRELOADED FILE HEADS:");
    for (const file of preloaded) {
      sections.push(`--- ${file.path} ---`, file.head);
    }
  }

  sections.push(
    "",
    "Do NOT implement features belonging to other tickets. Keep shell checks brief (at most 1-2 quick commands); the harness runs the full verify gate after you finish.",
  );

  return sections.join("\n");
}

export function buildReviewPrompt(ticket: Ticket, diff: string): string {
  return [
    "Run /code-review on the git diff below.",
    "",
    "SCOPE RULE: Review STRICTLY against this ticket's acceptance criteria below.",
    "NEVER reject for missing features that belong to other tickets.",
    "",
    `TICKET: ${ticket.id} — ${ticket.title}`,
    "ACCEPTANCE CRITERIA:",
    ...ticket.acceptanceCriteria.map((c, i) => `${i + 1}. ${c}`),
    "",
    "GIT DIFF:",
    diff || "(empty diff)",
    "",
    "Output ONLY valid JSON matching this exact schema:",
    `{
  "approved": true,
  "summary": "Brief review summary",
  "issues": []
}`,
  ].join("\n");
}

export function buildJsonRepairPrompt(badOutput: string, schemaHint: string): string {
  return [
    "Your previous response was not valid JSON.",
    "Convert the content below into ONLY valid JSON matching the required schema.",
    "Do NOT include any explanation or prose.",
    "",
    "REQUIRED SCHEMA:",
    schemaHint,
    "",
    "PREVIOUS RESPONSE:",
    badOutput.slice(0, 8000),
  ].join("\n");
}
