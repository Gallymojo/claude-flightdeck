import { expect, test } from 'claude-code/testing'

import { FORGET_MS, KEEP_DONE_MS, STALL_MS, applyLine, describeCall, newSession, orderRuns, standing, watchCodex, windowLabel } from '../hooks/codex'
import { T0, call, disk, ev, item, meta, output, rec, tokens } from './disk'


const read = (...lines: string[]) => lines.reduce(applyLine, newSession())

test('a session is read from its lines: what it is, what it is doing, what it has done', () => {
  const start = [meta('s1', '/w/menu-map'), ev('task_started', { model_context_window: 1000 }), rec('turn_context', { model: 'm-1', effort: 'high' })]
  let s = read(...start, item({ type: 'UserMessage', content: [{ type: 'text', text: 'Map the menu' }] }), call('c1', 'text(await tools.exec_command({cmd:"npm \\"a\\" test"}))'))
  expect([s.run.name, s.run.model, s.run.effort, s.run.status, s.run.task, s.run.current]).toEqual(['menu-map', 'm-1', 'high', 'running', 'Map the menu', 'npm "a" test'])
  s = [
    item({ type: 'CommandExecution', command: ['/usr/bin/bash', '-lc', 'npm test'], status: 'failed', exit_code: 1 }),
    output('c1'),
    item({ type: 'CommandExecution', command: ['/usr/bin/bash', '-lc', 'ls'], status: 'completed', exit_code: 0 }),
    item({ type: 'FileChange', status: 'completed', changes: { '/w/a.ts': {}, '/w/b.ts': {} } }),
    tokens(50_000, 18_000),
  ].reduce(applyLine, s)
  expect([s.run.commands, s.run.failed, s.run.edits, s.run.ctx, s.run.window, s.run.out, s.run.current]).toEqual([2, 1, 2, 50_000, 200_000, 18_000, ''])
  expect(s.run.tools.map(t => `${t.isError ? '!' : ''}${t.text}`)).toEqual(['!npm test', 'ls', 'edit a.ts, b.ts'])
  expect(s.limit && [s.limit.label, s.limit.pct, s.limit.resetsAt]).toEqual(['7d', 31, 1_800_000_000_000])
  s = applyLine(s, ev('task_complete', { last_agent_message: 'All mapped' }, T0 + 5000))
  expect([s.run.status, s.run.endedAt, s.run.answer]).toEqual(['done', T0 + 5000, 'All mapped'])
  s = applyLine(s, ev('task_started', {}, T0 + 9000))
  expect([s.run.status, s.run.startedAt, s.run.endedAt, s.run.answer, s.run.commands]).toEqual(['running', T0 + 9000, null, '', 2])
  expect(applyLine(s, ev('turn_aborted')).run.status).toBe('stopped')
})

test('odd lines change nothing, and Codex\'s own approval reviewer is hidden', () => {
  const s = read(meta('s1', '/w/x'))
  for (const l of ['{"cut', 'null', '[]', '{}', ev('something_new'), ev('token_count', { info: null, rate_limits: null }), item({ type: 'Reasoning' })]) expect(applyLine(s, l).run).toEqual(s.run)
  expect(read(meta('g', '/w', { subagent: { other: 'guardian' } })).isHidden).toBe(true)
  expect(s.isHidden).toBe(false)
})

test('credentials are masked in everything kept', () => {
  const s = read(
    meta('s1', '/w/x'),
    item({ type: 'UserMessage', content: [{ text: 'use password=hunter2 now' }] }),
    call('c', 'tools.exec_command({cmd:"curl --token hunter2 x"})'),
    item({ type: 'CommandExecution', command: ['bash', '-lc', 'API_KEY=hunter2 run'], status: 'completed' }),
    ev('task_complete', { last_agent_message: 'set secret: hunter2' }),
    call('c2', 'tools.exec_command({cmd:"psql postgres://a:hunter2@h/x"})'),
  )
  expect(JSON.stringify(s)).not.toContain('hunter2')
})

test('a call is described by its command, in either spelling, else by its name', () => {
  expect(describeCall('exec', "x({ cmd: 'ls -la' })")).toBe('ls -la')
  expect(describeCall('shell', '{"command":"git status","n":1}')).toBe('git status')
  expect(describeCall('exec', 'tools.apply_patch("*** Begin")')).toBe('editing files')
  expect(describeCall('wait', '{"ms":5}')).toBe('wait')
  expect(describeCall('exec', 'x({cmd:"never closed')).toBe('exec')
  const t0 = Date.now()
  describeCall('exec', 'cmd:"'.repeat(100_000))
  expect(Date.now() - t0).toBeLessThan(500)
  expect([windowLabel(300), windowLabel(10_080), windowLabel(90), windowLabel(0)]).toEqual(['5h', '7d', '90m', 'limit'])
})

