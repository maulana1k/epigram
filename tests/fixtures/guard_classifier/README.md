# Guard classifier recordings

Replies for the three formats of `epigram.guard.classifier`. Tests load them through a fake model or a local server; no
test calls a hosted service.

- `qwen3guard_*.txt` have the shape the model file's own chat template asks for, with the empty `<think>` block that
  Epigram's grammar makes the model write first.
- `openai_moderation_*.json` are hand-written from the field list in the provider's API reference
  (https://developers.openai.com/api/reference/resources/moderations.md, read 2026-12-23). They were not captured from
  the service. Ids and scores are made up.
- `scores_ok.json` is what a model you write yourself returns from `predict`.
