import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { extractErrorFromJsonl, extractJsonFromText, extractJsonWithRepair, extractTextFromJsonl } from "../src/json.ts";

describe("JSON extraction", () => {
  it("assembles assistant text from opencode JSONL events", () => {
    const jsonl = [
      JSON.stringify({ type: "step_start", timestamp: 1 }),
      JSON.stringify({ type: "text", part: { text: "Here is the result:\n" } }),
      JSON.stringify({ type: "text", part: { text: '```json\n{"approved": true, "summary": "ok", "issues": []}\n```' } }),
      JSON.stringify({ type: "step_finish", reason: "stop" }),
    ].join("\n");

    const text = extractTextFromJsonl(jsonl);
    const parsed = extractJsonFromText<{ approved: boolean; summary: string; issues: string[] }>(text);
    assert.deepEqual(parsed, { approved: true, summary: "ok", issues: [] });
  });

  it("extracts JSON wrapped in prose without code fences", () => {
    const prose = 'Sure! Here is your plan: {"tickets":[{"id":"t1","title":"Add test"}]} Hope that helps.';
    const parsed = extractJsonFromText<{ tickets: Array<{ id: string; title: string }> }>(prose);
    assert.equal(parsed.tickets.length, 1);
    assert.equal(parsed.tickets[0].id, "t1");
  });

  it("runs exactly 1 automatic repair retry when the model replies with prose", async () => {
    const badJsonl = JSON.stringify({ type: "text", part: { text: "I think it looks good overall, approved!" } });
    let repairCalls = 0;

    const result = await extractJsonWithRepair<{ approved: boolean; summary: string; issues: string[] }>(
      badJsonl,
      async () => {
        repairCalls += 1;
        return JSON.stringify({
          type: "text",
          part: { text: '{"approved": true, "summary": "Repaired", "issues": []}' },
        });
      },
    );

    assert.equal(repairCalls, 1);
    assert.deepEqual(result, { approved: true, summary: "Repaired", issues: [] });
  });

  it("throws if both initial extraction and repair fail", async () => {
    await assert.rejects(
      () => extractJsonWithRepair("not json at all", async () => "still not json"),
      /repair retry also failed/i,
    );
  });

  it("extracts opencode JSONL error events", () => {
    const errJsonl = JSON.stringify({
      type: "error",
      error: { type: "provider.no-route", message: "Variant unavailable" },
    });
    assert.equal(extractErrorFromJsonl(errJsonl), "provider.no-route: Variant unavailable");
    assert.equal(extractErrorFromJsonl(JSON.stringify({ type: "text", part: { text: "ok" } })), null);
  });
});
