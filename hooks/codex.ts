// Codex sessions, read from the session files Codex appends to as it runs
// (`$CODEX_HOME/sessions/YYYY/MM/DD/rollout-*.jsonl`). Nothing here touches `$`: the reducer is pure and
// the watcher takes its file access as an argument, so both are testable directly.
import type { Codex, CodexRun } from '../types'
import { redact, shorten } from './core'

export const DEFAULT_CODEX: Codex = { runs: [], limit: null }

/** How long a finished run stays listed. */
export const KEEP_DONE_MS = 10 * 60_000
/** A turn that has written nothing for this long may have been killed: Codex leaves no mark when it is. */
export const STALL_MS = 5 * 60_000
/** A session file untouched for this long is not read, and an unfinished run in it is dropped. */
export const FORGET_MS = 60 * 60_000
/** How often every recent day folder is listed: a resumed session is written in the folder of the day it began. */
export const SWEEP_MS = 30_000
const SWEEP_DAYS = 30
const CHUNK = 1 << 20
/** The most one `$.fs.read` answers. */
const MAX_READ = 4 << 20
/** The most read in one poll, so a first look at large sessions is spread over several. */
const POLL_BYTES = 8 << 20

type Json = Record<string, unknown>
const obj = (v: unknown): Json => (typeof v === 'object' && v !== null && !Array.isArray(v) ? (v as Json) : {})
const str = (v: unknown) => (typeof v === 'string' ? v : '')
const num = (v: unknown) => (typeof v === 'number' && Number.isFinite(v) ? v : 0)
/** Masked before the cut, so a key the cut would split is masked whole. */
const clean = (s: string, n: number) => shorten(redact(s), n)

// ---------------------------------------------------------------- one session

/** A session as read so far: the run the pane shows, and the calls still waiting for their output. */
export type Session = { run: CodexRun; isHidden: boolean; pending: [string, string][]; limit: Codex['limit'] }

export const newSession = (): Session => ({
  run: {
    id: '', name: '', cwd: '', model: '', effort: '', status: 'idle', startedAt: 0, endedAt: null, ctx: 0, window: 0, out: 0,
    commands: 0, failed: 0, edits: 0, current: '', task: '', tools: [], answer: '',
  },
  isHidden: false,
  pending: [],
  limit: null,
})

/** A window's short name from its length: `5h`, `7d`. */
export const windowLabel = (minutes: number) =>
  minutes <= 0 ? 'limit' : minutes % 1440 === 0 ? `${minutes / 1440}d` : minutes % 60 === 0 ? `${minutes / 60}h` : `${minutes}m`

const QUOTED = /"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|`(?:[^`\\]|\\.)*`/y

