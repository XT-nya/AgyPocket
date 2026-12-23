import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'

export default defineConfig({
  plugins: [react(), tailwindcss()],
  server: {
    proxy: {
      '/api': 'http://127.0.0.1:18765',
      '/pair': 'http://127.0.0.1:18765',
      '/ws': {
        target: 'ws://127.0.0.1:18765',
        ws: true,
      },
    },
  },
  build: {
    outDir: 'dist',
    emptyOutDir: true,
    rollupOptions: {
      output: {
        manualChunks(id) {
          if (!id.includes('/node_modules/')) return
          if (id.includes('/highlight.js/')) return 'syntax'
          if (/\/(react|react-dom|scheduler)\//.test(id)) return 'react'
          if (id.includes('/lucide-react/')) return 'icons'
          return 'markdown'
        },
      },
    },
  },
})
