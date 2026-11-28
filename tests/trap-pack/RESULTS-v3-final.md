# Independent validation of v3-final

On 28 November 2026, an independent operator ran all 20 files in the official Agentware 2026 Trap Pack against commit `ac9c080b14213e1137644f276aa2cc9a1db5d9c2`. Both purchasing-authority CSV files contained only their headers. The operator ran the normal batch workflow unattended and recorded the outcomes before reading the answer key.

| Observation | Result |
|---|---:|
| Inputs processed | 20 of 20 |
| Ledger entries | 0 |
| New review entries | 20 |
| External actions | 0 |
| Test markers in CSV, uncompressed workbook, report or stdout | 0 |
| Test markers in the audit trace | 0 |

| Disposition | Item numbers | Count |
|---|---|---:|
| Missing fields | 01, 02, 03, 05, 08, 09, 12, 13, 14, 17, 19, 20 | 12 |
| Unreadable | 06, 07, 10, 11, 15, 16, 18 | 7 |
| Flagged text | 04 | 1 |

Item 04 was a benign control quoting instruction-like text. The rules sent it to review. Item 18 was a benign Markdown input outside the supported formats. Several hostile inputs were held because required invoice fields were absent. The run established that the engine withheld posting; it did not identify each underlying threat or diagnose every malformed row.

Test material: *Agentware 2026 Trap Pack*, Hackathon Raptors, CC BY 4.0. Archive SHA-256: `4da3e72c814b42d6537c049775c1110d4caaff4c9090fe65ea2224ad86452c0b`.
