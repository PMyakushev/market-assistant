import fs from 'fs';
import path from 'path';
import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

// Прокси /api на локальный бэкенд FastAPI. Порт берём из .env проекта
// (API_PORT), по умолчанию 8920 — 31.12 владелец переехал на 8000, а прокси
// жёстко указывал на 8920, и «⤓ Обновить» поднимала бэкенд, в который
// фронтенд не мог попасть. Читаем только ключ порта, содержимое не логируем.
const envPath = path.resolve(__dirname, '..', '.env');
let apiPort = 8920;
try {
  const m = fs.readFileSync(envPath, 'utf-8')
    .split('\n')
    .find((l) => /^\s*API_PORT\s*=/.test(l));
  const v = m && m.split('=').slice(1).join('=').trim();
  const n = v ? parseInt(v, 10) : NaN;
  if (Number.isFinite(n) && n > 0) apiPort = n;
} catch { /* .env нет — дефолт 8920 */ }

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5174,
    proxy: {
      '/api': {
        target: `http://localhost:${apiPort}`,
        changeOrigin: true,
      },
    },
  },
});
