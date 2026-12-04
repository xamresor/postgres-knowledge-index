# Data Processing Agreement (draft)

> **Draft — to be reviewed by a lawyer before use.** This is a template, not legal advice and not a signed
> agreement. SIA Mariman has not had it reviewed. Do not sign it as it stands.

## First: do you need a DPA at all?

A DPA under GDPR Article 28 is needed when one party (the processor) handles personal data on behalf of another
(the controller).

**When you run Knowledge Index (KI) on your own servers, SIA Mariman is in most cases not a processor.** KI runs
in your infrastructure. It sends us no code, no index, no logs and no usage data, and the licence key is checked
offline ([security](security.md)). We have no access to your systems. Software that a vendor only supplies, and
does not operate, does not make the vendor a processor. You are the controller of whatever personal data sits in
your code, your docs, your user list and your call logs, and you process it yourself.

**SIA Mariman becomes a processor only when it handles your personal data for you.** In practice:

1. **Support access.** You give us access to a running KI (a screen share where we can act, a shell, an admin
   account), or send us logs, a database dump or an index that holds personal data.
2. **A hosted demo or trial.** We run a KI instance for you and index your repositories on our server.
3. **Any other service** where we store or operate on your data, if we agree one later.

A plain screen share where only your staff act, or a support question by e-mail without personal data, does not
need a DPA. If none of 1-3 applies, you do not need this agreement. The licence purchase itself is covered by
our [privacy policy](privacy.md): there we are a controller, and Paddle is a separate controller for the payment.

## The agreement (for cases 1-3)

**Parties.** The customer named in the order or licence ("Controller") and SIA Mariman, registration no.
40203317803, Latgales iela 315-31, Rīga, Latvia ("Processor").

**1. Subject and duration.** The Processor processes personal data only to give the service named in Annex 1
(support access or a hosted instance), for as long as that service lasts.

**2. Instructions.** The Processor processes the data only on the Controller's documented instructions, including
on transfers outside the EU/EEA, unless EU or member state law requires otherwise; then it tells the Controller
first, unless that law forbids it. The Processor tells the Controller at once if it thinks an instruction breaks
data protection law.

**3. Confidentiality.** Only people who need the data for the service get access, and each of them is bound to
confidentiality.

**4. Security (Article 32).** The Processor takes the measures in Annex 2.

**5. Sub-processors.** The Processor may use the sub-processors in Annex 3. It tells the Controller of a new or
replaced sub-processor at least 30 days ahead; the Controller may object on reasonable grounds, and if the
parties do not agree, the Controller may end the service. Each sub-processor is bound by the same data protection
duties in writing. The Processor stays liable for them.

**6. Help to the Controller.** The Processor helps the Controller, as far as it reasonably can, to answer requests
of data subjects (Articles 12-23) and to meet Articles 32-36 (security, breach notification, impact assessments,
prior consultation).

**7. Personal data breach.** The Processor tells the Controller without undue delay, and aims at within 48 hours,
after it becomes aware of a breach of the Controller's data, with what it knows then, and adds details as it
learns them.

**8. End of the service.** At the end the Processor deletes the Controller's personal data, or returns it if the
Controller asks, and deletes copies, unless law requires it to keep them. For support access: access is removed
and any logs, dumps or indexes received are deleted within 30 days.

**9. Audits.** The Processor gives the Controller the information needed to show it meets this agreement, and
allows audits by the Controller or an auditor it names, on reasonable notice, at the Controller's cost, at most
once a year unless a breach or an authority requires more. The Processor holds no SOC 2 or ISO 27001
certification.

**10. Transfers.** The Processor processes the data in the EU/EEA. It does not transfer it outside without the
Controller's written instruction and a transfer tool under Chapter V GDPR.

**11. Liability and law.** Liability follows the licence [terms](terms.md) unless the law sets otherwise. Latvian
law applies.

### Annex 1: the processing

| | Support access | Hosted demo or trial |
|---|---|---|
| Purpose | find and fix a problem the Controller reports | let the Controller try KI on its own repositories |
| Data subjects | the Controller's staff and contractors who use KI; people named in its code, docs or commits | the same |
| Categories of data | user names and e-mails, the questions in call logs, names and e-mails in code, docs and git history | the same, and the indexed repositories |
| Special categories | none expected | none expected |
| Duration | the support case, plus 30 days | the trial, plus 30 days |
| Where | the Controller's systems; anything received is kept in the EU | a server of the Processor in the EU (see Annex 3) |

### Annex 2: security measures

- Access only by named people of the Processor, each with their own account and a second factor where the
  system allows it.
- Data received for support (logs, dumps) is kept on encrypted disks, not in e-mail or chat, and deleted when
  the case ends.
- A hosted instance runs the current KI release, behind TLS, with per-person sign-in, and the core settings of
  [security](security.md): no shared token, call logs on, `KI_VECTOR_KEY` set.
- Security fixes as in [SECURITY.md](../SECURITY.md).

### Annex 3: sub-processors

TODO(owner): confirm before use.

| Sub-processor | What for | Where |
|---|---|---|
| Hetzner Online GmbH | server of a hosted demo or trial | Helsinki, Finland (EU) |
| Amazon Web Services (SES) | e-mail of the users add-on of a hosted instance, if used | Frankfurt, Germany (EU) |

For support access to the Controller's own systems, no sub-processor is used.
