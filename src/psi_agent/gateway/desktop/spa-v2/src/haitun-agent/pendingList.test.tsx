/** The "Needs your input" list: one row per waiting question, click to answer, sent as a normal chat message.
 *
 * @vitest-environment jsdom
 */

import '@testing-library/jest-dom/vitest'

import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { LanguageProvider } from '../i18n'
import type { Task } from './model'
import { PendingList } from './PendingList'
import { pendingEntries } from './taskSignals'
import { buildPendingAnswerMessage } from '../services/sessionBridge'

afterEach(cleanup)

const task = (overrides: Partial<Task> = {}): Task => ({
  id: 's1',
  title: 'Report',
  shortTitle: 'Report',
  category: 'ws',
  summary: '',
  progress: 0,
  status: 'attention',
  statusLabel: '待您处理',
  eta: '',
  updated: '',
  accent: '#000',
  workspace: 'ws-1',
  agentId: '/packs/a',
  agentMissing: false,
  deliverables: [],
  newDeliverables: [],
  deliverablePaths: {},
  deliveryState: 'none',
  steps: [],
  attentions: [
    { run_id: 'run-a', request_id: 'req-a', question: 'Who is the owner?', created_at: '2026-11-01T00:00:00+00:00' },
    { run_id: 'run-b', request_id: 'req-b', question: 'Which region?', created_at: '2026-11-02T00:00:00+00:00' },
  ],
  ...overrides,
})

function renderList(tasks: Task[], onAnswer = vi.fn(), busy: string[] = []) {
  render(
    <LanguageProvider>
      <PendingList tasks={tasks} busyTaskIds={busy} onAnswer={onAnswer} />
    </LanguageProvider>,
  )
  return onAnswer
}

describe('PendingList', () => {
  it('lists one row per waiting question, in order', () => {
    renderList([task()])
    const rows = screen.getAllByTestId('pending-item')
    expect(rows).toHaveLength(2)
    expect(rows[0]).toHaveTextContent('Who is the owner?')
    expect(rows[1]).toHaveTextContent('Which region?')
  })

  it('sends the answer for the clicked item only', () => {
    // A lone session on the workspace, with the resume tool confirmed by the Gateway.
    const onAnswer = renderList([task({ methodResume: true })])
    const rows = screen.getAllByTestId('pending-item')
    fireEvent.click(rows[0].querySelector('button.pending-open') as HTMLElement)
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Lin' } })
    fireEvent.click(screen.getByRole('button', { name: '提交回答' }))

    expect(onAnswer).toHaveBeenCalledTimes(1)
    const [sent, message] = onAnswer.mock.calls[0]
    expect(sent.id).toBe('s1')
    expect(message).toContain('run_id=run-a')
    expect(message).toContain('request_id=req-a')
    expect(message).toContain('Lin')
    expect(message).not.toContain('req-b')
    expect(message).toBe('[pending-answer] run_id=run-a request_id=req-a\n```answer\nLin\n```')
    // The second item is still listed and untouched.
    expect(screen.getAllByTestId('pending-item')[1]).toHaveTextContent('Which region?')
  })

  it('does not submit an empty answer', () => {
    const onAnswer = renderList([task()])
    fireEvent.click(screen.getAllByTestId('pending-item')[0].querySelector('button.pending-open') as HTMLElement)
    fireEvent.click(screen.getByRole('button', { name: '提交回答' }))
    expect(onAnswer).not.toHaveBeenCalled()
  })

  it('blocks answering while that session has a turn running', () => {
    const onAnswer = renderList([task()], vi.fn(), ['s1'])
    fireEvent.click(screen.getAllByTestId('pending-item')[0].querySelector('button.pending-open') as HTMLElement)
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Lin' } })
    expect(screen.getByRole('button', { name: '提交回答' })).toBeDisabled()
    expect(onAnswer).not.toHaveBeenCalled()
  })
})

describe('pendingEntries', () => {
  it('counts every question plus attention tasks that have none (missing pack)', () => {
    const entries = pendingEntries([
      task(),
      task({ id: 's2', attentions: [] }),
      task({ id: 's3', status: 'working', attentions: [] }),
    ])
    expect(entries.map((e) => e.kind)).toEqual(['question', 'question', 'task'])
  })
})

describe('pendingEntries across sessions', () => {
  it('lists a shared-workspace question once', () => {
    const entries = pendingEntries([task({ id: 's1' }), task({ id: 's2' })])
    const questions = entries.filter((e) => e.kind === 'question')
    expect(questions).toHaveLength(2)
  })

  it('keeps the same question ids on a different workspace as separate rows', () => {
    const entries = pendingEntries([task({ id: 's1' }), task({ id: 's2', workspace: 'ws-2' })])
    expect(entries.filter((e) => e.kind === 'question')).toHaveLength(4)
  })

  it('keeps a question that only a sibling session carries', () => {
    const extra = { run_id: 'run-c', request_id: 'req-c', question: 'Which team?' }
    const entries = pendingEntries([
      task({ id: 's1' }),
      task({ id: 's2', attentions: [...(task().attentions ?? []), extra] }),
    ])
    expect(entries.filter((e) => e.kind === 'question')).toHaveLength(3)
  })

  it('still shows an attention task without questions once per task', () => {
    const entries = pendingEntries([task({ id: 's1', attentions: [] }), task({ id: 's2', attentions: [] })])
    expect(entries.map((e) => e.kind)).toEqual(['task', 'task'])
  })
})

