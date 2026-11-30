import { describe, expect, it } from 'vitest'
import type { Task } from '../haitun-agent/model'
import {
  extractSendPaths,
  historyToChat,
  historyToDeliverables,
  applySessionAttention,
  markMissingPack,
  sessionToTask,
  titleFromHistoryMessages,
  withCompletedTurn,
  withDeliverables,
  withTodoProgress,
} from './sessionBridge'
import type { SessionInfo } from './api'

const baseTask = (): Task => ({
  id: 's1',
  title: 't',
  shortTitle: 't',
  category: 'ws',
  summary: 's',
  progress: 12,
  status: 'working',
  statusLabel: '进行中',
  eta: '进行中',
  updated: 'x',
  accent: '#007bff',
  deliverables: [],
  newDeliverables: [],
  deliverablePaths: {},
  deliveryState: 'none',
  turnSettled: false,
  todoItems: [],
  steps: [
    { label: '理解目标与上下文', state: 'done' },
    { label: '推进中', state: 'working' },
    { label: '产出与确认', state: 'waiting' },
  ],
})

describe('historyToChat', () => {
  it('maps roles and strips transfer markers', () => {
    expect(
      historyToChat([
        { role: 'user', text: '看图\n[RECV:/tmp/a.png]' },
        { role: 'assistant', text: '好的\n[SEND:/tmp/out.md]' },
      ]),
    ).toEqual([
      { role: 'user', text: '看图' },
      { role: 'agent', text: '好的' },
    ])
  })

  it('attaches file stubs from sends for reload preview', () => {
    expect(
      historyToChat([
        {
          role: 'assistant',
          text: '写好了',
          sends: ['/ws/reports/out.md', '/ws/reports/out.md'],
        },
      ]),
    ).toEqual([
      {
        role: 'agent',
        text: '写好了',
        files: [{ name: 'out.md', data: '', path: '/ws/reports/out.md' }],
      },
    ])
  })

  it('rehydrates an upload as an empty-data stub that still carries its path (after a restart)', () => {
    // After a Gateway restart the SPA holds no bytes; the chip must keep the path so a
    // click can ask ``GET /workspace/file`` and, on failure, say why.
    const [bubble] = historyToChat([
      { role: 'user', text: '看图', recvs: ['/Users/u/Downloads/.psi/2026-11-11/abc/a.pdf'] },
    ])
    expect(bubble?.files).toEqual([
      { name: 'a.pdf', data: '', path: '/Users/u/Downloads/.psi/2026-11-11/abc/a.pdf' },
    ])
  })

  it('attaches file stubs from user recvs (upload chips survive refresh)', () => {
    expect(
      historyToChat([
        {
          role: 'user',
          text: '看图',
          recvs: ['/Downloads/.psi/a.png', '/Downloads/.psi/a.png'],
        },
        { role: 'assistant', text: '收到' },
        {
          role: 'user',
          text: '',
          recvs: ['/tmp/only.pdf'],
        },
      ]),
    ).toEqual([
      {
        role: 'user',
        text: '看图',
        files: [{ name: 'a.png', data: '', path: '/Downloads/.psi/a.png' }],
      },
      { role: 'agent', text: '收到' },
      {
        role: 'user',
        text: '',
        files: [{ name: 'only.pdf', data: '', path: '/tmp/only.pdf' }],
      },
    ])
  })

  it('keeps assistant SEND-only chip rows (DeepSeek-style)', () => {
    expect(
      historyToChat([
        { role: 'user', text: '导出' },
        { role: 'assistant', text: '', sends: ['/ws/only.html'] },
      ]),
    ).toEqual([
      { role: 'user', text: '导出' },
      {
        role: 'agent',
        text: '',
        files: [{ name: 'only.html', data: '', path: '/ws/only.html' }],
      },
    ])
  })

  it('drops schedule.silent and empty rows', () => {
    expect(
      historyToChat([
        { role: 'user', text: '# Heartbeat', kind: 'schedule.silent' },
        { role: 'assistant', text: 'HEARTBEAT_OK', kind: 'schedule.silent' },
        // Raw marker text without ``recvs`` (Gateway never emits this after strip).
        { role: 'user', text: '[RECV:/x]' },
        { role: 'assistant', text: '日报', kind: 'schedule.display' },
        { role: 'user', text: '你好' },
      ]),
    ).toEqual([
      { role: 'agent', text: '日报' },
      { role: 'user', text: '你好' },
    ])
  })

  it('coalesces consecutive assistant rows keeping only the last prose', () => {
    expect(
      historyToChat([
        { role: 'user', text: '做剧本杀包' },
        { role: 'assistant', text: 'Step 2 ✅ 开场与规则说明' },
        { role: 'assistant', text: 'Step 3 ✅ 角色卡对照表' },
        {
          role: 'assistant',
          text: 'Step 4 ✅ 生成 .docx 并交付',
          sends: ['/ws/pack.docx'],
        },
        {
          role: 'assistant',
          text: 'write_word 的工具结果和实际写入不一致，我直接用 Python 生成文件。',
        },
        { role: 'user', text: '再改一版' },
        { role: 'assistant', text: '好的' },
      ]),
    ).toEqual([
      { role: 'user', text: '做剧本杀包' },
      {
        role: 'agent',
        text: 'write_word 的工具结果和实际写入不一致，我直接用 Python 生成文件。',
        files: [{ name: 'pack.docx', data: '', path: '/ws/pack.docx' }],
      },
      { role: 'user', text: '再改一版' },
      { role: 'agent', text: '好的' },
    ])
  })

  it('merges consecutive assistant reasoning for expandable thinking', () => {
    expect(
      historyToChat([
        {
          role: 'assistant',
          text: 'Step 1',
          reasoning: '先读文件',
        },
        {
          role: 'assistant',
          text: '最终回复',
          reasoning: '再总结',
        },
      ]),
    ).toEqual([
      {
        role: 'agent',
        text: '最终回复',
        reasoning: '先读文件\n再总结',
      },
    ])
  })

  it('maps structured tools separately from reasoning', () => {
    expect(
      historyToChat([
        {
          role: 'assistant',
          text: '完成了',
          reasoning: '先列目录再读文件',
          tools: [
            { name: 'list_dir', arguments: '{"path": "."}' },
            { name: 'read', arguments: '{"path": "a.md"}' },
          ],
        },
      ]),
    ).toEqual([
      {
        role: 'agent',
        text: '完成了',
        reasoning: '先列目录再读文件',
        tools: ['浏览 `.`', '读取 `a.md`'],
      },
    ])
  })

  it('projects created_at / thinking_ms and prefers later values when coalescing', () => {
    expect(
      historyToChat([
        {
          role: 'user',
          text: 'hi',
          created_at: '2026-09-12T01:00:00.000Z',
        },
        {
          role: 'assistant',
          text: 'step',
          created_at: '2026-09-12T01:00:01.000Z',
          thinking_ms: 1000,
        },
        {
          role: 'assistant',
          text: 'final',
          created_at: '2026-09-12T01:00:05.000Z',
          thinking_ms: 5000,
        },
      ]),
    ).toEqual([
      { role: 'user', text: 'hi', createdAt: '2026-09-12T01:00:00.000Z' },
      {
        role: 'agent',
        text: 'final',
        createdAt: '2026-09-12T01:00:05.000Z',
        thinkingMs: 5000,
      },
    ])
  })
})

