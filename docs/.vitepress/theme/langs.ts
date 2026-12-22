// Replaces composables/langs of the default theme (alias in config.mts): the language switch of an
// English-only page leads to the home page of the other language, not to a 404.
import { computed } from 'vue'
import { useData } from 'vitepress'
import { LANGS, localLink, pageOf, TRANSLATED } from '../i18n/pages'

export function useLangs(_options?: { correspondingLink?: boolean }) {
  const { localeIndex, page, hash } = useData()
  const home = (key: string) => (key === 'root' ? '/' : `/${key}/`)
  const currentLang = computed(() => ({ label: LANGS[localeIndex.value as keyof typeof LANGS]?.label, link: home(localeIndex.value) }))
  const all = computed(() => Object.entries(LANGS).map(([key, { code, label }]) => {
    const name = pageOf(`/${page.value.relativePath}`)
    const same = TRANSLATED.includes(name) && !page.value.isNotFound
    return { key, code, text: label, link: (same ? localLink(`/${name}`, key) : home(key)), current: key === localeIndex.value }
  }))
  const localeLinks = computed(() => all.value.filter((l) => !l.current))
  return { localeLinks, currentLang, all, hash }
}
