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

const SITE = 'https://knowledge-index.sereda.lv'
const OG_IMAGE = `${SITE}/og.png`   // 1200x630, docs/public/og.png

// One line per page for search results and link previews. A page without a line gets the site description.
const DESCRIPTIONS: Record<string, string> = {
  'index.md': 'Knowledge Index is a self-hosted code knowledge base for AI agents: one graph over many repositories, their APIs and their docs, served over MCP.',
  'getting-started.md': 'Install Knowledge Index with Docker Compose, index your first projects and connect an AI agent over MCP.',
  'agent-setup.md': 'One page an AI agent can follow to install Knowledge Index, index your projects and connect itself over MCP.',
  'pricing.md': 'Knowledge Index is free for personal use. A company pays EUR 15 per seat per month, or EUR 150 per seat per year, for the optional add-ons.',
  'tools.md': 'The MCP tools of Knowledge Index: contracts between frontend and API, graph explain, impact analysis, routes, code search, docs search, and the add-ons.',
  'docker.md': 'Run Knowledge Index as a Docker stack: Postgres with pgvector, the embedding server and the MCP server. Update, back up and check it.',
  'kubernetes.md': 'Run Knowledge Index on Kubernetes with the Helm chart: several server replicas, a build CronJob, external Postgres with pgvector.',
  'backup.md': 'Back up and restore Knowledge Index: what to keep (Postgres, keys, a few files), what to rebuild, and a tested restore.',
  'configuration.md': 'Configure Knowledge Index: projects, code hosts (GitHub, GitLab, Bitbucket, Gitea), languages, SCIP indexers, access and environment variables.',
  'licenses.md': 'How Knowledge Index is licensed: an AGPL core, paid add-ons under the BSL, free personal use, and how a license key works.',
  'triage.md': 'Triage a stack trace, a Sentry issue or a ticket without the code: the methods, routes, controllers, tables and screens it touches.',
  'design.md': 'How Knowledge Index works inside and how it compares with Sourcegraph, Zoekt, CodeQL, Glean and RAG tools.',
  'feedback.md': 'Send feedback about Knowledge Index: a bug, a missing feature or a question.',
  'terms.md': 'Terms of the commercial license for the paid add-ons of Knowledge Index.',
  'privacy-retention.md': 'How long a Knowledge Index server keeps records about people, the GDPR export and erase of one person, and the audit export to a SIEM.',
  'privacy.md': 'What personal data the Knowledge Index site and license server handle, and why.',
  'refunds.md': 'Refund policy for Knowledge Index licenses: a full refund within 14 days of the first payment.',
  'security.md': 'Security and data flow of Knowledge Index: what it stores, what leaves your server, sign-in, audit, signed images, and short questionnaire answers.',
  'threat-model.md': 'Threat model of Knowledge Index: what it defends against, what it leaves to you, and what it cannot do.',
  'faq.md': 'Questions about Knowledge Index: what it is, who it is for, whether agents need the code, how it compares with grep and Sourcegraph, cost, data flow, languages, install.',
  'about.md': 'Who builds and sells Knowledge Index: Romans Sereda, a backend developer in Riga, and SIA Mariman, Latvia.',
  'dpa.md': 'A draft Data Processing Agreement for Knowledge Index, and when a self-hosted install needs one.',
  'tuning.md': 'Tune Knowledge Index search per project: settings, profiles, kinds of search and what each is good at, recipes for contracts, laws and scans, measured numbers.',
  'provenance-contract.md': 'The ki/provenance contract of Knowledge Index: each field, when it is present, stability rules, a checklist for a gateway and the JSON Schema.',
}
const NOINDEX = new Set(['account.md'])

