# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Changed
- **Breaking** for some identity providers: the web image updates Authlib to 1.10.0, which
  checks more at sign-in. Sign-in now fails with a server error when:
  - the issuer your provider reports in its `/.well-known/openid-configuration` differs
    from `OIDC_ISSUER` by more than a trailing slash. Set `OIDC_ISSUER` to the reported
    issuer if the provider also serves that document under it. Otherwise change the issuer
    at the provider: in Authentik, keep `OIDC_ISSUER` and set the provider's issuer mode
    to a different issuer for each provider, based on the application slug (the default).
  - the ID token's `aud` doesn't contain `OIDC_CLIENT_ID`, even if its `azp` does. Have the
    provider include the client ID in the audience.
  - the provider doesn't list its ID token signing algorithms and uses another than RS256.
    Have it sign with RS256, or list its algorithm in that document's
    `id_token_signing_alg_values_supported`.

### Fixed
- With Authlib 1.10.0 or later, signing in failed when `OIDC_ISSUER` and the identity
  provider's own issuer differed only by a trailing slash, or when the client secret had a
  character such as `+` or `/` and the provider doesn't URL-decode it. Both work again. The
  images up to 0.2.1 have an older Authlib and were not affected.
- With Authlib 1.10.0 or later, a sign-in where UserInfo names another user than the ID
  token, or none, was refused with a server error instead of the page that explains it,
  and without the warning in the log. The images up to 0.2.1 were not affected.

## [0.2.1] - 2026-12-30

### Fixed
- The web app refuses to start, with a clear error, when `WEB_SECRET_KEY` is not valid
  UTF-8. Before, it started and then answered every request, `/healthz` included, with a
  server error.

## [0.2.0] - 2026-12-22

### Added
- App passwords can expire after 30, 90 or 365 days, chosen in Settings, or after N days
  with `radicale-apppass create --expires-days N`. Existing passwords never expire. An
  expired one is refused like a wrong one and no longer counts toward the limit of 50 per
  user, `prune` now also removes passwords that expired more than DAYS days ago, and the
  `app-password-create` audit line has an `expires_days` field. Update both the web and
  Radicale images: an older Radicale image refuses every password that has an expiry.
