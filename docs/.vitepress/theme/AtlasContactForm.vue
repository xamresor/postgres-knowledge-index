<script setup lang="ts">
import { ref } from 'vue'
import { useT } from '../i18n'

defineProps<{ label: string }>()
const { t } = useT()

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
    note.value = r.status === 429 ? t('Too many messages from this address. Try again in an hour.')
      : r.status === 422 ? t('The message was not accepted. Check its length (up to 4000 characters).')
      : t('Not sent: the server answered {status}.').replace('{status}', String(r.status))
  } catch {
    note.value = t('Not sent: no connection to the server.')
  }
  state.value = 'error'
}
</script>

<template>
  <div class="atlas-contact">
  <p v-if="state === 'sent'" class="atlas-custom-done" role="status">{{ t('Sent. Thank you, we will answer by email.') }}</p>
  <form v-else class="atlas-custom-form" @submit.prevent="send">
    <label for="atlas-custom-message">{{ label }}</label>
    <textarea id="atlas-custom-message" v-model="message" rows="5" maxlength="4000" required></textarea>
    <label for="atlas-custom-contact">{{ t('Your email') }}</label>
    <input id="atlas-custom-contact" v-model="contact" type="email" maxlength="200" required autocomplete="email">
    <input v-model="website" class="atlas-custom-trap" type="text" name="website" tabindex="-1" autocomplete="off" aria-hidden="true">
    <button class="atlas-primary" type="submit" :disabled="state === 'sending'">{{ state === 'sending' ? t('Sending…') : t('Send') }}</button>
    <p v-if="note" class="atlas-custom-note" role="alert">{{ note }}</p>
    <p class="atlas-custom-small" v-html="t(`We receive the message and the email, nothing else. See <a href='/privacy'>privacy</a>.`)"></p>
  </form>
  </div>
</template>