describe('answer target', () => {
  const PACK_A = '/packs/a'
  const PACK_Z = '/packs/z'
  /** Questions as the Gateway lists them for a run started by *session* running *pack*. */
  const startedBy = (session: string | undefined, pack: string | undefined) =>
    (task().attentions ?? []).map((q) => ({
      ...q,
      ...(session ? { origin_session_id: session } : {}),
      ...(pack ? { origin_agent: pack } : {}),
    }))
  const firstRow = (entries: ReturnType<typeof pendingEntries>) => {
    const row = entries.find((e) => e.kind === 'question')
    if (row?.kind !== 'question') throw new Error('no question row')
    return row
  }

  it('prefers the session that started the run when it is usable', () => {
    const a = task({ id: 'a', attentions: startedBy('b', PACK_A) })
    const b = task({ id: 'b', attentions: startedBy('b', PACK_A) })
    const row = firstRow(pendingEntries([a, b]))
    expect(row.task.id).toBe('b')
    expect(row.blocked).toBeUndefined()
  })

  it('skips a pinned sibling whose pack is missing and answers through the origin session', () => {
    const attentions = startedBy('good', PACK_A)
    const broken = task({ id: 'pinned-broken', agentMissing: true, agentId: '/packs/gone', attentions })
    const good = task({ id: 'good', attentions })
    const row = firstRow(pendingEntries([broken, good]))
    expect(row.task.id).toBe('good')
    expect(row.blocked).toBeUndefined()
  })

  it('falls back only to a session running the origin pack when the origin session is broken', () => {
    const attentions = startedBy('origin', PACK_A)
    const originBroken = task({ id: 'origin', agentMissing: true, agentId: PACK_A, attentions })
    const otherPack = task({ id: 'other-pack', agentId: PACK_Z, attentions })
    const samePack = task({ id: 'same-pack', agentId: PACK_A, methodResume: true, attentions })
    const row = firstRow(pendingEntries([originBroken, otherPack, samePack]))
    expect(row.task.id).toBe('same-pack')
    expect(row.blocked).toBeUndefined()
  })

  it('does not hand the answer to a usable session with a different pack (it may lack the resume tool)', () => {
    const attentions = startedBy('origin', PACK_A)
    const originBroken = task({ id: 'origin', agentMissing: true, agentId: PACK_A, attentions })
    const otherPack = task({ id: 'other-pack', agentId: PACK_Z, attentions })
    const row = firstRow(pendingEntries([originBroken, otherPack]))
    expect(row.blocked).toBe('no-usable-session')
  })

  it('is blocked when the origin session was deleted and nobody runs its pack', () => {
    const row = firstRow(pendingEntries([task({ id: 'x', agentId: PACK_Z, attentions: startedBy('gone', PACK_A) })]))
    expect(row.blocked).toBe('no-usable-session')
  })

  it('is blocked when every session on the workspace has a missing pack', () => {
    const attentions = startedBy('x', PACK_A)
    const row = firstRow(
      pendingEntries([
        task({ id: 'x', agentMissing: true, attentions }),
        task({ id: 'y', agentMissing: true, attentions }),
      ]),
    )
    expect(row.blocked).toBe('no-usable-session')
  })

  describe('legacy runs without recorded provenance', () => {
    const legacy = () => startedBy(undefined, undefined)

    it('uses the only usable session when the Gateway confirms it has the resume tool', () => {
      const attentions = legacy()
      const broken = task({ id: 'broken', agentMissing: true, attentions })
      const only = task({ id: 'only', methodResume: true, attentions })
      const row = firstRow(pendingEntries([broken, only]))
      expect(row.task.id).toBe('only')
      expect(row.blocked).toBeUndefined()
    })

    it('does not route to the only usable session when its pack lacks the resume tool', () => {
      const row = firstRow(pendingEntries([task({ id: 'only', methodResume: false, attentions: legacy() })]))
      expect(row.blocked).toBe('open-original-task')
    })

    it('does not route to the only usable session when the tool cannot be verified', () => {
      // `methodResume` absent: an older Gateway, or a session that is not serving right now.
      const row = firstRow(pendingEntries([task({ id: 'only', attentions: legacy() })]))
      expect(row.blocked).toBe('open-original-task')
    })

    it('asks the user to open the original task when several sessions could take it', () => {
      const attentions = legacy()
      const row = firstRow(
        pendingEntries([
          task({ id: 'a', methodResume: true, attentions }),
          task({ id: 'b', methodResume: true, attentions }),
        ]),
      )
      expect(row.blocked).toBe('open-original-task')
    })

    it('is blocked as unusable when none can take it', () => {
      const row = firstRow(pendingEntries([task({ id: 'a', agentMissing: true, attentions: legacy() })]))
      expect(row.blocked).toBe('no-usable-session')
    })

    it('shows the open-the-original-task reason and disables submit for an unverified lone session', () => {
      const onAnswer = renderList([task({ id: 'only', attentions: legacy() })])
      fireEvent.click(screen.getAllByTestId('pending-item')[0].querySelector('button.pending-open') as HTMLElement)
      fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Lin' } })
      expect(screen.getByRole('button', { name: '提交回答' })).toBeDisabled()
      expect(screen.getByText(/打开最初发起这个流程的任务/)).toBeTruthy()
      expect(onAnswer).not.toHaveBeenCalled()
    })
  })

  it('does not hand a run with provenance to a same-pack session that lacks the tool', () => {
    // The pack identity matches but the Gateway says the live session has no resume tool.
    const attentions = startedBy('origin', PACK_A)
    const originBroken = task({ id: 'origin', agentMissing: true, agentId: PACK_A, attentions })
    const samePackNoTool = task({ id: 'same-pack', agentId: PACK_A, methodResume: false, attentions })
    expect(firstRow(pendingEntries([originBroken, samePackNoTool])).blocked).toBe('no-usable-session')
  })

  it('sends the answer through the origin session, not the pinned broken one', () => {
    const attentions = startedBy('good', PACK_A)
    const onAnswer = renderList([
      task({ id: 'pinned-broken', agentMissing: true, agentId: '/packs/gone', attentions }),
      task({ id: 'good', attentions }),
    ])
    fireEvent.click(screen.getAllByTestId('pending-item')[0].querySelector('button.pending-open') as HTMLElement)
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Lin' } })
    fireEvent.click(screen.getByRole('button', { name: '提交回答' }))
    expect(onAnswer).toHaveBeenCalledTimes(1)
    expect(onAnswer.mock.calls[0][0].id).toBe('good')
  })

  it('cannot submit when no session can take the answer, and says why', () => {
    const attentions = startedBy('x', PACK_A)
    const onAnswer = renderList([
      task({ id: 'x', agentMissing: true, attentions }),
      task({ id: 'y', agentMissing: true, attentions }),
    ])
    fireEvent.click(screen.getAllByTestId('pending-item')[0].querySelector('button.pending-open') as HTMLElement)
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Lin' } })
    expect(screen.getByRole('button', { name: '提交回答' })).toBeDisabled()
    expect(screen.getByText(/没有可用的会话/)).toBeTruthy()
    expect(onAnswer).not.toHaveBeenCalled()
  })

  it('tells the user to open the original task for an ambiguous legacy run', () => {
    const attentions = startedBy(undefined, undefined)
    const onAnswer = renderList([task({ id: 'a', attentions }), task({ id: 'b', attentions })])
    fireEvent.click(screen.getAllByTestId('pending-item')[0].querySelector('button.pending-open') as HTMLElement)
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Lin' } })
    expect(screen.getByRole('button', { name: '提交回答' })).toBeDisabled()
    expect(screen.getByText(/打开最初发起这个流程的任务/)).toBeTruthy()
    expect(onAnswer).not.toHaveBeenCalled()
  })
})

