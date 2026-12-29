# Prompts to try

Paste one into Claude. If the repo is new to your app, Claude adds it first. Every answer should come with a link to the lines.

## [psf/requests](https://github.com/psf/requests): lets Python programs open web pages

| Paste this | You should learn |
|---|---|
| Use codebase-helper. In https://github.com/psf/requests, does it try again when a request fails? | Not by default. You can turn it on with `max_retries`. |
| Use codebase-helper. In https://github.com/psf/requests, how long does it wait for a slow website before giving up? | Forever, unless you set `timeout`. |
| Use codebase-helper. In https://github.com/psf/requests, is my login passed on if a website sends me to a different one? | No, the `Authorization` header is removed. A login saved for the new site in `.netrc` is used instead. |

## [pallets/flask](https://github.com/pallets/flask): builds websites in Python

| Paste this | You should learn |
|---|---|
| Use codebase-helper. In https://github.com/pallets/flask, can visitors read or change what is in their session cookie? | They can read it, but not change it without the secret key. |
| Use codebase-helper. In https://github.com/pallets/flask, how do I limit the size of uploads, and what happens when one is too big? | Set `MAX_CONTENT_LENGTH`. Bigger ones get a 413 error. There is no limit by default. |
| Use codebase-helper. In https://github.com/pallets/flask, what happens if my page function returns a dict? | It is turned into a JSON response. |

## [pallets/itsdangerous](https://github.com/pallets/itsdangerous): signs data so that changes are noticed

| Paste this | You should learn |
|---|---|
| Use codebase-helper. In https://github.com/pallets/itsdangerous, how does it notice that someone changed the data? | It makes the signature again with the secret key and compares the two. If they differ, it raises `BadSignature`. |
| Use codebase-helper. In https://github.com/pallets/itsdangerous, how do I make a link that stops working after an hour? | Sign it with the time included, then check it with `max_age=3600`. An old one raises `SignatureExpired`. |
| Use codebase-helper. In https://github.com/pallets/itsdangerous, can I change the secret key without breaking old links? | Yes. Pass a list of keys, oldest to newest. It signs with the newest and still accepts the others. |

## [scrapy/scrapy](https://github.com/scrapy/scrapy): collects data from websites

| Paste this | You should learn |
|---|---|
| Use codebase-helper. In https://github.com/scrapy/scrapy, how does it avoid visiting the same page twice? | It keeps a fingerprint of every request and skips ones it has seen. |
| Use codebase-helper. In https://github.com/scrapy/scrapy, how many times does it try again when a page fails? | 2 more times, so 3 in total, for errors such as 429 and 503. |
| Use codebase-helper. In https://github.com/scrapy/scrapy, how long does it wait between requests to the same site? | 1 second in a new project. Without that setting, it doesn't wait. |

## Prompts for any repo

- Use codebase-helper. What does LINK do, and which file should I read first?
- Use codebase-helper. In LINK, where is the code that does SOMETHING?
- Use codebase-helper. In LINK, how does it send an email? (If it doesn't, the answer should be "I don't know".)
