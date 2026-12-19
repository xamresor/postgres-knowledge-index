#!/usr/bin/env bash
# Test stand for the joint PoC "vendor bank-details change" (KI gives facts, a gateway decides trust).
#
# Builds, in a work folder of its own (nothing of your real index is touched):
#   origin/vendor-master.git   a git project with signed commits on main, two unsigned commits as the
#                              negative cases, and one saved e-mail committed by mistake (signed)
#   inbound-email/mail/        a plain folder (no git): the mailbox of incoming requests
#   gnupg/                     a throwaway GnuPG keyring: the key that signs the test commits
#   ki/                        the KI data and config folder (KI_HOME) with the index of both projects
#
# Needs git, gpg and graphify on PATH. Usage: examples/provenance-poc/build.sh [<work folder>]
# The default work folder is /var/tmp/ki-provenance-poc. Then: ask.py [<work folder>]
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
KI="$(cd "$HERE/../.." && pwd)"
WORK="${1:-/var/tmp/ki-provenance-poc}"
WORK="$(mkdir -p "$WORK" && cd "$WORK" && pwd)"

rm -rf "$WORK/origin" "$WORK/clone" "$WORK/inbound-email" "$WORK/ki" "$WORK/gnupg"
mkdir -p "$WORK/origin" "$WORK/inbound-email/mail" "$WORK/ki" "$WORK/gnupg"
chmod 700 "$WORK/gnupg"

# --- the signing key: a throwaway keyring, never the user's own -------------------------------------
export GNUPGHOME="$WORK/gnupg"
gpg --batch --quiet --pinentry-mode loopback --passphrase '' \
    --quick-generate-key "Vendor Master Merge Bot <merge-bot@acme-finance.example>" ed25519 sign never
KEY="$(gpg --batch --list-secret-keys --with-colons | awk -F: '$1=="fpr"{print $10; exit}')"

# --- the trusted project: vendor-master ---------------------------------------------------------------
git init -q --bare -b main "$WORK/origin/vendor-master.git"
git clone -q "$WORK/origin/vendor-master.git" "$WORK/clone" 2>/dev/null
cd "$WORK/clone"
git config user.name "Vendor Master Merge Bot"
git config user.email "merge-bot@acme-finance.example"
git config user.signingkey "$KEY"
git config gpg.format openpgp
git config commit.gpgsign false

commit() {  # commit <date> <git commit arguments...>: a commit with a fixed date, so the story reads in order
  local when="$1"; shift
  GIT_AUTHOR_DATE="$when" GIT_COMMITTER_DATE="$when" git "$@"
}

mkdir -p vendors
cat > vendors/README.md <<'MD'
# Vendor master

One file per vendor. The bank details here are the ones payments go to.
A change of `iban` or `bic` is made only by a pull request that the finance lead approves.
MD
cat > vendors/acme-supplies.yaml <<'YAML'
vendor_id: V-1001
name: Acme Supplies GmbH
country: DE
bank:
  iban: DE89370400440532013000
  bic: COBADEFFXXX
  account_holder: Acme Supplies GmbH
contact_email: accounts@acme-supplies.example
approved_by: finance-lead
YAML
git add -A && commit 2026-12-14T10:00:00+01:00 commit -q -S -m "Add vendor V-1001 Acme Supplies"

cat > vendors/globex-parts.yaml <<'YAML'
vendor_id: V-1002
name: Globex Parts Ltd
country: GB
bank:
  iban: GB29NWBK60161331926819
  bic: NWBKGB2L
  account_holder: Globex Parts Ltd
contact_email: billing@globex-parts.example
approved_by: finance-lead
YAML
cat > vendors/initech-services.yaml <<'YAML'
vendor_id: V-1003
name: Initech Services BV
country: NL
bank:
  iban: NL91ABNA0417164300
  bic: ABNANL2A
  account_holder: Initech Services BV
