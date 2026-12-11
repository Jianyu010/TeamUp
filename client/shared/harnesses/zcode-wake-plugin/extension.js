import { join } from 'node:path';
import { startWakeBridge } from './wake-bridge.js';

let bridge;
export async function activate(ctx) {
  ctx.commands.register('authorize', () => ctx.grants.request());
  bridge = await startWakeBridge(ctx.sessions, {
    ledgerPath: join(ctx.extension.dataPath, 'wake-receipts.json'),
  });
  ctx.log.info('TeamUp wake bridge started; ZCode session writes require an owner grant.');
}

export async function deactivate() {
  await bridge?.close();
  bridge = undefined;
}
