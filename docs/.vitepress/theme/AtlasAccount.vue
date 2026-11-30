<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { withBase } from 'vitepress'

// The buyer's licenses, read from the license server (docs/privacy.md). Sign-in is a link sent by email:
// no password. The link carries a token after "#", which the browser never sends to a server by itself.
const API = 'https://admin.sereda.lv/ki/account'
const STORE = 'ki-account-session'

type License = {
  id: string, holder: string, seats: number | null, trial: boolean, issued: string, expires: string,
  status: 'active' | 'replaced' | 'expired' | 'revoked', subscription: boolean, subscription_canceled: boolean,
  key: string | null,
}

const view = ref<'loading' | 'form' | 'sent' | 'list'>('loading')
const email = ref('')
const website = ref('')            // a trap for bots: hidden, a person leaves it empty
const busy = ref(false)
const note = ref('')
const who = ref('')
const licenses = ref<License[]>([])
const copied = ref('')

const STATUS: Record<License['status'], string> = {
  active: 'Active', replaced: 'Replaced by a newer key', expired: 'Expired', revoked: 'Revoked',
}

function saved(): string {
  try { return sessionStorage.getItem(STORE) || '' } catch { return '' }
}
function save(token: string) {
  try { token ? sessionStorage.setItem(STORE, token) : sessionStorage.removeItem(STORE) } catch { /* private window */ }
}

async function call(path: string, init: RequestInit = {}) {
  const r = await fetch(`${API}/${path}`, { ...init, headers: { 'Content-Type': 'application/json', ...(init.headers || {}) } })
  let body: any = null
  try { body = await r.json() } catch { /* no body */ }
  return { ok: r.ok, status: r.status, body }
}

async function load(token: string): Promise<boolean> {
  const r = await call('licenses', { headers: { Authorization: `Bearer ${token}` } })
  if (!r.ok) return false
  who.value = r.body?.email || ''
  licenses.value = r.body?.licenses || []
  view.value = 'list'
  return true
}

onMounted(async () => {
  const m = /[#&]t=([^&]+)/.exec(location.hash)
  try {
    if (m) {
      history.replaceState(null, '', location.pathname)      // the token leaves the address bar at once
      const r = await call('session', { method: 'POST', body: JSON.stringify({ token: decodeURIComponent(m[1]) }) })
      if (r.ok && r.body?.token) {
        save(r.body.token)
        if (await load(r.body.token)) return
      }
      note.value = r.body?.error || 'The link is not valid any more. Ask for a new one.'
    } else if (saved()) {
      if (await load(saved())) return
      save('')
    }
  } catch {
    note.value = 'No connection to the license server. Try again in a minute.'
  }
  view.value = 'form'
})

async function ask() {
  if (busy.value) return
  busy.value = true
  note.value = ''
  try {
    const r = await call('link', { method: 'POST', body: JSON.stringify({ email: email.value.trim(), website: website.value }) })
    if (r.ok) view.value = 'sent'
    else note.value = r.body?.error || (r.status === 429 ? 'Too many tries. Try again in an hour.' : 'Check the email address.')
  } catch {
    note.value = 'Not sent: no connection to the license server.'
  }
  busy.value = false
}

async function copy(l: License) {
  if (!l.key) return
  try {
    await navigator.clipboard.writeText(l.key)
    copied.value = l.id
    setTimeout(() => { if (copied.value === l.id) copied.value = '' }, 2000)
  } catch { /* the field is selectable by hand */ }
}

function leave() {
  save('')
  licenses.value = []
  who.value = ''
  view.value = 'form'
}
</script>

<template>
  <div class="atlas-page atlas-pricing">
    <section class="atlas-hero atlas-hero--slim">
      <header class="atlas-intro">
        <h1>My licenses</h1>
      </header>
    </section>

    <section class="atlas-stack atlas-custom atlas-account" aria-label="My licenses">
      <p v-if="view === 'loading'">Loading…</p>

      <template v-else-if="view === 'form'">
        <p>Enter the email the license was bought with. We send a sign-in link there. No password.</p>
        <form class="atlas-custom-form" @submit.prevent="ask">
          <label for="atlas-account-email">Your email</label>
          <input id="atlas-account-email" v-model="email" type="email" maxlength="200" required autocomplete="email">
          <input v-model="website" class="atlas-custom-trap" type="text" name="website" tabindex="-1" autocomplete="off" aria-hidden="true">
          <button class="atlas-primary" type="submit" :disabled="busy">{{ busy ? 'Sending…' : 'Send the link' }}</button>
          <p v-if="note" class="atlas-custom-note" role="alert">{{ note }}</p>
          <p class="atlas-custom-small">
            We use the email only to find your licenses. See <a :href="withBase('/privacy')">privacy</a>.
          </p>
        </form>
      </template>

      <p v-else-if="view === 'sent'" class="atlas-custom-done" role="status">
        If this address has licenses, we sent a link. It works for 30 minutes.
      </p>

      <template v-else>
        <p class="atlas-account-who">
          Licenses of <strong>{{ who }}</strong>
          <button class="atlas-secondary atlas-account-leave" type="button" @click="leave">Sign out</button>
        </p>
        <p v-if="!licenses.length">No licenses for this address.</p>
        <article v-for="l in licenses" :key="l.id" class="atlas-account-card" :class="`is-${l.status}`">
          <header>
            <h2>{{ l.holder }}</h2>
            <span class="atlas-account-status">{{ STATUS[l.status] }}<template v-if="l.trial"> · trial</template></span>
          </header>
          <dl>
            <div><dt>Seats</dt><dd>{{ l.seats ?? 'unlimited' }}</dd></div>
            <div><dt>Issued</dt><dd>{{ l.issued }}</dd></div>
            <div><dt>Valid until</dt><dd>{{ l.expires }}</dd></div>
          </dl>
          <p v-if="l.subscription_canceled" class="atlas-custom-small">
            The subscription is cancelled: no renewal. The key works until {{ l.expires }}.
          </p>
          <p v-else-if="l.subscription && l.status === 'active'" class="atlas-custom-small">
            The subscription renews by itself; a new key comes by email after each payment. To change seats or to
            cancel, use the link in Paddle's receipt email or write to us.
          </p>
          <template v-if="l.key">
            <label :for="`atlas-key-${l.id}`">License key</label>
            <textarea :id="`atlas-key-${l.id}`" class="atlas-account-key" readonly rows="3" :value="l.key" @focus="($event.target as HTMLTextAreaElement).select()"></textarea>
            <button class="atlas-primary" type="button" @click="copy(l)">{{ copied === l.id ? 'Copied' : 'Copy the key' }}</button>
            <p class="atlas-custom-small">
              Set it with <code>ki license set &lt;key&gt;</code>, or paste it on the Settings page of <code>/admin</code>
              of your Knowledge Index.
            </p>
          </template>
        </article>
      </template>
    </section>
  </div>
</template>
