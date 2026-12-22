# Measured: what an agent session over documents costs

One bench, run on 2026-12-22. It compares an agent that has only Knowledge Index with the same agent using
plain grep, SQL over index cards, or all tools together. It reports quality, tokens, price and time, and it
names what KI loses.

Short version: KI with no model anywhere (0.23.2, the passes off, no index cards) gives the answers of plain
grep in the same 5 to 6 minutes, and the agent pays about a quarter less: 226-251k new tokens a session
against 294-329k. The agent has no copy of the files. With the passes on the agent pays less still
(174-205k), but a session takes 12 to 24 minutes and a small model spends millions of tokens, with no gain
in quality.

## What was measured

- **Documents:** 510 English contracts (the public CUAD set), as Markdown.
- **Questions, first set:** 37 in one agent session: 29 ask for one fact in one contract, 8 ask for every
  contract with a given clause. 6 of the 8 lists are topics the index cards name, 2 are not.
- **Questions, held-out set:** 15 facts and 6 lists, written after the settings were fixed. 3 of the 6 lists
  are topics the cards do not name.
- **Agent:** one command-line agent on one mid-size model for every row. KI's passes (`docs_scan`) use a
  small model.
- **Score:** a fact is right or wrong. A list gets F1 against the labels of the set (the mean of recall and
  precision that punishes a low one).
- **New tokens:** what the agent reads and writes for the first time: tool answers, its own output. Text it
  reads again from its cache is counted in the price, not here.
- **Runs:** 2 or 3 for KI, 1 or 2 for the other methods (named in each table). Trust the direction more than
  the second digit.

## The methods

| Method | What the agent has |
|---|---|
| **KI 0.23.2, no model** | only the KI tools `search`, `grep`, `docs_get`, `batch`. No add-on `docs-cards`, so no model reads the documents, at build time or later. No copy of the files. |
| **KI 0.23.2, cards, no passes** | the same plus `docs_filter` over index cards written by a model at build time. The passes are off, as 0.23.2 ships them. |
| **KI 0.23, cards and passes** | the same plus `docs_scan`: a small model reads the candidate documents when a question comes in. |
| **KI 0.22** | the same tools before short answers, with the settings of that version |
| **Plain grep** | the files on disk, the agent's own grep and file reader |
| **SQL over cards** | the files, grep, and a SQL table of index cards written by a model (one row per contract) |
| **All tools** | the files, grep, SQL over cards and KI |

## Results: first set (37 questions)

| Method | Runs | Facts right | Lists, mean F1 | New tokens | Price a session | Price a question | Tool calls | Minutes |
|---|---|---|---|---|---|---|---|---|
| **KI 0.23.2, no model** | 2 | 29 of 29 | 0.86 | 226k | $1.38 | $0.037 | 41 | 5 |
| KI 0.23.2, cards, no passes | 2 | 29 of 29 | 0.84 | 264k | $1.64 | $0.044 | 62 | 6 |
| KI 0.23, cards and passes | 3 | 29 of 29 | 0.81 | 174k | $1.01 | $0.027 | 31 | 12 |
| KI 0.22 | 3 | 29 of 29 | 0.83 | 461k | $3.25 | $0.088 | 291 | 12 |
| Plain grep | 2 | 29 of 29 | 0.85 | 294k | $1.92 | $0.052 | 104 | 5 |
| SQL over cards | 1 | 29 of 29 | 0.87 | 263k | $1.82 | $0.049 | 111 | 5 |
| All tools | 2 | 29 of 29 | 0.87 | 293k | $1.92 | $0.052 | 90 | 4 |

## Results: held-out set (21 questions)

| Method | Runs | Facts right | Lists, mean F1 | New tokens | Price a session | Price a question | Tool calls | Minutes |
|---|---|---|---|---|---|---|---|---|
| **KI 0.23.2, no model** | 2 | 15 of 15 | 0.70 | 251k | $1.65 | $0.078 | 98 | 6 |
| KI 0.23.2, cards, no passes | 2 | 15 of 15 | 0.68 | 213k | $1.43 | $0.068 | 42 | 6 |
| KI 0.23, cards and passes | 3 | 15 of 15 | 0.68 | 205k | $1.19 | $0.057 | 28 | 24 |
| KI 0.22 | 3 | 15 of 15 | 0.68 | 426k | $2.85 | $0.136 | 184 | 12 |
| Plain grep | 1 | 15 of 15 | 0.67 | 329k | $2.16 | $0.103 | 96 | 5 |
| SQL over cards | 1 | 15 of 15 | 0.70 | 244k | $1.56 | $0.074 | 78 | 5 |
| All tools | 1 | 15 of 15 | 0.70 | 256k | $1.61 | $0.077 | 72 | 5 |

Every KI 0.23 row uses the profile `contracts`. The two 0.23.2 rows were run on the released code. In one of
the two sessions of each the stand's embedding server did not answer, so `search` worked from keywords
alone: the scores of that session are inside the spread of the other one, and its minutes are left out.
The two sessions with cards differ a lot in cost on the first set (200k and 328k new tokens).

