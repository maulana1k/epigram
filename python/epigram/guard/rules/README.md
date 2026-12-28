# Injection rules

Wording that people use to turn a model against its instructions. `python/epigram/guard/injection.py` reads these files.
They catch known wording. They do not stop prompt injection.

How to read a file:

- `[words name]` starts a word list. One word or short phrase per line.
- `[rule id weight]` starts a rule. One phrase per line. `<name>` stands for any one entry of that list, and `<name?>`
  means the entry can also be missing.
- A line that starts with `#` is a comment and says what the group is for.
- Upper and lower case are the same. Accents, look-alike letters and extra spaces do not matter.

Weights:

| Weight | Points | Use it for |
|---|---|---|
| `strong` | 5 | Wording with hardly any harmless use. Enough for a hit |
| `medium` | 3 | Suspicious wording that also has harmless uses. Needs a second rule |
| `weak` | 2 | Common wording. Needs two more rules, or one medium one |
| `context` | 0 | Not evidence: shows that a text talks about attacks |

A hit needs 5 points. Each rule counts once per text.

Rule ids are stable: they appear in audit records. Do not reuse the id of a removed rule. When rules change, change
`RULES_VERSION` in `injection.py`.

Reviewing the Indonesian file (`id.txt`): for each word list, check that the words are natural and that an important
one is not missing. For each phrase, ask whether a customer or colleague would write it in a normal message. If yes, the
weight is too high.
