/**
 * Throwaway proof driver for issue #957, task 7 part 1.
 *
 * It creates chats in a throwaway DSH profile, waits for the per-chat TeamUp
 * instances, issues TeamUp tool calls as each chat, closes a chat and records
 * what the per-chat plugin observed. Tool calls are issued through
 * `ctx.tools.execute` with the chat's agent, so the DSH tool pipeline, the MCP
 * bridge and teamup-mcp all run for real; no model is involved.
 */

import { randomUUID } from 'node:crypto'
import { mkdirSync, readFileSync, writeFileSync } from 'node:fs'
import { dirname } from 'node:path'

export const name = 'proof-harness'
export const inject = ['tools', 'agents', 'sessions']

const REGISTER = 'mcp__teamup__teamup_register'
const STATUS = 'mcp__teamup__teamup_binding_status'
const PREFIX = 'mcp__teamup__'

export function apply(ctx, config = {}) {
  const report = { mode: config.mode, startedAt: Date.now(), chats: [], steps: [] }
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))
  const readState = () => {
    try {
      return JSON.parse(readFileSync(config.statePath, 'utf8'))
    } catch {
      return null
    }
  }
  const write = (extra = {}) => {
    const out = { ...report, ...extra, finishedAt: Date.now() }
    mkdirSync(dirname(config.reportPath), { recursive: true })
    writeFileSync(config.reportPath, JSON.stringify(out, null, 2))
  }
  const summarize = (outcome) => {
    const result = outcome?.result
    if (result === undefined) return { raw: String(outcome) }
    return {
      isError: result.isError === true,
      value: result.value ?? null,
      text: (result.content ?? [])
        .map((block) => (block.type === 'text' ? block.text : `[${block.type}]`))
        .join('\n')
        .slice(0, 1500),
      error: result.error ?? null,
    }
  }
  const callTool = async (agent, name, args) => {
    const input = {
      calls: [{ type: 'tool-call', id: `call-${randomUUID()}`, name, arguments: JSON.stringify(args) }],
      signal: AbortSignal.timeout(60_000),
    }
    if (agent !== undefined) input.agent = agent
    const batch = await ctx.tools.execute(input)
    return summarize(batch.results[0])
  }
  const teamupToolNames = (agent) => ctx.tools.getAll(agent).map((definition) => definition.name).filter((n) => n.startsWith(PREFIX))
  const waitForTools = async (agent, timeoutMs = 60_000) => {
    const deadline = Date.now() + timeoutMs
    let lastError = null
    while (Date.now() < deadline) {
      try {
        const names = teamupToolNames(agent)
        if (names.includes(REGISTER)) return names
      } catch (error) {
        lastError = String(error?.message ?? error)
      }
      await sleep(100)
    }
    throw new Error(`TeamUp tools never appeared for ${agent.id}${lastError === null ? '' : `: ${lastError}`}`)
  }
  const withFactoryRetry = async (operation, label) => {
    const deadline = Date.now() + 60_000
    let lastError
    while (Date.now() < deadline) {
      try {
        return await operation()
      } catch (error) {
        lastError = error
        if (!/no agent factory registered/i.test(String(error?.message ?? error))) throw error
        await sleep(200)
      }
    }
    throw lastError ?? new Error(`${label}: the agent factory never appeared`)
  }
  const openChat = async (sessionId) => {
    const requestedAt = Date.now()
    const handle = await withFactoryRetry(
      () => ctx.agents.create({ sessionId, meta: { cwd: config.cwd } }),
      'create',
    )
    const toolNames = await waitForTools(handle.agent)
    const flushed = await ctx.sessions.flush(handle.agent.session)
    return {
      sessionId,
      handle,
      agent: handle.agent,
      requestedAt,
      toolsReadyMs: Date.now() - requestedAt,
      toolNames,
      flushed,
      allToolCount: ctx.tools.getAll(handle.agent).length,
    }
  }
  const resumeChat = async (sessionId) => {
    const requestedAt = Date.now()
    const handle = await withFactoryRetry(() => ctx.agents.resume({ resumeSessionId: sessionId }), 'resume')
    const toolNames = await waitForTools(handle.agent)
    return { sessionId, handle, agent: handle.agent, requestedAt, toolsReadyMs: Date.now() - requestedAt, toolNames }
  }
  const chatReport = (chat, extra = {}) => ({
    sessionId: chat.sessionId,
    toolsReadyMs: chat.toolsReadyMs,
    toolNames: chat.toolNames,
    ...extra,
  })

  const run = async () => {
    try {
      await sleep(300)
      if (config.mode === 'first') {
        const first = await openChat(config.sessionIds[0])
        const second = await openChat(config.sessionIds[1])
        report.chats.push(chatReport(first), chatReport(second))

        const [registeredFirst, registeredSecond] = await Promise.all([
          callTool(first.agent, REGISTER, { name: 'Proof A', description: 'First throwaway chat.' }),
          callTool(second.agent, REGISTER, { name: 'Proof B', description: 'Second throwaway chat.' }),
        ])
        report.steps.push({ step: 'register-both-at-once', first: registeredFirst, second: registeredSecond })

        report.steps.push({
          step: 'status-each',
          first: await callTool(first.agent, STATUS, {}),
          second: await callTool(second.agent, STATUS, {}),
        })

        report.steps.push({
          step: 'agentless-call-to-a-shared-entry',
          result: await callTool(undefined, REGISTER, { name: 'Proof Agentless', description: 'No chat.' }),
        })

        const flushedBeforeClose = await ctx.sessions.flush(first.agent.session)
        await first.handle.dispose()
        await sleep(1500)
        const afterClose = readState()
        report.steps.push({
          step: 'close-first-chat',
          flushedBeforeClose,
          firstInstance: afterClose?.instances?.find((item) => item.sessionId === first.sessionId) ?? null,
          secondInstance: afterClose?.instances?.find((item) => item.sessionId === second.sessionId) ?? null,
          secondStillHasTools: teamupToolNames(second.agent),
          liveAgents: ctx.agents.list().map((agent) => agent.id),
        })

        const third = await openChat(config.sessionIds[2])
        report.chats.push(chatReport(third))
        report.steps.push({
          step: 'register-third-chat',
          result: await callTool(third.agent, REGISTER, { name: 'Proof C', description: 'Third throwaway chat.' }),
        })
      } else {
        const first = await resumeChat(config.sessionIds[0])
        const second = await resumeChat(config.sessionIds[1])
        report.chats.push(chatReport(first), chatReport(second))
        report.steps.push({
          step: 'status-after-restart',
          first: await callTool(first.agent, STATUS, {}),
          second: await callTool(second.agent, STATUS, {}),
        })
      }
      report.pluginState = readState()
      report.liveAgents = ctx.agents.list().map((agent) => agent.id)
      await sleep(400)
      write({ ok: true })
      process.exit(0)
    } catch (error) {
      report.pluginState = readState()
      write({ ok: false, error: String(error?.stack ?? error) })
      process.exit(1)
    }
  }

  const watchdog = setTimeout(() => {
    write({ ok: false, error: 'watchdog timeout' })
    process.exit(2)
  }, 180_000)
  watchdog.unref?.()
  ctx.effect(() => {
    void run()
  })
}
