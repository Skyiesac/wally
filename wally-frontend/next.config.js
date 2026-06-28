/** @type {import('next').NextConfig} */
const nextConfig = {
  output: 'standalone',
  experimental: {
    proxyTimeout: 10 * 60 * 1000,
  },
  async rewrites() {
    const configuredBackend = process.env.WALLY_BACKEND_URL
    const backend = (configuredBackend || 'http://127.0.0.1:8000').replace(/\/+$/, '')
    const localHost = {
      type: 'header',
      key: 'host',
      value: '(?:localhost|127\\.0\\.0\\.1|\\[::1\\])(?::[0-9]+)?',
    }
    return [
      { source: '/api/health', destination: `${backend}/health` },
      { source: '/api/:path*', destination: `${backend}/api/:path*` },
      { source: '/ws', destination: `${backend}/ws` },
    ].map((route) => configuredBackend ? route : { ...route, has: [localHost] })
  },
}

module.exports = nextConfig
