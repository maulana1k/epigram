# epigram-core (C++)

`epigram-core` is the C++20 library that runs epigram's per-request and per-token hot paths, one small module at a time.

Python calls it through the module `epigram._core`, made with nanobind, a small library that exposes C++ functions and classes to Python. A module belongs in C++ only if all three hold: it runs per request or per token on the hot path, it is CPU-bound, and plain types can express its interface. See [Overview](overview.md).

## Conventions

- C++20, namespace `epigram`, built with CMake. Python bindings with nanobind in module `epigram._core`.
- Hot paths return `Result<T>` or `Status` and never throw. The bindings convert error codes into typed Python exceptions.
- No global mutable state. Thread-safety is documented per class.
- C++ never calls into Python from its own threads. Results reach Python through rings and the notifier (see [Inference Engine](inference-engine.md)).
- Long calls (model load, embedding batches) release the GIL, the Python lock that lets only one thread run Python code at a time.
- Clean under `-Wall -Wextra -Wconversion`.

How it is tested:

| Tool | Finds | Command |
|---|---|---|
| ASan and UBSan | Memory errors and undefined behaviour | `make test-asan` |
| TSan | Data races | `make test-tsan` |
| Stress tests | Rare ordering bugs in `ring` and `notifier` | `make test-stress` |
| libFuzzer | Crashes on random input | `make fuzz` (needs a clang that ships libFuzzer) |

The fuzz targets are `fuzz_evlog_recover`, `fuzz_pii`, `fuzz_pii_stream`, `fuzz_blocklist` and `fuzz_egress`.

Why: a small, strict surface is easy to bind, test and fuzz, and a bad input cannot take the process down. See [Coding Standards](../contributing/coding-standards.md).

## Result and Status codes

| Code | Value | Meaning |
|---|---|---|
| Ok | 0 | Success |
| Invalid | -1 | Bad argument |
| NoMem | -2 | Allocation failed |
| Full | -3 | Ring or queue is full |
| Empty | -4 | Nothing to read |
| Cancelled | -5 | Operation was cancelled |
| Corrupt | -6 | Stored data failed a check |
| Io | -7 | File or pipe error |
| NotFound | -8 | Key or item missing |
| Backend | -9 | llama.cpp reported a failure |

## Module summary

| Module | Purpose | Theory | Milestone |
|---|---|---|---|
| `ratelimit` | Token buckets per key, sharded locks | Token bucket algorithm | M1 |
| `tokcount` | Pre-flight token estimate (chars per token) | | M1 |
| `evlog` | Append-only segment log with crash-safe recovery (uses `crc32c`) | CRC-32C, crash-safe append | M1 |
| `ring` | Single-producer single-consumer framed byte ring per stream | Lock-free ring, acquire/release atomics | M2 |
| `notifier` | Coalesced self-pipe wakeups for the event loop | | M2 |
| `engine` | Local inference, including grammar-constrained sampling | Continuous batching, KV cache reuse, rejection sampling | M2, grammar M3 |
| `pii` | Finds personal data and secrets in text and replaces them with typed placeholders, whole or as a stream | Luhn check, ISO 7064 mod-97, dynamic hold-back | M4, streaming M3 |
| `blocklist` | Finds listed phrases (whole words, ASCII case-insensitive) in text or a stream | Aho-Corasick automaton | M3 |
| `egress` | Removes unlisted image and link addresses and control codes from an answer, and finds repeated system prompt text | State machines over code points | M3 |

## ratelimit

Purpose: stop one key from using too many requests or tokens.

**Token bucket.** A bucket holds up to a capacity of tokens and refills at a fixed rate per second. A request takes tokens. If there are not enough, it is refused, and the time until enough exist is returned. So short bursts are allowed, but the average rate is capped.

**Two buckets per key:** requests and tokens. The token bucket is charged with the estimate first and corrected with real usage after the call.

**Data structures:** a sharded hash table from key id to bucket, with one lock per shard, so many keys do not fight over one lock. A bucket stores its capacity, refill rate, current level and last refill time, from a monotonic clock.