// What the product is, for search engines (schema.org), on the home page.
const APP_LD = {
  '@context': 'https://schema.org',
  '@type': 'SoftwareApplication',
  name: 'Knowledge Index',
  applicationCategory: 'DeveloperApplication',
  operatingSystem: 'Linux, macOS, Windows (Docker)',
  description: DESCRIPTIONS['index.md'],
  url: SITE,
  license: 'https://www.gnu.org/licenses/agpl-3.0.html',
  publisher: {
    '@type': 'Organization',
    name: 'SIA Mariman',
    url: `${SITE}/about`,
    address: { '@type': 'PostalAddress', addressLocality: 'Riga', addressCountry: 'LV' },
    founder: {
      '@type': 'Person',
      name: 'Romans Sereda',
      sameAs: ['https://www.linkedin.com/in/romans-sereda', 'https://github.com/xamresor'],
    },
    sameAs: ['https://github.com/xamresor/postgres-knowledge-index', 'https://www.linkedin.com/in/romans-sereda'],
  },
  author: { '@type': 'Person', name: 'Romans Sereda', url: `${SITE}/about` },
  offers: [
    { '@type': 'Offer', name: 'Core and personal use', price: '0', priceCurrency: 'EUR' },
    { '@type': 'Offer', name: 'Enterprise seat, monthly', price: '15', priceCurrency: 'EUR' },
    { '@type': 'Offer', name: 'Enterprise seat, yearly', price: '150', priceCurrency: 'EUR' },
  ],
}

