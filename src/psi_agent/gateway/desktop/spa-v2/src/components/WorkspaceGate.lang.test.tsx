/** The agent-package gate lists the pack directories with the UI language's own separator.
 *
 * @vitest-environment jsdom
 */

import '@testing-library/jest-dom/vitest'

import { cleanup, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { LanguageProvider } from '../i18n'

vi.mock('../services/api', () => ({
  fetchCwd: vi.fn().mockResolvedValue({ cwd: '/home/user' }),
  fetchDefaults: vi.fn().mockResolvedValue({ agent: '/home/user/pack', workspace: '/home/user/work' }),
  fetchLanguage: vi.fn(),
  saveLanguage: vi.fn(),
}))

import { fetchLanguage } from '../services/api'
import WorkspaceGate from './WorkspaceGate'

afterEach(() => {
  cleanup()
})

async function descriptionFor(language: string): Promise<string> {
  vi.mocked(fetchLanguage).mockResolvedValue({ language } as never)
  render(
    <LanguageProvider>
      <WorkspaceGate kind="agent" initialPath="/home/user/pack" onReady={() => {}} />
    </LanguageProvider>,
  )
  const code = await screen.findByText('skills/')
  const paragraph = code.closest('p')
  expect(paragraph).not.toBeNull()
  return paragraph!.textContent ?? ''
}

describe('WorkspaceGate directory list', () => {
  it('uses a comma in English', async () => {
    await waitFor(async () => {
      expect(await descriptionFor('en-US')).toContain('(tools/, skills/, systems/)')
    })
  })

  it.each(['zh-CN', 'zh-TW'])('uses 、 in %s', async (language) => {
    await waitFor(async () => {
      expect(await descriptionFor(language)).toContain('tools/、skills/、systems/')
    })
  })
})
