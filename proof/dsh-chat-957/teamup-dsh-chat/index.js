/**
 * Proof prototype of TeamUp's per-chat DSH plugin, second version.
 *
 * Same route as before (one `teamup-mcp` process per chat, mounted in that chat's
 * own scope, chat ID from `agent.id`), but the transport is now the official MCP
 * client library carried by this bundle as its own dependency.
 *
 * It also shows the lifecycle rules the contract asks for: a start time limit,
 * a per-call time limit, no automatic repeat of a call, "result unknown" when a
 * process ends during a call, and stopping the process when the chat closes.
 *
 * Throwaway code for issue #957, task 22. It writes no product file.
 */

import { Client } from '@modelcontextprotocol/client'
import { StdioClientTransport } from '@modelcontextprotocol/client/stdio'
import { appendFileSync, mkdirSync, writeFileSync } from 'node:fs'
import { dirname } from 'node:path'

export const name = 'teamup-dsh-chat'
export const inject = ['tools']

const TRACE_PATH = '/tmp/dsh957proof/plugin-activation.log'

function trace(line) {
  try {
    appendFileSync(TRACE_PATH, `${new Date().toISOString()} ${line}\n`)
  } catch {
    // Diagnostics only.
  }
}

/** Parent environment without `DSH_*` and credential-shaped names. */
function scrubbedEnv() {
  const env = {}
  for (const [key, value] of Object.entries(process.env)) {
    if (value === undefined) continue
    if (key.toUpperCase().startsWith('DSH_')) continue
    if (/(KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL)/i.test(key)) continue
    env[key] = value
  }
  return env
}

function textOf(content) {
  return (content ?? [])
    .map((block) => (block?.type === 'text' ? block.text : `[${block?.type ?? 'unknown'}]`))
    .join('\n')
}

function withLimit(promise, ms, what) {
  let timer
  const limit = new Promise((_resolve, reject) => {
    timer = setTimeout(() => reject(new Error(`${what} took longer than ${ms} ms`)), ms)
  })
  return Promise.race([promise, limit]).finally(() => clearTimeout(timer))
}

