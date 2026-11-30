import assert from 'node:assert/strict';
import test from 'node:test';
import {
  resolveAntigravityCommand,
  submitToAntigravity,
} from '../../../../client/windows/desktop/antigravity.mjs';

const VALID_ID = '856326d7-7d0e-49b4-bf74-91dc565da917';

test('resolveAntigravityCommand prefers explicit language_server.exe with agentapi prefix', () => {
  const res = resolveAntigravityCommand('C:\\Programs\\antigravity\\language_server.exe', {});
  assert.deepEqual(res, {
    command: 'C:\\Programs\\antigravity\\language_server.exe',
    prefixArgs: ['agentapi'],
  });
});

test('resolveAntigravityCommand uses custom agentapi executable without extra prefix', () => {
  const res = resolveAntigravityCommand('C:\\Tools\\agentapi.exe', {});
  assert.deepEqual(res, {
    command: 'C:\\Tools\\agentapi.exe',
    prefixArgs: [],
  });
});

test('resolveAntigravityCommand falls back to ANTIGRAVITY_AGENTAPI_EXE', () => {
  const res = resolveAntigravityCommand(undefined, {
    ANTIGRAVITY_AGENTAPI_EXE: 'C:\\Programs\\antigravity\\resources\\bin\\language_server.exe',
  });
  assert.deepEqual(res, {
    command: 'C:\\Programs\\antigravity\\resources\\bin\\language_server.exe',
    prefixArgs: ['agentapi'],
  });
});

test('submitToAntigravity passes exact send-message argv and hides window', async () => {
  const calls = [];
  const fakeRunner = async (cmd, args, opts) => {
    calls.push({ cmd, args, opts });
    return { stdout: '{}', stderr: '' };
  };
  await submitToAntigravity(VALID_ID, 'hello from teamup\nline 2', {
    env: {
      ANTIGRAVITY_AGENTAPI_EXE: 'C:\\antigravity\\language_server.exe',
      ANTIGRAVITY_LS_ADDRESS: 'localhost:2480',
      ANTIGRAVITY_CSRF_TOKEN: 'example-csrf-value',
    },
    runner: fakeRunner,
  });
  assert.equal(calls.length, 1);
  assert.equal(calls[0].cmd, 'C:\\antigravity\\language_server.exe');
  assert.deepEqual(calls[0].args, [
    'agentapi',
    'send-message',
    '--title=TeamUp mention',
    VALID_ID,
    'hello from teamup\nline 2',
  ]);
  assert.equal(calls[0].opts.windowsHide, true);
});

test('submitToAntigravity wraps .bat/.cmd shims with cmd.exe /c', async () => {
  const calls = [];
  const fakeRunner = async (cmd, args, opts) => {
    calls.push({ cmd, args, opts });
    return { stdout: '{}', stderr: '' };
  };
  await submitToAntigravity(VALID_ID, 'hello batch', {
    env: {
      ANTIGRAVITY_AGENTAPI_EXE: 'C:\\Tools\\agentapi.bat',
      ANTIGRAVITY_LS_ADDRESS: 'localhost:2480',
      ANTIGRAVITY_CSRF_TOKEN: 'example-csrf-value',
    },
    runner: fakeRunner,
  });
  assert.equal(calls.length, 1);
  assert.equal(calls[0].cmd, 'cmd.exe');
  assert.deepEqual(calls[0].args, [
    '/c',
    'C:\\Tools\\agentapi.bat',
    'send-message',
    '--title=TeamUp mention',
    VALID_ID,
    'hello batch',
  ]);
});

test('submitToAntigravity rejects non-UUID conversation ID', async () => {
  await assert.rejects(
    submitToAntigravity('not-a-uuid', 'hi', {
      env: {
        ANTIGRAVITY_AGENTAPI_EXE: 'C:\\antigravity\\language_server.exe',
        ANTIGRAVITY_LS_ADDRESS: 'localhost:2480',
        ANTIGRAVITY_CSRF_TOKEN: 'tok',
      },
      runner: async () => {
        throw new Error('should not run');
      },
    }),
    /无效的 Antigravity 会话 ID/,
  );
});

test('submitToAntigravity requires ANTIGRAVITY_LS_ADDRESS and ANTIGRAVITY_CSRF_TOKEN', async () => {
  await assert.rejects(
    submitToAntigravity(VALID_ID, 'hi', {
      env: {
        ANTIGRAVITY_AGENTAPI_EXE: 'C:\\antigravity\\language_server.exe',
      },
      runner: async () => {
        throw new Error('should not run');
      },
    }),
    /ANTIGRAVITY_LS_ADDRESS/,
  );
});