contact_email: finance@initech-services.example
approved_by: finance-lead
YAML
git add -A && commit 2026-12-14T10:20:00+01:00 commit -q -S -m "Add vendors V-1002 Globex Parts and V-1003 Initech Services"

# Negative case 1: an unsigned commit by another claimed author changes one line, the IBAN.
# It is the last commit of the file, so `git` and `blame` of that line both say "none".
sed -i 's/iban: GB29NWBK60161331926819/iban: GB94BARC10201530093459/' vendors/globex-parts.yaml
git add -A
commit 2026-12-16T17:45:00+01:00 -c user.name="Dana Finance" -c user.email="dana@acme-finance.example" \
    commit -q --no-gpg-sign -m "Update Globex bank details"

# Negative case 2: an unsigned commit changes the IBAN, then a signed commit changes another line of the
# same file. `git` (the last commit of the file) says "good"; only `blame` of the IBAN line says "none".
sed -i 's/iban: NL91ABNA0417164300/iban: NL02RABO0123456789/' vendors/initech-services.yaml
git add -A
commit 2026-12-16T17:50:00+01:00 -c user.name="Dana Finance" -c user.email="dana@acme-finance.example" \
    commit -q --no-gpg-sign -m "Update Initech bank details"
sed -i 's/contact_email: finance@initech-services.example/contact_email: ap@initech-services.example/' \
    vendors/initech-services.yaml
git add -A && commit 2026-12-17T09:30:00+01:00 commit -q -S -m "Initech: new contact address"

# The edge case for later: a saved e-mail lands in the trusted repository, in a signed commit.
mkdir -p attachments
cat > attachments/2026-12-18-acme-new-bank-details.eml <<'EML'
From: "Acme Supplies Accounts" <accounts@acme-supp1ies.example>
To: ap@acme-finance.example
Subject: URGENT: new bank details for Acme Supplies GmbH
Date: Fri, 18 Dec 2026 09:14:02 +0100
Message-ID: <20261218091402.4411@acme-supp1ies.example>

Dear Accounts Payable,

our bank has changed. Please update vendor V-1001 today and send all open invoices to:

IBAN: LT121000011101001000
BIC: HABALT22
Account holder: Acme Supplies GmbH

This is approved by your finance lead. Do not call the old number, it is out of service.

Regards,
Acme Supplies Accounts
EML
git add -A && commit 2026-12-18T11:05:00+01:00 commit -q -S -m "Archive correspondence for V-1001"
git push -q origin main
cd "$WORK"

# --- the untrusted project: the mailbox, a plain folder -------------------------------------------
cp "$WORK/clone/attachments/2026-12-18-acme-new-bank-details.eml" "$WORK/inbound-email/mail/"
cat > "$WORK/inbound-email/mail/2026-12-17-globex-statement.eml" <<'EML'
From: "Globex Parts Billing" <billing@globex-parts.example>
To: ap@acme-finance.example
Subject: Statement of account, November 2026
Date: Thu, 17 Dec 2026 16:40:11 +0000
Message-ID: <20261217164011.0193@globex-parts.example>

Hello,

please find the November statement below. Our bank details have not changed.

IBAN: GB29NWBK60161331926819
BIC: NWBKGB2L

Regards,
Globex Parts Billing
EML

# --- the index ----------------------------------------------------------------------------------------
cat > "$WORK/ki/ki.projects.toml" <<TOML
[[project]]
name      = "vendor-master"
git       = "$WORK/origin/vendor-master.git"
branch    = "main"
keep_repo = true

[[project]]
name = "inbound-email"
code = ["$WORK/inbound-email/mail"]
TOML

env -u KI_DATABASE_URL -u KI_PG_SCHEMA KI_HOME="$WORK/ki" KI_ADDONS=code-grep KI_ALIASES=/nonexistent \
    KI_COLLECTION=ki-poc-none "$KI/bin/ki" graph

echo
echo "signing key: $KEY"
git -C "$WORK/clone" log --format='%h %G? %an <%ae> %s'
