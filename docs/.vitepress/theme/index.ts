// The default theme (without its bundled font: Manrope and IBM Plex Mono are served from this site,
// fonts.css and public/fonts/) plus the "Thread Atlas" look in custom.css and two page components for the home and pricing pages.
import { h } from 'vue'
import DefaultTheme from 'vitepress/theme-without-fonts'
import AtlasHome from './AtlasHome.vue'
import AtlasPricing from './AtlasPricing.vue'
import AtlasFeedback from './AtlasFeedback.vue'
import AtlasAccount from './AtlasAccount.vue'
import AtlasLangs from './AtlasLangs.vue'
import './fonts.css'
import './custom.css'

export default {
  extends: DefaultTheme,
  Layout: () => h(DefaultTheme.Layout, null, { 'nav-bar-content-after': () => h(AtlasLangs) }),
  enhanceApp({ app }: { app: any }) {
    app.component('AtlasHome', AtlasHome)
    app.component('AtlasPricing', AtlasPricing)
    app.component('AtlasFeedback', AtlasFeedback)
    app.component('AtlasAccount', AtlasAccount)
  },
}
