# Agent instructions

These rules apply to every change in this repository.

This project is a Radicale auth plugin plus a Flask web app, shipped as two container
images. The layout is below. Operator-facing options live in `README.md` (the
configuration tables), `web.env.example`, `shared.env.example`, `.env.example` and
`config/radicale/config`. Keep those in sync and don't duplicate them elsewhere.

Do not tag a release, push a tag, push to a remote, or publish to PyPI or a container
registry. Maintainers do that.

## Layout

| Path | What it is |
| --- | --- |
| `src/radicale_oauth_webview/auth.py` | Radicale auth backend (`[auth] type = radicale_oauth_webview.auth`). |
| `src/radicale_oauth_webview/rights.py` | Radicale rights backend (`[rights] type = radicale_oauth_webview.rights`): `owner_only`, and read-only app passwords cannot write. |
| `src/radicale_oauth_webview/service.py` | HMAC per-user credential the web app uses to call Radicale. |
| `src/radicale_oauth_webview/store.py` | SQLite store: app passwords and user display settings. Shared by both containers. |
| `src/radicale_oauth_webview/cli.py` | `radicale-apppass` admin CLI. |
| `src/radicale_oauth_webview/web/__init__.py` | Flask app factory: OIDC sign-in, routes, CSRF, security headers. |
| `src/radicale_oauth_webview/web/dav.py` | Minimal CalDAV/CardDAV client for Radicale. |
| `src/radicale_oauth_webview/web/calview.py` | Pure functions: recurrence expansion, month grid, agenda, tasks. |
| `src/radicale_oauth_webview/web/templates/`, `static/` | Jinja templates and the single stylesheet. |
| `docker/radicale.Dockerfile`, `docker/web.Dockerfile` | The two images. |
| `compose.yaml`, `config/radicale/config`, `scripts/init.sh` | Reference deployment. |
| `tests/` | pytest suite; `conftest.py` runs a real Radicale over HTTP. |

The plugin modules (`auth`, `rights`, `service`, `store`, `cli`) must import only the standard
library and Radicale. The Radicale image installs the package without the `web` extra,
so importing Flask, Authlib, icalendar or requests from them breaks that image.

## This repository is public

Never commit deployment-specific information: real hostnames or domains, IP addresses,
usernames, email addresses, identity provider URLs, client IDs, secrets, or paths from
someone's server. Use `example.com`, `alice`/`bob`, and the RFC 5737 documentation
ranges (`192.0.2.0/24`) in code, tests and docs. `web.env`, `shared.env`, `.env` and
`data/` are gitignored; keep them that way, and never add real values to the `*.example`
files.

## One change per commit

Put each logical change in its own commit. Do not bundle unrelated edits. Leave unrelated
files untouched.

A review comment, a bugfix, and a test addition are separate commits when they are
separate changes. The test that shows a bugfix belongs in that bugfix commit.

## Commit messages