export default defineConfig({
  markdown: { config: repoLinks },
  // An agent reads /llms.txt (docs/public) and then /agent-setup.md: serve that page as plain Markdown too.
  buildEnd(site: any) {
    copyFileSync(join(site.srcDir, 'agent-setup.md'), join(site.outDir, 'agent-setup.md'))
  },
  ignoreDeadLinks: [/^\.\/\.\.\//, /^\.\/docs\//],
  sitemap: {
    hostname: SITE,
    transformItems: (items: any[]) => items.filter((i) => !/^account(\.html)?$/.test(i.url)),
  },
  transformPageData(page: any) {
    if (!page.frontmatter.description && DESCRIPTIONS[page.relativePath]) page.description = DESCRIPTIONS[page.relativePath]
  },
  // Per page: the canonical address, the link-preview tags, and noindex for the pages that hold no content.
  transformHead({ pageData, title, description }: any) {
    const path = pageData.relativePath.replace(/(^|\/)index\.md$/, '$1').replace(/\.md$/, '')
    const url = `${SITE}/${path}`
    const tags: any[] = [
      ['link', { rel: 'canonical', href: url }],
      ['meta', { property: 'og:type', content: 'website' }],
      ['meta', { property: 'og:site_name', content: 'Knowledge Index' }],
      ['meta', { property: 'og:title', content: title }],
      ['meta', { property: 'og:description', content: description }],
      ['meta', { property: 'og:url', content: url }],
      ['meta', { property: 'og:image', content: OG_IMAGE }],
      ['meta', { property: 'og:image:width', content: '1200' }],
      ['meta', { property: 'og:image:height', content: '630' }],
      ['meta', { name: 'twitter:card', content: 'summary_large_image' }],
      ['meta', { name: 'twitter:title', content: title }],
      ['meta', { name: 'twitter:description', content: description }],
      ['meta', { name: 'twitter:image', content: OG_IMAGE }],
    ]
    if (NOINDEX.has(pageData.relativePath) || pageData.isNotFound) tags.push(['meta', { name: 'robots', content: 'noindex' }])
    if (pageData.relativePath === 'index.md') tags.push(['script', { type: 'application/ld+json' }, JSON.stringify(APP_LD)])
    return tags
  },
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
    // click counter: which links people press (same Umami, no cookies, no personal data: a name and the page)
    ['script', {}, `document.addEventListener('click',function(e){var a=e.target.closest&&e.target.closest('a,button');if(!a||!window.umami)return;var h=a.getAttribute('href')||'',t=(a.textContent||'').trim().toLowerCase(),n='';if(/github\\.com/.test(h))n='github';else if(/stemcell\\.sereda\\.lv/.test(h))n='stemcell';else if(/^mailto:/.test(h))n='email';else if(/linkedin\\.com/.test(h))n='linkedin';else if(/paddle|checkout/.test(h)||/^(buy|subscribe|start trial|get a license)/.test(t))n='buy';else if(/\\/pricing/.test(h))n='pricing';else if(/\\/(getting-started|agent-setup|install|docker)/.test(h))n='start';else if(/\\/account/.test(h))n='account';if(n)window.umami.track(n,{from:location.pathname})},true)`],
    ['link', { rel: 'preload', href: '/fonts/manrope-latin.woff2', as: 'font', type: 'font/woff2', crossorigin: '' }],
  ],
  themeConfig: {
    logo: '/favicon.svg',
    nav: [
      { text: 'Guide', link: '/getting-started' },
      { text: 'Agent setup', link: '/agent-setup' },
      { text: 'Pricing', link: '/pricing' },
      { text: 'Changelog', link: '/changelog' },
      { text: 'FAQ', link: '/faq' },
      { text: 'About', link: '/about' },
      { text: 'Feedback', link: '/feedback' },
      { text: 'My licenses', link: '/account' },
    ],
    sidebar: [
      { text: 'Introduction', items: [
        { text: 'Getting started', link: '/getting-started' },
        { text: 'Questions people ask', link: '/faq' },
        { text: 'Tools and add-ons', link: '/tools' },
        { text: 'Provenance contract', link: '/provenance-contract' },
        { text: 'Measured: tokens and price', link: '/benchmark' },
        { text: 'Licenses and add-ons', link: '/licenses' },
        { text: 'Data dictionary', link: '/data-dictionary' },
        { text: 'Triage: errors and tickets', link: '/triage' },
      ] },
      { text: 'Installation', items: [
        { text: 'Install and configure', link: '/install' },
        { text: 'Set up by an AI agent', link: '/agent-setup' },
        { text: '… if you are Codex', link: '/agent-setup#if-you-are-codex' },
        { text: '… if you are Cursor', link: '/agent-setup#if-you-are-cursor' },
        { text: 'Configuration reference', link: '/configuration' },
        { text: 'Tuning search per project', link: '/tuning' },
      ] },
      { text: 'Shared server', items: [
        { text: 'The shared server', link: '/server' },
        { text: 'Docker', link: '/docker' },
        { text: 'Kubernetes', link: '/kubernetes' },
        { text: 'Backup and restore', link: '/backup' },
        { text: 'Postgres mode', link: '/postgres' },
        { text: 'Vector key', link: '/vector-key' },
        { text: 'Retention and SIEM export', link: '/privacy-retention' },
        { text: 'Access protocol', link: '/access-protocol' },
        { text: 'Security and data flow', link: '/security' },
        { text: 'Threat model', link: '/threat-model' },
      ] },
      { text: 'Writing docs', items: [
        { text: 'Documentation guide', link: '/documentation-guide' },
      ] },
      { text: 'Legal', items: [
        { text: 'Terms and conditions', link: '/terms' },
        { text: 'Refund policy', link: '/refunds' },
        { text: 'Privacy policy', link: '/privacy' },
        { text: 'Data processing (draft)', link: '/dpa' },
      ] },
      { text: 'Appendix', items: [
        { text: 'Design and roadmap', link: '/design' },
        { text: 'Changelog', link: '/changelog' },
      ] },
    ],
    outline: { level: [2, 3], label: 'On this page' },
    search: { provider: 'local', options: { translations: { button: { buttonText: 'Search docs' } } } },
    socialLinks: [
      { icon: 'github', link: 'https://github.com/xamresor/postgres-knowledge-index' },
      { icon: 'linkedin', link: 'https://www.linkedin.com/in/romans-sereda' },
    ],
    editLink: { pattern: 'https://github.com/xamresor/postgres-knowledge-index/edit/main/docs/:path' },
    footer: {
      message: '<a href="/about">About</a> · <a href="/faq">FAQ</a> · <a href="/terms">Terms</a> · <a href="/privacy">Privacy</a> · <a href="/refunds">Refunds</a> · '
        + '<a href="/licenses">Licenses</a> · <a href="https://github.com/xamresor/postgres-knowledge-index">Source</a>'
        + '<br>Core AGPL-3.0-or-later, paid add-ons BSL 1.1. Payments are not open yet; checkout will be by Paddle.com, Merchant of Record.',
      copyright: '© 2026 SIA Mariman',
    },
  },
})
