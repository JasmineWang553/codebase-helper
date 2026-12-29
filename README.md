# Codebase helper: an MCP server for GitHub repos

**An MCP server that lets Claude search any GitHub repo you give it and answer with links to the exact lines of code.**
MCP is the standard way to plug outside tools into AI apps like Claude.

https://github.com/user-attachments/assets/8ef611b3-41fb-4f02-b7fa-5b11a7036382

## Example

> **You:** Use codebase-helper. How many redirects does https://github.com/psf/requests follow before giving up?
>
> **Claude:** 30 by default. If the next response is another redirect, it raises `TooManyRedirects`. [`sessions.py`, lines 484-488](https://github.com/psf/requests/blob/c184a0aa7339f34552864ca8adcd1b9b5191e9ea/src/requests/sessions.py#L484-L488)

> **You:** Is my login sent along if a redirect goes to another site?
>
> **Claude:** Usually no. The `Authorization` header is removed when the redirect goes to a different host. [`sessions.py`, lines 309-333](https://github.com/psf/requests/blob/c184a0aa7339f34552864ca8adcd1b9b5191e9ea/src/requests/sessions.py#L309-L333)

Both are shortened from real chats. [More prompts to try](examples/README.md) · [What was tested](TEST-REPORT.md)

## Supported platforms

| Where you ask | What you need |
|---|---|
| Claude in the browser | The app's address and a key, saved as a connector |
| Claude CLI (Claude Code in the terminal) | The app's address and a key, saved with one command |
| Claude CLI + local Docker | Docker; `./setup` does the rest |

The local setup has only been tested on Linux.

## Where it is hosted

On your own computer, in Docker, with no cloud server; Tailscale only gives it a public address, so it works while that computer is on and online.

## Set it up

1. Install [Docker](https://docs.docker.com/get-started/get-docker/) and [Claude Code](https://claude.com/claude-code).
2. Run this:

   ```sh
   git clone https://github.com/JasmineWang553/codebase-helper
   cd codebase-helper
   ./setup
   ```

3. Open Claude Code, paste a GitHub link and ask.

`./setup` also connects Claude Code on this computer, so you can stop here if that is all you need.

Public repos just run; for a private repo, Claude gives you a code to sign in to GitHub.

To stop, run `./setup stop`.

## Connect the browser or another computer

Claude needs two things to find your app: its **address** and a **key**. You save them once.

**1. Get the address.** On the computer running the app, install [Tailscale](https://tailscale.com/download), sign in, and run:

```sh
sudo tailscale funnel --bg 8321
```

If it shows a link, open it to allow Funnel, then run the command again. Your address is the `https://….ts.net` link it prints, with `/mcp` added at the end.

**2. Make a key** for each person, on the same computer. It is shown only once:

```sh
./setup key anna
```

**3. Save both in Claude.**

In the **browser**, this is called a connector:

1. Open [Claude's connectors](https://claude.ai/customize/connectors) and choose **Add**, then **Add custom connector**.
2. Paste the address and choose **Continue**.
3. For **Sign-in method**, choose **API key** and paste the key.
4. For **Send as**, choose **Authorization: Bearer**, then **Add**.

In the **CLI**, it is one command, run on the other computer:

```sh
claude mcp add --scope user --transport http codebase-helper https://YOUR-ADDRESS/mcp --header "Authorization: Bearer YOUR-KEY"
```

`claude mcp list` should then say **Connected**.

**4. Ask** in a new chat: "Use codebase-helper. How many redirects does https://github.com/psf/requests follow before giving up?"

**Anyone on the internet can reach this address, so never share a key;** cancel one with `./setup cancel anna`, or go offline with `sudo tailscale funnel --https=443 off`.

## How long a new repo takes

You can ask right away: exact words are searchable within seconds, and search by meaning fills in after that.

| Repo | Files | Search by words | Search by meaning | Space |
|---|---|---|---|---|
| pallets/itsdangerous | 44 | 1 second | 20 seconds | 3 MB |
| psf/requests | 117 | 1 second | 4 minutes | 16 MB |
| pallets/flask | 227 | 1 second | 8 minutes | 32 MB |
| scrapy/scrapy | 709 | 2 seconds | 39 minutes | 126 MB |
| django/django | 6,456 | 9 seconds | about 4 to 5 hours* | about 900 MB* |

Measured on a 4-core laptop (Intel i7-1185G7) that was also doing other work. *Estimated from the other repos.
The app has since been rewritten from TypeScript to Python. Only pallets/itsdangerous was measured again: search by meaning took 24 to 44 seconds, and the TypeScript version took 32 to 44 seconds on the same day.

Later updates only redo the files that changed. The limits are 10,000 files and a 500 MB download.

## How it works

![How a question reaches the app and an answer comes back](docs/how-it-works.svg)

The app is written in Python: [Starlette](https://starlette.dev) and [Uvicorn](https://uvicorn.dev) for the web server, the official [MCP SDK](https://github.com/modelcontextprotocol/python-sdk), and SQLite for the index.

| To read about | Open |
|---|---|
| The web server and the key check | [`web.py`](codebase_helper/web.py) |
| The tools Claude gets | [`tools.py`](codebase_helper/tools.py) |
| Who may see which repo | [`visitor.py`](codebase_helper/visitor.py) |
| Indexing and search | [`helper.py`](codebase_helper/helper.py) |

To run the tests, with Python 3.13 or 3.14 and Git:

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest
.venv/bin/mypy
```

## Your code

- Copies stay on the computer running the app, and its owner could read them.
- Private copies are deleted 24 hours after last use, and public ones after 30 days, but a repo added with `./setup LINK` stays until you run `./setup remove owner/name`.
- The app asks GitHub for new commits every 5 minutes.
- Claude sees the lines it looks up.
- Claude is told to say "I don't know" when it finds no proof, but it can still make mistakes, so check the link.
