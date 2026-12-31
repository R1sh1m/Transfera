import { defineConfig } from "vitest/config";
import path from "path";

export default defineConfig({
  test: {
    // jsdom gives frontend tests a browser-like DOM so they run under the
    // preview engine's DOM assumptions without a real browser or Tauri.
    environment: "jsdom",
  },
  resolve: {
    alias: {
      "@": path.resolve(__dirname, "./src"),
    },
  },
});
