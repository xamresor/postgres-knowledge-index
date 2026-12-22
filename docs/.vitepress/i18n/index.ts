import { useData } from 'vitepress'
import de from './de.json'
import lv from './lv.json'
import ru from './ru.json'
import { localLink } from './pages'

const TABLES: Record<string, Record<string, string>> = { lv, ru, de }

/** t('English text') gives the text in the language of the page. A missing text stops the build. */
export function useT() {
  const { localeIndex } = useData()
  const link = (to: string) => localLink(to, localeIndex.value)
  const t = (text: string) => {
    const table = TABLES[localeIndex.value]
    if (!table) return text
    if (!table[text]) throw new Error(`docs/.vitepress/i18n/${localeIndex.value}.json has no text for: ${text}`)
    // links inside a text: to the page in this language, or marked as English
    return table[text].replace(/<a href='(\/[^']*)'>([^<]*)<\/a>/g, (_, to, words) =>
      `<a href='${link(to)}'>${words}</a>${link(to) === to ? ' (EN)' : ''}`)
  }
  return { t, link }
}
