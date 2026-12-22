<script setup lang="ts">
import { useT } from '../i18n'
import AtlasContactForm from './AtlasContactForm.vue'

const { t, link } = useT()
</script>

<template>
  <div class="atlas-page atlas-pricing">
    <section class="atlas-hero atlas-hero--slim">
      <header class="atlas-intro">
        <h1>{{ t('Free. A company pays only for some add-ons') }}</h1>
      </header>
    </section>

    <p class="atlas-free-banner" v-html="t(`<strong>For personal use everything is free, add-ons too.</strong> An add-on is an extra tool you switch on. The core and the four add-ons a company needs to work with it are AGPL-3.0, free for anyone. Ten optional add-ons are under BSL 1.1. To use those in a company's work, the company needs a license, per seat.`)"></p>

    <section class="atlas-pricing-grid" :aria-label="t('Plans')">
      <article class="atlas-price-card atlas-price-card--plain">
        <h2>{{ t('Core') }}</h2>
        <p class="atlas-price">&euro;0</p>
        <p class="atlas-unit">{{ t('AGPL-3.0, for anyone, companies too') }}</p>
        <ul>
          <li><svg viewBox="0 0 32 32" aria-hidden="true"><g fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M16 3 28 9.5v13L16 29 4 22.5v-13z"/><path d="M4 9.5 16 16l12-6.5M16 16v13"/></g></svg>{{ t('Postgres + pgvector in Docker') }}</li>
          <li><svg viewBox="0 0 32 32" aria-hidden="true"><g fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="m16 4 12 6-12 6-12-6z"/><path d="m4 16 12 6 12-6M4 22l12 6 12-6"/></g></svg>{{ t('MCP and agent setup') }}</li>
          <li><svg viewBox="0 0 32 32" aria-hidden="true"><g fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="14" cy="14" r="9"/><path d="m21 21 7 7"/></g></svg>{{ t('Exact code search (code-grep)') }}</li>
          <li><svg viewBox="0 0 32 32" aria-hidden="true"><g fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="m11 9-7 7 7 7M21 9l7 7-7 7M18 6l-4 20"/></g></svg>{{ t('Doc text, code mode, multicall (docs-text, code-mode, tool-multicall)') }}</li>
        </ul>
        <a class="atlas-secondary" :href="link('/getting-started')">{{ t('Get started') }}</a>
      </article>

      <article class="atlas-price-card">
        <h2>{{ t('Personal') }}</h2>
        <p class="atlas-price">&euro;0</p>
        <p class="atlas-unit">{{ t('personal and non-commercial use') }}</p>
        <ul>
          <li><svg viewBox="0 0 32 32" aria-hidden="true"><g fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="m16 4 12 6-12 6-12-6z"/><path d="m4 16 12 6 12-6M4 22l12 6 12-6"/></g></svg>{{ t('Everything in Core') }}</li>
          <li><svg viewBox="0 0 32 32" aria-hidden="true"><g fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="16" cy="16" r="4.5"/><path d="M16 3v4M16 25v4M3 16h4M25 16h4M6.8 6.8l2.8 2.8M22.4 22.4l2.8 2.8M6.8 25.2l2.8-2.8M22.4 9.6l2.8-2.8"/></g></svg>{{ t('All add-ons, the paid ones too') }}</li>
          <li><svg viewBox="0 0 32 32" aria-hidden="true"><g fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="16" cy="11" r="5"/><path d="M6 28c1.5-6 5.5-9 10-9s8.5 3 10 9"/></g></svg>{{ t('Say once that your use is personal, no key') }}</li>
        </ul>
        <a class="atlas-secondary" :href="link('/licenses')">{{ t('How to declare') }}</a>
      </article>

      <article class="atlas-price-card atlas-price-card--hot">
        <h2>{{ t('Enterprise') }}</h2>
        <p class="atlas-price">&euro;15</p>
        <p class="atlas-unit" v-html="t('per seat per month, excl. VAT<br>or €150 per seat per year')"></p>
        <ul>
          <li><svg viewBox="0 0 32 32" aria-hidden="true"><g fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="m16 4 12 6-12 6-12-6z"/><path d="m4 16 12 6 12-6M4 22l12 6 12-6"/></g></svg>{{ t('All 10 paid add-ons: SCIP, audit, metrics, data dictionary, fast routes, review context, co-change, API-breaking checks, triage, document cards') }}</li>
          <li><svg viewBox="0 0 32 32" aria-hidden="true"><g fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M16 16c-3-4-5.5-6-8.5-6a6 6 0 0 0 0 12c3 0 5.5-2 8.5-6s5.5-6 8.5-6a6 6 0 0 1 0 12c-3 0-5.5-2-8.5-6z"/></g></svg>{{ t('Future add-ons') }}</li>
          <li><svg viewBox="0 0 32 32" aria-hidden="true"><g fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="7" width="24" height="18" rx="2.5"/><path d="m4.5 8.5 11.5 9 11.5-9"/></g></svg>{{ t('Email support') }}</li>
          <li><svg viewBox="0 0 32 32" aria-hidden="true"><g fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="16" cy="16" r="12"/><path d="M16 9v7l5 3"/></g></svg>{{ t('30-day free trial') }}</li>
        </ul>
        <button class="atlas-primary" type="button" disabled aria-disabled="true">{{ t('Coming soon') }}</button>
      </article>
    </section>

    <p class="atlas-pricing-note">{{ t('A license is for one company or person, named on it, for use in their work. A seat is one person who uses KI in that work, directly or through an agent. It is a subscription, paid by the month or by the year, that renews until you cancel; after each payment a new key comes by email. Prices exclude VAT. Full refund of the first payment within 14 days. Sold by SIA Mariman through Paddle. Payment is not open yet; until then, write to us through the form below.') }}</p>

    <p class="atlas-pricing-note" v-html="t('<strong>For companies.</strong> The same price is the enterprise price: there is no separate plan. Want to pay by invoice instead of a card? Write to us through the form below and we agree it in correspondence. Support is by email: we answer within two business days. Each version of a paid add-on becomes AGPL-3.0 four years after its release, so your team can keep using and changing it whatever happens to us.')"></p>

    <section class="atlas-stack atlas-custom" aria-labelledby="atlas-custom-h">
      <h2 id="atlas-custom-h">{{ t('Need a custom solution?') }}</h2>
      <p>{{ t('A language or framework we do not link yet, a code host we do not cover, a private deployment, or an integration with your own tools. Tell us what you need.') }}</p>
      <AtlasContactForm :label="t('What do you need?')" />
    </section>

    <section class="atlas-stack" aria-labelledby="atlas-stack-h">
      <h2 id="atlas-stack-h">{{ t('Two ways to install') }}</h2>
      <div class="atlas-stack-cols">
        <div>
          <h3>{{ t('Run it yourself') }}</h3>
          <code class="atlas-code atlas-code--long">docker compose -f compose.postgres.yml up -d</code>
        </div>
        <div>
          <h3>{{ t('Or ask your agent') }}</h3>
          <div class="atlas-codes">
            <a class="atlas-code" :href="link('/agent-setup')">/agent-setup</a>
            <a class="atlas-code" href="/llms.txt">llms.txt</a>
          </div>
        </div>
      </div>
    </section>

    <p class="atlas-prototype-note" v-html="t(`The first version kept its index in plain files. It still works for one developer without Docker: <a href='https://github.com/xamresor/knowledge-index'>github.com/xamresor/knowledge-index</a>.`)"></p>
  </div>
</template>
