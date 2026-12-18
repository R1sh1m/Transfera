import { spawn } from "node:child_process";
import { extractErrorFromJsonl, extractJsonWithRepair, extractTextFromJsonl } from "./json.ts";
import { buildJsonRepairPrompt } from "./prompts.ts";

export interface OpenCodeRunOptions {
  cwd: string;
  model: string;
  prompt: string;
  agent?: string;
  timeoutMs?: number;
  onStatus?: (activity: string) => void;
}

export interface OpenCodeRunResult {
  exitCode: number;
  stdout: string;
  stderr: string;
  text: string;
}

function describeJsonlEvent(line: string): string | null {
  const trimmed = line.trim();
  if (!trimmed) return null;
  try {
    const ev = JSON.parse(trimmed) as Record<string, unknown>;
    if (ev.type === "tool_use") {
      const part = ev.part as Record<string, unknown> | undefined;
      const tool = typeof part?.tool === "string" ? part.tool : typeof ev.tool === "string" ? ev.tool : "tool";
      return `tool:${tool}`;
    }
    if (ev.type === "retry") {
      const attempt = typeof ev.attempt === "number" ? `#${ev.attempt}` : "";
      return `retry ${attempt}`.trim();
    }
    if (ev.type === "text") {
      return "streaming output";
    }
    if (ev.type === "step_start") {
      return "reasoning";
    }
  } catch {
    // Ignore non-JSON lines
  }
  return null;
}

/**
 * Run a fresh `opencode run --auto --archived --format json --model <model>` session
 * with the prompt passed via stdin (never CLI args).
 */
export function runOpenCode(options: OpenCodeRunOptions): Promise<OpenCodeRunResult> {
  const args = [
    "run",
    "--auto",
    "--archived",
    "--format",
    "json",
    "--model",
    options.model,
  ];
  if (options.agent) {
    args.push("--agent", options.agent);
  }

  return new Promise((resolve, reject) => {
    const isWin = process.platform === "win32";
    const cmd = isWin ? "cmd.exe" : "opencode";
    const spawnArgs = isWin ? ["/d", "/s", "/c", "opencode", ...args] : args;

    const child = spawn(cmd, spawnArgs, {
      cwd: options.cwd,
      shell: false,
      stdio: ["pipe", "pipe", "pipe"],
    });

    let stdout = "";
    let stderr = "";
    let lineBuf = "";
    let settled = false;
    let totalTimer: NodeJS.Timeout | null = null;
    let idleTimer: NodeJS.Timeout | null = null;

    const clearTimers = (): void => {
      if (totalTimer) clearTimeout(totalTimer);
      if (idleTimer) clearTimeout(idleTimer);
    };

    const failWithTimeout = (label: string, ms: number): void => {
      if (settled) return;
      settled = true;
      clearTimers();
      try {
        child.kill("SIGTERM");
      } catch {
        // Ignore kill error
      }
      reject(new Error(`opencode ${label} after ${Math.round(ms / 1000)}s`));
    };

    const idleMs = options.timeoutMs && options.timeoutMs > 0 ? options.timeoutMs : 0;
    const resetIdleTimer = (): void => {
      if (idleTimer) clearTimeout(idleTimer);
      if (idleMs > 0) {
        idleTimer = setTimeout(() => failWithTimeout("stalled (no output)", idleMs), idleMs);
        idleTimer.unref();
      }
    };

    if (options.timeoutMs && options.timeoutMs > 0) {
      const hardMs = Math.max(options.timeoutMs, 900_000);
      totalTimer = setTimeout(() => failWithTimeout("timed out", hardMs), hardMs);
      totalTimer.unref();
      resetIdleTimer();
    }

    child.stdout.setEncoding("utf8");
    child.stderr.setEncoding("utf8");
    child.stdout.on("data", (chunk: string) => {
      resetIdleTimer();
      stdout += chunk;
      if (options.onStatus) {
        lineBuf += chunk;
        const lines = lineBuf.split(/\r?\n/);
        lineBuf = lines.pop() ?? "";
        for (const line of lines) {
          const activity = describeJsonlEvent(line);
          if (activity) options.onStatus(activity);
        }
      }
    });
    child.stderr.on("data", (chunk: string) => {
      resetIdleTimer();
      stderr += chunk;
    });

    child.on("error", (err) => {
      clearTimers();
      if (settled) return;
      settled = true;
      reject(new Error(`Failed to spawn opencode: ${err.message}`));
    });

    child.on("close", (code) => {
      clearTimers();
      if (settled) return;
      settled = true;
      resolve({
        exitCode: code ?? 1,
        stdout,
        stderr,
        text: extractTextFromJsonl(stdout),
      });
    });

    child.stdin.write(options.prompt, "utf8");
    child.stdin.end();
  });
}

export async function runOpenCodeJson<T>(
  options: OpenCodeRunOptions,
  schemaHint: string,
  validate?: (value: unknown) => value is T,
): Promise<T> {
  const result = await runOpenCode(options);
  const jsonlError = extractErrorFromJsonl(result.stdout);
  if (jsonlError) {
    throw new Error(`opencode error (${options.model}): ${jsonlError}`);
  }
  if (result.exitCode !== 0 && !result.stdout.trim()) {
    throw new Error(`opencode exited with code ${result.exitCode}: ${result.stderr.trim()}`);
  }

  return extractJsonWithRepair<T>(
    result.stdout,
    async (badText) => {
      const repair = await runOpenCode({
        cwd: options.cwd,
        model: options.model,
        agent: options.agent,
        timeoutMs: options.timeoutMs,
        onStatus: options.onStatus,
        prompt: buildJsonRepairPrompt(badText, schemaHint),
      });
      return repair.stdout;
    },
    validate,
  );
}