- App passwords can be read-only, for a device that should show calendars and contacts but
  never change them: tick the box in Settings, or use `radicale-apppass create --read-only`.
  They need Radicale 3.9 or later, `[rights] type = radicale_oauth_webview.rights` (set in
  the reference `config/radicale/config`), and `[group] type` and `[sharing] type` left at
  `none`; otherwise they are refused. The new `config/radicale/config` needs the matching
  Radicale image (an older one doesn't start with it), so update the checkout and the image
  together. If you keep your own Radicale config, change the rights type to use them.
- `RADICALE_IMAGE` and `WEB_IMAGE` in `.env` set the full reference of each Compose
  image, so you can pin the images by digest (`...@sha256:...`) rather than by a tag that
  can be pushed again; set both, and `IMAGE_TAG` to the same version. When they are
  unset, `IMAGE_PREFIX` and `IMAGE_TAG` choose the images as before. Compose can't build
  an image named by digest, so leave them unset when you use `--build`; see README.md.
- `radicale-apppass delete-user USERNAME --yes` deletes a former user's app password
  entries, display settings, hidden calendar choices and web session key, which also
  stops their devices syncing and ends their web sessions. Without `--yes` it only shows
  what would be deleted. Calendars and address books are not touched.
- The web app logs an `audit action=...` line for sign-ins, refused sign-ins, sign-outs,
  app passwords created and revoked, and collections created, renamed and deleted. See
  README.md. The warning for a sign-in error sent back to `/callback` now escapes quotes,
  so that a request can't copy a quoted audit field into it.
- Images are now also published for `linux/arm64`; releases up to 0.1.3 are `linux/amd64`
  only.
- Released images now have a signed build attestation on GitHub, so you can check with
  `gh attestation verify` that this repository's release workflow built the digest you
  pin; see README.md.
- Settings and the new-password page explain setup for iPhone, iPad, Mac and Thunderbird,
  besides DAVx⁵, with your server address and user name filled in (shown when
  `RADICALE_URL` is set). If that value can't be parsed as a URL, the iPhone, iPad and Mac
  steps are left out and a warning is logged.
- The week can start on Saturday.
- Show or hide calendars in the month and agenda views; the choice is saved per user.
- Export a calendar, task list or address book from Settings, as an `.ics` or `.vcf` file.
- Import an `.ics` or `.vcf` file (up to 2 MiB and 2000 entries) into a new calendar, task
  list or address book. A reverse proxy that limits request bodies must allow just over
  2 MiB to the web app.
- Search events by title, location and description, from one year back to two years ahead.
- Mark tasks done and reopen them in the web view. A change made on a device in the meantime
  is kept and reported. Marking a recurring task done completes only the occurrence shown.
  Each change is logged as an `audit action=...` line.
- Create events in the web view: all-day or with a start and end in your time zone, with a
  title, location and description. The web view sends no invitations, updates or
  cancellations to attendees. Calendars you have hidden are listed last in the form
  and marked. Each one is logged as an `audit action=event-create` line.
- Edit events in the web view. Recurring events are edited as a whole series; data the web
  view doesn't show is kept, apart from another client's formatted copy of a description,
  or map point of a location, that you change. If an event's stored end is too early for
  the form to show, changing the start also writes the end the form showed. Each change is
  logged as an `audit action=event-update` line.
- Delete events in the web view, after a confirmation page. A repeating event is deleted
  with all its occurrences. A change made on a device in the meantime is kept and reported,
  and each deletion is logged as an `audit action=event-delete` line.

### Changed
- Revoking an app password in Settings now asks for confirmation first, on a page that
  shows the device's name and when it was created and last synced.
- The event page's back link returns to the month or agenda you came from, and the month
  page's Agenda link opens at the first day of the month you are viewing, or at today for
  the current month.
- The `web` extra now requires `python-dateutil` below 3.0, which the recurrence limits
  are written against. The published web image already uses 2.9.0.post0.
- The app password database now records its schema version and is migrated when the web
  app, the plugin or the CLI opens it. Nothing to do on upgrade.
- The images are built on Radicale 3.9.4 and on Alpine 3.25.1, which brings their
  security fixes. Radicale 3.9.4 also refuses more kinds of malformed calendar and contact
  data. Some items stored earlier with such data, such as an event with a recurrence
  INTERVAL of 0, now count as broken: by default Radicale leaves them out and logs a
  warning, so they disappear from clients and the web app. If you added
  `validate_path_value = unicode-none` to `config/radicale/config`, Radicale now refuses
  requests for collections and items whose names have characters above U+00FF, which it
  used to accept; set it to `none` to keep the former behavior. See Radicale's changelog
  for the rest.
- The web image updates urllib3 to 2.8.1, which fixes CVE-2026-141412, CVE-2026-141413,
  CVE-2026-141414 and CVE-2026-141415, and Authlib to 1.9.12, which fixes a flaw in its
  OAuth 1 signatures (GHSA-2mw8-rwrm-44hv); the web app doesn't use OAuth 1.
- **Breaking:** neither image contains pip any more. The image scan reported
  CVE-2025-47273 for the setuptools 70.3.0 `pkg_resources` that pip carries, also in its
  newest release, 26.3.1. The vulnerable code (setuptools' `PackageIndex`) was not in the
  images. Nothing to do for the reference deployment. If you build your own image `FROM`
  one of these and run `pip`, `python -m ensurepip` or `python -m venv` there, that step
  now fails; see README.md (Container images) for how to add a package.

### Fixed
- Both images upgrade busybox (CVE-2026-124747) and the SQLite library (CVE-2026-119586)
  to Alpine's fixed packages, which the base images don't hold yet. Neither was reachable
  in these images: they don't use busybox's `wget` for FTP and don't ship the `sqlite3`
  shell. Building the images now also needs access to Alpine's package repository.
- `scripts/init.sh` checks the Docker network named by a `PROXY_NETWORK=name` line in
  `.env`. Before, only the shell environment was read, so its note about a missing
  network could name the wrong one. Other forms that Compose accepts, such as `export`
  or `${VAR}`, are still not read.
- The "Delete forever" button is readable in dark mode (contrast 6.7:1, was 2.5:1).
- Today's day number is readable when the month view shows it outside the month you are
  viewing. Before, it was gray on the blue highlight (contrast below 1.2:1).
- A collection whose name has repeated spaces or line breaks, or only whitespace, can be
  deleted by typing the name the confirmation page shows. A whitespace-only name is now
  shown as the collection id.
- A collection name holding a control character, U+FFFE or U+FFFF is refused with a
  message when you create or rename a collection. Before, DEL and the C1 controls were
  saved, though they are normally invisible, and the rest showed the "Calendar server
  unavailable" page. Tabs, line breaks and other whitespace still become a single space.
  A collection already stored with DEL or a C1 control in its name can still have its color
  changed if you leave the name as it is; a changed name can't hold these characters.
- A recurring task shows its earliest occurrence that isn't completed or cancelled, with
  that occurrence's due date and title. Before, changed occurrences were ignored, so a
  finished first occurrence stayed listed as overdue. A series with every occurrence
  completed is listed once as completed, and one with every occurrence cancelled isn't
  listed. If the next open occurrence can't be worked out (a recurrence limit, the page
  time limit, a DUE that is before its DTSTART or a different kind of value, or none
  within about five years of a series that goes on), the task is shown with the series'
  own dates and counted in the page's notice.
- The month, agenda and tasks pages say when events or tasks couldn't be shown (unreadable
  items, recurrence limits, the page time limit, or too many events for one view). Before,
  they were only logged.
