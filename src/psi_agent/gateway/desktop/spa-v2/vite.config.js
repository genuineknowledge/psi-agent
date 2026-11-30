import { defineConfig, loadEnv } from 'vite'
import react from '@vitejs/plugin-react'
import { fileURLToPath, URL } from 'node:url'

/**
 * Dev-only fallback for the Gateway app-name placeholder.
 *
 * Production builds must keep ``__GATEWAY_APP_NAME__`` so the Gateway can
 * replace it per ``--app-name``; ``vite dev`` has no Gateway in front of the
 * HTML, so show the default name instead of the raw token.
 */
function appNameDevFallback() {
  return {
    name: 'gateway-app-name-dev-fallback',
    transformIndexHtml(html, ctx) {
      return ctx.server ? html.replaceAll('__GATEWAY_APP_NAME__', 'HaiTun Agent') : html
    },
  }
}

/**
 * Node 25+ ships its own global ``localStorage``. Started without
 * ``--localstorage-file`` it is ``undefined``, and Vitest 4's jsdom environment
 * keeps Node's property instead of installing jsdom's Storage, so any test that
 * reaches ``window.localStorage.setItem`` throws. CI runs Node 26, where this
 * made HubLoginPanel's "new account" test hang until the 5s timeout; Node 22
 * passed. ``--no-webstorage`` removes Node's global so jsdom's is used.
 * Node 22 rejects the flag, hence the version check. Vitest 5 fixes this
 * upstream (vitest-dev/vitest#10867); drop this when upgrading.
 */
const NODE_MAJOR = Number(process.versions.node.split('.')[0])
const TEST_EXEC_ARGV = NODE_MAJOR >= 25 ? ['--no-webstorage'] : []

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), '')
  const gatewayOrigin = (env.GATEWAY_ORIGIN || 'http://127.0.0.1:8765').replace(/\/+$/, '')
  // The Gateway refuses a request whose Origin is not itself, so the dev proxy presents
  // the Gateway's own origin (and Host) instead of Vite's.
  const gateway = {
    target: gatewayOrigin,
    changeOrigin: true,
    headers: { Origin: gatewayOrigin },
  }

  return {
    plugins: [react(), appNameDevFallback()],
    test: {
      execArgv: TEST_EXEC_ARGV,
    },
    base: '/spa-v2/',
    build: {
      outDir: 'dist',
      assetsDir: 'assets',
    },
    resolve: {
      alias: {
        '@': fileURLToPath(new URL('./src', import.meta.url)),
      },
    },
    server: {
      port: 5174,
      strictPort: false,
      proxy: {
        // Dev: Vite on :5174, Gateway APIs on GATEWAY_ORIGIN (default :8765)
        '/ais': gateway,
        '/sessions': gateway,
        '/titles': gateway,
        '/summaries': gateway,
        '/defaults': gateway,
        '/auth': gateway,
        '/workspace': gateway,
        '/ui': gateway,
        '/openapi.json': gateway,
        '/health': gateway,
      },
    },
  }
})