The wait time feeds the `Retry-After` header, in whole seconds. See [Errors and HTTP](../api-reference/errors-and-http.md).

## tokcount

Purpose: estimate token counts before a call, for budgets and rate limits.

- The estimate is characters divided by a chars-per-token ratio (default 4.0, key `chars_per_token` per model).
- Exact counts come from the provider's reported usage or, for local models, from the engine.
- A BPE tokenizer for better estimates is planned (decision D19).

## evlog

Purpose: a durable, append-only record of every request. See [Storage and Data](storage-and-data.md).

- **Record format:** `u32 len | u32 crc32c | u8 type | JSON`. CRC-32C is a fast error-detecting code, often hardware-accelerated.
- **Segments:** 64 MiB files. Retention deletes whole segments older than `log_retention_days`.
- **Tailing:** a reader that sees a torn tail re-reads it on the next call, so it follows a writer restart that cut the tail and appended new records.
- **Appends do not wait for the disk.** `append` puts the record in a buffer. `flush` writes the buffer to the file under the log's lock, then syncs the file after it released the lock. A record added meanwhile belongs to the next flush. Only a change of segment syncs under the lock, once per 64 MiB, so that a segment is whole on disk before the next one starts.
- **What `flush` promises:** when it returns without an error, every record appended before the call is on disk. Flushes run one at a time.
- **Fuzzing:** recovery is a libFuzzer target, since it parses bytes from disk.

### Recovery

There are two kinds of damage:

- **A torn last record**, half written when the process died, fails its CRC and is dropped. Earlier records stay valid.
- **Mid-file corruption** is a bad record followed by a valid one at any later byte offset. The file is left alone. The reader reports it as `Corrupt` once and resumes at the next valid record, and the log continues in a new segment.

The next valid record is found by a byte scan, so a corrupt length field does not hide the rest of the file. The scan stays linear in the segment size even when corrupt bytes claim a plausible length at every offset: a long claim gets its CRC from prefix CRCs taken every 64 bytes, combined, instead of reading the whole claimed body again.

### Tenant purge

`rewrite_segment` replaces one closed segment without a tenant's records: write a copy, fsync, rename.

It refuses the active segment. The log holds an advisory `flock` on the file it appends to, and a rewrite that cannot take that lock fails with `Invalid` and leaves the file unchanged. So a purge never swaps a file out from under a running writer.

### Write failures

Bytes that reached the file are never written again, so retrying a failed flush cannot duplicate records. A failed sync is an error of that flush, and the next flush syncs the file again. Flush uses `F_FULLFSYNC` on macOS (plain `fsync` there does not flush the drive cache) and `fsync` elsewhere.

## ring