- Starting both containers, or both web workers, at once on a new app password database
  could fail with "database is locked".
- A correct app password is accepted while another process holds the database's write
  lock. When the "last synced" time was due for an update, the login used to wait 10
  seconds and then fail. Recording that time now waits at most about a quarter of a
  second for the lock, and a failure to record it is logged as a warning.
- A login whose password Radicale decoded to text that cannot be encoded as UTF-8 (a
  lone surrogate) now fails like a wrong password, with 401 after the failed-login
  padding. A client could cause this by naming a charset such as `unicode_escape` or
  `utf-7` in the request's `Content-Type`; Radicale used to answer 500 at once, without
  the padding.
- Building the Radicale image no longer downloads an unpinned setuptools from PyPI; it
  installs the build backend from the hashed pins in `docker/requirements-build.txt`,
  as the web image does.
- The web image serves requests with four threads in each of its two workers, so a few
  requests waiting on Radicale or the identity provider no longer block other users or
  the health check (each worker handles four at a time). Calendar data is read one
  request at a time in each worker, and a worker that takes more than 30 seconds to read
  it is restarted.
- Both containers refuse to start, with a clear error, when
  `RADICALE_APPPASS_SERVICE_SECRET` is not valid UTF-8. Before, they started and then
  failed on every request the web app made to Radicale.

## [0.1.3] - 2026-12-12

### Changed
- `compose.yaml` and `.env.example` now use the images published on Docker Hub,
  `hometinker12/radicale-oauth-webview-radicale` and `-web` (`linux/amd64`), so without
  an `.env` `docker compose up -d` pulls them instead of building from your checkout.
  Keep the checkout on the release tag that matches the images (`v0.1.3` for `0.1.3`).
  To keep building locally, set `IMAGE_PREFIX=radicale-oauth-webview` in `.env` and run
  `docker compose up -d --build`. An `.env` copied from the old `.env.example` already
  sets that prefix, so it keeps building locally; remove the line to switch to the
  published images.
- The web image updates recurring-ical-events to 3.10.3 and x-wr-timezone to 3.0.0.
  An item whose calendar names an unknown time zone in `X-WR-TIMEZONE` is now shown
  instead of skipped, and a lowercase `RANGE=thisandfuture` on a changed occurrence
  now applies to the occurrences after it, as the uppercase form already did.

