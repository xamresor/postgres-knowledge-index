import { copyFileSync } from 'node:fs'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { defineConfig } from 'vitepress'
import de from './i18n/de.json'
import lv from './i18n/lv.json'
import ru from './i18n/ru.json'
import { LANGS, localLink, pageOf, TRANSLATED } from './i18n/pages'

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
  'benchmark.md': 'Measured on 510 contracts: tokens, price and quality of an agent session with Knowledge Index against plain grep and SQL over index cards, and what KI loses.',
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

const TABLES: Record<string, Record<string, string>> = { lv, ru, de }
const OTHERS = Object.keys(TABLES)

// T('English text') in a language; a missing text stops the build, as in the page components (i18n/index.ts).
const texts = (locale: string) => (text: string) => {
  if (locale === 'root') return text
  const found = TABLES[locale][text]
  if (!found) throw new Error(`docs/.vitepress/i18n/${locale}.json has no text for: ${text}`)
  return found
}

// The menus, once for all languages. A page that is only in English is marked so.
function menus(locale: string) {
  const T = texts(locale)
  const L = (link: string) => localLink(link, locale)
  const E = (text: string, link: string) => T(text) + (locale !== 'root' && L(link) === link ? ' (EN)' : '')
  const F = (text: string, link: string) => `<a href="${L(link)}">${E(text, link)}</a>`
  return {
    nav: [
      { text: E('Guide', '/getting-started'), link: L('/getting-started') },
      { text: E('Agent setup', '/agent-setup'), link: L('/agent-setup') },
      { text: E('Pricing', '/pricing'), link: L('/pricing') },
      { text: E('FAQ', '/faq'), link: L('/faq') },
      // eight items in a row pushed the theme switch off a 1280 px screen
      { text: T('More'), items: [
        { text: E('About', '/about'), link: L('/about') },
        { text: E('Feedback', '/feedback'), link: L('/feedback') },
        { text: E('Changelog', '/changelog'), link: L('/changelog') },
        { text: E('My licenses', '/account'), link: L('/account') },
      ] },
    ],
    sidebar: [
      { text: T('Introduction'), items: [
        { text: E('Getting started', '/getting-started'), link: L('/getting-started') },
        { text: E('Questions people ask', '/faq'), link: L('/faq') },
        { text: E('Tools and add-ons', '/tools'), link: L('/tools') },
        { text: E('Provenance contract', '/provenance-contract'), link: L('/provenance-contract') },
        { text: E('Measured: tokens and price', '/benchmark'), link: L('/benchmark') },
        { text: E('Licenses and add-ons', '/licenses'), link: L('/licenses') },
        { text: E('Data dictionary', '/data-dictionary'), link: L('/data-dictionary') },
        { text: E('Triage: errors and tickets', '/triage'), link: L('/triage') },
      ] },
      { text: T('Installation'), items: [
        { text: E('Install and configure', '/install'), link: L('/install') },
        { text: E('Set up by an AI agent', '/agent-setup'), link: L('/agent-setup') },
        { text: E('… if you are Codex', '/agent-setup#if-you-are-codex'), link: L('/agent-setup#if-you-are-codex') },
        { text: E('… if you are Cursor', '/agent-setup#if-you-are-cursor'), link: L('/agent-setup#if-you-are-cursor') },
        { text: E('Configuration reference', '/configuration'), link: L('/configuration') },
        { text: E('Tuning search per project', '/tuning'), link: L('/tuning') },
      ] },
      { text: T('Shared server'), items: [
        { text: E('The shared server', '/server'), link: L('/server') },
        { text: E('Docker', '/docker'), link: L('/docker') },
        { text: E('Kubernetes', '/kubernetes'), link: L('/kubernetes') },
        { text: E('Backup and restore', '/backup'), link: L('/backup') },
        { text: E('Postgres mode', '/postgres'), link: L('/postgres') },
        { text: E('Vector key', '/vector-key'), link: L('/vector-key') },
        { text: E('Retention and SIEM export', '/privacy-retention'), link: L('/privacy-retention') },
        { text: E('Access protocol', '/access-protocol'), link: L('/access-protocol') },
        { text: E('Security and data flow', '/security'), link: L('/security') },
        { text: E('Threat model', '/threat-model'), link: L('/threat-model') },
      ] },
      { text: T('Writing docs'), items: [
        { text: E('Documentation guide', '/documentation-guide'), link: L('/documentation-guide') },
      ] },
      { text: T('Legal'), items: [
        { text: E('Terms and conditions', '/terms'), link: L('/terms') },
        { text: E('Refund policy', '/refunds'), link: L('/refunds') },
        { text: E('Privacy policy', '/privacy'), link: L('/privacy') },
        { text: E('Data processing (draft)', '/dpa'), link: L('/dpa') },
      ] },
      { text: T('Appendix'), items: [
        { text: E('Design and roadmap', '/design'), link: L('/design') },
        { text: E('Changelog', '/changelog'), link: L('/changelog') },
      ] },
    ],
    editLink: { pattern: `${REPO}/edit/main/docs/:path`, text: T('Edit this page') },
    footer: {
      message: [F('About', '/about'), F('FAQ', '/faq'), F('Terms', '/terms'), F('Privacy', '/privacy'), F('Refunds', '/refunds'),
        F('Licenses', '/licenses'), `<a href="${REPO}">${T('Source')}</a>`].join(' · ')
        + '<br>' + T('Core AGPL-3.0-or-later, paid add-ons BSL 1.1. Payments are not open yet; checkout will be by Paddle.com, Merchant of Record.'),
      copyright: '© 2026 SIA Mariman',
    },
  }
}

