<script setup lang="ts">
import { ref } from 'vue'
import { withBase } from 'vitepress'

// The contact form posts to the same address as the Feedback page of /admin (docs/privacy.md).
const CONTACT_URL = 'https://admin.sereda.lv/ki/feedback'
const message = ref('')
const contact = ref('')
const website = ref('')            // a trap for bots: hidden, a person leaves it empty
const state = ref<'idle' | 'sending' | 'sent' | 'error'>('idle')
const note = ref('')

async function send() {
  if (state.value === 'sending') return
  state.value = 'sending'
  note.value = ''
  try {
    const r = await fetch(CONTACT_URL, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ message: message.value.trim(), contact: contact.value.trim(), version: 'site', website: website.value }),
    })
    if (r.ok) {
      state.value = 'sent'
      message.value = ''
      return
    }
    note.value = r.status === 429 ? 'Too many messages from this address. Try again in an hour.'
      : r.status === 422 ? 'The message was not accepted. Check its length (up to 4000 characters).'
      : `Not sent: the server answered ${r.status}.`
  } catch {
    note.value = 'Not sent: no connection to the server.'
  }
  state.value = 'error'
}
</script>

<template>
  <div class="atlas-page atlas-pricing">
    <section class="atlas-hero atlas-hero--slim">
      <header class="atlas-intro">
        <h1>Free. Enterprises need a license for some add-ons</h1>
      </header>
    </section>

    <p class="atlas-free-banner">
      <strong>For personal use everything is free, add-ons too.</strong>
      The core and most add-ons are AGPL-3.0, free for anyone. Three are under BSL 1.1: Review context,
      Co-change and API-breaking checks. For those we sell a license to use them in a company's work, issued to
      one named company or person.
    </p>

    <section class="atlas-pricing-grid" aria-label="Plans">
      <article class="atlas-price-card atlas-price-card--plain">
        <h2>Core</h2>
        <p class="atlas-price">&euro;0</p>
        <p class="atlas-unit">AGPL-3.0-or-later</p>
        <ul>
          <li><svg viewBox="0 0 32 32" aria-hidden="true"><g fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M16 3 28 9.5v13L16 29 4 22.5v-13z"/><path d="M4 9.5 16 16l12-6.5M16 16v13"/></g></svg>Postgres + pgvector in Docker</li>
          <li><svg viewBox="0 0 32 32" aria-hidden="true"><g fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="m16 4 12 6-12 6-12-6z"/><path d="m4 16 12 6 12-6M4 22l12 6 12-6"/></g></svg>MCP</li>
          <li><svg viewBox="0 0 32 32" aria-hidden="true"><g fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="16" cy="16" r="4.5"/><path d="M16 3v4M16 25v4M3 16h4M25 16h4M6.8 6.8l2.8 2.8M22.4 22.4l2.8 2.8M6.8 25.2l2.8-2.8M22.4 9.6l2.8-2.8"/></g></svg>Agent setup</li>
        </ul>
        <a class="atlas-secondary" :href="withBase('/getting-started')">Get started</a>
      </article>

      <article class="atlas-price-card">
        <h2>Add-ons</h2>
        <table class="atlas-tiers" aria-label="Who pays">
          <tr><th>Personal</th><td class="atlas-tier-free">&euro;0</td></tr>
          <tr><th>Enterprise</th><td><span class="atlas-tier-paid">&euro;20</span></td></tr>
        </table>
        <p class="atlas-unit atlas-unit--small">per add-on, per year, excl. VAT</p>
        <ul>
          <li><svg viewBox="0 0 32 32" aria-hidden="true"><g fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="14" cy="14" r="9"/><path d="m21 21 7 7"/></g></svg>Review context</li>
          <li><svg viewBox="0 0 32 32" aria-hidden="true"><g fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="16" cy="7" r="3.5"/><circle cx="7" cy="25" r="3.5"/><circle cx="25" cy="25" r="3.5"/><path d="M16 10.5V17M16 17l-7 5M16 17l7 5"/></g></svg>Co-change</li>
          <li><svg viewBox="0 0 32 32" aria-hidden="true"><g fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="m11 9-7 7 7 7M21 9l7 7-7 7M18 6l-4 20"/></g></svg>API-breaking checks</li>
        </ul>
        <button class="atlas-secondary" type="button" disabled aria-disabled="true">Coming soon</button>
      </article>

      <article class="atlas-price-card atlas-price-card--hot">
        <h2>License</h2>
        <table class="atlas-tiers" aria-label="Who pays">
          <tr><th>Personal</th><td class="atlas-tier-free">&euro;0</td></tr>
          <tr><th>Enterprise</th><td><span class="atlas-tier-paid">&euro;50</span></td></tr>
        </table>
        <p class="atlas-unit atlas-unit--small">all add-ons, per year, excl. VAT</p>
        <ul>
          <li><svg viewBox="0 0 32 32" aria-hidden="true"><g fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="m16 4 12 6-12 6-12-6z"/><path d="m4 16 12 6 12-6M4 22l12 6 12-6"/></g></svg>All add-ons</li>
          <li><svg viewBox="0 0 32 32" aria-hidden="true"><g fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M16 16c-3-4-5.5-6-8.5-6a6 6 0 0 0 0 12c3 0 5.5-2 8.5-6s5.5-6 8.5-6a6 6 0 0 1 0 12c-3 0-5.5-2-8.5-6z"/></g></svg>Future add-ons</li>
          <li><svg viewBox="0 0 32 32" aria-hidden="true"><g fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="7" width="24" height="18" rx="2.5"/><path d="m4.5 8.5 11.5 9 11.5-9"/></g></svg>Email support</li>
        </ul>
        <button class="atlas-primary" type="button" disabled aria-disabled="true">Coming soon</button>
      </article>
    </section>

    <p class="atlas-pricing-note">
      A license is for one company or person, named on it, for use in their work. Prices exclude VAT. Full refund within 14 days. Payment is not open yet.
    </p>

    <section class="atlas-stack atlas-custom" aria-labelledby="atlas-custom-h">
      <h2 id="atlas-custom-h">Need a custom solution?</h2>
      <p>
        A language or framework we do not link yet, a code host we do not cover, a private deployment,
        or an integration with your own tools. Tell us what you need.
      </p>
      <p v-if="state === 'sent'" class="atlas-custom-done" role="status">Sent. Thank you, we will answer by email.</p>
      <form v-else class="atlas-custom-form" @submit.prevent="send">
        <label for="atlas-custom-message">What do you need?</label>
        <textarea id="atlas-custom-message" v-model="message" rows="5" maxlength="4000" required></textarea>
        <label for="atlas-custom-contact">Your email</label>
        <input id="atlas-custom-contact" v-model="contact" type="email" maxlength="200" required autocomplete="email">
        <input v-model="website" class="atlas-custom-trap" type="text" name="website" tabindex="-1" autocomplete="off" aria-hidden="true">
        <button class="atlas-primary" type="submit" :disabled="state === 'sending'">{{ state === 'sending' ? 'Sending…' : 'Send' }}</button>
        <p v-if="note" class="atlas-custom-note" role="alert">{{ note }}</p>
        <p class="atlas-custom-small">
          We receive the message and the email, nothing else. See <a :href="withBase('/privacy')">privacy</a>.
        </p>
      </form>
    </section>

    <section class="atlas-stack" aria-labelledby="atlas-stack-h">
      <h2 id="atlas-stack-h">Two ways to install</h2>
      <div class="atlas-stack-cols">
        <div>
          <h3>Run it yourself</h3>
          <code class="atlas-code atlas-code--long">docker compose -f compose.postgres.yml up -d</code>
        </div>
        <div>
          <h3>Or ask your agent</h3>
          <div class="atlas-codes">
            <a class="atlas-code" :href="withBase('/agent-setup')">/agent-setup</a>
            <a class="atlas-code" href="/llms.txt">llms.txt</a>
          </div>
        </div>
      </div>
    </section>

    <p class="atlas-prototype-note">
      The first version kept its index in plain files. It still works for one developer without Docker:
      <a href="https://github.com/xamresor/knowledge-index">github.com/xamresor/knowledge-index</a>.
    </p>
  </div>
</template>
