import fs from "node:fs";
import path from "node:path";
import type { ForgeConfig, ForgeState } from "./types.ts";

export function getForgeDir(repoRoot: string): string {
  return path.join(repoRoot, ".forge");
}

export function getConfigPath(repoRoot: string): string {
  return path.join(getForgeDir(repoRoot), "config.json");
}

export function getStatePath(repoRoot: string): string {
  return path.join(getForgeDir(repoRoot), "state.json");
}

export function loadConfig(repoRoot: string): ForgeConfig {
  const configPath = getConfigPath(repoRoot);
  if (!fs.existsSync(configPath)) {
    throw new Error(`Missing ${configPath}. Run "mini-forge init --goal ..." first.`);
  }
  return JSON.parse(fs.readFileSync(configPath, "utf8")) as ForgeConfig;
}

export function saveConfig(repoRoot: string, config: ForgeConfig): void {
  const forgeDir = getForgeDir(repoRoot);
  fs.mkdirSync(forgeDir, { recursive: true });
  fs.writeFileSync(getConfigPath(repoRoot), `${JSON.stringify(config, null, 2)}\n`, "utf8");
}

export function loadState(repoRoot: string): ForgeState | null {
  const statePath = getStatePath(repoRoot);
  if (!fs.existsSync(statePath)) {
    return null;
  }
  return JSON.parse(fs.readFileSync(statePath, "utf8")) as ForgeState;
}

export function saveState(repoRoot: string, state: ForgeState): void {
  const forgeDir = getForgeDir(repoRoot);
  fs.mkdirSync(forgeDir, { recursive: true });
  state.updatedAt = new Date().toISOString();
  const statePath = getStatePath(repoRoot);
  const tmpPath = `${statePath}.tmp`;
  fs.writeFileSync(tmpPath, `${JSON.stringify(state, null, 2)}\n`, "utf8");
  fs.renameSync(tmpPath, statePath);
}
