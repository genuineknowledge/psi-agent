export type ProviderDef = {
  v: string
  base: string
  models: string[]
}

/** Display names live in the i18n catalogs under ``provider.<v>``. */
export const PROVIDERS: ProviderDef[] = [
  { v: 'deepseek', base: 'https://api.deepseek.com/v1', models: ['deepseek-v4-pro', 'deepseek-v4-flash'] },
  { v: 'openai', base: 'https://api.openai.com/v1', models: ['gpt-5.5', 'gpt-5.5-pro', 'gpt-5.4', 'gpt-5.1'] },
  { v: 'anthropic', base: 'https://api.anthropic.com', models: ['claude-opus-4-8', 'claude-sonnet-5', 'claude-fable-5', 'claude-sonnet-4-6'] },
  { v: 'gemini', base: 'https://generativelanguage.googleapis.com', models: ['gemini-3.5-flash', 'gemini-3.1-pro'] },
  { v: 'qwen', base: 'https://dashscope.aliyuncs.com/compatible-mode/v1', models: ['qwen3.7-max', 'qwen3.7-plus', 'qwen-max', 'qwen-plus'] },
  { v: 'zhipu', base: 'https://open.bigmodel.cn/api/paas/v4', models: ['glm-4.6', 'glm-4.6-flash', 'glm-4.5'] },
  { v: 'moonshot', base: 'https://api.moonshot.cn/v1', models: ['kimi-k2.7', 'kimi-k2.6', 'moonshot-v1-128k'] },
  { v: 'doubao', base: 'https://ark.cn-beijing.volces.com/api/v3', models: ['doubao-seed-2.1-pro', 'doubao-seed-2.1-turbo'] },
  { v: 'stepfun', base: 'https://api.stepfun.com/v1', models: ['step-3.7-flash'] },
  { v: 'minimax', base: 'https://api.minimax.chat/v1', models: ['MiniMax-M3', 'MiniMax-M2.5'] },
  { v: 'baichuan', base: 'https://api.baichuan-ai.com/v1', models: ['Baichuan4-Turbo', 'Baichuan4-Air', 'Baichuan4'] },
  { v: 'yi', base: 'https://api.lingyiwanwu.com/v1', models: ['yi-lightning'] },
  { v: 'xai', base: 'https://api.x.ai/v1', models: ['grok-4.3', 'grok-4-fast-reasoning'] },
]
