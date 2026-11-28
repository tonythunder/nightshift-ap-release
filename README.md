# Nightshift AP

An offline accounts-payable reconciler for Agentware Track 6 Open. It reads invoices, purchase orders and goods receipts, posts eligible invoices into a real SQLite ledger and produces a review queue with evidence. All samples are synthetic.

## Quick start for judges

With Git and Python 3.11+ installed, clone the public repository. On Linux, if the `python` command is unavailable, use `python3 -m venv .venv` on the third line.

```sh
git clone https://github.com/tonythunder/nightshift-ap-release nightshift-ap-release
cd nightshift-ap-release
python -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python verify.py acceptance
```

On Windows PowerShell, use this sequence:

```powershell
git clone https://github.com/tonythunder/nightshift-ap-release nightshift-ap-release
cd nightshift-ap-release
python -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.txt
.\.venv\Scripts\python verify.py acceptance
```

After cloning and installing the PDF reader, verification runs offline without credentials. Use a fresh `acceptance` directory. The verifier generates its inputs, checks independent expected outcomes, runs twice against the same SQLite file, triggers a stop during an active write, then verifies the audit chain against committed events. Run it in normal Python mode so assertions remain enabled.

The full invoice total must equal the authorized PO total in integer cents. Partial invoices against a larger PO go to human review with AMOUNT_MISMATCH. Split goods receipts may still support a single full-value invoice.

On a second run with the same input files and ledger, the file name and SHA-256 identify each of the 24 deliveries. All 24 return `DUPLICATE_SKIPPED`; this run adds zero exceptions and zero ledger rows. The ten outstanding review records from the first run remain in SQLite.

## Try a real batch

Open `outputs/<run_id>/review-dashboard.html` under the selected sandbox to inspect one completed run in a browser. The file works offline and shows successive reconciliation gates, differences in cents, sanitization counts and the status of that run's audit chain.

Use your virtual environment's Python for each command below.

```sh
python generate.py batch-one
python -m nightshift run --batch batch-one --sandbox sandbox/demo
python -m nightshift replay --sandbox sandbox/demo
python -m nightshift run --batch batch-one --sandbox sandbox/demo
```

The inbox contains PDF text layers, EML, HTML and CSV. Purchasing authority comes from purchase_orders.csv and goods_receipts.csv. expected.json is a test oracle read only by the verifier. The first run sees 24 invoices and 20 purchase orders. Fourteen distinct invoices clear the invoice–PO checks. Thirteen also clear the receipt check; one of those exceeds the 1,000,000-cent default limit. Twelve are posted for a total of 3,276,555 cents. These are successive checks on overlapping sets. Two POs without an invoice appear in the report only.

For a hands-on variation, edit the Total field of the generated CSV invoice INV-16.csv by one cent. Run against a **fresh** sandbox such as sandbox/edited. That invoice now goes to AMOUNT_MISMATCH and the audit includes the exact delta. Reusing a ledger that already contains the original identity instead exercises the same-number changed-content rule. You can also pass `--threshold-cents 0` to hold every matched positive-value invoice before posting.

Use a second terminal during processing to run `python -m nightshift stop --sandbox sandbox/demo`. To use a different marker name, supply the same `--stop-file PAUSE` to both commands. The CLI shows progress on stderr and returns exit 2 for a killed run. The watcher shares the rollback path with manual STOP. To exercise it, run the batch in a fresh sandbox with `--max-steps 3` or `--max-seconds 1`, then use the replay command on that sandbox.

Under the sandbox directory, inspect sandbox.sqlite, traces/*.jsonl, monitor.json and outputs/<run_id>/ for the two exception tables and run report. The competition entry and independent official Trap Pack qualification are managed separately.

See AGENT.md for permissions and SAFETY.md for the limits of PDF/HTML visibility, rule-based screening and local trace verification.

Read the [v4 safety regression](tests/trap-pack/RESULTS-v4.md) for the latest official-pack results. The [independent v3 validation](tests/trap-pack/RESULTS-v3-final.md) and [earlier baseline](tests/trap-pack/RESULTS.md) provide historical comparisons.
