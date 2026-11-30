import { afterEach, describe, expect, it, vi } from 'vitest'

/**
 * The cloud origin is injected at build time. These tests pin both branches:
 * configured → a usable free-model entry; unconfigured → the entry is hidden
 * instead of sending a request to a domain the deployment does not own.
 */
describe('VITE_CLOUD_BASE_URL injection', () => {
  afterEach(() => {
    vi.unstubAllEnvs()
    vi.resetModules()
  })

  it('uses the injected base URL and trims a trailing slash', async () => {
    vi.resetModules()
    vi.stubEnv('VITE_CLOUD_BASE_URL', 'https://cloud.example.test/llm/v1/')

    const mod = await import('./bootstrapAi')

    expect(mod.FREE_MODEL_CONFIGURED).toBe(true)
    expect(mod.DEFAULT_REMOTE_AI.base_url).toBe('https://cloud.example.test/llm/v1')
  })

  it('stays disabled when the build has no cloud URL', async () => {
    vi.resetModules()
    vi.stubEnv('VITE_CLOUD_BASE_URL', '')

    const mod = await import('./bootstrapAi')

    expect(mod.FREE_MODEL_CONFIGURED).toBe(false)
    expect(mod.DEFAULT_REMOTE_AI.base_url).toBe('')
  })
})
