# Writing epigram docs

All documentation lives as Markdown in `docs/content/`. The same files are read on GitHub, by AI coding agents,
and by the docs website (`docs/index.html`). Keep them in this format so all three work.

## Source of truth

- The code defines behaviour; `docs/content/architecture/` and `docs/content/contributing/decisions.md` record the
  design and the decisions behind it. Docs must agree with the code. If they disagree, report it and fix one of them.
- A page about a feature that is not built yet starts with the **Planned** callout below until the feature ships.

## Page rules

1. File path matches `docs/content/nav.json` (e.g. `guides/caching` → `docs/content/guides/caching.md`).
2. First line: `# <Title>` (same title as in nav.json). Second block: one-sentence description of the page.
3. Third block, on pages describing features not built yet:
   `> **Planned:** This describes the v1 design. It is not implemented yet. See [Roadmap](../contributing/roadmap.md).`
4. Use `##` and `###` for sections; they appear in the "On this page" panel.
5. Link other pages with relative `.md` paths, e.g. `[Guardrails](../guides/guardrails.md)`.
6. Plain English, short sentences. Explain a term the first time it appears. No marketing words.
7. Never invent package versions, prices or model IDs. Use placeholders such as `<model-id>`.
8. No classification labels, no em-dashes.

## Supported Markdown

The site renders this subset (anything else shows as plain text):

| Element | Syntax |
|---|---|
| Headings | `#`, `##`, `###` |
| Bold, italic, inline code | `**b**`, `*i*`, `` `c` `` |
| Links | `[text](path.md)`, `[text](https://...)` |
| Code blocks | fenced with three backticks and a language: `python`, `toml`, `bash`, `c`, `text` |
| Tables | GitHub pipe tables with a header row |
| Lists | `- item` or `1. item`, one level (indent two spaces for one nested level) |
| Callouts | `> **Note:** ...`, `> **Warning:** ...`, `> **Planned:** ...` |
| Rule | `---` |
| Steps | headings that start with a number: `## 1. Create a project` |
| Charts | a `<!-- chart: ... -->` line above a table (see below) |

No raw HTML and no images for now.

## Tables, steps and charts

Pick the form by what the reader is doing.

- **Table**: look something up or compare options. Keep a cell to one short sentence. Move longer text below the table.
- **Steps**: do things in order. Number the headings `## 1. ...`, `## 2. ...`. Start with a verb, one action per step, and
  end with what the reader should see. A `text` block right after a `bash` block is shown as its output.
- **Chart**: compare measured numbers. Only numbers with a source: a command and a date on the same page.
- **Paragraph**: explain why. Do not turn an explanation into a table.

Parameters, options, keys and members go in a table whose last column is `Description`, with `Type` and `Default` columns when
they apply. The site shows each row as an entry with the description at full width, so a description may hold up to three
short sentences there. Write `required` in the `Default` column when there is no default. Every entry gets a link of its own.

On an API Reference page, each function, command or section comes in this order: one sentence on what it does, the
signature with one parameter per line, a short example, the parameter table, what it returns, the errors.

A chart is a normal table with one comment line above it. GitHub and coding agents see the table, the site draws the bars:

```text
<!-- chart: title="16 streams at once" unit="tokens per second" better=higher -->
| Server | Tokens/s |
|---|---|
| epigram | 100 |
| other server | 80 |
```

One row per bar, or one row per group with a column per bar. Every bar in a chart shares one scale that starts at zero, so use
one unit per chart. Options: `title`, `unit`, `better` (`higher` or `lower`), `max` (the full width, for example `100`
for percentages) and `columns` (for example `2,4`, counted from 1). Rows or columns named `epigram...` are drawn darker.

## Preview

```bash
make docs        # http://localhost:3000
```