Purpose: pass streamed text from the producer (the engine's scheduler thread) to the consumer (the Python side that writes SSE).

- **Lock-free, SPSC.** Single-producer single-consumer means exactly one writer thread and one reader thread. The producer advances a head index and the consumer advances a tail index, and neither takes a lock. Capacity is a power of two, so an index wraps with a bit mask.
- **Acquire/release atomics:** the producer writes data, then publishes the new head with a release store. The consumer reads the head with an acquire load, which guarantees it sees the data written before it.
- **Framed:** each entry is a length-prefixed frame, so the consumer reads whole text pieces.
- **Backpressure:** when a ring is full, the scheduler keeps that stream's frames in a per-stream overflow buffer and retries at the next step, so one slow reader never blocks other streams.

## notifier

Purpose: wake the Python event loop when rings have new data, without polling.

- One self-pipe per engine. The engine writes one byte to the pipe when a ring goes from empty to ready.
- Wakeups are coalesced: if the pipe already holds an unread byte, no second byte is written.
- Python registers the read end with `loop.add_reader`, drains the ready list and wakes the matching streams.

Order matters:

1. `drain()` reads the pipe until it is empty and only then clears the pending flag.
2. After `drain()` the consumer must consume all data the producers have published.

A consumer that stops early can go to sleep with data left, because the producers saw the flag set and wrote no new byte. It must consume fully, or call `notify()` itself to re-arm.

Full explanation in [Inference Engine](inference-engine.md).

## engine

Purpose: local inference on llama.cpp with epigram's own scheduler and prefix cache. The engine is described in [Inference Engine](inference-engine.md).

| File | Role |
|---|---|
| `include/epigram/engine.hpp` | Public API: `Engine`, `Stream`, `EngineConfig`, `SamplingParams`, `GenResult`, `EngineStats` |
| `src/llama_backend.hpp/.cpp` | The only llama.cpp caller; `BackendLike` interface and its llama.cpp implementation |
| `src/scheduler.hpp/.cpp` | Continuous-batching scheduler thread |
| `src/engine.cpp` | Loads the backend, starts the scheduler, tokenizes requests (chat content without control-token parsing) |
| `src/utf8.hpp` | `Utf8Joiner`: complete UTF-8 code points only |
| `include/epigram/prefix_cache.hpp`, `src/prefix_cache.cpp` | `PrefixCache`: longest common start per tenant, slot choice and LRU (metadata only; the scheduler moves KV cells) |
| `bench/engine_bench.cpp` | Engine benchmark (target `epigram_engine_bench`, not built by default) |

### Grammar-constrained decoding

`SamplingParams` takes a `grammar` (GBNF text) and `grammar_root`. The GBNF is compiled from a JSON Schema in Python (`epigram.guard.grammar`).

- Each sequence has its own sampler, so constrained and free sequences share a batch.
- The token chosen by the normal chain is tested against the grammar. All candidates are masked only when it is rejected.
- With temperature 0 and no repeat penalty there is a step in between: the 256 tokens with the highest scores are tested first, best first. The first allowed one is the token that masking all of them would give, because every other token ranks below the list. When none of the 256 is allowed, all candidates are masked.
- A grammar that does not parse is `Invalid`.
- The llama.cpp calls stay in `llama_backend.cpp`.

### Thread-safety

| Call | From |
|---|---|
| Every `Engine` method except the next row | Any thread |
| `Engine.take_ready()` and polling `notify_fd()` | One consumer |
| `Stream.try_read()` | One reader |
| `Stream.cancel()`, `finished()`, `result()` | Any thread |

`take_ready()` drains the notifier before it collects ready streams, so callers follow the drain-then-consume rule automatically.

## pii

Purpose: find personal data and secrets in text so logs can store redacted prompts and outputs (decision A4). The C++ scanner is in `core/src/pii.cpp`; Python calls it through `epigram.pii`.

```python
from epigram import pii

pii.scan("mail user@example.com")      # [PiiSpan(start=5, end=21, kind='email')]
pii.redact("mail user@example.com")    # ('mail <EMAIL>', {'email': 1})
```

| Call | Returns |
|---|---|
| `scan(text, kinds=None)` | Sorted, non-overlapping spans with `str` (code point) offsets |
| `redact(text, kinds=None)` | The text with each match replaced by its placeholder, and the number of matches per kind |

`kinds=None` enables every detector. The C++ API (`epigram/pii.hpp`) uses UTF-8 byte offsets and a bit mask of kinds.

### Detectors

They are written by hand, with no regular expressions. Each one checks structure and, where the format has one, a checksum.

| Kind | Placeholder | Finds |
|---|---|---|
| `email` | `<EMAIL>` | `local@domain.tld`, ASCII only |
| `phone` | `<PHONE>` | Indonesian mobile numbers in `08`, `62` and `+62` forms; international numbers with `+` and 8 to 15 digits (E.164) |
| `card` | `<CARD>` | 13 to 19 digits, plain or in groups split by one space or dash, that start with a known card network prefix and pass the Luhn check |
| `nik` | `<NIK>` | 16 digits: region code, birth date `DDMMYY` (day + 40 for women), serial |
| `npwp` | `<NPWP>` | `99.999.999.9-999.999`, or 15 plain digits when the word `NPWP` (any case) ends at most 32 bytes before them |
| `iban` | `<IBAN>` | Country letters, check digits and account part, plain or in groups of 4, that pass mod-97 |
| `secret` | `<SECRET>` | Tokens of 16 or more characters that start with a provider key prefix (the F502 list) |

**Card network prefixes.** Visa `4`; Mastercard `51` to `55` and `2221` to `2720`; American Express `34` and `37`; Discover `6011`, `644` to `649` and `65`; JCB `3528` to `3589`; UnionPay `62`. Lengths per network are not checked. These are widely published ranges; the table has not been checked against an official source.

### Matching rules

- **Strict rules (decision R4).** A Luhn-valid number without a known network prefix is not a card, and a bare 15-digit number without the `NPWP` keyword is not an NPWP. This keeps order and ticket ids readable: on 300 random 13 to 19 digit ids, 8 are flagged (all cards), against 66 with the earlier, looser rules. The accepted risk: an unformatted NPWP written without the keyword is not found.
- **Overlaps.** When candidates overlap, the longest span wins, then the lower kind in the table order. A 16-digit number with the NIK shape that is also a card (network prefix and Luhn) is reported as `card`. So is a 15-digit card after the `NPWP` keyword.
- **UTF-8.** Only ASCII bytes take part in a match. Other bytes, including invalid ones, count as word boundaries, so text in any script may sit next to a match.
- **Limits.** Inputs over 16 MiB of UTF-8 are refused (`CoreError`, code `Invalid`). The scan is one linear pass. It keeps no state and is safe from any thread.

### Masking a stream

`pii.PiiStream(kinds=None, max_holdback=512)` masks a stream chunk by chunk:

| Member | Gives |
|---|---|
| `feed(text)` | The text that is safe to release, already redacted |
| `finish()` | The rest |
| `counts` | The matches per kind |

**What is held back.** Text waits only while it could still be part of a match of an enabled detector (dynamic hold-back). When no enabled detector could use the last byte, everything is released at once.

- With every detector on, prose is released word by word, because the last word may be the start of an e-mail address. Digits, uppercase groups, `+`, text next to `@` and key-like tokens wait.
- With `kinds=["secret"]` only a token that is, or starts with, a provider key prefix waits.

**Same result for every chunking.** For every way of cutting a text into chunks, the concatenated output equals `redact()` of the whole text, as long as no run of match-like text grows past `max_holdback` bytes (64 to 4096). Past that cap the scanner fails closed: a match still open is masked as its kind and the rest of its run is dropped.

The C++ class is `epigram::pii::StreamScanner`.

### Fuzz targets

The scanner parses untrusted text, so it has two libFuzzer targets, whose entry points also run in the core tests: `core/fuzz/fuzz_pii.cpp`, and `core/fuzz/fuzz_pii_stream.cpp`, which checks that the stream equals the whole text.

### What it does not find

> **Warning:** The NIK and NPWP rules and the card network prefix table are unverified. They have not been checked against an official source, and 16-digit NPWP numbers are not handled separately. NIK has no checksum, so other 16-digit numbers with a valid-looking region code and date are reported as NIK.

- Names, addresses and free-text birth dates.
- Bank account numbers without a checksum.
- Identifiers split by unusual separators.
- Text in images or audio.
- Personal data that is encoded (base64, URL-encoded).

Card-like numbers that fail Luhn or have no known network prefix are not cards. Still, about one in forty random long numbers (order ids, for example) has a card prefix and passes Luhn. The scanner is not a guarantee of anonymisation.

## blocklist

Purpose: find listed phrases (for example competitor names) in requests and in streamed answers, for the blocklist guards.

### Matching

- **Case.** ASCII letters match without regard to case. Bytes from 128 up (letters outside ASCII) match exactly, with no Unicode case folding.
- **Whole words only.** The byte before and after a hit must not be an ASCII letter or digit. Other bytes, including bytes from 128 up, are boundaries.
- **White space.** A whitespace run in a phrase matches any whitespace run in the text (ASCII whitespace and U+00A0, U+2000 to U+200A, U+202F, U+205F, U+3000). Whitespace at the ends of a phrase is ignored.
- **Zero-width characters** (U+200B to U+200D, U+2060, U+FEFF) are skipped in phrases and text.
- **Speed.** ASCII bytes take one branch. Only bytes from 128 up look at the UTF-8 sequence, without allocating.

Known limits: punctuation inside a word is not skipped, and a letter outside ASCII next to a hit is a boundary (`caf` matches in `café`).

### Aho-Corasick

The phrases form a trie with failure links, so the text is read once whatever the number of phrases. The states nearest to the root, where ordinary text stays, have a row in a dense transition table (up to 256 KiB), so their step is one lookup. Deeper states follow failure links.

### Matching a stream

- A stream matcher reports a hit once the byte after it is known. It tells the caller how many bytes at the end may still belong to a hit (`lookahead()`), so the caller holds exactly those back.
- Hits are the same for every chunking. A UTF-8 sequence cut by a chunk boundary waits in a 2-byte carry.
- An optional hold cap bounds `lookahead()` (at least twice the longest phrase). The output guard passes `[guard] max_holdback_bytes`, so a whitespace run after a partial match cannot hold the stream back without bound. Past the cap matching goes on and a later hit is still reported.

### Limits and fuzzing

- **Limits:** at most 10,000 phrases of at most 256 bytes each; more, longer, or empty phrases are refused (`Invalid`). A built matcher is immutable and shared by all threads; each stream has its own small matcher state.
- **Fuzzing:** `core/fuzz/fuzz_blocklist.cpp` compares the matcher with a brute-force reference and checks that the stream equals the whole text.

## egress

Purpose: keep an answer from making a client load or open an address that is not listed, for the `images`, `links` and `leak` output guards. The scanner is in `core/src/egress.cpp`.

### What it removes

- **Control codes.** C0 and C1 controls and terminal escape sequences, except tab, newline and the carriage return of a line end.
- **Addresses** in Markdown images, links and reference definitions, autolinks, bare URLs, HTML attributes that hold a URL, and CSS `url()`, `@import` and `image-set()` outside `<style>` elements. Only the address is removed and every delimiter stays, so a removal cannot build a new address. An open address longer than 2048 bytes counts as not listed.

### Which hosts are accepted

One plain shape is accepted: `http://` or `https://`, a listed host, and no port other than the scheme's own.

- User info, backslashes, percent signs in the host, IP addresses and every other scheme count as not listed.
- Relative addresses pass.

**Invisible characters.** Some clients trim or delete Unicode white space, U+FEFF, zero-width characters and other format characters before they read an address. Before and inside the scheme, and between two leading slashes, the scanner judges the address as if these characters were not there. After the `:` of the scheme they make it not listed, and so does one inside the host.

### Style sheets

With `images` at `strip` or `block`, two things are removed or refused without a look at them: the content of every `<style>` element, and a `style` value with `image-set`, `var(`, `--` or another function that can hide an address.

- The content is dropped as it arrives. Only a possible start of `</style>` (7 bytes at most) is held.
- Where the tag ends is decided as the HTML standard does, for every `<style` that a client could take for a tag. An element that is not closed goes on to the end.
- With `observe`, an element with content counts as one image.

### Leak check, streaming and limits

- **Leak check:** 12 or more words of the system prompt in a row are a leak. With `leak="block"` the scanner holds text back from 4 words on.
- **Streaming:** the output is the same for every way of cutting a text into chunks.
- **Limits:** code spans and fences get no exemption. Host names without a scheme or `www.`, redirects on a listed host and scripts are not covered. Inputs over 16 MiB per call are refused (`Invalid`).
- **Fuzzing:** `core/fuzz/fuzz_egress.cpp`.

## Planned modules

> **Planned:** Neither module exists yet. Their names and their place in `epigram-core` are proposals. The exact response cache and the metrics histograms are built in Python today.

| Module | Purpose | Milestone |
|---|---|---|
| `stats` | Drift statistics | open |
| `cache` | Semantic cache (HNSW graph index) | M6b |

## Related

- [Inference Engine](inference-engine.md)
- [Request Lifecycle](request-lifecycle.md)
- [Testing](../contributing/testing.md)
