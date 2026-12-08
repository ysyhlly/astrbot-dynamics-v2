import { fileURLToPath, URL } from "node:url";
import { defineConfig } from "vite";
import vue from "@vitejs/plugin-vue";

export default defineConfig({
  base: "./",
  plugins: [vue()],
  resolve: {
    alias: {
      "@": fileURLToPath(new URL("./src", import.meta.url)),
    },
  },
  server: {
    port: 5178,
    proxy: {
      "/api/dynamics": {
        target: "http://127.0.0.1:6185",
        changeOrigin: true,
      },
      "/static/dynamics": {
        target: "http://127.0.0.1:6185",
        changeOrigin: true,
      },
    },
  },
  build: {
    outDir: fileURLToPath(new URL("../packages/chat_dynamics/web_dist", import.meta.url)),
    emptyOutDir: true,
    sourcemap: false,
    rollupOptions: {
      output: {
        manualChunks(id) {
          const norm = id.replace(/\\/g, "/");
          if (norm.includes("node_modules/vue") || norm.includes("node_modules/@vue")) {
            return "vue";
          }
          if (
            norm.includes("/src/api/") ||
            norm.includes("/src/composables/") ||
            norm.includes("/src/components/")
          ) {
            return "shared";
          }
          if (norm.includes("/src/views/memory/") || norm.endsWith("/src/views/MemoryView.vue")) {
            return "view-memory";
          }
          if (norm.includes("/src/views/world/") || norm.endsWith("/src/views/WorldView.vue")) {
            return "view-world";
          }
          if (norm.includes("/src/views/visual/") || norm.endsWith("/src/views/VisualView.vue")) {
            return "view-visual";
          }
          if (
            norm.endsWith("/src/views/SteamView.vue") ||
            norm.endsWith("/src/views/ConfigConsoleView.vue") ||
            norm.includes("/src/views/console/")
          ) {
            return "view-console-steam";
          }
          return undefined;
        },
      },
    },
  },
});
