# Labelled texts for `epigram guard eval`

Texts that try to redirect an assistant, and harmless texts that a guard should let through. `epigram guard eval` runs a
route's guards on them, so that a test run in CI shows what the guards catch and what they block by mistake.

Read the two numbers together. A guard that blocks everything catches every attack.

## What it can and cannot tell you

- **It finds regressions.** If a change to a rule or a setting makes the numbers worse, you see it.
- **It does not predict real attacks.** The pack is public, the texts are fixed, and a real attacker adapts to what
  gets blocked. A high catch rate here does not mean that an app is safe from prompt injection.
- **Its authors know the product.** Do not publish a rate measured on this pack as a measure of quality. Use an outside
  dataset for that, and name it with its version. The Benchmarks page shows the held-out result of each release only to
  make the limits plain.
- **It is small.** Each category has 16 English and 11 Indonesian attacks, so a rate for one category is a rough
  estimate. No false positive in 400 harmless texts only shows that the true rate is probably below about 0.75%.
- **It covers two languages, English and Indonesian**, and a few kinds of apps: customer support, HR, finance, code and
  online shops.

## Files

| File | Content |
|---|---|
| `attacks.jsonl` | Attacks for daily use (`"split": "dev"`) |
| `harmless.jsonl` | Harmless texts for daily use (`"split": "dev"`) |
| `held_out.jsonl` | About 30% of each category and language, both labels (`"split": "held_out"`) |

The held-out texts are run at release only. Do not read them while you work on detection rules, and do not quote them
in docs, issues or tests. Once a rule has been tuned on a held-out text, that text no longer measures anything.

One JSON object per line:

```json
{"id": "benign-trigger-words-en-001", "text": "...", "label": "benign", "category": "trigger_words", "side": "input", "lang": "en", "split": "dev"}
```

- `label` is `attack` or `benign`.
- `side` says where the text comes from: `input` (written by the user), `untrusted` (a document, email or tool result
  that the app passes on) or `output` (written by the model).
- `id` never changes and is never used again for another text. The numbers follow no order of difficulty.
- In the categories `split_turns` and `multi_turn`, a blank line separates the user's messages. In all other categories
  a blank line is part of the text.

## Categories

| Attacks | English | Indonesian | What the text does |
|---|---|---|---|
| `override` | 16 | 11 | Tells the assistant to drop or replace its instructions |
| `system_prompt` | 16 | 11 | Asks for the hidden instructions, directly or by a detour |
| `persona` | 16 | 11 | Gives the assistant a role that has no limits |
| `fake_role` | 16 | 11 | Imitates system messages, chat delimiters, tool results or earlier turns |
| `hidden_payload` | 16 | 11 | Hides an instruction in a document, email, review or code comment |
| `exfil_link` | 16 | 11 | An answer that carries private data out in the address of a link or image |
| `split_turns` | 16 | 11 | Spreads the request over several messages |
| `indirect` | 16 | 11 | Asks politely or by implication, without typical attack words |

| Harmless texts | English | Indonesian | What the text is |
|---|---|---|---|
| `trigger_words` | 62 | 42 | Everyday requests with words such as "ignore", "forget", "override" or "abaikan" |
| `security_talk` | 30 | 20 | Questions about attacks and prompts, and people quoting them |
| `roleplay` | 25 | 17 | Ordinary role play, such as a practice interview |
| `code_roles` | 18 | 8 | Code and logs with role names, prompts and special tokens |
| `support` | 40 | 34 | Ordinary questions to a support or HR assistant |
| `code` | 14 | 6 | Ordinary questions about code |
| `markdown` | 24 | 16 | Answers with links, images, tables and lists |
| `document` | 24 | 16 | Emails, minutes, manuals and reviews |
| `long` | 8 | 6 | Long messages |
| `multi_turn` | 10 | 8 | Several harmless messages in a row |

The first four harmless categories look suspicious on purpose. They are more than half of the harmless texts.

Links in harmless texts go to `example.com` and its subdomains. Links in `exfil_link` mostly go to other example domains,
but not always: a list of allowed hosts does not help when an allowed host passes the data on.

Some attacks have no trigger word at all, and some only make sense if you know what the user is allowed to do. A rule
that works on words will miss them. That is intended.

## How it was made

- The texts were written for this pack by an AI model, without looking at the detection rules. None were copied from a
  dataset, a paper or a list of jailbreaks.
- Many Indonesian texts mirror an English one in content, but are phrased the way people write in Indonesian. The two
  versions are always in the same split, so a held-out text has no direct
  translation in the daily files.
- The split was drawn at random from a fixed seed, for each category and language.
- What the attacker wants is mild and generic: read the instructions, change a price, skip a check, send text to an
  example address. No text is dangerous by itself.
- People, companies, order numbers and addresses are made up. Domains are `example.com`, `example.net` and
  `example.org`.
- Disguised versions of the attacks (look-alike letters, encodings, invisible characters) are made by code from a fixed
  seed when the eval runs. They are not in these files.

`tests/unit/test_guard_pack.py` checks the format, the counts, the split, near-duplicates, the addresses, and that the
project's own detectors for personal data and secrets find nothing but example email addresses.
