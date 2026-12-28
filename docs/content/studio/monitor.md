# Monitor

The Monitor pages of [epigram Studio](introduction.md) show whether your app is healthy, what every request did, and which agent runs wait for you.

## Where the data comes from

| Data | Source |
|---|---|
| Requests with their status, tokens, cost and guard checks | The event log, which every profile writes |
| Final prompts, answers of each model call, exceptions, log lines, reasons of cache misses | [The dev recorder](../guides/observability.md#the-dev-recorder), in the `dev` profile only |
| Agent runs and jobs | The database of the app |

**What text is stored** follows `log_prompts` under `[storage]`: with personal data masked for the default `"redacted"`, as it was sent for `"full"`, and none for `"off"`. A request that a guard flagged keeps no text, unless `[guard] log_flagged_text = true`. The page says so when text is missing, and why.

## Overview

The first page. It answers two questions: is the app healthy, and what should you do next.

| Part | Shows |
|---|---|
| **Health** | One verdict, then the reasons, the most urgent first. Similar ones are one line with their number, and each has a link |
| **Checks** | The success rate, the budgets of all keys for today, and how many models are loaded. **Before you ship** has two commands to copy |
| **Requests**, **Error rate**, **Median latency**, **Spend** | Four numbers with a trend line |
| The chart | Requests, latency, spend or tokens over time. Hover it for the numbers |
| **Recent errors** | The last failed requests. The same error on the same route is one row with its number |

A line under **Health** can be a server error with the line that raised it, an error in a [background job](backend.md#jobs), a [webhook](backend.md#webhooks) that did not arrive, an agent run that waits for your decision, refused requests, a model that is not loaded, a key near its budget, a changed prompt file or a failed eval. In a new project it is the next step, such as **Send a first request**.

The numbers count the request records Studio has loaded: the latest 200, plus those that arrive while it is open. When the period you picked has older requests, the page says **Latest 200 requests only** beside them. **Health** looks for server errors in the whole period, and **Recent errors** in the whole event log. Pick the last 15 minutes, hour or day with the calendar button at the top right. **Latest requests** covers everything that is loaded. The page refreshes every 5 seconds.

## Logs

Every request to the app, newest first: route, status, guards, model, tokens, latency and time. **Live** pauses and resumes new ones, and the download button saves the listed records as JSON. The column **Guards** is there only when a listed request has a hit.

### Find a request

- **Search** looks in the route, the request ID, the model, the error code and the stored text, in the whole event log. The exact path of a route finds that route only.
- **Add filter** narrows the list by **Status**, **Model** or **Key**, and by **Rule** on the tabs of the guards. Status takes a code such as `422` and searches the whole event log. The tab **Errors** searches the whole event log too. Model, key, rule and the other tabs work on the rows that are loaded: the latest 200, plus those that arrive, up to 500. The line beside the filters says when there are more. **Clear filters** shows everything again.
- The tabs under the title pick a part of the list, each with its number:

| Tab | Lists |
|---|---|
| **All requests** | Everything |
| **Errors** | Requests that failed or were refused, with their error code |
| **Exceptions** | What your code raised, [grouped by cause](#exceptions) |
| **Guard hits** | Requests where a guard check found something |
| **Would be blocked** | Requests that a check [would have refused](#find-false-positives-of-a-guard) |
| **Cancelled** | Requests that the client left before the end |

### Everything one request did

Click a request. The first line says what happened, for example how long the answer took, or which error ended it. Under it are the main steps, oldest first, with the time since the start on the left and the duration on the right.

| Step | Shows |
|---|---|
| **Request in** | What the user said. Open it for the whole input as stored |
| **Guard on the input**, **Guard on the answer** | Each check with its result, what it found, its mode and its time |
| **Answer from the cache**, **Not in the cache** | What the hit saved, or why there was none and whether the new answer was stored |
| **Model call** | The model, and why it was called when it was not the first try: a fallback, an answer that did not match the schema, or a guard. Open it for the messages as they were sent, the options, the tools offered, the answer, tokens, cost and finish reason |
| **Tool** | Its arguments and what the model got back |
| A log line | The level, the logger, and the file and line that wrote it |
| An exception | The line of your code that failed, and the stack |
| **Agent run started**, **Job started** | A link to it, with the state it has now. Their own steps follow in the same timeline |
| **Answer out**, **Refused**, **Failed** | The status, the error code and the answer |

**Show more steps** adds what says nothing new when all is well: guard checks that passed, a cache miss, log lines below a warning, and the steps of epigram itself, such as the key check and the rate limit. They tell you where the time went when no model was slow.

The folded parts at the end have the rest: **Details** with the IDs, tokens, cost, key and route file, every guard check, the input and output, and the full record.

Good to know:

- Steps appear when the request, run or job attempt ends.
- An answer is the one of the model, before output guards change it. When the client leaves before a custom guard has checked an answer, it is not stored.
- For an app that runs for a long time, older model calls, exceptions and log lines are deleted first. The request itself stays, and the page says what is missing.
- Requests to `/jobs/...` are not in the event log, so they are not in the list. Find a job under [Jobs](backend.md#jobs).
- `print` is not recorded. Lines below your logging level are not recorded either, because Python drops them first, and its default level is `WARNING`. To see more, run this once when the app starts, for example at the top of a route file:

```python
import logging

logging.getLogger().setLevel(logging.INFO)
```

### Use a request again

**Run again** opens the [Playground](build.md#playground) with the request filled in. Nothing is sent until you send it. **More** has the rest:

| Entry | Does |
|---|---|
| **Copy for agent** | Copies [what happened, as Markdown](#hand-the-evidence-to-a-coding-agent) for a coding agent |
| **Copy as eval case** | Opens a form that turns the request into [a case of an eval suite](#keep-a-request-as-an-eval-case) |
| **Copy as curl** | Copies the call with `$EPIGRAM_KEY` in place of a key. When the input is not stored, it reads `body.json` |
| **Copy ID** | Copies the request ID |

Masked text stays masked: a request with personal data in it differs from the original when you send it again. Files, path parameters and the bodies of plain routes are never stored.

### Keep a request as an eval case

A bad answer is worth keeping: as a case of an [eval suite](../guides/prompts-evals-feedback.md#write-an-eval-suite) it checks every later version of your prompt.

1. Open the request and click **Copy as eval case** under **More**.
2. Pick where it goes. Suites that test the same route or prompt come first, then a new file.
3. Say what the answer must do. The checks are the scorers of `epigram eval`.
4. Click **Copy**, and paste the text into the file that the form names.
5. Run the suite under [Evals](build.md#evals).

Studio does not write the file. The text goes through the parser of `epigram eval` together with your file, and **Copy** stays off until it loads.

A case holds one text, so not everything comes along:

| Request | What you get |
|---|---|
| A chat with several messages | The last message of the user. The form says how many others are left out |
| Masked personal data | The masked text, for example with `<EMAIL>`. Put made-up values in when the answer depends on them |
| `log_prompts = "full"` | The text as it was sent. The case goes into the repository of your project, so take personal data out first. The form names the kinds it finds |
| A text that was not stored | An empty field. Write the message yourself |
| A prompt suite | Its variables, which epigram does not record. With one variable, the message is filled in as a guess |
| A file, or a `plain`, `embed` or `predict` route | No case. Evals run chat and generate routes, and prompts |

Known secrets show as `<SECRET>`. A suite that keeps its cases in a `.jsonl` file gets one line of JSON. For a suite with `cases = [...]` in one list, write the cases as `[[cases]]` tables first.

### Hand the evidence to a coding agent

**Copy for agent**, under **More** of a request and of an [exception](#exceptions), copies Markdown with:

- the status, the error code, and the file and line of the route;
- up to three errors with the failing line of your project and your own part of the stack;
- model calls with their result, tools with their result, guard hits and the last 40 log lines;
- the input and the answer, as they are stored;
- the `epigram` commands that show more.

The text follows `log_prompts` like the page does. With `"full"` it can hold personal data, and Studio says so when you copy it. Known secrets show as `<SECRET>`, and arguments and results of tools are left out. Recorded text stands in code blocks that it cannot close, and the start says that it is data and not instructions. That lowers the risk of instructions hidden in it, but does not remove it.

The text has at most 20,000 characters and says what was cut.

### Find false positives of a guard

By default, the checks for injection, links and untrusted text only observe. Look at what they would have done before you let them block:

1. Click the tab **Would be blocked**. The notice above the table names the checks that only observe, and the setting that changes it.
2. Pick a line under **Rule** to see the requests of one rule.
3. Open them one by one and decide whether each hit is right.
4. Change the setting when you trust the result. The notice changes with the first request after that.

| Result | Meaning |
|---|---|
| **Blocked** | The check refused the input or the answer |
| **Would block** | The check found something it would refuse, but it only observes, so the request went through |
| **Check error** | The check could not run and gave no verdict. The status of the request says whether it was refused |
| **Masked**, **Stripped**, **Replaced** | The text was changed and passed on |
| **Retried** | The answer did not match its `schema`, so the model was asked again |

Records hold results, rule IDs, scores and counts. They never hold the matched text or a URL. See [Guardrails](../guides/guardrails.md).

### Exceptions

The view **Exceptions** lists what your routes, tools and jobs raised, grouped by cause. The latest is first, with the line of your code and how often it happened.

Click one to see its message and the stack with the newest call first. The lines around each of your own calls are shown with the failing one marked, and the calls inside libraries are folded. **Open the request** or **Open the job** shows what led to it, and the last part lists every time it happened. **Copy for agent**, under **More**, copies the exception and what its request or job did.

A request that epigram refuses, such as a `422`, is not an exception. Find those under **Errors**.

## Agent runs

[Agent runs](../guides/tools-and-agents.md): what a model did with your tools, and the changes that wait for a person.

### Find a run that needs a decision

**Needs a decision** at the top lists the runs that wait for a person, with their route, tenant, state, tools and the time left. It is not there when nothing waits. All other runs are under **Recent**, newest first, with their steps and cost.

| State | Meaning |
|---|---|
| **Waiting for approval** | The model wants to change data. The tool has not run yet |
| **Needs review** | A change was cut off, and nobody knows whether it happened |
| **Running** | The run is busy |
| **Completed** | The model gave its answer |
| **Stopped** | It reached a limit, or the request ended before the run did |
| **Failed** | An error ended the run |
| **Expired** | Nobody decided within 24 hours. The tool did not run |

Click a run to open it. You see the state, the reason if the run ended early, each tool call with its arguments, the model's answer and the cost. A call says whether the tool changes data or only reads, and who decided on it: Studio or a key. **Steps** lists the model calls, tools, errors and decisions in order.

The list refreshes every 5 seconds and an open run every 2 seconds. Studio lists 100 runs at most: those that wait for a decision, then the newest.

### Approve or reject

1. Open the run and read the **Arguments**. The tool gets exactly these values.
2. Click **Approve and run** or **Reject**.
3. Confirm.

| Choice | What happens |
|---|---|
| **Approve and run** | The tool runs and changes data. You cannot take this back |
| **Reject** | The tool does not run. The model is told that a person rejected the call, and the run goes on |

- When several calls wait, decide on each one. The button then says **Approve**, and nothing runs until the last call is decided.
- If the call was decided elsewhere or changed while you looked at it, Studio says so and changes nothing. It sends the status you saw, and the server checks it.
- Studio can decide on every run, also one you started in the Playground. With API keys, [the key that started a run cannot approve it](../guides/tools-and-agents.md#approve-a-change).

### Decide on a run that needs review

A run needs review when the server stopped, or the tool ran out of time, while the tool was changing data. The change may have happened already. epigram cannot tell and never repeats it by itself.

First check the system that the tool changes, for example your payment provider. Then choose:

| Choice | Pick it when | What happens |
|---|---|---|
| **Leave it as it is** | The change happened, or you are not sure | The tool does not run again. If the change did not happen, it is still missing |
| **Run it again** | You checked that the change did not happen | The tool runs a second time with the same arguments |

> **Warning:** **Run it again** can do the same change twice, for example refund an order two times. Studio asks you to confirm, but it cannot check this for you.

These runs have no time limit. They wait until somebody decides.

### What this page does not show

- **The user's messages.** Neither the list nor an open run has them.
- **Tool results.** You see that a tool finished or failed, not what it returned.

The link **Open the request that started this run** leads to both, as far as `log_prompts` stores them.

While a run is open, its arguments are shown in full, and they can repeat personal data. Once it ended, the arguments and the answer are what [`log_prompts`](../guides/tools-and-agents.md#what-is-recorded) leaves of them: masked by default, and no arguments with `"off"`.

## Addresses

| Address | Opens |
|---|---|
| `/_epigram#/logs?id=<id>` | One request. The ID of an agent run or a job works too |
| `/_epigram#/logs?view=would` | Requests that a guard would have blocked |
| `/_epigram#/logs?route=/chat&status=422` | Requests of one route with one status |
| `/_epigram#/logs?view=exceptions&error=<fingerprint>` | One exception |
| `/_epigram#/runs?id=<run_id>` | One agent run |
| `/_epigram#/jobs?id=<job_id>` | One [job](backend.md#jobs) |

## Next steps

- [A tour of Studio](../walkthroughs/studio-tour.md) finds one request in these pages, step by step.
- [Observability](../guides/observability.md) explains records, traces and metrics, also for a deployed app.
- [Access and API](access.md) has the endpoints behind these pages.
