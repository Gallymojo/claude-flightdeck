// Codex session lines, and files in memory to hold them.
import type { FileIo } from '../hooks/codex'

export const T0 = new Date(2026, 11, 30, 12, 0, 0).getTime()
export const rec = (type: string, payload: unknown, at = T0) => JSON.stringify({ timestamp: new Date(at).toISOString(), type, payload })
export const ev = (type: string, more: object = {}, at = T0) => rec('event_msg', { type, ...more }, at)
export const item = (i: object) => ev('item_completed', { item: i })
export const meta = (id: string, cwd: string, source: unknown = 'exec') => rec('session_meta', { id, cwd, source })
export const tokens = (input: number, out: number, pct = 31) =>
  ev('token_count', {
    info: { last_token_usage: { input_tokens: input, output_tokens: 5 }, total_token_usage: { output_tokens: out }, model_context_window: 200_000 },
    rate_limits: { primary: { used_percent: pct, window_minutes: 10_080, resets_at: 1_800_000_000 }, secondary: null },
  })
export const call = (id: string, input: string) => rec('response_item', { type: 'custom_tool_call', call_id: id, name: 'exec', input })
export const output = (id: string) => rec('response_item', { type: 'custom_tool_call_output', call_id: id, output: [] })

export const disk = () => {
  const files = new Map<string, { bytes: Uint8Array; mtimeMs: number }>()
  const reads: number[] = []
  const slice = (path: string, offset: number, length: number) => {
    const f = files.get(path)
    if (!f) throw new Error('ENOENT')
    if (length > 4 << 20) throw new Error('too large')
    reads.push(length)
    return f.bytes.slice(offset, offset + length)
  }
  const io: FileIo = {
    list: async path => {
      const out = new Map<string, { name: string; kind: string; size: number; mtimeMs: number }>()
      for (const [p, f] of files) {
        if (!p.startsWith(`${path}/`)) continue
        const [name = '', ...rest] = p.slice(path.length + 1).split('/')
        out.set(name, rest.length > 0 ? { name, kind: 'directory', size: 0, mtimeMs: 0 } : { name, kind: 'file', size: f.bytes.length, mtimeMs: f.mtimeMs })
      }
      if (out.size === 0) throw new Error('ENOENT')
      return [...out.values()]
    },
    read: async (path, offset, length) => new TextDecoder().decode(slice(path, offset, length)),
    afterNewline: async (path, offset, length) => slice(path, offset, length).indexOf(10) + 1 || -1,
  }
  const write = (path: string, bytes: Uint8Array, mtimeMs: number) => files.set(path, { bytes, mtimeMs })
  const append = (path: string, more: string | Uint8Array, mtimeMs = T0) => {
    const a = files.get(path)?.bytes ?? new Uint8Array()
    const b = typeof more === 'string' ? new TextEncoder().encode(more) : more
    const both = new Uint8Array(a.length + b.length)
    both.set(a)
    both.set(b, a.length)
    write(path, both, mtimeMs)
  }
  return { io, append, write, reads }
}
