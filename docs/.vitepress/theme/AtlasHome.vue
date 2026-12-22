<script setup lang="ts">
import { useT } from '../i18n'
import AtlasFormats from './AtlasFormats.vue'
import AtlasThreadsStage from './AtlasThreadsStage.vue'

const { t, link } = useT()
</script>

<template>
  <div class="atlas-page">
    <section class="atlas-hero" aria-labelledby="atlas-heading">
      <ClientOnly><AtlasThreadsStage /></ClientOnly>
      <header class="atlas-intro">
        <h1 id="atlas-heading">{{ t('Code search for AI agents') }}</h1>
        <p>{{ t('An MCP server on your own machine. It gives an AI agent the map of all your repos: which Vue screen calls which Laravel endpoint, what breaks when a method changes, which doc explains it.') }}</p>
        <p class="atlas-rag"><span>{{ t('RAG+, GraphRAG, agentic RAG. Names come and go.') }}</span><br>
          <span>{{ t('Knowledge Index: minimum stored, maximum understood.') }}</span></p>
        <ul class="atlas-pills" :aria-label="t('Stack')">
          <li>{{ t('On your server or laptop') }}</li>
          <li>Postgres + pgvector + qmd</li>
          <li>{{ t('An API key per service, with its own scope') }}</li>
        </ul>
      </header>

      <figure class="atlas-diagram">
        <figcaption class="atlas-sr">{{ t('MCP connects the frontend, API, and documentation.') }}</figcaption>
        <svg class="atlas-curves" viewBox="0 0 1000 104" preserveAspectRatio="none" aria-hidden="true">
          <defs>
            <linearGradient id="atlas-g-left" x1="1" y1="0" x2="0" y2="0">
              <stop offset="0" stop-color="var(--atlas-pink)"/><stop offset="1" stop-color="var(--atlas-violet)"/>
            </linearGradient>
            <linearGradient id="atlas-g-right" x1="0" y1="0" x2="1" y2="0">
              <stop offset="0" stop-color="var(--atlas-pink)"/><stop offset="1" stop-color="var(--atlas-orange)"/>
            </linearGradient>
          </defs>
          <path d="M488 46 C480 88 166.7 56 166.7 100" stroke="url(#atlas-g-left)"/>
          <path d="M500 23 V100" stroke="var(--atlas-pink)"/>
          <path d="M512 46 C520 88 833.3 56 833.3 100" stroke="url(#atlas-g-right)"/>
        </svg>
        <div class="atlas-node atlas-hub">MCP</div>
        <ul class="atlas-leaves">
          <li class="atlas-node atlas-frontend">{{ t('Frontend') }}</li>
          <li class="atlas-node atlas-api">API</li>
          <li class="atlas-node atlas-docs">{{ t('Docs') }}</li>
        </ul>
      </figure>

      <div class="atlas-actions">
        <a class="atlas-primary" :href="link('/getting-started')">{{ t('Get started') }}</a>
        <a class="atlas-secondary" :href="link('/agent-setup')">{{ t('Let your agent install it') }}</a>
      </div>
    </section>

    <section class="atlas-cards" :aria-label="t('Features')">
      <article class="atlas-card">
        <svg class="atlas-ico" viewBox="0 0 64 64" aria-hidden="true">
          <g fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round">
            <rect x="6" y="10" width="16" height="10" rx="4"/><rect x="6" y="27" width="16" height="10" rx="4"/>
            <rect x="6" y="44" width="16" height="10" rx="4"/>
            <path d="M22 15c14 0 14 17 28 17M22 32h28M22 49c14 0 14-17 28-17"/>
          </g>
          <circle cx="52" cy="32" r="4" fill="var(--atlas-orange)"/>
        </svg>
        <div><h3>{{ t('Across repositories') }}</h3><p v-html="t('Any number of projects <br>in one graph.')"></p></div>
      </article>
      <article class="atlas-card">
        <svg class="atlas-ico" viewBox="0 0 64 64" aria-hidden="true">
          <g fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round">
            <rect x="3" y="24" width="16" height="16" rx="5"/><rect x="24" y="24" width="16" height="16" rx="5"/>
            <rect x="45" y="24" width="16" height="16" rx="5" stroke="var(--atlas-orange)"/>
            <path d="M19 32h5M40 32h5"/>
          </g>
        </svg>
        <div><h3>{{ t('From call to controller') }}</h3><p v-html="t('From a fetch() in Vue <br>to the Laravel method.')"></p></div>
      </article>
      <article class="atlas-card">
        <svg class="atlas-ico" viewBox="0 0 64 64" aria-hidden="true">
          <g fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round">
            <path d="M14 6h22l10 10v14M14 6v46h16"/><path d="M22 22h14M22 31h10M22 40h6"/>
            <circle cx="42" cy="44" r="9" stroke="var(--atlas-pink)"/><path d="m49 51 8 8" stroke="var(--atlas-pink)"/>
          </g>
        </svg>
        <div><h3>{{ t('Docs by meaning') }}</h3><p v-html="t('Ask in plain words, <br>get the doc page.')"></p></div>
      </article>
      <article class="atlas-card">
        <svg class="atlas-ico" viewBox="0 0 64 64" aria-hidden="true">
          <g fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round">
            <path d="M8 32h12l6-18 10 36 6-18h14"/>
          </g>
        </svg>
        <div><h3>{{ t('Review a diff') }}</h3><p v-html="t('Paste a diff, see the callers, <br>routes and docs it hits.')"></p></div>
      </article>
      <article class="atlas-card">
        <svg class="atlas-ico" viewBox="0 0 64 64" aria-hidden="true">
          <g fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round">
            <circle cx="14" cy="48" r="6"/><circle cx="50" cy="48" r="6"/><circle cx="32" cy="14" r="6"/>
            <path d="M32 20v10M20 44l8-12M44 44l-8-12"/>
          </g>
        </svg>
        <div><h3>{{ t('Ways from A to B') }}</h3><p v-html="t('How one class reaches another, <br>shortest path first.')"></p></div>
      </article>
      <article class="atlas-card">
        <svg class="atlas-ico" viewBox="0 0 64 64" aria-hidden="true">
          <g fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round">
            <rect x="8" y="10" width="48" height="14" rx="4"/><rect x="8" y="30" width="48" height="14" rx="4"/>
            <path d="M16 17h.01M16 37h.01M32 44v10M20 54h24"/>
          </g>
        </svg>
        <div><h3>{{ t('A team server') }}</h3><p v-html="t('One index for the team, <br>access per project.')"></p></div>
      </article>
    </section>

    <section class="atlas-why" aria-labelledby="atlas-why-h">
      <h2 id="atlas-why-h">{{ t('What is it for?') }}</h2>
      <p class="atlas-why-lead">{{ t('Better context for AI. Knowledge Index (KI) gives an AI agent the context of a large system: the agent finds the right place faster and keeps its bearings across many services and projects.') }}</p>
      <p class="atlas-why-lead atlas-why-more"><span>{{ t('Built to keep any kind of project indexed.') }}</span><br>
        <span>{{ t('Ask your agent to add the projects you want.') }}</span></p>
      <figure class="atlas-why-chart">
        <svg viewBox="0 -50 1300 430" role="img" aria-labelledby="atlas-why-t">
          <title id="atlas-why-t">{{ t('How much of a system an AI keeps in view: a chat sees one problem; KI keeps the context of a whole infrastructure. Illustrative, not measured.') }}</title>
          <defs>
            <linearGradient id="atlas-why-g" x1="0" y1="0" x2="1" y2="0">
              <stop offset="0" stop-color="var(--atlas-violet)" /><stop offset="0.6" stop-color="var(--atlas-pink)" />
              <stop offset="1" stop-color="var(--atlas-orange)" />
            </linearGradient>
          </defs>
          <!-- axes -->
          <path class="atlas-why-axis" d="M95 320 H1246 M95 320 V30" />
          <text class="atlas-why-axislabel" x="95" y="360">{{ t('One problem') }}</text>
          <text class="atlas-why-axislabel" x="1246" y="360" text-anchor="end">{{ t('Infrastructure') }}</text>
          <text class="atlas-why-axislabel" x="95" y="8">{{ t('Context the AI keeps') }}</text>
          <!-- the curve -->
          <path class="atlas-why-curve" d="M149 300 C 406 290, 569 250, 704 200 S 1029 70, 1178 52" />
          <!-- points -->
          <g class="atlas-why-pt"><circle cx="149" cy="300" r="7" /><text x="130" y="262">{{ t('Chat') }}</text>
            <text class="atlas-why-sub" x="130" y="280">{{ t('one problem, short context') }}</text></g>
          <g class="atlas-why-pt"><circle cx="447" cy="272" r="7" /><text x="425" y="230" text-anchor="end">{{ t('IDE agent') }}</text>
            <text class="atlas-why-sub" x="425" y="248" text-anchor="end">{{ t('the open repository') }}</text></g>
          <g class="atlas-why-pt"><circle cx="597" cy="235" r="7" /><text x="617" y="268">RAG</text>
            <text class="atlas-why-sub" x="617" y="286">{{ t('documents, found by meaning') }}</text></g>
          <g class="atlas-why-pt"><circle cx="758" cy="178" r="7" /><text x="737" y="138" text-anchor="end">{{ t('Code search tools') }}</text>
            <text class="atlas-why-sub" x="737" y="156" text-anchor="end">{{ t('many repositories, mostly text') }}</text></g>
          <g class="atlas-why-pt atlas-why-ki"><circle cx="1178" cy="52" r="11" />
            <text x="1205" y="-6" text-anchor="end">Knowledge Index</text>
            <text class="atlas-why-sub" x="1205" y="14" text-anchor="end">{{ t('services, APIs, docs: one picture') }}</text></g>
        </svg>
      </figure>
    </section>

    <section class="atlas-nocode" aria-labelledby="atlas-nocode-h">
      <h2 id="atlas-nocode-h">{{ t('Can it answer without the code?') }}</h2>
      <p class="atlas-why-lead">{{ t('KI reads the code on its own server. Whoever asks needs no copy of the repositories: a person, or an agent that has only a log in front of it.') }}</p>
      <div class="atlas-nocode-cols">
        <div>
          <h3>{{ t('Who debugs without the code?') }}</h3>
          <p>{{ t('An agent looking at a production error sees the stack trace, not the repositories. KI tells it what the failing method does, who calls it and which screen sent the request.') }}</p>
        </div>
        <div>
          <h3>{{ t('Who asks in plain words?') }}</h3>
          <p>{{ t('Someone in support or product: where is this rule, what happens when a customer does this. They need no copy of the code and no developer to ask.') }}</p>
        </div>
        <div>
          <h3>{{ t('What about agents in another repository?') }}</h3>
          <p>{{ t('A frontend agent learns the API it calls. A service learns the contracts of its neighbours.') }}</p>
        </div>
      </div>
      <p class="atlas-nocode-fact">{{ t('Measured on 40 questions over six repositories of a real system: an agent with no copy of the code answered through KI as well as an agent with the full code and grep (score 0.95 against 0.945) at 0.84 of the cost. Without KI it answered almost nothing.') }}</p>
      <p class="atlas-nocode-fact">{{ t('On 7 open-source codebases in 7 languages (PHP, Python, Go, Rust, C#, Java, C++) the agent with only KI stayed within 1.5 points of the agent with the full code and scored higher on 3 of them. On ClickHouse, 2.9 million lines of C++, KI also helped the agent that has the code: 0.974 against 0.951, at 15% lower cost.') }}</p>
      <p class="atlas-nocode-fact" v-html="t(`<b>You decide how much source code a user sees.</b> Per user: answers without the source code (about 0.81 of what a user with the code gets, no file to read and no function body), a daily quota of code lines, an alert when someone reads hundreds of files in an hour. <a href='/server#source-code-access'>How it works</a>.`)"></p>
    </section>

    <AtlasFormats />

    <section class="atlas-stack" aria-labelledby="atlas-stack-h">
      <h2 id="atlas-stack-h">{{ t('How do I install it?') }}</h2>
      <div class="atlas-stack-cols">
        <div>
          <h3>{{ t('Run it yourself') }}</h3>
          <code class="atlas-code atlas-code--long">docker compose -f compose.postgres.yml up -d</code>
          <p v-html="t(`You need Docker. Every file and step: <a href='/docker'>Docker guide</a>. On a cluster: <a href='/kubernetes'>Kubernetes (Helm)</a>.`)"></p>
        </div>
        <div>
          <h3>{{ t('Or ask your agent') }}</h3>
          <div class="atlas-codes">
            <a class="atlas-code" :href="link('/agent-setup')">/agent-setup</a>
            <a class="atlas-code" href="/llms.txt" target="_self">llms.txt</a>
          </div>
          <p>{{ t('Give your agent one of these two addresses. It installs KI and checks the result in one task.') }}</p>
        </div>
      </div>
    </section>

    <section class="atlas-nocode atlas-faq" aria-labelledby="atlas-faq-h">
      <h2 id="atlas-faq-h">{{ t('Questions people ask') }}</h2>
      <div class="atlas-nocode-cols">
        <div>
          <h3>{{ t('What does it cost?') }}</h3>
          <p v-html="t(`Free for personal use, add-ons included. The AGPL core is free for everyone. A company pays €15 per seat per month, or €150 per year, for the paid add-ons. <a href='/pricing'>Pricing</a>.`)"></p>
        </div>
        <div>
          <h3>{{ t('Does my code leave my server?') }}</h3>
          <p v-html="t(`KI sends it nowhere: it runs on your server, with no telemetry and an offline license check. What your agent sends to its own model provider is the agent's traffic. <a href='/security'>Security and data flow</a>.`)"></p>
        </div>
        <div>
          <h3>{{ t('How is it different from grep or Sourcegraph?') }}</h3>
          <p v-html="t(`It knows the structure across repositories: callers, routes, docs. For one team on one server. <a href='/design#where-this-sits-and-where-it-does-not'>Comparison</a>.`)"></p>
        </div>
      </div>
      <p class="atlas-nocode-fact" v-html="t(`<a href='/faq'>All questions</a> · <a href='/benchmark'>Measured: tokens and price</a> · <a href='/about'>Who makes KI</a> · <a href='https://stemcell.sereda.lv/?ref=ki'>Stem Cell: our AI workers for your own server</a>`)"></p>
    </section>
  </div>
</template>
