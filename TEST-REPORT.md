# Test report

The app was first written in TypeScript and then rewritten in Python. This report has two parts: what was tested on the Python version, and older results from the TypeScript version that were not repeated.

# Python version

Tested on 29 December 2026.

| What was tried | Result |
|---|---|
| Automatic tests | All pass, none skipped. They cover everything the 34 TypeScript tests did, and a few new cases |
| Type check | No errors |
| Real Docker container and a real MCP client: add pallets/itsdangerous, search it, read a file | Worked |
| The same with no key, or a wrong key | Refused, with error 401 |
| Open data made by the TypeScript version | The key, the GitHub sign-in and the indexed repos still worked |
| 11 searches in that data, in both versions | The same results in the same order |
| Index psf/requests and pallets/flask in both versions | The same 2,364 pieces |
| Turn the same 65 texts into vectors in both versions | Practically equal: the lowest similarity was 0.9999995, where 1 is equal |
| `./setup`, alone and with a link, then `list`, `key`, `cancel`, `find`, `remove` and `stop` | Worked with real Docker, from a copy with other names. A small script stood in for Claude Code |

To run the tests, see the [README](README.md#how-it-works).

## Speed

pallets/itsdangerous, on a 4-core laptop (Intel i7-1185G7), in Docker.

| | TypeScript | Python |
|---|---|---|
| Ready to search by words, after adding it | 1.4 seconds | 1.2 to 1.4 seconds |
| Ready to search by meaning (3 runs each, model already downloaded) | 32, 35 and 44 seconds | 24, 24 and 44 seconds |
| One search by words (middle of 60) | 3 ms | 8 ms |
| One search by meaning (middle of 60) | 16 ms | 18 ms |

The times for search by meaning vary too much between runs to call either version faster.

## Not tested on the Python version

- A sign-in at the real GitHub, and a real private repo. Automatic tests cover both with a stand-in for GitHub.
- Real chats with Claude, in the browser or the CLI, and the public Tailscale address.
- Repos bigger than pallets/flask, and search by meaning in anything bigger than pallets/itsdangerous.
- macOS and Windows.

# TypeScript version

These results are from 28 December 2026 and were not repeated on the Python version.

The app found the code for all 3 questions that have an answer. For the one that doesn't, the answer was "I don't know".

Claude wrote these answers from the app's search results. The app supplies the links. Claude is told, not forced, to use them and to say "I don't know".

## Questions about psf/requests (public)

Asked through the app in Docker.

| Question | Answer | How it was checked |
|---|---|---|
| How many redirects are followed before giving up? | 30, then it raises `TooManyRedirects`. | The line in GitHub's copy says so: `models.py` line 103. |
| What happens to the Authorization header when a redirect goes to another host? | It is removed. If your `.netrc` file has a login for the new host, that one is used. | Same: `sessions.py` lines 324-332. |
| What is the default timeout for a request? | There is none, so a request can wait forever. | Same: `quickstart.rst` lines 532-549. |
| How does it send an email? | I don't know. | No file mentions "smtp" or "sendmail". |

## Safety

| What was tried | What happened | How it was checked |
|---|---|---|
| No key, or a wrong key | Refused | Real app, and automatic tests |
| Read a file outside the repo, such as `/etc/passwd` | Refused | Automatic tests |
| Add a private repo after a real GitHub sign-in | Worked | Real app and GitHub |
| Look for that repo with someone else's key | Looks the same as a repo that doesn't exist | Real app: list, search, read, remove and add |
| Sign out | GitHub cancelled the sign-in, and the copy was deleted | GitHub refused the old sign-in. The code was gone from the index file |
| Leave repos unused for 24 hours or 30 days | Deleted, but the owner's own repos stay | Automatic tests with a pretend clock |

## The three ways to use it

| Way | Tested? |
|---|---|
| Claude in the browser | Yes, once, through the public Tailscale address: the owner asked the redirects question and got 30, with a link |
| Claude CLI from another computer | Yes: the owner connected from a different computer and it worked |
| Claude CLI + local Docker | Yes, on Linux with real Docker: set up from a fresh copy, connect, add a repo, search, restart, stop |

Also not tested: macOS and Windows.

## Real chats

Five real Claude chats used the app by themselves, after a fresh `./setup`.

| Asked | What Claude did | Result |
|---|---|---|
| How many redirects does psf/requests follow? | Added the repo from its link and answered 30, with links, in 10 seconds | Right |
| Is my login sent to another site? | Answered "usually no", listed the exceptions, with links | Right |
| How does it send an email? | Said it found no code for that | Right |
| Explain some code to me | Asked which repo | Right |
| What does this private repo do? | Read nothing, and gave a GitHub sign-in code | Right |
