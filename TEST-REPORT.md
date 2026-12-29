# Test report

The app found the code for all 3 questions that have an answer. For the one that doesn't, the answer was "I don't know". Tested on 28 December 2026.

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

34 automatic tests pass, none skipped: `npm install`, then `npm test`.
