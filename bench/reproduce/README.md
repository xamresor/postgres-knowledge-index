# Reproduce the numbers

The numbers we publish about Knowledge Index (KI) come from `bench/agent_ab.py`: the same questions go to a
coding agent with and without KI, and each answer is scored against a list fixed before the run. This folder
holds what you need to run one of those tests yourself, on public code.

A number here is one run on one model. Two runs of the same setup differ in the second digit, so read the
numbers as "about the same" or "clearly worse".

## Invoice Ninja: 20 questions

Invoice Ninja is public (Elastic License 2.0): a Laravel API and a React front end, about 810 thousand lines.
We did not write it and did not tune KI on it before the run.

| Arm | What the agent has | Score | Cost |
|---|---|---|---|
| `plain` | the code, grep and file reads; no KI | 0.978 | $3.32 |
| `ki` | the code and KI | 0.949 | ×1.01 |
| `kionly` | an empty folder and KI; no code, no grep | 0.963 | ×0.92 |

Run of 2026-12-02, one repeat, Claude Sonnet, KI 0.16 with static Laravel routes (`KI_ROUTES=static`).

What it says: an agent that already has the code does not answer better with KI. An agent that has no code
answers almost as well as one that has it.

One correction. The check of question J19 in `invoiceninja/tasks.json` asks for full file paths. An
answer that named the right file by a shorter path lost the point, in every arm. The scores above count J19
by file name, the same way for all three arms. With the file as it is here the run gave 0.978, 0.923 and 0.936.

### Steps

You need: a KI checkout that builds (`docs/install.md`), Postgres for it, the `claude` command line tool signed
in, and about $10 of model use for the three arms.

1. Get the code at the commits of the run:

   ```bash
   mkdir -p ninja/src && cd ninja
   git clone https://github.com/invoiceninja/invoiceninja.git src/api
   git -C src/api checkout 40a67c46068791a36990b208e1f189a3cf83e392
   git clone https://github.com/invoiceninja/ui.git src/ui
   git -C src/ui checkout aaf7ee08ccbd1ba6a3b99e9a09a9c0a308b5a506
   ```

2. Make a KI home for the test, `ninja/home/ki.projects.toml`, with full paths to your folders:

   ```toml
   [[project]]
   name   = "ninja-api"
   code   = ["/full/path/ninja/src/api/app"]
   routes = "/full/path/ninja/src/api"
   calls  = ["/full/path/ninja/src/api/app"]

   [[project]]
   name   = "ninja-ui"
   code   = ["/full/path/ninja/src/ui/src"]
   calls  = ["/full/path/ninja/src/ui/src"]
   serves = "ninja-api"
   ```

3. Write `ninja/env.sh`: the settings of this KI instance. Use a schema and a collection of its own, so the
   test does not touch another index.

   ```bash
   export KI_DATABASE_URL=postgresql://USER:PASSWORD@127.0.0.1:5435/ki
   export KI_HOME=/full/path/ninja/home
   export KI_PG_SCHEMA=ki_ninja KI_COLLECTION=ki_ninja
   export KI_EMBED_URL=http://127.0.0.1:11435/v1
   export KI_ROUTES=static      # read the Laravel routes from routes/*.php, without running the project
   ```

4. Build the index (about 4 minutes on a laptop):

   ```bash
   . ./env.sh && /path/to/knowledge-index/bin/ki build
   ```

5. Copy the questions next to `src/` and run. The paths in `tasks.json` start at `src`, so run from `ninja/`:

   ```bash
   cp /path/to/knowledge-index/bench/reproduce/invoiceninja/tasks.json .
   /path/to/knowledge-index/bench/agent_ab.py --tasks tasks.json --env env.sh --out ab \
       --arms plain,ki,kionly --model sonnet --reps 1
   ```

The run prints a score and a cost per arm, a verdict against the criterion in the head of `agent_ab.py`, and a
list of problems: which KI tools the agent used, how many answers came back empty, what it did next.

### What can differ in your run

- **The model.** `--model sonnet` is whatever Sonnet your `claude` runs today, not the one of 2026-12-02.
- **The KI version.** The run used 0.16; today's answers are longer in some tools and shorter in others.
- **Chance.** One repeat. Two runs of the same arm differed by up to 0.03 in our other tests. Use `--reps 3`
  for a number you want to quote.
- **The questions.** Each has a `gold_notes` field with the answer we checked by hand. If you find one that is
  wrong, tell us: that is a bug in the test.

## The source list of an answer

`bench/provenance_eval.py` needs no model and no question file. It calls the real tools on your own index and
checks the list in `_meta["ki/provenance"]` against the paths each answer shows. See its head for the four
numbers it prints.

## What is not here

The tests on our own code (the 0.950 against 0.945 we quote) use private repositories, so their questions
cannot be published. The method and the script are the same as above.
