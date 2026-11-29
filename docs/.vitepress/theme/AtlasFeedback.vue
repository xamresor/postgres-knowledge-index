<script setup lang="ts">
import AtlasContactForm from './AtlasContactForm.vue'
</script>

<template>
  <div class="atlas-page atlas-pricing">
    <section class="atlas-hero atlas-hero--slim">
      <header class="atlas-intro">
        <h1>Feedback</h1>
      </header>
    </section>
    <section class="atlas-stack atlas-custom" aria-label="Feedback">
      <p>
        A bug, a missing feature, a question, or what you think of Knowledge Index. We read every message.
      </p>
      <AtlasContactForm label="Your message" />
    </section>
  </div>
</template>
