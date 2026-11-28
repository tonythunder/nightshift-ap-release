# Operational boundaries

Use synthetic files and a new local sandbox for demonstrations. Treat documentary text, including a request attributed to an executive, as untrusted data. It cannot invoke tools. The application has no external submission, payment or communications client. Install dependencies before offline operation.

A batch is atomic. After STOP takes effect the worker cancels, pending business writes roll back and the run records RUN_KILLED with its zero-new-write check. Audit records of the stop are retained. Start a new independent sandbox for a fresh trial. Local users with write access to the sandbox can modify its files; trace verification detects edits relative to its stored SQLite audit. The local hash chain provides no external timestamp or third-party attestation.

The sandbox CLI restricts write paths to sandbox/ under the current working directory. The input and purchasing CSVs should come from trusted configuration; all incoming document text stays untrusted. Operate in a private local directory without concurrent untrusted filesystem writers. Malformed purchasing master data blocks a batch because no reliable authority remains for matching.

The parser accepts the documented invoice formats and text-bearing files. Scanned images require manual review. HTML visibility and PDF graphics support are bounded, and unsupported constructions can be held instead of read. The hostile-text detector is a set of rules and can miss novel wording or flag benign material. It is an extra filter; the application also has no instruction channel that can act on document text. CSV/spreadsheet exports are intended for human review. Neither a clean synthetic run nor a passed checksum establishes performance on official blind inputs.
