export const DEFAULT_MODEL = "warp/deepseek-v4.1-flash-free#max";
export const DEFAULT_MAX_RETRIES = 3;
export const DEFAULT_CONCURRENCY = 2;
export const DEFAULT_TIMEOUT_SEC = 600;

export type TicketStatus = "pending" | "in_progress" | "done" | "blocked";

export interface ForgeConfig {
  goal: string;
  baseBranch: string;
  verifyCommand: string;
  maxRetries: number;
  model: string;
  concurrency?: number;
  timeoutSec?: number;
  usePr?: boolean;
  squashMerge?: boolean;
}

export interface Ticket {
  id: string;
  title: string;
  description: string;
  acceptanceCriteria: string[];
  filesHint: string[];
  testsHint: string[];
  dependsOn?: string[];
  verifyCommand: string;
  status: TicketStatus;
  retries: number;
  notes: string[];
  branch?: string;
}

export interface ForgeState {
  version: 1;
  goal: string;
  model: string;
  planCompleted: boolean;
  startedAt: string;
  updatedAt: string;
  tickets: Ticket[];
}

export interface ReviewResult {
  approved: boolean;
  summary: string;
  issues: string[];
}

export interface PlanOutput {
  tickets: Array<{
    id: string;
    title: string;
    description: string;
    acceptanceCriteria: string[];
    filesHint: string[];
    testsHint?: string[];
    dependsOn?: string[];
    verifyCommand?: string;
  }>;
}

export interface ProgressStats {
  total: number;
  done: number;
  blocked: number;
  inProgress: number;
  pending: number;
  completedOrBlocked: number;
  percent: number;
}
