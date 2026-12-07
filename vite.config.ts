import { defineConfig } from 'vite'
export default defineConfig({
  base: '/',
  server: {
    host: '127.0.0.1',
    port: 5173,
    strictPort: true,
    // This is a long-running local research workstation, not an HMR session.
    // Vite's default recursive watcher includes data, results, .venv and
    // project-local Node binaries. Python writes and Dhan token rotation
    // must not exhaust inotify watches or restart the frontend.
    watch: null,
    hmr: false,
    proxy: {'/api': {target: 'http://127.0.0.1:8765', changeOrigin: false}},
  },
  build: { outDir: 'dist', sourcemap: false, target: 'es2022' },
})
