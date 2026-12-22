<script setup lang="ts">
import { useT } from '../i18n'
import AtlasContactForm from './AtlasContactForm.vue'

const { t } = useT()
</script>

<template>
  <div class="atlas-page atlas-pricing">
    <section class="atlas-hero atlas-hero--slim">
      <header class="atlas-intro">
        <h1>{{ t('Feedback') }}</h1>
      </header>
    </section>
    <section class="atlas-stack atlas-custom" :aria-label="t('Feedback')">
      <p>{{ t('A bug, a missing feature, a question, or what you think of Knowledge Index. We read every message.') }}</p>
      <AtlasContactForm :label="t('Your message')" />
    </section>
  </div>
</template>