describe('historyToDeliverables', () => {
  it('collects unique basenames and paths from sends', () => {
    expect(
      historyToDeliverables([
        { role: 'assistant', text: 'ok', sends: ['/ws/a.md', '/other/a.md'] },
        { role: 'assistant', text: '', sends: ['/ws/b.html'] },
        { role: 'user', text: 'hi', sends: ['/ws/ignore.md'] },
      ]),
    ).toEqual({
      names: ['a.md', 'b.html'],
      paths: { 'a.md': '/other/a.md', 'b.html': '/ws/b.html' },
    })
  })
})

describe('extractSendPaths', () => {
  it('parses plain and space-padded SEND markers', () => {
    expect(
      extractSendPaths('ok\n[SEND:/ws/a.md]\n[ SEND:C:/docs/b.html ]'),
    ).toEqual(['/ws/a.md', 'C:/docs/b.html'])
  })

  it('parses lowercase SEND markers', () => {
    expect(
      extractSendPaths('ok\n[Send:/ws/a.md]\n[send: C:/docs/b.html ]'),
    ).toEqual(['/ws/a.md', 'C:/docs/b.html'])
  })
})

describe('withTodoProgress (via layered resolver)', () => {
  it('streaming without todos → 正在处理 (activity)', () => {
    const next = withTodoProgress(baseTask(), [], { streaming: true, turnSettled: false })
    expect(next.phase).toBe('advance')
    expect(next.hasTodoTrack).toBe(false)
    expect(next.progressIndeterminate).toBe(true)
    expect(next.steps).toEqual([{ label: '正在处理', state: 'working' }])
  })

  it('maps todo in_progress to checklist + N/M', () => {
    const next = withTodoProgress(
      baseTask(),
      [
        { id: '1', content: '调研', status: 'completed' },
        { id: '2', content: '写方案', status: 'in_progress' },
        { id: '3', content: '评审', status: 'pending' },
        { id: 'x', content: '废弃', status: 'cancelled' },
      ],
      { streaming: true, turnSettled: false },
    )
    expect(next.phase).toBe('advance')
    expect(next.hasTodoTrack).toBe(true)
    expect(next.progressLabel).toBe('2/3')
    expect(next.steps).toEqual([
      { label: '调研', state: 'done' },
      { label: '写方案', state: 'working' },
      { label: '评审', state: 'waiting' },
    ])
    expect(next.progress).toBe(33)
  })

  it('all todos done while streaming → deliver', () => {
    const next = withTodoProgress(
      baseTask(),
      [
        { id: '1', content: 'a', status: 'completed' },
        { id: '2', content: 'b', status: 'completed' },
      ],
      { streaming: true, turnSettled: false },
    )
    expect(next.phase).toBe('deliver')
    expect(next.steps.at(-1)?.state).toBe('working')
    expect(next.steps.at(-1)?.label).toBe('产出与确认')
  })
})

