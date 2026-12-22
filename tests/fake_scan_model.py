#!/usr/bin/env python3
"""A stand-in for the model of the tool `docs_scan` (add-on `docs-cards`, KI_CARDS_CMD) in the tests: no
model is called.

The expansion prompt ("A search must find EVERY document") gets two paraphrases and three patterns, one
of them not a valid regular expression. The comparison with the index cards ("Is one item the same thing") gets
the answer FAKE_SCAN_MATCH, "<item>|<relation>" (default: none; "garbage": no JSON). A judging prompt is answered by the markers in its passages:
  MARK-YES      yes, quoting the line with the marker (the quote is in the text: verified)
  MARK-MADEUP   yes, with a quote that is not in the text (unverified)
  MARK-UNSURE   unsure, quoting the line
  MARK-FAIL     exits with an error (a failed call)
  else          no
The answers come in the JSON wrapper with token usage that cards_build.py reads from a command.
FAKE_SCAN_LOG: a file that gets one line per call (EXPAND, MATCH, or the document name).
FAKE_SCAN_SLEEP: seconds each judging call waits (a long pass).
"""
import json
import os
import re
import sys
import time

prompt = sys.stdin.read()


def log(word: str) -> None:
    if os.environ.get("FAKE_SCAN_LOG"):
        with open(os.environ["FAKE_SCAN_LOG"], "a") as f:
            f.write(word + "\n")


def answer(obj) -> None:
    print(json.dumps({"type": "result", "is_error": False, "result": json.dumps(obj),
                      "usage": {"input_tokens": len(prompt) // 4, "cache_creation_input_tokens": 0,
                                "cache_read_input_tokens": 0, "output_tokens": 40}}))


if "A search must find EVERY document" in prompt:
    log("EXPAND")
    answer({"paraphrases": ["The supplier shall not charge the buyer more than any other customer.",
                            "No other sponsor shall receive any benefit of greater value."],
            "patterns": [r"best\s+price", r"lowest\s+(price|fee)", r"((unclosed"]})
    sys.exit(0)

if "Is one item the same thing" in prompt:
    log("MATCH")
    item, _, relation = os.environ.get("FAKE_SCAN_MATCH", "none|none").partition("|")
    if item == "garbage":
        print("I would say it is the same.")
    else:
        answer({"item": item, "relation": relation, "reason": "compared"})
    sys.exit(0)

m = re.search(r"of the document \S+?/(\S+?)\.md\. ", prompt)
name = m.group(1) if m else "?"
log(name)
if os.environ.get("FAKE_SCAN_SLEEP"):
    time.sleep(float(os.environ["FAKE_SCAN_SLEEP"]))
rows = [re.match(r"^(\d+): (.*)$", ln) for ln in prompt.split("PASSAGES", 1)[-1].split("\n")]
rows = [(int(r.group(1)), r.group(2)) for r in rows if r]


def marked(word):
    return next(((n, t) for n, t in rows if word in t), None)


if marked("MARK-FAIL"):
    sys.stderr.write("model unavailable\n")
    sys.exit(3)
hit = marked("MARK-YES")
if hit:
    answer({"verdict": "yes", "line": hit[0], "quote": hit[1].strip(), "reason": "the clause is there"})
elif marked("MARK-MADEUP"):
    answer({"verdict": "yes", "line": marked("MARK-MADEUP")[0], "quote": "terms no worse than any licensee gets",
            "reason": "made up"})
elif marked("MARK-UNSURE"):
    n, t = marked("MARK-UNSURE")
    answer({"verdict": "unsure", "line": n, "quote": t.strip(), "reason": "cut off"})
else:
    answer({"verdict": "no", "reason": "nothing like it"})
