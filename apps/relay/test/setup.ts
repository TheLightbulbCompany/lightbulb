import { afterAll, afterEach, beforeAll } from 'vitest';
import { handlers, jwks, network } from './tokens';

beforeAll(() => {
  network.enable();
  network.use(...handlers);
});
afterEach(() => {
  network.resetHandlers(...handlers);
  jwks.down = false;
});
afterAll(() => network.disable());
