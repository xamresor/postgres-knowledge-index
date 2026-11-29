<script setup lang="ts">
// The home hero background: preset 3 (Neural signals) behind, a sparser preset 5 (Comet procession) in front.
// `?threads=N` shows one preset alone, for the comparison page /threads.
import AtlasThreads from './AtlasThreads.vue'

const single = Number(new URLSearchParams(window.location.search).get('threads')) || 0
</script>

<template>
  <AtlasThreads v-if="single" :variant="single" />
  <template v-else>
    <AtlasThreads :variant="3" />
    <AtlasThreads :variant="5" :density="0.5" />
  </template>
</template>
