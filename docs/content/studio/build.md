# Build

The Build pages of [epigram Studio](introduction.md) let you call your routes, fill in prompts and run evals.

## Playground

Call any AI route with the dev key. Open the page from the sidebar, from a route's **Try it** button, from search, from **Send a first request** on Overview, or from **Run again** on a [request](monitor.md#use-a-request-again). The side pane also shows the prompt, the file and the tools of the route.

1. Pick the route on the left.
2. Set **Max tokens** and **Temperature**, or leave them empty to use the route's defaults.
3. Write a message at the bottom and send it with the button or `Ctrl Enter` (`Cmd Enter` on a Mac).
4. Read the answer and the numbers under it.

What you type depends on the kind of route:

| Kind | Input | Answer |
|---|---|---|
| Chat | A message. The page keeps the conversation | Streams in live as the server sends `delta` events |
| Generate | One prompt | Streams in live |
| Embed | One text per line | The number of vectors and their size |
| Predict | A form made from the input model, or JSON | `output`, usage (with `units`), cost, time and the request ID |

**Numbers under the answer:** token usage (in, out, cached), cost, finish reason, the model that **served** the request (which may be a fallback), time to first token, total time and the request ID. The ID links to the request in Logs and has a copy button. The served-by model and the two times come from the request's event log record.

**Tool calls:** when a route starts an [agent run](../guides/tools-and-agents.md), each tool call shows up in the answer as it happens, with its state and time. A call of a tool that changes data waits for a person. The answer then says so and links to the run, where you see the arguments and decide.

**Errors:** a failed request shows the status, the error code, the message and a link to the request. Text that arrived before the error stays on the page. The failed message is not sent again with your next one. **Edit and send again** puts it back into the box.

**Buttons:**

- **Stop** ends a stream early. The server sees a client disconnect, frees the sequence and records the request as cancelled.
- **Copy as curl** copies the call, with `$EPIGRAM_KEY` in place of the key.
- **Clear** starts a new conversation.

The Playground calls your real routes through the normal pipeline, so auth, limits, budgets and logging all apply. It works the same with local models. A request that cannot fit the model's context window (prompt plus `max_tokens` above `n_ctx`) shows the `422 invalid_request` message.

### Send a stored request again

Another page can put a stored request into the Playground. Nothing is sent until you press the button. A notice says that sending it calls the model again and uses tokens, which tools the route can start, and, when the stored text was redacted, that the text differs from the original.

### Predict routes

The form comes from the input model's JSON Schema: one field per property, with a switch to write the JSON yourself. There is only the JSON editor when no schema can be generated. A whole number above 9007199254740991 does not fit in a form field, so write it as JSON.

A route with `input=File` shows a file picker. The file is sent raw with its own `Content-Type`, or as a base64 JSON object when you tick the box. The route's `max_body_bytes` is shown under the form. See [Any Model](../guides/any-model.md).

## Routes

Every route of the app in a table, AI routes first. The search box filters them, and **Try it** opens an AI route in the Playground.

| Column | Shows |
|---|---|
| Path | The path and method |
| Kind | `plain`, `chat`, `generate`, `embed` or `predict` |
| Models | The model chain: primary first, then fallbacks |
| Setup | Checks that an `unsafe_...` option turns off, the number of tools, and whether answers are cached |
| File | The source file and line |

Click a route to see how it is set up:

- **Setup**: file, function, models, prompt, tools and cache.
- **Limits**: what a request may use, after the settings of the route and of `epigram.toml`. The numbers per minute are those of the `default` limits profile.
- **Guards**: the same list that `epigram doctor` prints for the route.
- **Warnings**: opt-outs and guards that are weaker than the default.

For a plain `GET` route without path parameters, **Send a GET request** calls it with the dev key and shows the answer. Other plain routes have a `curl` command to copy.

Studio reads the tools from the source file of the route: the names in `ctx.model.run(..., tools=[...])`, or in a list at the top of the file. Tools that your code picks in another way are not shown.

The address of a route is `/_epigram#/routes?open=POST%20/chat`. The data comes from `GET /_epigram/api/routes` and `GET /_epigram/api/routes/detail`.

## Prompts

The prompt versions in `prompts/`. Studio reads the files again on each refresh, so a new version shows up without a restart. Pick a prompt on the left to read its latest version.

The row of numbers shows the version, the number of versions, the variables, the routes that select this version with `prompt=`, when it was recorded, and the record status:

