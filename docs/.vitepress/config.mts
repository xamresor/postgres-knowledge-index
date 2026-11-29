import { copyFileSync } from 'node:fs'
import { join } from 'node:path'
import { defineConfig } from 'vitepress'

// The documentation site: knowledge-index.sereda.lv. Source: the Markdown in docs/ (the same files the
// KI itself indexes). Build: `npm run docs:build` in the repository root -> docs/.vitepress/dist.
const REPO = 'https://github.com/xamresor/postgres-knowledge-index'

// Links from docs/ to files outside it (../README.md, ../skills/...) point to GitHub on the site, and
// links written from the repository root (docs/server.md, in the included CHANGELOG) to the page itself.
function repoLinks(md: any) {
  const open = md.renderer.rules.link_open || ((t: any, i: number, o: any, e: any, s: any) => s.renderToken(t, i, o))
  md.renderer.rules.link_open = (tokens: any, idx: number, opts: any, env: any, self: any) => {
    const href: string = tokens[idx].attrGet('href') || ''
    if (href.startsWith('../')) {
      tokens[idx].attrSet('href', `${REPO}/blob/main/${href.replace(/^(\.\.\/)+/, '')}`)
    } else if (href.startsWith('docs/')) {
      tokens[idx].attrSet('href', '/' + href.slice(5).replace(/\.md(#|$)/, '$1'))
    }
    return open(tokens, idx, opts, env, self)
  }
}

export default defineConfig({
  markdown: { config: repoLinks },
  // An agent reads /llms.txt (docs/public) and then /agent-setup.md: serve that page as plain Markdown too.
  buildEnd(site: any) {
    copyFileSync(join(site.srcDir, 'agent-setup.md'), join(site.outDir, 'agent-setup.md'))
  },
  ignoreDeadLinks: [/^\.\/\.\.\//, /^\.\/docs\//],
  title: 'Knowledge Index',
  description: 'GraphRAG for code: one search over related code projects and their docs, for AI agents.',
  lang: 'en-US',
  cleanUrls: true,
  lastUpdated: true,
  srcExclude: ['**/README.md'],
  appearance: 'dark',
  head: [
    ['meta', { name: 'theme-color', content: '#110b19' }],
    ['link', { rel: 'icon', type: 'image/svg+xml', href: '/favicon.svg' }],
    ['link', { rel: 'icon', href: '/favicon.ico', sizes: '32x32' }],
    ['link', { rel: 'apple-touch-icon', href: '/apple-touch-icon.png' }],
    // visit counter (self-hosted Umami at stats.sereda.lv, no cookies)
    ['script', { defer: '', src: 'https://stats.sereda.lv/script.js', 'data-website-id': 'a740b31a-58fd-4bb6-bdd4-ef52a1d0e7ab' }],
    ['link', { rel: 'preload', href: '/fonts/manrope-latin.woff2', as: 'font', type: 'font/woff2', crossorigin: '' }],
  ],
  themeConfig: {
    logo: '/favicon.svg',
    nav: [
      { text: 'Guide', link: '/getting-started' },
      { text: 'Agent setup', link: '/agent-setup' },
      { text: 'Pricing', link: '/pricing' },
      { text: 'Configuration', link: '/configuration' },
      { text: 'Changelog', link: '/changelog' },
      { text: 'Feedback', link: '/feedback' },
    ],
    sidebar: [
      { text: 'Introduction', items: [
        { text: 'Getting started', link: '/getting-started' },
        { text: 'Tools and add-ons', link: '/tools' },
        { text: 'Licenses and add-ons', link: '/licenses' },
        { text: 'Data dictionary', link: '/data-dictionary' },
      ] },
      { text: 'Installation', items: [
        { text: 'Install and configure', link: '/install' },
        { text: 'Set up by an AI agent', link: '/agent-setup' },
        { text: '… if you are Codex', link: '/agent-setup#if-you-are-codex' },
        { text: '… if you are Cursor', link: '/agent-setup#if-you-are-cursor' },
        { text: 'Configuration reference', link: '/configuration' },
      ] },
      { text: 'Shared server', items: [
        { text: 'The shared server', link: '/server' },
        { text: 'Docker', link: '/docker' },
        { text: 'Postgres mode', link: '/postgres' },
        { text: 'Vector key', link: '/vector-key' },
        { text: 'Access protocol', link: '/access-protocol' },
      ] },
      { text: 'Writing docs', items: [
        { text: 'Documentation guide', link: '/documentation-guide' },
      ] },
      { text: 'Legal', items: [
        { text: 'Terms and conditions', link: '/terms' },
        { text: 'Refund policy', link: '/refunds' },
        { text: 'Privacy policy', link: '/privacy' },
      ] },
      { text: 'Appendix', items: [
        { text: 'Design and roadmap', link: '/design' },
        { text: 'Changelog', link: '/changelog' },
      ] },
    ],
    outline: { level: [2, 3], label: 'On this page' },
    search: { provider: 'local', options: { translations: { button: { buttonText: 'Search docs' } } } },
    socialLinks: [{ icon: 'github', link: 'https://github.com/xamresor/postgres-knowledge-index' }],
    editLink: { pattern: 'https://github.com/xamresor/postgres-knowledge-index/edit/main/docs/:path' },
    footer: {
      message: '<a href="/terms">Terms</a> · <a href="/privacy">Privacy</a> · <a href="/refunds">Refunds</a> · '
        + '<a href="/licenses">Licenses</a> · <a href="https://github.com/xamresor/postgres-knowledge-index">Source</a>'
        + '<br>Core AGPL-3.0-or-later, paid add-ons BSL 1.1. Payments are not open yet; checkout will be by Paddle.com, Merchant of Record.',
      copyright: '© 2026 SIA Mariman',
    },
  },
})
