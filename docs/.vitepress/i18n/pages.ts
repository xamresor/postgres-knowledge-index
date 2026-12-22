// Languages of the site. English is the source (docs/*.md and the English text in theme/*.vue).
// Another language: its pages in docs/<code>/, the texts of the page components
// and of the menus in i18n/<code>.json (English text -> translation). tests/test_site_languages.py names what is missing.
export const LANGS = { root: { code: 'en', label: 'English' }, lv: { code: 'lv', label: 'Latviešu' }, ru: { code: 'ru', label: 'Русский' }, de: { code: 'de', label: 'Deutsch' } } as const

// Pages that exist in every language. The rest (reference, changelog, legal texts) is English only.
export const TRANSLATED = ['', 'pricing', 'about', 'getting-started', 'faq', 'feedback']

/** The page of an address: '/ru/pricing#x' -> 'pricing' */
export const pageOf = (path: string) => path.replace(/[#?].*$/, '').replace(/^\/(lv|ru|de)(?=\/|$)/, '').replace(/^\//, '').replace(/\.(md|html)$/, '').replace(/(^|\/)index$/, '$1')

/** The address of a page in a language; an English-only page keeps its address. */
export function localLink(link: string, locale: string) {
  return locale === 'root' || !link.startsWith('/') || !TRANSLATED.includes(pageOf(link)) ? link : `/${locale}${link}`
}