describe('buildPendingAnswerMessage', () => {
  const ref = { run_id: 'r', request_id: 'q' }

  it('wraps the answer in a fenced block under the fixed first line', () => {
    expect(buildPendingAnswerMessage(ref, ' Lin ')).toBe('[pending-answer] run_id=r request_id=q\n```answer\nLin\n```')
  })

  it('keeps a multiline answer with blank lines inside the block', () => {
    const answer = 'Line one\n\nLine three after a blank line\n\n\nand another'
    const message = buildPendingAnswerMessage(ref, answer)
    expect(message).toBe('[pending-answer] run_id=r request_id=q\n```answer\n' + answer + '\n```')
  })

  it('uses a longer fence when the answer itself contains a code fence', () => {
    const answer = 'See:\n```js\nx()\n```\nthanks'
    const message = buildPendingAnswerMessage(ref, answer)
    expect(message.split('\n')[1]).toBe('````answer')
    expect(message.endsWith('\n````')).toBe(true)
    expect(message).toContain(answer)
  })

  it('is still recognisable after the Session appends its per-turn context block', () => {
    const sent = buildPendingAnswerMessage(ref, 'Lin')
    const received = sent + '\n\n## Current Date & Time (THIS TURN)\nDate: 2026-11-22'
    const fenced = received.split('\n```answer\n')[1].split('\n```')[0]
    expect(fenced).toBe('Lin')
  })
})
