import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

// Прокси /api на локальный бэкенд FastAPI (порт 8920; у TradePilot 8900)
export default defineConfig({
  plugins: [react()],
  server: {
    port: 5174,
    proxy: {
      '/api': {
        target: 'http://localhost:8920',
        changeOrigin: true,
      },
    },
  },
});
