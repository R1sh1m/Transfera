/**
 * Extract an error message from `opencode run --format json` JSONL error events, if present.
 */
export function extractErrorFromJsonl(rawStdout: string): string | null {
  const errors: string[] = [];
  for (const line of rawStdout.split(/\r?\n/)) {
    const trimmed = line.trim();
    if (!trimmed) continue;
    try {
      const event = JSON.parse(trimmed) as Record<string, unknown>;
      if (event && event.type === "error") {
        const err = event.error;
        if (err && typeof err === "object") {
          const msg = (err as Record<string, unknown>).message;
          const errType = (err as Record<string, unknown>).type;
          if (typeof msg === "string" && msg) {
            errors.push(typeof errType === "string" ? `${errType}: ${msg}` : msg);
          }
        } else if (typeof err === "string" && err) {
          errors.push(err);
        }
      }
    } catch {
      // Ignore non-JSON lines
    }
  }
  return errors.length > 0 ? errors.join(" | ") : null;
}

/**
 * Extract assistant text from `opencode run --format json` JSONL output.
 * Falls back to raw stdout if the output is plain text rather than JSONL.
 */
export function extractTextFromJsonl(rawStdout: string): string {
  const lines = rawStdout.split(/\r?\n/);
  const chunks: string[] = [];
  let parsedAnyJsonLine = false;

  for (const line of lines) {
    const trimmed = line.trim();
    if (!trimmed) continue;

    let event: unknown;
    try {
      event = JSON.parse(trimmed);
      parsedAnyJsonLine = true;
    } catch {
      continue;
    }

    if (!event || typeof event !== "object") continue;
    const obj = event as Record<string, unknown>;

    // opencode JSONL: { type: "text", part: { text: "..." } }
    if (obj.type === "text" && obj.part && typeof obj.part === "object") {
      const partText = (obj.part as Record<string, unknown>).text;
      if (typeof partText === "string") {
        chunks.push(partText);
        continue;
      }
    }

    // Generic / alternate event shapes
    if (typeof obj.text === "string") {
      chunks.push(obj.text);
      continue;
    }
    if (typeof obj.result === "string") {
      chunks.push(obj.result);
      continue;
    }
    if (typeof obj.content === "string") {
      chunks.push(obj.content);
      continue;
    }
    if (obj.message && typeof obj.message === "object") {
      const msg = obj.message as Record<string, unknown>;
      if (typeof msg.content === "string") {
        chunks.push(msg.content);
        continue;
      }
      if (Array.isArray(msg.content)) {
        for (const block of msg.content) {
          if (block && typeof block === "object") {
            const b = block as Record<string, unknown>;
            if (b.type === "text" && typeof b.text === "string") {
              chunks.push(b.text);
            }
          }
        }
      }
    }
  }

  if (parsedAnyJsonLine && chunks.length > 0) {
    return chunks.join("");
  }
  return rawStdout;
}

function findBalancedJsonCandidates(text: string): string[] {
  const candidates: string[] = [];

  for (let i = 0; i < text.length; i += 1) {
    const startChar = text[i];
    if (startChar !== "{" && startChar !== "[") continue;

    let depth = 0;
    let inString = false;
    let escaped = false;

    for (let j = i; j < text.length; j += 1) {
      const ch = text[j];
      if (inString) {
        if (escaped) {
          escaped = false;
        } else if (ch === "\\") {
          escaped = true;
        } else if (ch === '"') {
          inString = false;
        }
        continue;
      }

      if (ch === '"') {
        inString = true;
      } else if (ch === "{" || ch === "[") {
        depth += 1;
      } else if (ch === "}" || ch === "]") {
        depth -= 1;
        if (depth === 0) {
          candidates.push(text.slice(i, j + 1));
          break;
        }
      }
    }
  }

  return candidates;
}

/**
 * Extract and parse JSON from text that may contain markdown code fences or prose.
 */
export function extractJsonFromText<T = unknown>(text: string): T {
  const trimmed = text.trim();
  if (!trimmed) {
    throw new Error("Empty output; expected JSON.");
  }

  try {
    return JSON.parse(trimmed) as T;
  } catch {
    // Continue to fenced / balanced extraction
  }

  const fenceRegex = /```(?:json)?\s*\r?\n?([\s\S]*?)```/gi;
  const fencedMatches: string[] = [];
  for (const match of trimmed.matchAll(fenceRegex)) {
    if (match[1]) fencedMatches.push(match[1].trim());
  }

  for (let i = fencedMatches.length - 1; i >= 0; i -= 1) {
    try {
      return JSON.parse(fencedMatches[i]) as T;
    } catch {
      // Try next fence
    }
  }

  const candidates = findBalancedJsonCandidates(trimmed);
  for (const candidate of candidates) {
    try {
      return JSON.parse(candidate) as T;
    } catch {
      // Try next balanced candidate
    }
  }

  throw new Error(`Could not extract valid JSON from output: ${trimmed.slice(0, 200)}`);
}

/**
 * Extract JSON from opencode JSONL output, with 1 automatic repair retry if prose/invalid JSON is returned.
 */
export async function extractJsonWithRepair<T>(
  rawStdout: string,
  repairFn: (badText: string) => Promise<string>,
  validate?: (value: unknown) => value is T,
): Promise<T> {
  const primaryText = extractTextFromJsonl(rawStdout);

  try {
    const parsed = extractJsonFromText<unknown>(primaryText);
    if (!validate || validate(parsed)) {
      return parsed as T;
    }
    throw new Error("Parsed JSON did not match expected schema.");
  } catch (primaryErr) {
    const repairedStdout = await repairFn(primaryText);
    const repairedText = extractTextFromJsonl(repairedStdout);
    try {
      const repaired = extractJsonFromText<unknown>(repairedText);
      if (!validate || validate(repaired)) {
        return repaired as T;
      }
      throw new Error("Repaired JSON did not match expected schema.");
    } catch (repairErr) {
      const firstMsg = primaryErr instanceof Error ? primaryErr.message : String(primaryErr);
      const secondMsg = repairErr instanceof Error ? repairErr.message : String(repairErr);
      throw new Error(`JSON extraction failed (${firstMsg}); repair retry also failed (${secondMsg}).`);
    }
  }
}
