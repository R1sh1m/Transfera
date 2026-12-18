import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { computeProgress, formatElapsed, renderProgressBar } from "../src/progress.ts";
import type { Ticket } from "../src/types.ts";

function makeTicket(id: string, status: Ticket["status"]): Ticket {
  return {
    id,
    title: `Ticket ${id}`,
    description: "",
    acceptanceCriteria: [],
    filesHint: [],
    testsHint: [],
    verifyCommand: "npm test",
    status,
    retries: 0,
    notes: [],
  };
}

describe("progress counting", () => {
  it("counts ticket statuses and computes completion percentage", () => {
    const tickets: Ticket[] = [
      makeTicket("t1", "done"),
      makeTicket("t2", "blocked"),
      makeTicket("t3", "in_progress"),
      makeTicket("t4", "pending"),
    ];

    const stats = computeProgress(tickets);
    assert.deepEqual(stats, {
      total: 4,
      done: 1,
      blocked: 1,
      inProgress: 1,
      pending: 1,
      completedOrBlocked: 2,
      percent: 50,
    });
    assert.equal(renderProgressBar(stats, 10), "[#####-----] 2/4 (50%)");
  });

  it("handles empty ticket list safely", () => {
    const stats = computeProgress([]);
    assert.equal(stats.total, 0);
    assert.equal(stats.percent, 0);
    assert.equal(renderProgressBar(stats, 8), "[--------] 0/0 (0%)");
  });

  it("formats elapsed durations as MM:SS and H:MM:SS", () => {
    assert.equal(formatElapsed(0), "00:00");
    assert.equal(formatElapsed(65_000), "01:05");
    assert.equal(formatElapsed(3_661_000), "1:01:01");
  });
});