Commit subjects use the
[Conventional Commits](https://www.conventionalcommits.org/en/v1.0.0/) format,
`type: summary` or `type(scope): summary`, with these additional rules for this
repository: the type is lowercase and comes from the table below, and the summary is
imperative, starts with a lowercase word and has no trailing period. A name, identifier or
acronym keeps its own capitalization wherever it appears (`OIDC`, `README.md`, `Radicale`).

```
fix: reject app passwords for revoked devices
```

Use exactly one type. The type names the purpose of the change, not the files it touches.
Everything that purpose requires goes in the same commit under that type: its tests, its
`CHANGELOG.md` bullet, its documentation and config (see *Changelog, docs and config*),
and small supporting edits such as a test dependency or an ignore-file line. When a commit
has two separate purposes it is two changes; split it.

"Ships" below means anything an operator runs or copies: the package, the images, and the
reference deployment (`compose.yaml`, `config/radicale/config`, `scripts/init.sh`,
`*.env.example`).

| Type | Purpose |
| --- | --- |
| `revert` | Undo an earlier commit. The summary is that commit's summary without its type, shortened when needed to fit; the body gives its hash and the reason. |
| `fix` | Correct wrong behavior of something that ships. Includes security fixes, and hardening that adds no option. |
| `feat` | Add, change or remove user-visible behavior or an option of something that ships. Includes visual changes. |
| `perf` | Make something that ships faster or smaller without changing what it does. |
| `refactor` | Restructure shipped code without changing behavior. |
| `test` | Add or change tests, with no change to the behavior of what ships. |
| `docs` | Add or correct documentation, comments, docstrings or screenshots, with no change to the behavior of what ships. A comment-only edit is `docs` in any file. |
| `build` | Maintain packaging, the Dockerfiles or the reference deployment without changing behavior, and update Python packages or base images. |
| `ci` | Change the workflows or Dependabot config under `.github/`, including fixing a broken workflow and updating action versions. |
| `chore` | Upkeep with none of the purposes above, such as licensing, release preparation, `.gitignore` or `.gitattributes`. |

When more than one type fits a single purpose, take the one listed first in the table. Do
not invent other types.

A scope is optional. When used, it is one lowercase word for the area changed, such as
`fix(store): ...`.

A breaking change is one that makes an operator do something to keep a working deployment,
for example a renamed or removed environment variable, or a required edit to
`compose.yaml` or `config/radicale/config`. Put `!` immediately before the colon, as in
`feat!: ...` or `feat(store)!: ...`, and say in the body and in the `CHANGELOG.md` bullet
what the operator has to do. A change that no operator has to react to is not breaking.

Keep the whole subject line at 72 characters or fewer. Explain why in the body when the
subject does not make it obvious. A change that weakens a security invariant always gives
its reason in the body; see *Security invariants*.

A pull request with one commit uses that commit's subject as its title. With several
commits, the title describes the main change in the same format. Merge commit subjects
written by git or GitHub are left as they are.

Dependabot's subjects are accepted as it generates them, including their length and the
`deps-dev` scope. `.github/dependabot.yml` sets their prefixes: `build` for Python packages
and base images, `ci` for actions.

## Review of every commit

Review every commit once, before the next change starts, with independent review agents
that run in parallel. Which reviews a commit gets depends on what it changes:

- A `docs` commit that changes only documentation, comments or docstrings, so that
  nothing that runs or ships behaves differently, gets one **doc review**: the text is
  accurate against the code and config, doesn't overclaim, keeps operator docs in sync
  (see the top of this file), and adds nothing deployment-specific.
- Every other commit, whatever its type, gets a **code review** and a **security
  review**. So does a `docs` commit that also changes a test, config or anything else
  that runs or ships; a doc reviewer who finds such a change says so, and the commit
  goes to the code and security reviews instead.

The code review looks for wrong behavior, edge cases, lost coverage, a test that does not
exercise the code it names, a fix that hides an error, and docs, changelog or commit text
that is wrong or overclaims. The security review looks for an auth or isolation bypass,
CSRF, escaping, secrets in logs or responses, and anything else listed under *Security
invariants*.

1. Send the commit to its reviewers.
2. Apply every finding, nits included, to that same commit. Amend the commit when it has
   not been pushed. The fixes are not reviewed again.
3. Move on to the next change.

Reviewers label each finding nit or non-nit so it can be triaged and reported; the label
doesn't decide whether it is applied. A nit is wording, naming, or formatting that does
not change behavior and would not fail CI. Anything that can mislead a later reader about
what the code or a test guarantees is not a nit.

Reviewers report findings. They do not edit the tree. The implementing agent applies the
fixes.

## Security invariants

These hold today and are covered by tests. A change that weakens one needs an explicit
reason in the commit message, and the security review must say it agrees; if it doesn't,
the change waits for the person to decide.

- **CSRF**: every `POST` is checked in the `before_request` hook against the session
  token. Do not add state-changing `GET` routes.
- **No JavaScript, strict CSP**: the CSP is `default-src 'none'` with `style-src 'self'`.
  No inline `<script>`, `style=` attributes or event handlers. Per-calendar colors go
  through `/collections.css`, and every color passes `dav.clean_color()` first.
- **Escaping**: templates rely on Jinja autoescaping. Do not use `|safe` or `Markup` on
  data that came from Radicale, the identity provider, or a form.
- **Isolation**: routes resolve collections only through `DavClient.get_collection()`
  for the signed-in user, and item names are validated before use. Never build a DAV
  path from raw request input. The `owner_only` rights that
  `radicale_oauth_webview.rights` builds on are a second layer, not the only one.
- **Service credential**: computed per request from `RADICALE_APPPASS_SERVICE_SECRET`
  and the session user. It is never stored, logged, rendered or sent to a browser.
- **App passwords**: generated server-side, shown once, stored only as SHA-256 digests,
  bound to one username. Their alphabet never contains `:` so they cannot collide
  with the `svc1:` prefix.
- **Usernames**: every username from OIDC claims, the CLI or the plugin passes
  `store.valid_username()`, because Radicale uses it as a path component.
- **Logging**: never log passwords, the service credential, session contents, OIDC tokens
  or secrets.

## Radicale plugin constraints

- Radicale rejects unknown options in its config file, so plugin settings come from
  environment variables (`RADICALE_APPPASS_*`), not `[auth]` options.
- `BaseAuth.login()` applies `lc_username` and `strip_domain` before calling the plugin.
  Do not reimplement those in the plugin.
- Radicale 3.9 and later call the plugin's `_login_ext_with_groups()`, which also returns
  the login's groups; read-only app passwords depend on them. Older versions call
  `_login()`, which passes the login on to that method and refuses one that has a group.
  Put login changes in `_check()` or `_login_ext_with_groups()`, not in `_login()`.
- Radicale versions newer than 3.9.2 do not pad failed logins for third-party backends,
  so the plugin's `_login_ext_with_groups()` pads them itself with Radicale's `[auth]
  failed_auth_delay_*` options, and falls back to their defaults on older Radicale.
- Radicale's `script_name` only applies to proxied requests. The web app calls Radicale
  directly on the internal network with plain paths. Keep both cases working.

## Python in this repository

Match the file you are editing. Leave neighboring lines as they are.

### Versions

`requires-python` is `>=3.10`. CI runs the lowest and the newest supported versions.
Do not use syntax or standard-library behavior that 3.10 lacks. Modules that use `X | Y`
annotations start with `from __future__ import annotations`. The web image uses the
Python version in `docker/web.Dockerfile`; the Radicale image uses whatever Python the
upstream Radicale image ships.

### Checks

```
pip install -e ".[test]"
pytest -q
```

The suite has to pass on Linux and Windows. Docker changes are verified by building both
images and running `docker compose up` until both containers report `healthy`
(see *Docker* below).

### Tests

Put a test next to the case it extends: `test_store.py`, `test_radicale_plugin.py`,
`test_calview.py`, `test_web.py`, `test_init_script.py` or `test_version.py`. Use the
`radicale_server` fixture for anything that talks to Radicale; it runs a real Radicale with the plugin over HTTP. Mock OIDC by
monkeypatching `app.extensions["oidc_client"]`, and sign in with `session_transaction()`.
Assert the outcome a caller sees: a status code, rendered text, stored data, or what
Radicale returns.

An assertion that stays green when the branch it names is removed does not cover that
branch. A bugfix commit includes the test that failed before the fix.

When adding tests finds an existing bug, report it. Do not encode the defective result as
the expected outcome. An either-status assertion, a comment that calls a reachable failure
unreachable, or an assertion of the wrong contract is that encoding. Cross-user isolation
and CSRF tests must assert that the other user's data is unchanged, not only the status code.

### Errors and logging

The web app logs through `app.logger`; the plugin logs through `radicale.log.logger`.
Keep error messages specific. `DavError` becomes the friendly 502 page; do not catch it
to hide a failure, and do not turn an unrelated exception into success. Malformed calendar
data from a client is skipped with a warning so one bad item doesn't break a page.

### Changelog, docs and config

A user-visible change gets a bullet under `## [Unreleased]` in `CHANGELOG.md`. The version
is `__version__` in `src/radicale_oauth_webview/__init__.py`, which `pyproject.toml` reads
dynamically, and is repeated in `VERSION.md`. Change both together;
`tests/test_version.py` fails when they differ.

A new or changed environment variable is updated in all of: the docstring at the top of
`web/__init__.py`, the matching `*.env.example` file, and the configuration table in
`README.md`. A change to `config/radicale/config` that affects operators is described in
`README.md`.

## Docker

- Both images run as uid 1000 so they can share the SQLite file. Keep that.
- Containers run with a read-only root filesystem, `cap_drop: [ALL]` and
  `no-new-privileges`. Anything that needs to write uses a volume or `/tmp`
  (the web image sets `HOME=/tmp` for gunicorn).
- Keep the OCI labels and the `VERSION`, `REVISION` and `CREATED` build args; the
  publish pipeline will fill them in.
- Do not publish ports in `compose.yaml`; the reverse proxy reaches the containers
  over the external proxy network.
- When testing locally, remove the containers, images, `data/`, the env files and any
  Docker network you created afterwards. On Windows Git Bash, prefix `docker` commands
  that pass container paths with `MSYS_NO_PATHCONV=1`.

## Pull requests

Review the diff and run the full suite before pushing. Do not push a change when it fails.
When an assistant wrote part of the change, a person reviews it and the pull request says
so. The style of new code matches the file around it. Maintainers merge after CI passes.
