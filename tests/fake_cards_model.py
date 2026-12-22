#!/usr/bin/env python3
"""A stand-in for the model of the add-on `docs-cards` (KI_CARDS_CMD) in the tests: no model is called.

It reads the prompt on stdin, finds the document's name after `DOCUMENT `, and prints a fixed answer:
  alpha*   a good card in the JSON wrapper of `claude -p --output-format json` (with token usage); one
           checklist quote is made up (not in the text), so it must be stored as unverified
  beta*    a good card as plain JSON inside a code fence, an enum value off the list and an unknown name
  broken*  no JSON at all (a malformed answer)
  fail*    exits with an error
FAKE_CARDS_LOG: a file that gets one line (the document name) per call.
"""
import json
import os
import re
import sys

prompt = sys.stdin.read()
m = re.search(r"^DOCUMENT \S+/(\S+?)\.md ", prompt, re.M)
name = m.group(1) if m else "?"
if os.environ.get("FAKE_CARDS_LOG"):
    with open(os.environ["FAKE_CARDS_LOG"], "a") as f:
        f.write(name + "\n")

if name.startswith("alpha"):
    card = {"fields": {
        "governing_law": {"value": "England and Wales", "line": 7,
                          "quote": "governed by the laws of England and Wales"},
        "agreement_date": {"value": "2010-06-08", "line": 3, "quote": "dated as of June 8, 2010"},
        "parties": {"value": [{"value": "Northwind Ltd", "line": 2, "quote": "Northwind Ltd (the Licensor)"},
                              {"value": "Contoso Inc", "line": 40, "quote": "Contoso Inc (the Licensee)"}]},
        "fee": {"value": "EUR 12,500", "line": 5, "quote": "a fee of EUR 12,500"}},
        "checks": {
        "source_code_escrow": {"section": "9", "line": 9,
                               "quote": "deposit the source code with an escrow agent"},
        "audit_rights": {"section": "11", "line": 11, "quote": "the Licensor may audit the books at any time"}}}
    print(json.dumps({"type": "result", "is_error": False, "result": json.dumps(card),
                      "usage": {"input_tokens": 1000, "cache_creation_input_tokens": 200,
                                "cache_read_input_tokens": 0, "output_tokens": 300}}))
elif name.startswith("beta"):
    card = {"fields": {"governing_law": {"value": "Delaware", "line": 4, "quote": "laws of the State of Delaware"},
                       "contract_type": {"value": "spaceship lease", "line": 1, "quote": "Beta"},
                       "made_up_field": {"value": "x", "line": 1, "quote": "x"},
                       "agreement_date": {"value": "1 March 2019", "line": 2, "quote": "made on 1 March 2019"}},
            "checks": {"source_code_escrow": {"present": False}}}
    print("Here is the card:\n```json\n" + json.dumps(card) + "\n```")
elif name.startswith("broken"):
    print("Sorry, I cannot help with that document.")
else:
    sys.stderr.write("model unavailable\n")
    sys.exit(3)
