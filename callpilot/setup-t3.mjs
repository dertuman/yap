// One-time: issue a local bearer token so Yap can open chats in T3 Code.
// Uses the t3 CLI (~/.t3/bin/t3 or T3_BIN) when available, else the macOS app bundle.
// The token stays in ~/.config/yap/t3-token (0600).
import { execFileSync } from 'node:child_process';
import { existsSync, mkdirSync, writeFileSync } from 'node:fs';
import { homedir } from 'node:os';
import { join } from 'node:path';

const baseDir = process.env.T3CODE_HOME || join(homedir(), '.t3');
const issueArgs = ['auth', 'session', 'issue', '--base-dir', baseDir, '--label', 'yap call copilot', '--ttl', '3650d', '--token-only', '--log-level', 'none'];
const cli = process.env.T3_BIN || join(baseDir, 'bin/t3');

let out;
if (!process.env.T3_APP && existsSync(cli)) {
  out = execFileSync(cli, issueArgs, { encoding: 'utf8' }).trim();
} else {
  const app = process.env.T3_APP || ['/Applications/T3 Code (Nightly).app', '/Applications/T3 Code (Alpha).app'].find(existsSync) || '/Applications/T3 Code (Alpha).app';
  const bin = join(app, 'Contents/MacOS', app.split('/').pop().replace(/\.app$/, ''));
  const server = join(app, 'Contents/Resources/app.asar/apps/server/dist/bin.mjs');
  out = execFileSync(bin, [server, ...issueArgs], { env: { ...process.env, ELECTRON_RUN_AS_NODE: '1' }, encoding: 'utf8' }).trim();
}
if (!out) throw new Error('T3 did not return a token');
mkdirSync(join(homedir(), '.config/yap'), { recursive: true });
writeFileSync(join(homedir(), '.config/yap/t3-token'), out + '\n', { mode: 0o600 });
console.log('T3 token saved to ~/.config/yap/t3-token');
