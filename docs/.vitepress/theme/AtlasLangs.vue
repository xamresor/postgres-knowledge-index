<script setup lang="ts">
import { useRouter } from 'vitepress'
import { useLangs } from './langs'

const { all } = useLangs()
const router = useRouter()
const go = (e: Event) => router.go((e.target as HTMLSelectElement).value)
</script>

<template>
  <nav class="atlas-langs" aria-label="Language">
    <a v-for="l in all" :key="l.key" :href="l.link" :hreflang="l.code" :lang="l.code" :aria-label="l.text"
      :aria-current="l.current ? 'true' : undefined">{{ l.code.toUpperCase() }}</a>
  </nav>
  <!-- narrow screens: the four links do not fit next to the name -->
  <select class="atlas-langs-select" aria-label="Language" @change="go">
    <option v-for="l in all" :key="l.key" :value="l.link" :selected="l.current">{{ l.code.toUpperCase() }}</option>
  </select>
</template>