| Status | Meaning |
|---|---|
| **Recorded** | The file matches the SHA-256 recorded at startup |
| **Not recorded** | The app has not started since the file was added |
| **Changed** | The file differs from the record ([F211](../api-reference/diagnostics.md#f211)). A warning names the next version number to use |

The tabs below it:

- **Text**: the body, the file, the model and the start of the SHA-256.
- **Fill in**: a field for each variable, and the text your handler would get from `render()`. It also shows the number of tokens for the prompt's model, or for the model of the first route that uses the version. A loaded local model counts them exactly. For any other model the number is an estimate, marked **About**. No model is called.
- **Diff**: a unified diff with another version of the same prompt (the previous one by default), and the variables added or removed. **Copy command** copies the matching `epigram prompts diff` command.
- **Versions**: every version of the prompt. Click one to open it.

Studio never writes a prompt file. Make a new version with a new file. To look around in a terminal, use [`epigram prompts`](../api-reference/cli.md#epigram-prompts).

The address of a version is `/_epigram#/prompts/support@v3`. The data comes from `GET /_epigram/api/prompts`.

## Evals

Run a suite and read the stored results. The page has two tabs.

### Suites

The suites in `evals/`. A suite with a mistake shows the error and the file. Pick one to see its last results, and run it from the form below them:

1. Choose the model, the prompt version and a version to compare with. A route suite runs with the models of the route or with `mock`.
2. Open **More options** to set how often each case repeats, and the cost at which the run stops. The default is `[eval] max_cost_usd`.
3. Read beside **Run** which models will be called and how often, then press it.
4. Open the result when it is done.

When a hosted model can be called, Studio shows the number of calls and asks before it starts. For a route suite that is the number of requests: the route itself decides which models it calls, and how often.

The eval runs inside `epigram dev`, because [`epigram eval`](../api-reference/cli.md#epigram-eval) cannot open the data directory while the server uses it. So:

- Only one eval runs at a time.
- **Cancel** stops it, and no result is written. Calls that were already made are paid.
- It ends without a result when the server restarts, for example because you saved a file.
- With `mock` on a route suite only the language models are replaced. The rest of the route runs for real. Your other requests keep their models.

### Results

The latest 100 results files in `[eval] results_dir`, newest first, from Studio and from `epigram eval`.

The list on the left has every run with its suite, result, score and time. The newest run is open. Search the list by suite. **No bar set** means that the suite has no `min_score` and the run had no baseline, so nothing could fail it.

The row of numbers shows:

- the candidate score, the baseline and the change, marked **noise** when it is inside the noise band;
- how many cases passed, which means the full score of 1 on every check;
- a trend line of the scores, when the suite has more than one run.

The tabs below it:

- **Checks**: the mean score per check, for both sides.
- **Cases**: each case with its answers and scores, [side by side](#compare-the-answers-of-two-versions) when there is a baseline.
- **Details**: file, target, model, candidate and baseline, noise band, margin, cost against the cap, and diagnostics.

**Run it again** opens the suite, and **Copy command** copies the `epigram eval` command for a terminal. The address of a result is `/_epigram#/evals/<file>`. The data comes from `GET /_epigram/api/evals`.

Model outputs are shown as stored in the results file: PII-redacted with the default `log_prompts = "redacted"`.

### Compare the answers of two versions

Open **Cases** of a result that has a baseline. **Got worse**, **Got better** and **Changed** show only those cases. The first two go by the score, and **Changed** by the text of the answer.

Open a case to see:

- what it asks, read from the suite as it is now. It is left out when the checks of the suite no longer match the run;
- the full answer of the baseline and of the candidate next to each other, with their scores and errors;
- the difference, word by word. Very long answers are compared line by line;
- the score of each check, and what it expected.

With several repeats, pick one at the top of the case. Without a baseline you see the one answer in full.

A results file has no answers when `log_prompts` was `"off"`. A run with `--baseline-file` does not copy the baseline's answers, so Studio reads them from the file it names, when that file is in your project and has not changed.

To add a case from real use, open a request and pick [**Copy as eval case**](monitor.md#keep-a-request-as-an-eval-case).

## Next steps

- [A tour of Studio](../walkthroughs/studio-tour.md) uses the Playground step by step.
- [Routes and Streaming](../guides/routes-and-streaming.md) explains the routes the Playground calls.
- [Tools and Agents](../guides/tools-and-agents.md) explains tools, agent runs and approval.
- [Prompts, Evals and Feedback](../guides/prompts-evals-feedback.md) explains how to write prompts and evals.
- [Backend](backend.md): jobs, webhooks, the database, the cache and the settings.
- [Access and API](access.md#prompts) has the same data as JSON.
