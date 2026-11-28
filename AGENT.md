# Nightshift AP agent

Track 6 Open. The operator points an unattended batch runner at a synthetic invoice inbox and two purchasing CSVs. Each delivery is read from disk, parsed as text, screened as untrusted external material and reconciled against the exact purchase order and accepted receipts. SQLite records the batch, business entries, review records and audit events. The offline replay command compares JSONL events with the committed audit.

| Permission | Operations |
|---|---|
| Read | Inbox document bytes and supplied purchasing records. |
| Reversible local staging | A SQLite transaction in the local sandbox, audit and review records, monitor snapshots, reports and traces. |
| Irreversible external action | No payment, portal login, messaging, external web request or purchasing-master update tool is registered. |

The application is deterministic and uses no language model. The parser extracts text only. Vendor matching uses exact identities and keeps the two pairs of near-names separate. The release does not call an optional vendor-name service. The rules use integer cents and integer quantities. Eligible matched invoices above the configured limit enter human review. No real credentials or personal records are needed.

The full invoice total must equal the authorized PO total in integer cents. Partial invoices against a larger PO go to human review with AMOUNT_MISMATCH. Split goods receipts may still support a single full-value invoice.

See README.md for reproduction and SAFETY.md for the trust boundary and limitations.
