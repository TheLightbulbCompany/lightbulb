import { cloudflareTest } from '@cloudflare/vitest-plugin';
import { defineConfig } from 'vitest/config';

// Test-only values; the real ones are Wrangler secrets. CLERK_ISSUER is a host that msw answers (test/tokens.ts).
export default defineConfig({
  plugins: [
    cloudflareTest({
      wrangler: { configPath: './wrangler.jsonc', environment: 'dev' },
      miniflare: { bindings: { CLERK_ISSUER: 'https://clerk.relay.test', RELAY_SECRET: 'test-relay-secret' } },
    }),
  ],
  test: { setupFiles: ['./test/setup.ts'] },
});