describe('withCompletedTurn', () => {
  it('settles to done and keeps deliverable progress', () => {
    const withFile = withDeliverables(baseTask(), ['game.html'], { streaming: true })
    const next = withCompletedTurn(withFile, { summary: '已交付智斗游戏 HTML' })
    expect(next.phase).toBe('done')
    expect(next.turnSettled).toBe(true)
    expect(next.steps.every((s) => s.state === 'done')).toBe(true)
    expect(next.progress).toBe(100)
  })
})

describe('titleFromHistoryMessages', () => {
  it('uses the first user message (DeepSeek-style), not the last', () => {
    expect(
      titleFromHistoryMessages([
        { role: 'user', text: '帮我概括一下这个项目的目标和现状' },
        { role: 'user', text: '介绍一下你的功能，简短一点说' },
        { role: 'agent', text: '…' },
      ]),
    ).toBe('帮我概括一下这个项目的目标和现状')
  })

  it('falls back to default when history has no user text', () => {
    expect(titleFromHistoryMessages([{ role: 'agent', text: '你好' }])).toBe('新任务')
  })

  it('marks a missing recorded pack as attention and names the path', () => {
    const session: SessionInfo = {
      id: 's1',
      ai_id: 'ai',
      workspace: 'ws',
      channel_socket: 'sock',
      agent: 'D:/gone-pack',
      agent_missing: true,
    }
    const task = sessionToTask(session, '标题', { status: 'working', summary: '已恢复' })
    expect(task.status).toBe('attention')
    expect(task.summary).toContain('D:/gone-pack')
    expect(task.summary).toContain('没有换成默认包')
    const kept = markMissingPack(baseTask(), session, 'zh-CN')
    expect(kept.status).toBe('attention')
    expect(kept.summary).toContain('D:/gone-pack')
  })

  it('uses the first sentence of a long first user message (capped at 30)', () => {
    expect(
      titleFromHistoryMessages([
        {
          role: 'user',
          text: '目前你的前端有一个待您处理功能，该功能根据你的代码，它在什么时候会显示有待您处理事项？',
        },
      ]),
    ).toBe('目前你的前端有一个待您处理功能，该功能根据你的代码，它在什么')
  })
})

describe('sessionToTask attention', () => {
  const session = {
    id: 's1',
    ai_id: 'ai',
    workspace: 'D:/work',
    channel_socket: 'sock',
    attention: { run_id: 'a', request_id: 'req-a', question: 'Which file?' },
  }

  it('maps a waiting question onto attention without an explicit status', () => {
    const task = sessionToTask(session, 'Report')
    expect(task.status).toBe('attention')
    expect(task.summary).toBe('Which file?')
  })

  it('keeps an explicit working status for a task created in this tab', () => {
    const task = sessionToTask(session, 'Report', { status: 'working', summary: 'started' })
    expect(task.status).toBe('working')
    expect(task.summary).toBe('started')
  })
})