test('a finished run stays 10 minutes; a silent one is marked, then dropped', () => {
  const done = read(meta('a', '/w/a'), ev('task_started'), ev('task_complete')).run
  expect(standing(done, T0, T0 + KEEP_DONE_MS)?.status).toBe('done')
  expect(standing(done, T0, T0 + KEEP_DONE_MS + 1)).toBe(null)
  const live = read(meta('b', '/w/b'), ev('task_started')).run
  expect(standing(live, T0, T0 + STALL_MS)?.status).toBe('running')
  expect(standing(live, T0, T0 + STALL_MS + 1)?.status).toBe('stalled')
  expect(standing(live, T0, T0 + FORGET_MS + 1)).toBe(null)
  expect(standing(read(meta('c', '/w/c')).run, T0, T0)).toBe(null)
})

test("this project's runs come first, then running ones, then the newest", () => {
  const run = (id: string, cwd: string, status: 'running' | 'done', startedAt: number) => ({ ...newSession().run, id, cwd, status, startedAt })
  const runs = [run('other', '/x', 'running', 9), run('old', '/w/p', 'done', 1), run('new', '/w/p/sub', 'done', 2), run('live', '/w/p', 'running', 0), run('near', '/w/p2', 'running', 10)]
  expect(orderRuns(runs, '/w/p').map(r => r.id)).toEqual(['live', 'new', 'old', 'near', 'other'])
})

// ---------------------------------------------------------------- the watcher, over files in memory

const TODAY = '/c/sessions/2026/12/30'
const cmd = `${item({ type: 'CommandExecution', command: ['bash', '-lc', 'ls'], status: 'completed' })}\n`

test('only what was appended is read, and a line or character cut mid-write waits for its end', async () => {
  const d = disk()
  const f = `${TODAY}/rollout-a.jsonl`
  d.append(f, `${meta('a', '/w/añb')}\n${ev('task_started')}\n`)
  const w = watchCodex('/c/sessions', d.io)
  expect((await w.poll(T0, '')).runs.map(r => [r.name, r.commands])).toEqual([['añb', 0]])
  const line = new TextEncoder().encode(`${item({ type: 'UserMessage', content: [{ text: 'día' }] })}\n`)
  const cut = line.indexOf(0xc3) + 1 // between the two bytes of í
  d.append(f, line.slice(0, cut))
  expect((await w.poll(T0 + 2000, '')).runs[0]?.task).toBe('')
  d.append(f, line.slice(cut))
  d.append(f, cmd)
  const before = d.reads.length
  const r = (await w.poll(T0 + 4000, '')).runs[0]
  expect([r?.task, r?.commands]).toEqual(['día', 1])
  expect(d.reads.slice(before)).toEqual([line.length + cmd.length])
  await w.poll(T0 + 6000, '')
  expect(d.reads.length).toBe(before + 1) // nothing new: nothing read
})

test('a session resumed from an earlier day is found, one left alone for an hour is not read', async () => {
  const d = disk()
  d.append('/c/sessions/2026/12/02/rollout-old.jsonl', `${meta('old', '/w/old')}\n${ev('task_started')}\n`)
  d.append('/c/sessions/2026/12/01/rollout-gone.jsonl', `${meta('gone', '/w/gone')}\n${ev('task_started')}\n`, T0 - FORGET_MS - 1)
  d.append(`${TODAY}/notes.txt`, 'x')
  const w = watchCodex('/c/sessions', d.io)
  expect((await w.poll(T0, '')).runs.map(r => r.id)).toEqual(['old'])
  expect((await w.poll(T0 + 2000, '')).runs.map(r => r.id)).toEqual(['old'])
  expect(d.reads.length).toBe(1)
})

test('a line too long to read is passed over, a long one is read, and a rewritten file starts over', async () => {
  const d = disk()
  const f = `${TODAY}/rollout-a.jsonl`
  d.append(f, `${meta('a', '/w/a')}\n${ev('task_started')}\n${ev('junk', { x: 'é'.repeat(2_600_000) })}\n${cmd}${ev('junk', { x: 'y'.repeat(2_000_000) })}\n${cmd}`)
  const w = watchCodex('/c/sessions', d.io)
  let runs = (await w.poll(T0, '')).runs
  for (let i = 1; i < 5 && runs[0]?.commands !== 2; i += 1) {
    // Until the file is read to its end, no half-counted run shows.
    expect(runs).toEqual([])
    runs = (await w.poll(T0 + i * 2000, '')).runs
  }
  expect(runs.map(r => r.commands)).toEqual([2])
  d.write(f, new TextEncoder().encode(`${meta('b', '/w/b')}\n${ev('task_started')}\n`), T0)
  expect((await w.poll(T0 + 20_000, '')).runs.map(r => [r.id, r.commands])).toEqual([['b', 0]])
})

test('with no Codex folder there is nothing to show', async () => {
  expect(await watchCodex('/none', disk().io).poll(T0, '')).toEqual({ runs: [], limit: null })
})