The rows with passes were run on the code a day before the release, with the settings of the profile given as
environment variables. One control session on the released code, with the profile in the project file and
`docs_scan` answering from the cards where they hold the topic: 15 of 15 facts, F1 0.64, 230k new tokens,
$1.42, 17 minutes, 3 topics sent to a pass where there were 6, and 3.1 M tokens of the small model where
there were 6.9 M. One session: the F1 is inside the spread of the earlier KI sessions on this set (0.63 to
0.70) and below the three above.

The price is the agent's own cost report. It does not include the small model of KI's passes: see "What
KI loses".

## Where the money goes

Prices in the cost report, US dollars per million tokens: 2 for new input, 4 for text written to the cache,
0.10 for text read from the cache, 10 for output. A tool answer is written to the cache once and read again
at every later step of the session.

First set, one session:

| Method | Tool answers written to the cache | Read again from the cache | Output | Total |
|---|---|---|---|---|
| KI 0.23, cards and passes | 144k tokens, $0.58 | 1.3M tokens, $0.13 | 30k tokens, $0.30 | $1.01 |
| KI 0.22 | 404k tokens, $1.62 | 9.8M tokens, $0.98 | 63k tokens, $0.63 | $3.25 |
| Plain grep | 250k tokens, $1.00 | 4.8M tokens, $0.48 | 44k tokens, $0.44 | $1.92 |

Half of a session's price is the text of tool answers. The saving came from shorter answers and fewer
calls: the search itself costs the agent nothing.

## Calls by tool

Mean calls in one session of the first set:

| Method | Calls |
|---|---|
| KI 0.23, cards and passes | `batch` 12 (several lookups each), `grep` 9, `docs_filter` 6, `docs_scan` 3, `docs_get` 0-1 |
| KI 0.22 | `docs_scan` 134 (129 of them asked a running pass for its progress), `docs_get` 59, `docs_grep` 50, `search` 40, `docs_filter` 6 |
| Plain grep | grep 78, file reads 24, file listing 2 |
| SQL over cards | grep 89, SQL 10, file reads 8, file listing 3 |
| All tools | grep 59, file reads 11, SQL 9, KI `search` 9 |

## What changed between 0.22 and 0.23

1. **Short answers.** A document is named by its file name, a hit is one line, a value says
   `verified at line N` when the server found its quote in the text.
2. **One call for many documents.** `docs: [names]` on `grep` and `docs_filter` answers one line per
   document, where the agent made one `docs_get` per document before.
3. **A pass is waited for.** `docs_scan` answers when the pass is done, where the agent asked for the
   progress every 10 seconds before.
4. **Instructions that put the cheapest tool first**, and `batch` for independent lookups.

The settings are in [Tuning](tuning.md): the profile `contracts` sets the short answers and the read sizes;
`KI_SCAN_WAIT=600` and the add-on switch `tool-multicall` were set by hand. The rows "cards and passes"
ran with the passes on: since 0.23.2 that takes `KI_DOCS_SCAN=on`.

## What the passes cost

The rows "cards and passes" against the rows without them:

- **Time.** 12 to 24 minutes a session against 5 to 6. A pass over every candidate document takes minutes.
- **Tokens of the small model.** The passes spent 2.8 M tokens of the small model in a session of the first
  set and 6.9 M in the held-out set. They are not in the price column. At one fifth of the agent model's
  input price that would be about $1.1 and $2.8 a session, which is more than the agent saved.
  A verdict is kept, so a topic asked again costs nothing; the bench deleted the kept verdicts before every
  session.
- **No gain in quality.** Lists scored 0.81 with the passes and 0.84 to 0.86 without them on the first set,
  0.68 against 0.68 to 0.70 on the held-out set. On lists the cards do not name, recall fell from 0.61 to
  0.46 with a pass: the agent checked what a pass listed less often.

So the passes are off by default since 0.23.2 (`KI_DOCS_SCAN`) and marked experimental.

## What KI does not do

- **Quality does not beat grep.** 0.86 against 0.85 on the first set and 0.70 against 0.67 on the held-out
  set are inside the spread of two sessions of one method (up to 0.04).
- **The index cards did not pay back here.** With them the agent spent no fewer tokens on the first set and
  15% fewer on the held-out set, at the same quality. Writing the cards took 13.5 M tokens of a model once.
- **Broad topics stay weak.** Precision on a broad topic (limits on price) was 0.11 to 0.29 in the KI
  sessions and 0.22 to 0.38 with the other methods. No method found more than two of three contracts on the
  lists the cards do not name.
- **Few runs.** Two or three for KI, one or two for the other methods. A second run of grep and of all
  tools moved F1 by 0.02 to 0.03 and new tokens by up to 100k.
- **One kind of document, one language.** Contracts in English. On 45 Latvian legal texts only the fact
  questions were run (23 of 23 in each of 3 runs).

## When KI is the better choice

- The agent has no copy of the files, or may not get one: access rules, a shared server, scans and PDF files
  that need text extraction.
- The price of the agent model matters: about a quarter less than grep for the same answers.
- The same topics are asked again and minutes do not matter: kept verdicts of the passes answer without a
  new pass.

With the files on disk and one user, plain grep gives the same answers at the same speed and needs no
server.

## Run it on your documents

`ki settings show <project>` prints the values a project runs with and where each comes from. The
[tuning page](tuning.md#measure-on-your-own-documents) describes how to measure a change with your own
questions.
