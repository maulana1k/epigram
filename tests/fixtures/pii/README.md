# Synthetic PII corpus

Test data for the PII scanner (`epigram.pii`, `core/src/pii.cpp`). **Everything in this folder is synthetic.** No value
was copied from real data: `make_corpus.py` generates every line from fixed seeds (55, and 57 and 58 for the
streaming and near-miss files).

```bash
.venv/bin/python tests/fixtures/pii/make_corpus.py          # rewrite the .jsonl files
.venv/bin/python tests/fixtures/pii/make_corpus.py --check  # exit 1 if they are stale (also a test)
```

## Files

| File | Lines | Content |
|---|---|---|
| `positives.jsonl` | 600 | Text with one to three values; `spans` lists `[start, end, kind]` (code point offsets) that must be found |
| `negatives.jsonl` | 400 | Prose, code, dates, prices, versions, IP addresses, ids, decimals: nothing may be found |
| `ambiguous.jsonl` | 300 | Random 13 to 19 digit order ids; the structural detectors flag some by design, the rate is reported (earlier, looser rules: 66, strict rules: 8) |
| `near_miss.jsonl` | 300 | Ids one rule away from a match under the strict rules: Luhn-valid without a card network prefix, 15 digits without the `NPWP` keyword, the keyword too far, inside a word or after the number. Nothing may be found |
| `chunking.jsonl` | 150 | Stream cases: values between long runs the streaming scanner holds back (uppercase words, spaced digits, long lowercase or identifier-like runs), long e-mails and secrets, cards of the networks added with the strict rules, multi-byte neighbours. Spans as in `positives.jsonl` |

## Supported formats

The corpus defines "supported format" for the recall check (M3 exit: 100% recall on supported formats), following the
strict rules of decision R4:

- a card is 13 to 19 digits with a known network prefix (the unverified table in `core/src/pii.cpp`) that pass Luhn;
- an NPWP is the dotted form `99.999.999.9-999.999`, or 15 plain digits after the keyword `NPWP` (at most 32 bytes
  before the digits). A bare 15-digit NPWP without the keyword is not a supported format (accepted risk).

The strict rules do not change the other kinds.

## How values are made

| Kind | Generated as |
|---|---|
| email | Word-based local parts at reserved domains (`example.com`, `example.org`, `example.net`, `.example`, `.test`) |
| phone | Indonesian mobile forms (`08`, `62`, `+62`) with random digits; international numbers in fictional-style blocks |
| card | Test-style prefixes (4, 51 to 55, 34, 37; in `chunking.jsonl` also 2221 to 2720, 6011, 644 to 649, 65, 3528 to 3589, 62) with random digits and a computed Luhn digit |
| nik | Region `99` (made up), a random valid-shaped date (day + 40 for half of them) and serial. Rule unverified |
| npwp | Prefix `99`, random digits; dotted, or plain after a keyword lead such as `NPWP: `. Rule unverified |
| iban | Country codes `ZZ`, `QX`, `XQ` (not assigned to any country), random BBAN, computed mod-97 check digits |
| secret | A provider prefix followed by `FAKE` and random letters and digits; not a key for any service |

Random digits can by chance equal a number that exists somewhere. They are still made up, never looked up.

Values that could tie with a card under the overlap rule (a NIK, a plain 15-digit NPWP, or a phone of 13 or more
digits without `+` that also passes Luhn) are skipped by the generator, because the scanner reports a tie as `card`
(equal length, lower kind wins). With the strict rules only values with a card network prefix can tie, but the skip
stays so the random stream, and with it `ambiguous.jsonl`, does not change.

`make_corpus.py` checks nothing against the scanner; `tests/unit/test_pii.py` and `tests/unit/test_pii_stream.py` do
(recall, no findings in negatives and near misses, stream equals whole text).
