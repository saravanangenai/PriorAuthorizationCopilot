import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// Build output goes straight into the BFF's static folder: one app serves UI + API.
export default defineConfig({
  plugins: [react()],
  build: { outDir: "../backend/app/static", emptyOutDir: true },
  server: { proxy: { "/api": "http://localhost:8000" } },
});