### Fixed
- The event page of an occurrence after a changed occurrence with
  `RANGE=THISANDFUTURE` shows that change, as the month and agenda views do: its
  title, location, description and length, at the time that was clicked. It used to
  show the original event, or the changed occurrence's own day. The package now needs
  recurring-ical-events 3.10 or later, which gives each such occurrence its own
  `RECURRENCE-ID`; pip installs it on upgrade.

## [0.1.2] - 2026-12-07

### Changed
- The plugin pads each failed login to the slowest failed login so far, within
  `[auth] failed_auth_delay_min` and `failed_auth_delay_max`, because Radicale versions
  newer than 3.9.2 no longer do this for third-party backends. On Radicale 3.9.2, which
  has no such options, a failed app password login now takes at least 0.5 seconds and is
  padded to at most 3 seconds by the plugin.

## [0.1.1] - 2026-11-28

### Changed
- The Radicale image no longer keeps a copy of the plugin sources in an image layer,
  which makes the image slightly smaller. Building it now needs BuildKit, the default
  builder of `docker build` since Docker 23.0, of Compose v2 and of buildx.

### Fixed
- Opening an event whose item doesn't exist in your own collection now shows the
  "Not found" page instead of the "Calendar server unavailable" error.
- Log lines about skipped calendar items and calendar server errors escape control
  characters in item names and error text, and cut error text at 200 characters, so a
  client can't forge or garble log lines or make them huge.
- The agenda's `start` and the event page's `start` and `rid` links now accept only
  the forms the app writes (`YYYY-MM-DD` with ASCII digits, and ISO date-times for
  occurrences). Newer Pythons also read `20261127`, `2026-W48-5`, a `Z` suffix or
  `T24:00:00` there while 3.10 did not; anything else now shows today or the event
  itself, the same on Python 3.10 through 3.14.
- `radicale-apppass` reports a label, id or `list` username that isn't valid in the
  command line's encoding (decoded to lone surrogates) as an error with exit status 2
  instead of a traceback, and stores nothing.

## [0.1.0] - 2026-11-28

### Added
- Radicale auth plugin accepting per-device app passwords and a signed per-user
  credential for the web app.
- Web app with OIDC sign-in (authorization code + PKCE), month and agenda views,
  event details, task lists, and settings for collections, app passwords and display
  preferences.
- Admin CLI (`radicale-apppass`) to create, list and revoke app passwords, and
  `revoke-user` to revoke all of a user's app passwords and sign out their web
  sessions. The README's *Removing a user* section explains offboarding: removing
  someone at the identity provider alone doesn't stop their devices.
- Docker images for Radicale (with the plugin) and the web app, plus a hardened
  Compose file.
- Both images build from base images pinned by digest, and the web image installs its
  Python dependencies and build backend from hashed pins. Dependabot proposes updates
  weekly, so their patches reach the images when those pull requests are merged.
  To use another Radicale or Python version, edit the `FROM` line; the `RADICALE_TAG`
  and `PYTHON_VERSION` build args are gone.
- License: GNU General Public License v3 or later, the same as Radicale (`LICENSE.md`).
- `radicale-apppass prune --older-than DAYS` deletes app passwords that were revoked
  more than DAYS days ago (DAYS is at least 1). Active ones are never removed. Revoked
  rows were kept forever before.
- `radicale-apppass create` now refuses a username with uppercase letters. Radicale
  lowercases logins with `lc_username = True`, so the password it printed could never
  work. Use the lowercase name, or pass `--keep-case` if Radicale doesn't lowercase
  logins in your deployment.

### Fixed
- An item's VTIMEZONE no longer decides what the same time zone name means in other
  users' items, and the web app no longer keeps every time zone it has seen in memory.
  icalendar cached the first definition of each TZID for the whole process; each item
  is now parsed on its own.
