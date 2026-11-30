/** The default model row follows the UI language: HubModelsPanel is mounted for real, and the language
 * comes from LanguageProvider via ``fetchLanguage``, the same path as production.
 *
 * @vitest-environment jsdom
 */

import '@testing-library/jest-dom/vitest'

import { cleanup, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { LanguageProvider } from '../../i18n'
import type { AiInfo } from '../../services/api'

vi.mock('../../services/api', () => ({
  listAis: vi.fn(),
  createAi: vi.fn(),
  deleteAi: vi.fn(),
  fetchLanguage: vi.fn(),
  saveLanguage: vi.fn(),
}))

import { fetchLanguage, listAis } from '../../services/api'
import HubModelsPanel from './HubModelsPanel'

const CJK = /[\u4e00-\u9fff]/

const freeRow: AiInfo = {
  id: 'free',
  provider: 'openai',
  model: 'deepseek-v4-flash',
  base_url: 'https://cloud.example.test/llm/v1',
  api_key_kind: 'free',
}
const ownRow: AiInfo = {
  id: 'own',
  provider: 'deepseek',
  model: 'deepseek-chat',
  base_url: 'https://api.example.test/v1',
  api_key_kind: 'own',
  api_key_tail: '1111',
}

function mountPanel(language: string) {
  vi.mocked(fetchLanguage).mockResolvedValue({ language } as never)
  vi.mocked(listAis).mockResolvedValue([freeRow, ownRow])
  return render(
    <LanguageProvider>
      <HubModelsPanel
        show
        onClose={() => {}}
        selectedAiId="free"
        onSelectAi={() => {}}
        onOpenAdvanced={() => {}}
      />
    </LanguageProvider>,
  )
}

beforeEach(() => {
  vi.stubGlobal('localStorage', {
    getItem: () => null,
    setItem: () => {},
    removeItem: () => {},
    clear: () => {},
  })
})
afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

describe('HubModelsPanel connected rows follow the UI language', () => {
  it('en-US rows contain no CJK', async () => {
    const { container } = mountPanel('en-US')
    await waitFor(() => expect(screen.getByText('Free · openai')).toBeTruthy())
    expect(screen.getByText('Own key ···1111 · deepseek')).toBeTruthy()
    const info = Array.from(container.querySelectorAll('.hub-ai-info')).map((n) => n.textContent)
    expect(info).toHaveLength(2)
    for (const text of info) expect(text).not.toMatch(CJK)
  })

  it('zh-CN rows stay Chinese', async () => {
    mountPanel('zh-CN')
    await waitFor(() => expect(screen.getByText('免费 · openai')).toBeTruthy())
    expect(screen.getByText('自有 Key ···1111 · deepseek')).toBeTruthy()
  })

  it('zh-TW rows use Traditional characters', async () => {
    mountPanel('zh-TW')
    await waitFor(() => expect(screen.getByText('免費 · openai')).toBeTruthy())
    expect(screen.getByText('自有 Key ···1111 · deepseek')).toBeTruthy()
  })
})
