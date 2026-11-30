import { describe, expect, it, vi } from 'vitest'
import type { RetryDraft } from '../haitun-agent/model'
import { WorkspaceFileError, type readWorkspaceFile } from './api'
import { restoreRetryAttachments, submitBlockedReason, type UnresolvedAttachment } from './retryAttachments'

const att = (name: string) => ({ upload_id: name.padEnd(32, '0'), name, path: `/up/${name}` })

function reader(map: Record<string, () => unknown>): typeof readWorkspaceFile {
  return (async (path: string) => {
    const make = map[path]
    if (!make) throw new Error(`unexpected read ${path}`)
    return make()
  }) as unknown as typeof readWorkspaceFile
}

describe('restoreRetryAttachments', () => {
  it('keeps the readable file and names why each other one is unresolved', async () => {
    const draft: RetryDraft = {
      text: 'send these',
      attachments: [att('ok.txt'), att('swapped.pdf'), att('gone.png')],
      needs_reselect: true,
    }
    const read = reader({
      '/up/ok.txt': () => ({ name: 'ok.txt', data: btoa('hello'), path: '/up/ok.txt' }),
      '/up/swapped.pdf': () => {
        throw new WorkspaceFileError('changed', 'upload_changed', 409)
      },
      '/up/gone.png': () => {
        throw new WorkspaceFileError('gone', 'upload_missing', 404)
      },
    })

    const out = await restoreRetryAttachments(draft, 's1', read)

    expect(out.files.map((f) => f.name)).toEqual(['ok.txt'])
    expect(out.unresolved.map((u) => u.reason)).toEqual(['changed', 'missing', 'reselect'])
    expect(out.unresolved.slice(0, 2).map((u) => u.name)).toEqual(['swapped.pdf', 'gone.png'])
  })

  it('passes the session id so the Gateway can authorize the upload', async () => {
    const read = vi.fn(async () => ({ name: 'a', data: btoa('x'), path: '/up/a' }))
    await restoreRetryAttachments(
      { text: '', attachments: [att('a')], needs_reselect: false },
      'card-7',
      read as unknown as typeof readWorkspaceFile,
    )
    expect(read).toHaveBeenCalledWith('/up/a', 'card-7')
  })

  it('never drops an attachment silently: forbidden, oversize and network errors are unresolved too', async () => {
    const draft: RetryDraft = {
      text: '',
      attachments: [att('a'), att('b'), att('c')],
      needs_reselect: false,
    }
    const read = reader({
      '/up/a': () => {
        throw new WorkspaceFileError('no', 'forbidden', 403)
      },
      '/up/b': () => {
        throw new WorkspaceFileError('big', 'unknown', 413)
      },
      '/up/c': () => {
        throw new TypeError('Failed to fetch')
      },
    })
    const out = await restoreRetryAttachments(draft, 's1', read)
    expect(out.files).toEqual([])
    expect(out.unresolved.map((u) => u.name)).toEqual(['a', 'b', 'c'])
    // Only a 403 is "forbidden"; an oversize or unreachable file just has to be picked again.
    expect(out.unresolved.map((u) => u.reason)).toEqual(['forbidden', 'reselect', 'reselect'])
  })

  it('is empty when nothing was attached and nothing needs reselecting', async () => {
    const out = await restoreRetryAttachments({ text: 't', attachments: [], needs_reselect: false }, 's1', reader({}))
    expect(out).toEqual({ files: [], unresolved: [] })
  })

  it('reports a lone reselect when the backend lost every attachment', async () => {
    const out = await restoreRetryAttachments({ text: 't', attachments: [], needs_reselect: true }, 's1', reader({}))
    expect(out.files).toEqual([])
    expect(out.unresolved).toEqual([{ name: '', reason: 'reselect' }])
  })
})

describe('submitBlockedReason', () => {
  const pending: UnresolvedAttachment[] = [{ name: 'a.pdf', reason: 'changed' }]

  it('is non-null for a card with unresolved attachments', () => {
    expect(submitBlockedReason('c1', { c1: pending })).toBe('chat.attachmentUnresolved.blocked')
  })

  it('is null for other cards and for an emptied list', () => {
    expect(submitBlockedReason('c2', { c1: pending })).toBeNull()
    expect(submitBlockedReason('c1', { c1: [] })).toBeNull()
    expect(submitBlockedReason('c1', {})).toBeNull()
  })
})
