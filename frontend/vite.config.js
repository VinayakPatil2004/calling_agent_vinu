import react from '@vitejs/plugin-react';
import tailwindcss from '@tailwindcss/vite';
import { defineConfig } from 'vite';
import path from 'node:path';

import fs from 'node:fs';

function normalizeIndexHtmlLf() {
  let outDir = '';
  return {
    name: 'normalize-index-html-lf',
    enforce: 'post',
    configResolved(cfg) {
      outDir = cfg.build.outDir;
    },
    generateBundle(_opts, bundle) {
      const htmlAsset = bundle['index.html'];
      if (htmlAsset && htmlAsset.type === 'asset') {
        htmlAsset.source = String(htmlAsset.source).replace(/\r\n/g, '\n');
      }
    },
    writeBundle() {
      if (!outDir) return;
      const outHtml = path.resolve(outDir, 'index.html');
      if (fs.existsSync(outHtml)) {
        const raw = fs.readFileSync(outHtml, 'utf8');
        fs.writeFileSync(outHtml, raw.replace(/\r\n/g, '\n'), 'utf8');
      }
    },
  };
}

export default defineConfig({
  plugins: [react(), tailwindcss(), normalizeIndexHtmlLf()],
  base: '/admin/',
  resolve: {
    alias: {
      '@': path.resolve(import.meta.dirname, './src'),
    },
  },
  build: {
    outDir: path.resolve(import.meta.dirname, '../backend/app/static/admin'),
    emptyOutDir: true,
    sourcemap: false,
    rollupOptions: {
      output: {
        manualChunks(id) {
          if (id.includes('node_modules')) {
            if (id.includes('recharts') || id.includes('d3-') || id.includes('victory-vendor')) {
              return 'vendor-charts';
            }
            if (id.includes('leaflet')) {
              return 'vendor-maps';
            }
            if (id.includes('lucide-react')) {
              return 'vendor-icons';
            }
            if (id.includes('react-router') || id.includes('react-dom') || id.includes(`${path.sep}react${path.sep}`) || id.includes('/react/')) {
              return 'vendor-react';
            }
          }
          return undefined;
        },
      },
    },
  },
  server: {
    port: 5173,
    proxy: {
      '/api': {
        target: process.env.VITE_DEV_PROXY_TARGET || 'http://127.0.0.1:8000',
        changeOrigin: true,
      },
      '/health': {
        target: process.env.VITE_DEV_PROXY_TARGET || 'http://127.0.0.1:8000',
        changeOrigin: true,
      },
    },
  },
});