function locale(key: string) {
  const T = texts(key)
  return {
    label: LANGS[key as keyof typeof LANGS].label,
    lang: key,
    link: `/${key}/`,
    description: T('GraphRAG for code: one search over related code projects and their docs, for AI agents.'),
    themeConfig: {
      ...menus(key),
      outline: { level: [2, 3] as [number, number], label: T('On this page') },
      docFooter: { prev: T('Previous page'), next: T('Next page') },
      lastUpdated: { text: T('Last updated') },
      darkModeSwitchLabel: T('Appearance'),
      lightModeSwitchTitle: T('Switch to light theme'),
      darkModeSwitchTitle: T('Switch to dark theme'),
      sidebarMenuLabel: T('Menu'),
      returnToTopLabel: T('Return to top'),
      langMenuLabel: T('Change language'),
      skipToContentLabel: T('Skip to content'),
    },
  }
}

function searchTexts(key: string) {
  const T = texts(key)
  return {
    button: { buttonText: T('Search docs'), buttonAriaLabel: T('Search docs') },
    modal: {
      displayDetails: T('Display detailed list'), resetButtonTitle: T('Reset search'), backButtonTitle: T('Close search'),
      noResultsText: T('No results for'),
      footer: { selectText: T('to select'), navigateText: T('to navigate'), closeText: T('to close') },
    },
  }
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
    const name = pageOf(`/${pageData.relativePath}`)
    if (TRANSLATED.includes(name) && !pageData.isNotFound) {
      for (const [key, { code }] of Object.entries(LANGS)) tags.push(['link', { rel: 'alternate', hreflang: code, href: SITE + localLink(`/${name}`, key) }])
      tags.push(['link', { rel: 'alternate', hreflang: 'x-default', href: `${SITE}/${name}` }])
    }
    if (NOINDEX.has(pageData.relativePath) || pageData.isNotFound) tags.push(['meta', { name: 'robots', content: 'noindex' }])
    if (/^(\w\w\/)?index\.md$/.test(pageData.relativePath)) tags.push(['script', { type: 'application/ld+json' }, JSON.stringify(APP_LD)])
    return tags
  },
  title: 'Knowledge Index',
  description: 'GraphRAG for code: one search over related code projects and their docs, for AI agents.',
  lang: 'en-US',
  cleanUrls: true,
  locales: { root: { label: LANGS.root.label, lang: 'en-US' }, ...Object.fromEntries(OTHERS.map((l) => [l, locale(l)])) },
  vite: { resolve: { alias: [
    // the language switch of an English-only page leads to a home page, not to a 404 (theme/langs.ts)
    { find: /^\.\.?\/(.*\/)?composables\/langs(\.js)?$/, replacement: fileURLToPath(new URL('./theme/langs.ts', import.meta.url)) },
  ] } },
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
    ...menus('root'),
    outline: { level: [2, 3], label: 'On this page' },
    search: { provider: 'local', options: {
      translations: { button: { buttonText: 'Search docs' } },
      locales: Object.fromEntries(OTHERS.map((l) => [l, { translations: searchTexts(l) }])),
    } },
    socialLinks: [
      { icon: 'github', link: 'https://github.com/xamresor/postgres-knowledge-index' },
      { icon: 'linkedin', link: 'https://www.linkedin.com/in/romans-sereda' },
    ],
  },
})