/** What a call Codex has just made is doing. Its shell calls are small scripts: `tools.exec_command({cmd:"…"})`. */
export const describeCall = (name: string, input: string): string => {
  if (name === 'apply_patch' || input.includes('apply_patch')) return 'editing files'
  const key = /["']?\b(?:cmd|command)["']?\s*:\s*/.exec(input)
  if (key) {
    QUOTED.lastIndex = key.index + key[0].length
    const quoted = QUOTED.exec(input)?.[0]
    if (quoted) {
      let cmd = quoted.slice(1, -1)
      if (quoted[0] === '"') {
        try {
          cmd = JSON.parse(quoted) as string
        } catch {
          // An escape JSON lacks: shown as written.
        }
      }
      return clean(cmd, 160)
    }
  }
  return clean(name || 'tool', 40)
}

/** A command as typed, out of the shell Codex wraps it in: `["bash", "-lc", "npm test"]`. */
const commandText = (v: unknown) => {
  const argv = Array.isArray(v) ? v.map(str) : []
  return argv.length === 3 && /^-l?c$/.test(argv[1] ?? '') ? (argv[2] ?? '') : argv.join(' ')
}

const textOf = (content: unknown) =>
  (Array.isArray(content) ? content : [])
    .map(c => str(obj(c).text))
    .filter(Boolean)
    .join('\n')

const afterItem = (run: CodexRun, item: Json): CodexRun => {
  const isError = str(item.status) !== '' && str(item.status) !== 'completed'
  const note = (tool: string, text: string) => [...run.tools, { tool, text: clean(text, 160), isError }].slice(-3)
  switch (item.type) {
    case 'UserMessage':
      return { ...run, task: clean(textOf(item.content), 240) || run.task }
    case 'CommandExecution':
      return { ...run, commands: run.commands + 1, failed: run.failed + (isError ? 1 : 0), tools: note('shell', commandText(item.command)) }
    case 'FileChange': {
      const paths = Object.keys(obj(item.changes))
      const names = paths.map(p => p.split(/[\\/]/).pop()).join(', ')
      return { ...run, edits: run.edits + (isError ? 0 : paths.length), tools: note('edit', `edit ${names}`) }
    }
    case 'McpToolCall':
      return { ...run, tools: note('mcp', `${str(item.server)} ${str(item.tool)}`) }
    default:
      return run
  }
}

/** The session after one line of its file. A line that isn't JSON, or of a kind not known here, changes nothing. */
export const applyLine = (s: Session, line: string): Session => {
  let rec: Json
  try {
    rec = obj(JSON.parse(line))
  } catch {
    return s
  }
  const p = obj(rec.payload)
  const at = Date.parse(str(rec.timestamp)) || 0
  const run = s.run
  const calls = (pending: Session['pending'], r: CodexRun = run): Session => ({ ...s, pending, run: { ...r, current: pending[pending.length - 1]?.[1] ?? '' } })

  if (rec.type === 'session_meta') {
    const cwd = str(p.cwd)
    // Codex's own approval reviewer runs as a session too; it is no run of yours.
    const isHidden = obj(obj(p.source).subagent).other === 'guardian'
    return { ...s, isHidden, run: { ...run, id: str(p.id), cwd, name: clean(cwd.split(/[\\/]/).filter(Boolean).pop() ?? 'codex', 60) } }
  }
  if (rec.type === 'turn_context') return { ...s, run: { ...run, model: str(p.model) || run.model, effort: str(p.effort) || run.effort } }
  if (rec.type === 'response_item') {
    const id = str(p.call_id)
    if (p.type === 'custom_tool_call' || p.type === 'function_call') {
      return calls([...s.pending, [id, describeCall(str(p.name), str(p.input) || str(p.arguments))] as [string, string]].slice(-20))
    }
    if (p.type === 'custom_tool_call_output' || p.type === 'function_call_output') return calls(s.pending.filter(c => c[0] !== id))
    return s
  }
  if (rec.type !== 'event_msg') return s
  switch (p.type) {
    case 'task_started':
      return calls([], { ...run, status: 'running', startedAt: at, endedAt: null, answer: '', window: num(p.model_context_window) || run.window })
    case 'task_complete':
      return calls([], { ...run, status: 'done', endedAt: at, answer: clean(str(p.last_agent_message), 400) })
    case 'turn_aborted':
      return calls([], { ...run, status: 'stopped', endedAt: at })
    case 'item_completed':
      return { ...s, run: afterItem(run, obj(p.item)) }
    case 'token_count': {
      const info = obj(p.info)
      const last = obj(info.last_token_usage)
      const primary = obj(obj(p.rate_limits).primary)
      return {
        ...s,
        limit:
          typeof primary.used_percent === 'number'
            ? { label: windowLabel(num(primary.window_minutes)), pct: primary.used_percent, resetsAt: num(primary.resets_at) * 1000 || null, at }
            : s.limit,
        run: {
          ...run,
          ctx: num(last.input_tokens) || run.ctx,
          out: num(obj(info.total_token_usage).output_tokens) || run.out,
          window: num(info.model_context_window) || run.window,
        },
      }
    }
    default:
      return s
  }
}

// ---------------------------------------------------------------- which runs show

/** A run as it stands `now`, its file last written at `writtenAt`; null when it no longer shows. */
export const standing = (run: CodexRun, writtenAt: number, now: number): CodexRun | null => {
  if (run.id === '' || run.status === 'idle') return null
  if (run.status !== 'running') return now - (run.endedAt ?? writtenAt) > KEEP_DONE_MS ? null : run
  const silent = now - writtenAt
  return silent > FORGET_MS ? null : silent > STALL_MS ? { ...run, status: 'stalled' } : run
}

const isUnder = (path: string, root: string) => root !== '' && (path === root || path.startsWith(root.endsWith('/') ? root : `${root}/`))

/** Runs under the project first, then those still going, then the latest started. */
export const orderRuns = (runs: CodexRun[], project: string): CodexRun[] => {
  const rank = (r: CodexRun) => (isUnder(r.cwd, project) ? 0 : 2) + (r.status === 'running' ? 0 : 1)
  return [...runs].sort((a, b) => rank(a) - rank(b) || b.startedAt - a.startedAt)
}

export const isCodexActive = (r: CodexRun) => r.status === 'running'

// ---------------------------------------------------------------- the watcher

export type FileIo = {
  list: (path: string) => Promise<{ name: string; kind: string; size: number; mtimeMs: number }[]>
  read: (path: string, offset: number, length: number) => Promise<string>
  /** The offset, from the range's start, just past its first newline; -1 when it holds none. */
  afterNewline: (path: string, offset: number, length: number) => Promise<number>
}

type Tracked = { session: Session; offset: number; size: number; mtimeMs: number; isSkipping: boolean }

const utf8 = new TextEncoder()
const pad = (n: number) => String(n).padStart(2, '0')
const dayDir = (root: string, ms: number) => {
  const d = new Date(ms)
  return `${root}/${d.getFullYear()}/${pad(d.getMonth() + 1)}/${pad(d.getDate())}`
}

/**
 * Follows the session files under `root`. Each poll reads only what was appended since the last, up to the
 * final whole line, so an offset always stands at the start of a line and never inside a character.
 */
export const watchCodex = (root: string, io: FileIo) => {
  const files = new Map<string, Tracked>()
  let days: string[] = []
  let sweptAt = -Infinity
  const list = (path: string) => io.list(path).catch(() => [])

  const sweep = async () => {
    const found: string[] = []
    const newestFirst = async (path: string) =>
      (await list(path)).filter(x => x.kind !== 'file' && /^\d+$/.test(x.name)).map(x => `${path}/${x.name}`).sort().reverse()
    for (const year of await newestFirst(root)) {
      for (const month of await newestFirst(year)) {
        for (const day of await newestFirst(month)) {
          found.push(day)
          if (found.length >= SWEEP_DAYS) return found
        }
      }
    }
    return found
  }

  /** Reads one file forward; answers the bytes it took. */
  const advance = async (path: string, t: Tracked, budget: number) => {
    let used = 0
    while (t.offset < t.size && used < budget) {
      const left = t.size - t.offset
      if (t.isSkipping) {
        const length = Math.min(left, MAX_READ)
        const past = await io.afterNewline(path, t.offset, length)
        t.offset += past < 0 ? length : past
        t.isSkipping = past < 0
        used += length
        continue
      }
      let length = Math.min(left, CHUNK)
      let text = await io.read(path, t.offset, length)
      used += length
      let end = text.lastIndexOf('\n')
      if (end < 0 && left > length) {
        length = Math.min(left, MAX_READ)
        text = await io.read(path, t.offset, length)
        used += length
        end = text.lastIndexOf('\n')
      }
      if (end < 0) {
        // A line still being written waits for its end; one longer than a read can hold is passed over.
        if (length < MAX_READ) break
        t.isSkipping = true
        continue
      }
      const whole = text.slice(0, end + 1)
      for (const line of whole.split('\n')) if (line) t.session = applyLine(t.session, line)
      t.offset += utf8.encode(whole).length
      if (length === left) break
    }
    return used
  }

  return {
    async poll(now: number, project: string): Promise<Codex> {
      const isSweep = now - sweptAt >= SWEEP_MS
      if (isSweep) {
        days = await sweep()
        sweptAt = now
      }
      const dirs = new Set([dayDir(root, now), dayDir(root, now - 86_400_000), ...(isSweep ? days : [...files.keys()].map(f => f.slice(0, f.lastIndexOf('/'))))])
      for (const dir of dirs) {
        for (const x of await list(dir)) {
          if (x.kind !== 'file' || !x.name.endsWith('.jsonl')) continue
          const path = `${dir}/${x.name}`
          if (now - x.mtimeMs > FORGET_MS) {
            files.delete(path)
            continue
          }
          const t = files.get(path)
          // A file shorter than what was read was rewritten: start it over.
          if (t && x.size >= t.offset) Object.assign(t, { size: x.size, mtimeMs: x.mtimeMs })
          else files.set(path, { session: newSession(), offset: 0, size: x.size, mtimeMs: x.mtimeMs, isSkipping: false })
        }
      }
      const runs: CodexRun[] = []
      let limit: Codex['limit'] = null
      let budget = POLL_BYTES
      const newest = [...files].sort((a, b) => b[1].mtimeMs - a[1].mtimeMs)
      for (const [path, t] of newest) {
        if (t.offset < t.size && budget > 0) {
          // A file that can't be read this time is asked again at the next poll.
          budget -= await advance(path, t, budget).catch(() => 0)
        }
        // Counts from half a file would be wrong ones: a run shows once its file is read up to its last line.
        const isCaughtUp = t.size - t.offset < MAX_READ && !t.isSkipping && (budget > 0 || t.offset >= t.size)
        if (t.session.limit && (!limit || t.session.limit.at > limit.at)) limit = t.session.limit
        const run = isCaughtUp && !t.session.isHidden ? standing(t.session.run, t.mtimeMs, now) : null
        if (run) runs.push(run)
      }
      return { runs: orderRuns(runs, project), limit }
    },
  }
}
