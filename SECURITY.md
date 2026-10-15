# Security policy

## Reporting a vulnerability

**Please do not open a public issue.** Report it privately through GitHub: the
repository's **Security** tab → **Report a vulnerability**. Only the maintainer sees
the report.

Include what you can of:

- the version (app version from Help → About, the release you last updated to, or the
  commit if you run from source);
- how the app was set up: local only, shared with a password or secret link, read-only,
  or with a worker computer;
- the steps to reproduce it, and what an attacker gains.

This is a one-person project with no bug bounty. I will acknowledge a report as soon as
I can, keep you informed while it is fixed, and credit you in the release notes unless
you would rather not be named.

## Supported versions

Only the latest release gets security fixes. The desktop app's **Check for updates**
installs it. When running from source, use the current `main` branch.

## What the app is designed to protect

Knowing the intended boundaries helps you judge whether something is a vulnerability.

- **One trusted user on their own computer.** The Studio listens on `127.0.0.1:8000`
  and has no login of its own by default: anyone who can reach that port can use it.
  That is by design. Exposing it on another address without the sharing protections
  below is a configuration choice, not a vulnerability.
- **Sharing protections.** A password (`AUDIOBOOK_PASSWORD`), a secret link
  (`AUDIOBOOK_LINK_TOKEN`) and read-only mode (`AUDIOBOOK_READ_ONLY`) are meant to hold
  over HTTPS; see [`web/access.py`](web/access.py). Getting past any of them is in scope.
- **Websites must not control the local app.** A web page you visit should not be able
  to make the Studio on `127.0.0.1` do anything. The browser-origin check exists for
  that; it is not a login.
- **Books are untrusted input.** Book files, crawled web pages and text the language
  model writes about a book are treated as untrusted. Anything that lets them run code
  in the page, read files outside the project, or reach the host is in scope.
- **Worker computers** expose an agent on the home network (port 8700), protected by a
  token and meant for a trusted LAN over plain HTTP. Getting past the token, or reaching
  files outside the worker's mirror, is in scope; reading traffic on an untrusted network
  is not, because that is outside its intended use.
- **Containers and the desktop app.** In an installed setup, the Studio container reaches
  the container engine only through the desktop app's restricted controller socket.
  Escaping that restriction is in scope.
- **Downloads and updates.** Container images are pinned by digest, and model files and
  app updates are checked against pinned hashes. A way to make the app run or load
  something other than what was pinned is in scope.

## Out of scope

- Vulnerabilities in third-party components (llama.cpp, the speech models and their
  inference code, Electron, system packages) that the app does not make worse. Please
  report those upstream; tell me too if the app needs an update.
- Attacks that already require control of the user's account or machine.
- What a model generates, and misuse of voice cloning. These matter, but they are not
  software vulnerabilities; see [the project's principles](Legal/USER_FREEDOM.md).
