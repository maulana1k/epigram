# epigram Studio

epigram Studio is the local workbench for your app, served by `epigram dev` at `/_epigram`.

It shows whether your app is healthy, what every request did, and the line that raised an error. It also lets you decide on agent runs, try routes, compare prompts and eval runs, and manage models and keys.

> **Note:** Studio is a development tool. It runs on your machine only and does not exist in the `prod` profile. To put an app on a server, see [Deploy to your server](../guides/deploy.md). To watch a deployed app, see [Observability](../guides/observability.md).

New to Studio? [A tour of Studio](../walkthroughs/studio-tour.md) follows one request through it, step by step.

## Open it

```bash
epigram dev
```

Then open `http://127.0.0.1:3000/_epigram`. The port comes from your `dev` profile; the templates use 3000.

Studio works with no internet access and no extra install. It is one page of plain HTML, CSS and JavaScript, with a bundled font, that ships inside the epigram package.

## Find what you need

| You want to | Go to |
|---|---|
| See whether the app is healthy and what to do next | [Overview](monitor.md#overview) |
| See everything one request did, or why it failed or was slow | [Logs](monitor.md#logs) |
| Find the line that raised an error | [Exceptions](monitor.md#exceptions) |
| Find false positives before a guard blocks | [Would be blocked](monitor.md#find-false-positives-of-a-guard) |
| Approve or reject what an agent wants to change | [Agent runs](monitor.md#agent-runs) |
| Call a route without writing a client | [Playground](build.md#playground) |
| See how a route is set up, with its tools, limits and guards | [Routes](build.md#routes) |
| Compare two versions of a prompt | [Prompts](build.md#prompts) |
| Run a suite, or compare eval runs | [Evals](build.md#evals) |
| See why a background job failed, run it again or start one | [Jobs](backend.md#jobs) |
| See whether a webhook arrived, or why not | [Webhooks](backend.md#webhooks) |
| Look at what epigram keeps in its database | [Database](backend.md#database) |
| See whether the cache pays off, or clear it | [Cache](backend.md#cache) |
| See which setting is in force and where it comes from | [Config](backend.md#config) |
| Check that a model is loaded and how fast it is | [Models](manage.md#models) |
| Compare a new model with the current one | [Canary](manage.md#canary) |
| Create or revoke an API key | [Keys](manage.md#keys) |
| See what each route, model, key or tenant costs | [Usage](manage.md#usage) |
| Open a file from Studio in your editor | [Editor links](#open-files-in-your-editor) |
| Use the same data from a script or an agent | [API](access.md#api) |

Studio has fifteen pages on purpose. For everything else there is the terminal:

| You want to | Run |
|---|---|
| Find mistakes in the project | `epigram check` |
| List the code that skips something epigram manages | `epigram check --owned` |
| Try a text against the guards of a route | `epigram guard test --route <path> <file>` |
| Check models, keys and storage on this machine | `epigram doctor` |
| Count the scores your users gave, or export them | `epigram feedback stats`, `epigram export feedback` |

These commands work while `epigram dev` runs. See [CLI](../api-reference/cli.md).

## Navigation

There is no bar across the window. The side panel on the left has the name of the project, the search and the pages in groups:

| Group | Pages |
|---|---|
| [Monitor](monitor.md) | Overview, Logs, Agent runs |
| [Build](build.md) | Playground, Routes, Prompts, Evals |
| [Backend](backend.md) | Jobs, Webhooks, Database, Cache, Config |
| [Manage](manage.md) | Models (with a Canary view), Keys (with a Tenant provider keys view), Usage |

### Side panel

- Click a group's name to fold it. Studio remembers which ones are folded.
- The **search** button at the top (or `Ctrl K`, `Cmd K` on a Mac) lists every page, every route and a few actions, such as **Create key**. Pick an AI route to open it in the Playground.
- The button at the top right of the panel shrinks it to icons.
- On a narrow window the panel is hidden, and the button beside the title of the page opens it.

### The menu of the project

The name at the top left is that of the project folder. Click it for:

| Entry | Does |
|---|---|
| **Connected** | Says which address you opened. The dot turns red when `epigram dev` stops, or when your app does not start or answer |
| **Theme** | Switches between dark and light. Studio is dark by default and follows a light system setting |
| **Open files in** | Picks [your editor](#open-files-in-your-editor) |
| **Keyboard shortcuts** | Lists the [shortcuts](#shortcuts) |
| **Docs** | Has the commands that read these docs in your terminal |

Studio has no accounts, so there is no sign-in and no profile.

### Pages

- A page starts with one row: its title on the left, its buttons on the right. The info icon beside a title has what you cannot see from the page. Pages with several views have tabs under the title.
- Thin lines divide the rest of the page into panes. Tables and lines run from edge to edge.
- **Filters** stand in a row over a table: a search box, then a pill for each filter with its name and the value it has now. Click one to pick another value. In Logs, **Add filter** has the filters that are not in use.
- Playground, Prompts, Evals, Database, Models, Canary and Usage have a **side pane** on the left: pick there, read on the right. The first item is open when you arrive. Click the name of a section to fold it. The button beside the title hides the pane on every page, and Studio remembers that. On a narrow window it starts hidden.
- A request, an exception, an agent run, a route, a job, a delivery of a webhook, a row of a table and a stored answer open in a **drawer** on the right of their page. `Esc`, the close button or a click outside closes it. The rest of the page stays where it was.

### Addresses

Filters and the open item are part of the address. A refresh brings them back, and you can keep a link on your machine.

| Address | Opens |
|---|---|
| `/_epigram#/logs?route=/chat&status=422` | Requests of one route with one status |
| `/_epigram#/logs?id=<request_id>` | One request |
| `/_epigram#/runs?id=<run_id>` | One agent run |
| `/_epigram#/routes?open=POST%20/chat` | How one route is set up |
| `/_epigram#/jobs?id=<job_id>` | One job |
| `/_epigram#/jobs?state=failed` | Jobs that failed |
| `/_epigram#/webhooks?state=failed` | Webhook deliveries that failed |
| `/_epigram#/database?table=runs` | One table |
| `/_epigram#/models?model=fast` | One model |
| `/_epigram#/usage?by=model&days=30` | Usage of the last 30 days, by model |
| `/_epigram#/keys?new=1` | The form that creates a key |

The address of a page that is gone opens the page that has the most of what it showed.

### Open files in your editor

Studio names files with their line in many places. By default a file only has a button that copies its path. To open files with a click:

1. Click the name of the project at the top left, then **Open files in**.
2. Pick VS Code, VS Code Insiders or Zed.
3. Click the file after **Try it**. The browser may ask once whether it may open the editor.

This browser remembers the choice. The link goes from the browser to the editor. The server never starts a program.

### Shortcuts

| Key | Does |
|---|---|
| `/` | Focuses the search box of the page, or opens search on a page without one |
| `Ctrl K` or `Cmd K` | Opens search |
| `Esc` | Closes the drawer, a menu, a dialog or search |
| Up and down arrows | Move through a list or a table |
| `Enter` | Opens the focused row |
| `?` | Lists the shortcuts |

### Small things to know

- **Copy buttons** sit next to every ID: request IDs, trace IDs, key prefixes, paths and eval files. The icon turns into a check mark when the copy worked.
- **Times** are relative ("4 min ago") and stay fresh while the page is open. Hover one for the exact time.
- **Messages** at the bottom right confirm actions such as creating or revoking a key. Revoking a key asks first.
- **Loading** data shows a shimmering outline in its place instead of a jump.
- **Lost connection:** if `epigram dev` stops, one bar at the bottom says so and goes away when the server answers again.
- **Motion** is short and quiet (under a quarter of a second): the highlight of the picked page, row and tab slides, sections fold, the drawer slides in, a number that changed fades in. Nothing moves when a page opens. With the system setting for reduced motion, Studio does not animate.

## Next steps

- [A tour of Studio](../walkthroughs/studio-tour.md): one request, page by page.
- [Monitor](monitor.md): the state of the app, requests, exceptions and agent runs.
- [Build](build.md): try routes, and compare prompts and evals.
- [Backend](backend.md): jobs, webhooks, the database, the cache and the settings.
- [Manage](manage.md): models, keys and usage.
- [Configuration and Profiles](../guides/configuration.md) explains the `dev` profile.