export async function apply(ctx, config = {}) {
  const serverName = config.serverName ?? 'teamup'
  const prefix = `mcp__${serverName}__`
  const statePath = config.statePath
  const startLimitMs = config.startLimitMs ?? 10_000
  const callLimitMs = config.callLimitMs ?? 120_000
  const maxFailedStarts = config.maxFailedStarts ?? 3
  const entries = new Map()

  const publish = () => {
    if (typeof statePath !== 'string' || statePath.length === 0) return
    mkdirSync(dirname(statePath), { recursive: true })
    writeFileSync(statePath, JSON.stringify({
      updatedAt: Date.now(),
      transport: '@modelcontextprotocol/client (official), carried by the bundle',
      limits: { startLimitMs, callLimitMs, maxFailedStarts },
      instances: [...entries.values()].map(({ definitions, disposers, client, listed, ...rest }) => rest),
    }, null, 2))
  }
  publish()
  trace(`apply start; statePath=${typeof statePath === 'string' ? 'set' : 'missing'}`)

  const start = async (entry, agent) => {
    entry.startedAt = Date.now()
    entry.state = 'starting'
    entry.error = null
    const transport = new StdioClientTransport({
      command: config.command,
      args: config.args ?? [],
      cwd: config.cwd ?? process.cwd(),
      env: { ...scrubbedEnv(), ...(config.env ?? {}), TEAMUP_DSH_SESSION: agent.id },
    })
    const client = new Client(
      { name: 'teamup-dsh-chat', version: '0.0.0-proof' },
      { capabilities: {}, versionNegotiation: { mode: 'auto' } },
    )
    client.onclose = () => {
      if (entry.state === 'ready') entry.state = 'dead'
      entry.closedAt = entry.closedAt ?? Date.now()
      publish()
    }
    entry.client = client
    try {
      await withLimit(client.connect(transport), startLimitMs, 'the TeamUp process start')
      const listed = await withLimit(
        client.listTools(undefined, { cacheMode: 'refresh', signal: AbortSignal.timeout(startLimitMs) }),
        startLimitMs,
        'listing the TeamUp tools',
      )
      entry.tools = (listed.tools ?? []).map((tool) => tool.name).sort()
      entry.listed = listed.tools ?? []
      entry.state = 'ready'
      entry.readyAt = Date.now()
      entry.startupMs = entry.readyAt - entry.startedAt
      entry.failedStarts = 0
      trace(`ready ${agent.id} in ${entry.startupMs}ms with ${entry.tools.length} tools`)
    } catch (error) {
      entry.state = 'dead'
      entry.failedStarts += 1
      entry.error = `start failed: ${String(error?.message ?? error)}`
      trace(`start failed ${agent.id}: ${entry.error}`)
      try {
        await client.close()
      } catch {
        // The process is already gone or never started.
      }
      throw error
    }
  }

  const registerTools = (entry, agent) => {
    for (const tool of entry.listed ?? []) {
      const rawName = tool.name
      const definition = {
        name: `${prefix}${rawName}`,
        description: tool.description ?? '',
        parameters: tool.inputSchema ?? { type: 'object', properties: {} },
        output: {
          schema: {
            type: 'object',
            properties: { content: { type: 'array', items: {} }, structuredContent: {} },
            required: ['content'],
            additionalProperties: false,
          },
          render(_args, value) {
            return [{ type: 'text', text: textOf(value?.content) }]
          },
        },
        async execute(args, exec) {
          // A new call may start a new process; a call that was already sent is never repeated.
          if (entry.state !== 'ready') {
            if (entry.failedStarts >= maxFailedStarts) {
              throw new Error(
                `TeamUp: this chat's TeamUp process failed to start ${entry.failedStarts} times in a row and stays off `
                + `until the chat is reopened. Last reason: ${entry.error}`,
              )
            }
            await start(entry, agent)
          }
          const client = entry.client
          let result
          try {
            result = await client.callTool(
              { name: rawName, arguments: args ?? {} },
              { signal: exec.signal, timeout: callLimitMs },
            )
          } catch (error) {
            if (entry.state !== 'ready') {
              throw new Error(
                'TeamUp: this chat\'s TeamUp process ended during the call, so whether it took effect is unknown. '
                + 'Check with teamup_read_messages or teamup_binding_status before repeating it.',
              )
            }
            throw new Error(`TeamUp: ${String(error?.message ?? error)}`)
          }
          const text = textOf(result.content)
          if (result.isError === true) throw new Error(text)
          return {
            content: result.content ?? [],
            ...(result.structuredContent === undefined ? {} : { structuredContent: result.structuredContent }),
          }
        },
      }
      entry.definitions.add(definition)
      entry.disposers.push(agent.ctx.tools.register(definition))
    }
  }

  ctx.effect(() => {
    const created = async ({ agent }) => {
      const entry = {
        sessionId: agent.id,
        state: 'starting',
        startedAt: Date.now(),
        readyAt: null,
        startupMs: null,
        tools: [],
        listed: [],
        failedStarts: 0,
        closedAt: null,
        error: null,
        definitions: new Set(),
        disposers: [],
        client: null,
      }
      entries.set(agent.id, entry)
      publish()
      trace(`agent/created ${agent.id}`)
      try {
        await start(entry, agent)
        registerTools(entry, agent)
      } catch {
        // No tools are registered when the first start fails; the chat has no TeamUp tools.
      }
      publish()
    }

    const disposed = ({ agent }) => {
      const entry = entries.get(agent.id)
      if (entry === undefined) return
      trace(`agent/disposed ${agent.id}`)
      void (async () => {
        for (const dispose of entry.disposers.splice(0)) dispose()
        entry.state = 'stopped'
        try {
          await entry.client?.close()
        } catch {
          // The process is already gone.
        }
        entry.closedAt = Date.now()
        publish()
      })()
    }

    ctx.on('agent/created', created)
    ctx.on('agent/disposed', disposed)
    return () => {
      ctx.off('agent/created', created)
      ctx.off('agent/disposed', disposed)
      for (const entry of entries.values()) {
        for (const dispose of entry.disposers.splice(0)) dispose()
        void entry.client?.close()
      }
    }
  })

  // A TeamUp tool call must resolve to a per-chat instance this plugin started.
  const disposeGuard = ctx.tools.guard((exec) => {
    if (!exec.name.startsWith(prefix)) return undefined
    const entry = exec.agent === undefined ? undefined : entries.get(exec.agent.id)
    if (entry !== undefined && exec.definition !== undefined && entry.definitions.has(exec.definition)) {
      return undefined
    }
    return {
      reason:
        'TeamUp: this call would reach a shared TeamUp MCP entry, which cannot tell which chat made it. '
        + 'Use the per-chat TeamUp entry, or remove the shared entry that sets TEAMUP_DSH_SESSION in the profile.',
    }
  })
  ctx.effect(() => disposeGuard)
}
