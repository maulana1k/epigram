# Backend

The Backend pages of [epigram Studio](introduction.md) show what runs behind your routes: jobs, webhooks, the database, the cache and the settings.

## Jobs

[Background jobs](../guides/jobs-and-batch.md): what waits, runs and failed, and why. The page refreshes every 2 seconds.

The top says whether the worker is running, and how many jobs wait, run and failed. Below it are two lists:

- **Recent jobs**: the newest 100, with their state, result or error, attempt and time. Pick a state above the list.
- **Defined in your code**: every job in `app/jobs/` with its file, its retries and **Start one**.

Click a job to open it. The first line says what happened, with the error and the line of your code that raised it. Under it are the [delivery of its webhook](#webhooks) and everything the job did, step by step, as for [a request](monitor.md#everything-one-request-did).

| Button | Does |
|---|---|
| **Start one** | Opens a form for the payload and starts a real job, sent to your app with the dev key |
| **Run again** | Starts a new job with the same payload, key and webhook. Everything the first one did can happen a second time. It is refused when the key was revoked, or when the payload no longer matches the code |
| **Cancel job** | A queued job does not run. A running one stops at its next chunk. What it did so far is not undone. Its webhook is called |
| **Open the request** | Shows the request that started the job. It is there when epigram recorded one |

The first three ask before they do anything.

The page says so when a job cannot run:

- **No worker is running.** The worker is part of the server, so restart `epigram dev`.
- **No code defines it.** The job was renamed or removed while some still waited. Bring it back under the same name, or cancel them.

**The payload is never shown**, because it can hold personal data. **Details** has its size and the names of the fields that your payload type defines.

## Webhooks

[Webhooks](../guides/jobs-and-batch.md#webhooks) tell another system that a job has ended. The page shows which calls arrived, and why one did not. It refreshes every 2 seconds.

The top has the number of deliveries that arrived, that wait for a retry and that epigram gave up on, and the number of endpoints. Below it are two lists:

- **Deliveries**: the newest 100, with the webhook, the job, the state and error, the attempts and the time. Pick a state above the list.
- **Endpoints**: every `[webhooks.<name>]` table in `epigram.toml`, with its host, whether the variable with the signing secret is set, and how many jobs used it.

Click a delivery to open it. The first line says what happened, and the line under it what you can do. Then come the attempts, the time of the next one and the last error. **Open the job** shows the job it is about.

| State | Means |
|---|---|
| **Delivered** | The receiver answered with a `2xx` status |
| **Waiting** | It goes out now, or epigram tries again by itself, up to 6 attempts in all |
| **Failed** | epigram gave up. It does not send this delivery again |

Finished deliveries are kept for `[jobs] keep_finished_days` days, and so are the numbers at the top.

**What is never shown:** the body of a delivery (you see its size), the signing secret, and the path, query and login data of an address, because each can hold a secret.

The page only reads. Studio cannot send a failed delivery again, because epigram has no command for it. **Run again** on the job calls the webhook too, but it also repeats everything the job does.

## Database

The tables epigram keeps for itself in SQLite: keys, tenants, usage, jobs, webhook deliveries, prompt versions, feedback, agent runs and cached answers. The page reads them and never changes them. It does not show the database of your own app.

Pick a table on the left. The number beside it is its number of rows. **File** below the tables has the path, the size and whether all migrations are applied.

- The list has at most five columns, 50 rows per page, newest first. Click a row to see all of it.
- Click the name of a column to sort by it. Click it again to turn the order around, and a third time to go back to newest first.
- To find rows, pick a column under **Column** above the list and type a part of the text.

### What is hidden

Studio shows a column only when it is on a list in epigram. These are hidden:

- key hashes and the encrypted provider keys of tenants;
- texts of users and models: feedback labels and corrections, job payloads, the history and the answer of agent runs, tool arguments and results;
- cached answers.

A table or column that is not on the list yet is hidden too: you see its name, not its values. You cannot sort or search by a hidden column. The button beside the name of the table lists every column of the table, and why some are hidden.

There is no box for your own SQL. To run a query, open the file with a SQLite tool.

A long value is cut after 300 characters. When a read takes more than 2 seconds, Studio stops it and says so.

## Cache

Whether [`@cache`](../guides/caching.md) pays off, and what is stored now.

| Part | Shows |
|---|---|
| Top | Hit rate, money saved, stored answers and their size |
| **By route** | Hit rate and requests of each cached route, and how long an answer is kept |
| **Why requests missed** | The reasons, the most frequent first. Click one to open the last request with it |
| **Stored answers** | The latest 100 in use: route, who uses it, what a hit saves and when it expires. Click one for its model, size and times |
| **Prefix cache of local models** | Hits, misses and tokens that a [local model](../guides/local-models.md) did not have to read again since the app started. It is there only when the app has a local model |

Hits and misses come from the event log, so they are still there after a restart. A request that a guard blocks before the cache is not counted. That a stored answer expired is known only for the latest 1,000 misses in the [dev recorder](../guides/observability.md#the-dev-recorder). Older ones count as **No stored answer for this request**.

An answer is not stored when the request failed or was cut off, a guard flagged it, the answer used tools, or the model did not finish it. The page then gives that as the reason.

The cache holds a hash of each request and not its text. So Studio finds the route of a stored answer by comparing it with the requests in the event log. When none fits, or several of different routes, it says **Unknown**.

**Clear all** deletes every stored answer, for all tenants. The bin at the end of a row deletes one. Both ask first, because the next request calls the model again, which can cost money. Studio never shows a stored answer.

## Config

The settings in force, and where each one comes from. Studio never changes them: edit `epigram.toml`, and `epigram dev` restarts by itself.

The top has the profile, how many settings you have set, how many of them come from the environment, and how many are hidden.

**Settings** starts with the ones you have set. Switch to **All** to see the defaults too. The search looks through all of them, by name.

| From | Means |
|---|---|
| `epigram.toml:12` | The line that sets it. It opens in [your editor](introduction.md#open-files-in-your-editor) once you picked one |
| **Profile dev** and a line | The table of the profile, which wins over the rest of the file |
| `EPIGRAM__...` | An environment variable, which wins over the file. `epigram dev --port` sets one too |
| **Default** | Nobody has set it |

**Folders and versions** has the app folder, the data folder, and the versions of epigram, Python and the main packages. They help in a bug report.

A value is **Hidden** when it can hold a secret: webhook addresses, everything under `[app]`, and any value that looks like a secret or whose name says so. Addresses are shown without login data and query. For a setting that names an environment variable you see whether it is set, never its value.

## Next steps

- [Jobs and Batch](../guides/jobs-and-batch.md) explains jobs and webhooks.
- [Caching](../guides/caching.md) explains what the Cache page shows.
- [Configuration and Profiles](../guides/configuration.md) explains the settings.
- [Access and API](access.md#jobs) has the same data as JSON.
