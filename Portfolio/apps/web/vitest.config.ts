import path from "node:path";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

export default defineConfig({
  plugins: [react()],
  resolve: {
    alias: {
      "@": path.resolve(__dirname, "."),
      "@nova/types": path.resolve(__dirname, "../../packages/types/src/index.ts"),
      "@nova/config": path.resolve(__dirname, "../../packages/config/src/index.ts"),
    },
  },
  test: {
    environment: "jsdom",
    globals: true,
    include: ["../../tests/web/**/*.test.{ts,tsx}"],
  },
});
