// The default theme (without its bundled font: Manrope and IBM Plex Mono are served from this site,
// fonts.css and public/fonts/) plus the "Thread Atlas" look in custom.css and two page components for the home and pricing pages.
import DefaultTheme from 'vitepress/theme-without-fonts'
import AtlasHome from './AtlasHome.vue'
import AtlasPricing from './AtlasPricing.vue'
import AtlasFeedback from './AtlasFeedback.vue'
import AtlasAccount from './AtlasAccount.vue'
import './fonts.css'
import './custom.css'

export default {
  extends: DefaultTheme,
  enhanceApp({ app }: { app: any }) {
    app.component('AtlasHome', AtlasHome)
    app.component('AtlasPricing', AtlasPricing)
    app.component('AtlasFeedback', AtlasFeedback)
    app.component('AtlasAccount', AtlasAccount)
  },
}
