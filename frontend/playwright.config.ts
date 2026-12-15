import { defineConfig } from "@playwright/test";
const live = process.env.SCHEDULE_E2E_LIVE === "1";
export default defineConfig({
  testDir: "./tests",
  testMatch: live ? "**/live.spec.ts" : "**/app.spec.ts",
  workers: 1,
  use: {
    baseURL: "http://127.0.0.1:8001",
    browserName: "chromium",
    trace: "retain-on-failure",
  },
  webServer: {
    command: "..\\.venv\\Scripts\\python ../scripts/serve_e2e.py",
    url: "http://127.0.0.1:8001/api/health",
    reuseExistingServer: false,
  },
});
