import { describe, it, expect } from "vitest";

describe("Version parity check", () => {
  it("all manifest files should have version 1.2.3", () => {
    const fs = require("fs");
    const packageJson = require("./package.json");
    const tauriConf = JSON.parse(
      fs.readFileSync("./src-tauri/tauri.conf.json", "utf8"),
    );
    const cargoToml = fs.readFileSync("./src-tauri/Cargo.toml", "utf8");
    const cargoVersion = cargoToml.match(/version = "([^"]+)"/)?.[1];

    expect(packageJson.version).toBe("1.2.3");
    expect(tauriConf.version).toBe("1.2.3");
    expect(cargoVersion).toBe("1.2.3");
  });
});
