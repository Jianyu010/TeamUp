// A scripted `teamup-mcp`: an MCP server on stdio that fails on cue.
//
//   node stand_in_mcp.mjs <directory>
//
// <directory>/plan.json maps a chat ID (or "*") to the behaviour of its first, second, ... process;
// a process past the end of the list behaves well. Behaviour of one process:
//   listAfterMs  answer the tool list this late       exit      end with this code before listing
//   child        start a process of its own           stubborn  ignore SIGTERM and a closed stdin
// Everything that happens is appended to <directory>/events.jsonl.
//
// The arguments of a call choose its answer: `after` milliseconds, `never`, `exit` to end the
// process while the call is running, or `hangup` to break the connection and live on. `tag` marks
// the call in events.jsonl.

import { spawn } from 'node:child_process';
import { appendFileSync, closeSync, existsSync, openSync, readFileSync } from 'node:fs';
import { join } from 'node:path';
import { createInterface } from 'node:readline';

const directory = process.argv[2];
const chat = process.env.TEAMUP_DSH_SESSION ?? null;
const plan = existsSync(join(directory, 'plan.json')) ? JSON.parse(readFileSync(join(directory, 'plan.json'), 'utf8')) : {};

let start = 0;
for (;;) {
  try {
    closeSync(openSync(join(directory, `start-${Buffer.from(chat ?? 'none').toString('hex')}-${start}`), 'wx'));
    break;
  } catch (error) {
    if (error.code !== 'EEXIST') throw error;
    start += 1;
  }
}
const behaviour = (plan[chat] ?? plan['*'] ?? [])[start] ?? {};

const record = (event, extra = {}) => appendFileSync(
  join(directory, 'events.jsonl'), `${JSON.stringify({ event, chat, start, pid: process.pid, at: Date.now(), ...extra })}\n`,
);
const environment = Object.fromEntries(Object.entries(process.env).filter(([name]) => /^(?:TEAMUP|DSH)_/.test(name)));
record('start', { argv: process.argv.slice(3), environment });

// A process that the plugin failed to stop ends with the test run, which could not end otherwise.
setInterval(() => { if (!existsSync(directory)) process.exit(); }, 500).unref();

if (behaviour.child) {
  const child = spawn(process.execPath, [
    '-e', 'setInterval(() => { if (!fs.existsSync(process.argv[1])) process.exit(); }, 500)', directory,
  ], { stdio: 'ignore' });
  record('child', { child: child.pid });
}
if (behaviour.stubborn) {
  process.on('SIGTERM', () => {});
  setInterval(() => {}, 1000);
}
if (behaviour.exit !== undefined) {
  process.stderr.write('stand-in refuses to start\n');
  process.exit(behaviour.exit);
}

const TOOLS = ['teamup_register', 'teamup_binding_status', 'teamup_list_rooms'].map((name) => ({
  name, description: `Stand-in for ${name}.`, inputSchema: { type: 'object', properties: {}, additionalProperties: true },
}));
const send = (message) => process.stdout.write(`${JSON.stringify({ jsonrpc: '2.0', ...message })}\n`);
const tags = new Map();

/** Break the connection without ending: close the output. On Windows a Node.js process can't do
 * that: closeSync ignores the descriptors 0 to 2 there, and process.stdout is a second handle. So
 * it sends JSON that is no message, which ends the connection as well. */
function hangup() {
  const how = process.platform === 'win32' ? 'no message' : 'closed';
  if (how === 'closed') closeSync(1);
  else process.stdout.write('{"no":"message"}\n');
  record('hangup', { how });
}

function answer({ id, method, params }) {
  switch (method) {
    case 'initialize':
      return send({ id, result: {
        protocolVersion: params.protocolVersion, capabilities: { tools: {} }, serverInfo: { name: 'teamup', version: '0' },
      } });
    case 'ping': return send({ id, result: {} });
    case 'tools/list':
      return setTimeout(() => {
        record('listed');
        send({ id, result: { tools: TOOLS } });
      }, behaviour.listAfterMs ?? 0);
    case 'tools/call': {
      const { name, arguments: args = {} } = params;
      tags.set(id, args.tag ?? null);
      record('call', { tool: name, tag: args.tag ?? null });
      if (args.exit) return process.exit(9);
      if (args.hangup) return hangup();
      if (args.never) return undefined;
      return setTimeout(() => {
        record('answered', { tag: args.tag ?? null });
        const value = { chat, pid: process.pid, start, tool: name, tag: args.tag ?? null };
        send({ id, result: { content: [{ type: 'text', text: JSON.stringify(value) }], structuredContent: value } });
      }, args.after ?? 0);
    }
    case 'notifications/cancelled': return record('cancelled', { tag: tags.get(params.requestId) ?? null });
    default:
      return id === undefined ? undefined : send({ id, error: { code: -32601, message: 'Method not found' } });
  }
}

const input = createInterface({ input: process.stdin });
input.on('line', (text) => { if (text.trim()) answer(JSON.parse(text)); });
input.on('close', () => { if (!behaviour.stubborn) process.exit(0); });
