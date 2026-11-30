import { execFile } from 'node:child_process';
import { existsSync } from 'node:fs';
import { basename, isAbsolute, join } from 'node:path';
import { promisify } from 'node:util';

const run = promisify(execFile);
const UUID_RE = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;

export function resolveAntigravityCommand(profileExe, env = process.env) {
  if (typeof profileExe === 'string' && profileExe) {
    if (!isAbsolute(profileExe)) {
      throw new Error('antigravityExe 必须是绝对路径');
    }
    const base = basename(profileExe).toLowerCase();
    const prefix = base === 'language_server.exe' || base === 'language_server' ? ['agentapi'] : [];
    return { command: profileExe, prefixArgs: prefix };
  }
  const envExe = env.ANTIGRAVITY_AGENTAPI_EXE;
  if (typeof envExe === 'string' && envExe && isAbsolute(envExe)) {
    return { command: envExe, prefixArgs: ['agentapi'] };
  }
  if (env.LOCALAPPDATA) {
    const bundled = join(
      env.LOCALAPPDATA,
      'Programs',
      'antigravity',
      'resources',
      'bin',
      'language_server.exe',
    );
    if (existsSync(bundled)) {
      return { command: bundled, prefixArgs: ['agentapi'] };
    }
  }
  return null;
}

export async function submitToAntigravity(
  conversationId,
  text,
  { exe, env = process.env, runner = run, timeout = 15000 } = {},
) {
  if (!UUID_RE.test(conversationId)) {
    throw new Error('无效的 Antigravity 会话 ID');
  }
  const resolved = resolveAntigravityCommand(exe, env);
  if (!resolved) {
    throw new Error('找不到 Antigravity agentapi 可执行文件');
  }
  if (!env.ANTIGRAVITY_LS_ADDRESS || !env.ANTIGRAVITY_CSRF_TOKEN) {
    throw new Error(
      '缺少 ANTIGRAVITY_LS_ADDRESS 或 ANTIGRAVITY_CSRF_TOKEN，请通过 Antigravity Sidecar 运行本桥接进程',
    );
  }
  const args = [
    ...resolved.prefixArgs,
    'send-message',
    '--title=TeamUp mention',
    conversationId,
    text,
  ];
  return runner(resolved.command, args, {
    windowsHide: true,
    timeout,
    maxBuffer: 128 * 1024,
    env,
  });
}
