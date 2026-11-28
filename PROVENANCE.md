# Build history and independent verification

The Git history starts at `6646f89ecc9fb6fffd1b13515abc20a5c36063f3`. Its first commit includes the initial SQLite sandbox, STOP test and .gitignore. The original v3-final bundle resolves to `ac9c080b14213e1137644f276aa2cc9a1db5d9c2`; it contains 28 reachable commits from that root. V4 continues that history. Use `git log --reverse --format="%h %aI %s"` to inspect the development sequence.

## Reproduce the checks

1. Follow the public-clone steps in README.md and run `python -m unittest discover -s tests -v` in the same virtual environment.
2. Open acceptance/verification.json and inspect the SQLite ledger and review rows. The fixed 24-invoice cohort produces 12 posted rows totalling 3,276,555 cents and 10 outstanding reviews.
3. Check the second run. All 24 documents are duplicates, with no new ledger or review rows.
4. From the checkout, run `python tools/check_release.py acceptance --git`. The checker reads the evidence files, compares the exports and committed trace, checks for the root MIT license and verifies the original root commit contains .gitignore.

## Previously verified baseline

At v3-final, 34 unit tests passed and the release checker opened all 56 evidence files. A separately supplied archive reproduced all 24 expected dispositions and the 3,276,555-cent ledger total. Each of its 24 invoice files is byte-identical to its generated counterpart. This comparison measures reproducibility on those invoices. The [v3 official-pack report](tests/trap-pack/RESULTS-v3-final.md) records the independent operator's results for 20 additional inputs.