- The web image's access log records now carry only the fields the log format uses.
  Gunicorn passed every request header (the session Cookie, Authorization), the query
  string with the OIDC code and more as the record's arguments, and when a log handler
  failed, Python's `logging` printed them to stderr.
- The web app's error log line for an unhandled exception no longer writes the request
  path as it was decoded. A path such as `/x%0aFAKE` put a newline, or a control
  character, into the log; the path is now escaped like the access log's fields.
- The event page of a recurring event's changed occurrence that was moved to another
  time or day now shows that occurrence's own title, location and time. The pages
  link an occurrence by the start they show, but the page looked it up by the
  original time, so it showed the whole series' details instead. The link now also
  carries the occurrence's original time (`rid`), so a moved occurrence and a plain
  one that start at the same time open their own details. A malformed changed
  occurrence is skipped with a warning instead of breaking the page.
- The web image's access log no longer records a user name from an `Authorization:
  Basic` header. Gunicorn logged everything before the first colon of the decoded
  header, so a client that sent a secret there, with or without a colon, got it
  written to the container log. The user field is always `-`; the web app signs users
  in with OIDC and doesn't use Basic credentials.
- The web app no longer follows HTTP redirects from the Radicale server. Before, a
  redirect could keep the per-user service credential (to another path on the same
  host and port, or on an http to https upgrade) and replay the request body on 307
  and 308. A redirect now shows the calendar-server error page.
- Usernames with more than one `@`, or one at the end (`alice@`, `a@b@c`), are now refused
  by the plugin, the CLI and the web app. Radicale refuses to log such a user in, so an
  app password for one never worked and a web sign-in could not reach Radicale.
- Requests to the identity provider (discovery, signing keys, token exchange and
  UserInfo) now stop waiting when it sends nothing for 10 seconds, instead of waiting
  forever, so an unresponsive provider no longer ties up the web app's workers; sign-in
  shows an error page then.
- `scripts/init.sh` now creates `shared.env` and `web.env` readable only by their owner
  from the start, instead of after a short window with the default permissions, and
  makes `data/` mode 700 (owned by uid 1000) rather than world-readable. To tighten an
  existing install, re-run `sh scripts/init.sh` (it is safe to re-run).
- `radicale-apppass` no longer fails with a `UnicodeEncodeError` when a label contains
  characters the output encoding can't represent (an emoji when output is redirected to
  a file or pipe on Windows, where it is cp1252, or with `PYTHONIOENCODING=ascii`).
  Such characters are printed as backslash escapes. Before, `create` stored the
  password and then crashed before printing it, and it is shown only once.
- The calendar page's `month` parameter must be exactly `YYYY-MM` in ASCII digits; a
  value with a trailing newline or non-ASCII digits is treated as invalid and the
  current month is shown.
- A calendar item whose recurrence rule expands without end (for example
  `FREQ=SECONDLY`, or a rule that never matches) no longer ties up the web app's month
  and agenda pages. Expanding an item's recurrences is stopped after 2 seconds, and a
  page's items after 5 seconds together, checked often enough to hold to within a
  fraction of a second; rules that would do a lot of work between two checks are
  refused before they start, which counts conservatively: a rule with many times of
  day on few days, such as every 15 minutes on one day a year, can be refused too. An
  item over these limits, or with more than 2,000 occurrences in the shown range (an
  event every 15 minutes around the clock, for example), is skipped with a warning;
  once the page's time is used up, its remaining items are skipped without being read.
  A page lists at most 10,000 event days, and event titles and locations on these
  pages are cut to 300 characters. Not covered: time zones that an item defines itself
  (VTIMEZONE), whose rules are not limited; reading a very large item and building its
  rules, about a second per megabyte each; and Radicale, which can itself be slow to
  store or search such an item. A long-running event in such a time zone can reach the
  limits and be skipped.
- A username claim containing the Kelvin sign (U+212A), which lowercases to an ASCII
  `k`, is now refused at sign-in. With `LOWERCASE_USERNAMES=true` (the default) it was
  lowercased into an ASCII name, which could be another user's.
- A web app session now ends 12 hours after sign-in. Before, each request renewed it,
  so a session in regular use never ended, and a user removed at the identity
  provider kept using the web app; now they lose it at most 12 hours after signing in
  (their app passwords keep working). Sessions from before this change end at once, so
  everyone signs in again after upgrading.
- The web app refuses a POST without a session before reading its body. From a
  signed-in session, it refuses bodies over 64 KiB with a 413, and chunked bodies,
  which browsers don't send for forms, with a 411. Before, any anonymous client could
  make it read and parse a form of any size.
- **Breaking:** the reference `compose.yaml` gives Radicale a fixed address,
  `10.231.53.2`, on the internal `backend` network (subnet `10.231.53.0/28`), and the
  web app reaches it there instead of by the name `radicale`. Any container on the
  shared proxy network could answer to that name (for example a service called
  `radicale` in another Compose project) and be sent the web app's per-user Radicale
  credentials. If you changed `compose.yaml`, merge this in; if the subnet is taken on
  your host, pick another subnet and change the `ip_range` and Radicale's address to
  match, keeping the address outside the `ip_range` and the same in both places; if they
  differ, the web app sends the credentials to whatever answers at that address. If
  `docker compose up` fails with an error about the network or Radicale's IP address,
  run `docker compose down` first. If another container had the name or alias `radicale`
  on the proxy network, or you can't rule that out, move it off that network or rename
  it, then change `RADICALE_APPPASS_SERVICE_SECRET` in `shared.env` to a new random
  value (`scripts/init.sh` shows how to generate one) and recreate both containers with
  `docker compose up -d` (a restart keeps the old value). Until then, the credentials it
  was sent stay valid, and with them it could read and change those users' calendars and
  contacts; check them against a backup. Changes those users saved in the web app
  meanwhile may have gone to it and be missing.
- The web app ignores proxy settings (`HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`) for its
  requests to Radicale; Radicale must be reachable directly. Identity provider requests
  still use the proxy, and a CA bundle set with `REQUESTS_CA_BUNDLE` or `CURL_CA_BUNDLE`
  still applies. Before, with an http `RADICALE_INTERNAL_URL` as in the reference
  deployment, a proxy set in the web container's environment (for example in `web.env`,
  or injected by Docker's client proxy settings) received the requests to Radicale that
  `NO_PROXY` didn't exclude, with the user's Radicale credential, and a proxy given by
  name was found through Docker's DNS; with an https URL, only a TLS-intercepting proxy
  could read those requests. If such a proxy was set and you can't rule out that it, or
  something answering to its name, kept them, change `RADICALE_APPPASS_SERVICE_SECRET`
  in `shared.env` and recreate both containers with `docker compose up -d`. Until then
  the credentials it saw stay valid, and with them it could read and change those users'
  calendars and contacts; check that data against a backup. It also saw the calendar
  data it carried, and changes saved in the web app through it may be missing.
- A task due or completed at a time that falls outside years 1-9999 in the user's time
  zone (for example 23:00 UTC on 31 December 9999, seen from a zone east of UTC) no
  longer makes the task list fail with an error; that task is skipped with a warning in
  the log.
- A username ending in a newline (from the identity provider or the admin CLI) is now
  refused like any other invalid name. Before, it passed the check. Radicale 3.7.2 and
  later refuse such a login by default, so the web app showed an error page; older
  Radicale, or `validate_user_value = strict`, served it as a separate user. It gave no
  access to another user's data. App passwords created for such a name stop working;
  find their ids with `radicale-apppass list` and revoke them with
  `radicale-apppass revoke <id>`.
- A form sent with a CSRF token containing non-ASCII characters now gets the usual
  "session expired" page (400) instead of an internal server error.
- A sign-in that can't complete (declined at the identity provider, or a callback link
  that is old, reused or opened in another browser) now shows an error page (400) asking
  to sign in again, instead of an internal server error.
- The agenda now shows today when its start date is outside 1900-2200, the years the
  month view allows, instead of failing with an error for a date near year 1 or 9999.
- The event page no longer fails with an error when a date falls outside years 1-9999
  in the user's time zone. An occurrence date in the link that can't be shown is
  ignored and the event's own times are shown. A changed occurrence that can't be shown
  is skipped, and an event whose own times can't be shown is reported as not found,
  both with a warning in the log.
- Signing out of the web app now ends the user's sessions in every browser. Before,
  the session lived only in the cookie, so a copy of it kept working after sign-out.
  A browser whose own session has already ended can't sign out the others; sign in
  there again first.
- When the ID token lacks the username claim, or the groups claim with
  `OIDC_ALLOWED_GROUPS` set, and the web app asks the identity provider's UserInfo
  endpoint for it, it now checks that the answer is about the same subject (`sub`) as
  the ID token, as OpenID Connect requires, and refuses the sign-in otherwise. Before,
  the UserInfo claims were merged in without checking the subject.
- **Breaking:** the web app refuses to start when `WEB_SECRET_KEY` is shorter than 32
  characters. The key signs the session cookies, so a short one could be guessed
  offline from a single cookie and then used to sign in as anyone. Keys made by
  `scripts/init.sh` are 48 characters. If yours is shorter, replace it in `web.env`
  with a new random one, for example from
  `head -c 48 /dev/urandom | base64 | tr -d '\n/+=' | cut -c1-48` as `init.sh` does;
  everyone is signed out once.
- The reference `config/radicale/config` sets `delay = 0` instead of 2. Radicale held
  each failed login, request without credentials and refused request for 1 to 3
  seconds, so about 10 such requests a second from one address, within the README's
  example rate limit, used up all 20 connections, and every device's sync waited or
  failed. App passwords and the service credential are too long to guess, so the pause
  protected nothing. Existing installs with their own copy of the file can make the
  same change.
- Device labels for app passwords no longer keep control characters or bidirectional
  text controls. A label with a terminal escape sequence could act on the terminal of an
  admin running `radicale-apppass list`, and a right-to-left override could make one
  label read like another. These characters are dropped when an app password is
  created, and a label that holds nothing else is refused as empty; labels already
  stored are not changed.
- `radicale-apppass` shows control, bidi and other non-printable characters in usernames
  and labels as escapes (`\x1b`, `\u202e`) instead of sending them to the terminal, so
  rows stored by an earlier version can't act on the admin's terminal or disguise
  themselves. Some characters current labels can hold are shown as escapes too, for
  example the zero-width joiner inside some emoji, the tags in subdivision flags, soft
  hyphens and private-use icons, and a backslash is shown doubled.
- Once a user has 50 active app passwords, creating another asks them to revoke one
  first. Before, one signed-in session could add any number of them to the shared
  database. Users who already have more keep them.
- The web image's logs no longer record query strings. Gunicorn's default access log
  line includes the full request line, so every sign-in wrote the OIDC authorization
  code from `/callback?code=...` to the container log, as did its error log messages
  for a request it couldn't parse or that failed. Request targets are still logged in
  the access log, as the client sent them (percent-encoded) but without a
  `user:password@`, and everything but printable ASCII, `"` and `\` in every field is
  escaped, so a request can't add lines to the access log either. Anyone who keeps
  old web container logs can delete them; the codes are single-use, short-lived and
  useless without the PKCE verifier, which is kept in the user's signed session
  cookie and not in the log, but they shouldn't be kept.

[Unreleased]: https://github.com/hometinker12/radicale-oauth-webview/compare/v0.2.1...HEAD
[0.2.1]: https://github.com/hometinker12/radicale-oauth-webview/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/hometinker12/radicale-oauth-webview/compare/v0.1.3...v0.2.0
[0.1.3]: https://github.com/hometinker12/radicale-oauth-webview/compare/v0.1.2...v0.1.3
[0.1.2]: https://github.com/hometinker12/radicale-oauth-webview/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/hometinker12/radicale-oauth-webview/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/hometinker12/radicale-oauth-webview/releases/tag/v0.1.0