describe('sessionToTask attentions list', () => {
  const session = {
    id: 's1',
    ai_id: 'ai',
    workspace: 'D:/work',
    channel_socket: 'sock',
    attention: { run_id: 'a', request_id: 'req-a', question: 'First?' },
    attentions: [
      { run_id: 'a', request_id: 'req-a', question: 'First?', created_at: 't1' },
      { run_id: 'b', request_id: 'req-b', question: 'Second?', created_at: 't2' },
    ],
  }

  it('keeps every waiting question on the task', () => {
    const task = sessionToTask(session, 'Report')
    expect(task.status).toBe('attention')
    expect(task.attentions?.map((item) => item.run_id)).toEqual(['a', 'b'])
  })

  it('reads an old Gateway that only sends the single attention field', () => {
    const task = sessionToTask({ ...session, attentions: undefined }, 'Report')
    expect(task.attentions?.map((item) => item.run_id)).toEqual(['a'])
  })

  it('drops the answered one on the next refresh and keeps the other', () => {
    const task = sessionToTask(session, 'Report')
    const refreshed = applySessionAttention(
      task,
      { ...session, attention: session.attentions[1], attentions: [session.attentions[1]] },
      'zh-CN',
    )
    expect(refreshed.status).toBe('attention')
    expect(refreshed.attentions?.map((item) => item.run_id)).toEqual(['b'])
  })

  it('leaves attention once nothing is waiting', () => {
    const task = sessionToTask(session, 'Report')
    const refreshed = applySessionAttention(task, { ...session, attention: null, attentions: [] }, 'zh-CN')
    expect(refreshed.status).toBe('working')
    expect(refreshed.attentions).toEqual([])
  })
})

describe('sessionToTask carries what answer routing needs', () => {
  it('records workspace, pack and pack-missing state on the task', () => {
    const task = sessionToTask(
      {
        id: 's1',
        ai_id: 'ai',
        workspace: 'D:/work',
        channel_socket: 'sock',
        agent: 'D:/gone-pack',
        agent_id: 'D:/gone-pack',
        method_resume: false,
        agent_missing: true,
        attentions: [
          { run_id: 'a', request_id: 'req-a', question: 'Q?', origin_session_id: 's0', origin_agent: 'D:/pack' },
        ],
      },
      'Report',
    )
    expect(task.workspace).toBe('D:/work')
    expect(task.agentId).toBe('D:/gone-pack')
    expect(task.methodResume).toBe(false)
    expect(task.agentMissing).toBe(true)
    expect(task.attentions?.[0].origin_session_id).toBe('s0')
    expect(task.attentions?.[0].origin_agent).toBe('D:/pack')
  })

  it('refreshes the pack-missing flag when a pack comes back', () => {
    const session = { id: 's1', ai_id: 'ai', workspace: 'D:/work', channel_socket: 'sock', agent: 'p' }
    const was = sessionToTask({ ...session, agent_missing: true }, 'R')
    const now = applySessionAttention(was, { ...session, agent_missing: false, attentions: [] }, 'zh-CN')
    expect(now.agentMissing).toBe(false)
  })
})


describe('method_resume from the Gateway', () => {
  const session = { id: 's1', ai_id: 'ai', workspace: 'D:/work', channel_socket: 'sock' }

  it('keeps true, false and "could not be asked" distinct', () => {
    expect(sessionToTask({ ...session, method_resume: true }, 'R').methodResume).toBe(true)
    expect(sessionToTask({ ...session, method_resume: false }, 'R').methodResume).toBe(false)
    expect(sessionToTask({ ...session, method_resume: null }, 'R').methodResume).toBeUndefined()
    expect(sessionToTask(session, 'R').methodResume).toBeUndefined()
  })

  it('refreshes on a later listing', () => {
    const was = sessionToTask({ ...session, method_resume: false }, 'R')
    const now = applySessionAttention(was, { ...session, method_resume: true, attentions: [] }, 'zh-CN')
    expect(now.methodResume).toBe(true)
    const lost = applySessionAttention(now, { ...session, method_resume: null, attentions: [] }, 'zh-CN')
    expect(lost.methodResume).toBeUndefined()
  })
})
