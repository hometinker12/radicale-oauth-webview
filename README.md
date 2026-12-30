# radicale-oauth-webview

Authentication plugin for [Radicale](https://radicale.org) with per-device **app passwords**,
plus a small **web calendar** behind OpenID Connect (OAuth) sign-in where users view their
calendars and tasks, manage collections, and create app passwords for their phones.

```
browser ──OIDC sign-in──► reverse proxy ──► web        calendar.example.com
                                             │  calendar, agenda, tasks, settings
                                             │  internal network, signed per-user credential
                                             ▼
phones ──app password───► reverse proxy ──► radicale   dav.example.com (CalDAV/CardDAV)
(DAVx⁵, iOS, Thunderbird)                    │  owner-only rights
                                             ▼
                              data/collections   data/apppass/apppass.db
```

**Why:** CalDAV/CardDAV clients only speak HTTP Basic auth, so they can't do an OAuth
redirect or MFA. This project keeps your identity provider (Authentik, Keycloak, Authelia, …)
in charge of who signs in to the web app, and gives each device its own random, revocable
password. Device passwords don't go through the identity provider, so removing someone there
doesn't stop their devices; see [Removing a user](#removing-a-user).

## Features

- **Web calendar**: month and agenda views, event details, recurring events and
  timezones handled, color per calendar, task lists with due dates and overdue flags
  (a recurring task shows its next open occurrence). Show or hide calendars in the month
  and agenda views; the choice is saved per user.
  Works on phones. No JavaScript.
- **Search**: events by title, location and description, from one year back to two years
  ahead, in all your calendars, hidden ones too. The search term is part of the page's
  address: the web image's access log leaves query strings out, but a reverse proxy's log
  and the browser's history may keep it.
- **Settings**: create, rename, recolor and delete calendars, task lists and address books;
  export each one as an `.ics` or `.vcf` file;
  import such a file (up to 2 MiB and 2000 entries) into a new one;
  create and revoke app passwords, optionally expiring or read-only, with "last synced"
  times; timezone, week start (Saturday, Sunday or Monday), 12/24-hour clock.
  An import never goes into an existing calendar, task list or address book. Radicale locks
  its storage for everyone while it stores the file, so a large one can stop devices syncing
  and make other pages fail for as long as that takes, which can be a minute. Each web
  process runs one import at a time.
- **Radicale plugin**: accepts only app passwords (and the web app's signed credential).
  No fork of Radicale; it's loaded as `[auth] type = radicale_oauth_webview.auth`.
- **Admin CLI** for creating and revoking app passwords without the web app, and for
  removing a user's access, settings and app password entries.

In the web view you can create, edit and delete events, and mark tasks done and reopen them.
An event's form has a title, a location, a description of up to 4000 characters, and a start
and end that are times in your time zone or whole days. Calendars you have hidden come last
in the form for a new event and are marked. A new event doesn't repeat. Editing
keeps what the form doesn't show, such as reminders, attendees and repeat rules, but changing
a description or location drops another client's formatted copy of the description or map
point for the location. Deleting an event asks for confirmation first, can't be undone, and
for a repeating event removes every occurrence. No invitations or cancellations are sent. A
repeating event is edited as a whole series, and occurrences changed one by one keep their
own details. Its start can't be changed there if the series has skipped, added or changed
occurrences, repeats more often than daily, or has a rule that picks days (such as "every
Monday and Friday") or ends on a date. A title or location over 255 characters, or a
description over 4000, can't be edited there. Marking a repeating task done completes only
the occurrence shown. Reopen appears once the whole series is completed; until then, undo it
in a task app. Some repeating tasks have no button, such as one with a change to "this and
all later occurrences". You do everything else about tasks in your calendar apps.

## Screenshots

Month view, with one color per calendar:

![Month view](docs/screenshots/month.png)

Agenda view:

![Agenda view](docs/screenshots/agenda.png)

Task lists with due dates and overdue flags:

![Task lists](docs/screenshots/tasks.png)

Settings: collections, app passwords per device, and display preferences:

![Settings](docs/screenshots/settings.png)

Month view on a phone:

<img src="docs/screenshots/month-mobile.png" alt="Month view on a phone" width="320">

## Security model

- **App passwords**: 24 random characters (~119 bits), shown once, stored as SHA-256
  digests (a slow hash adds nothing at that entropy and would make every sync request
  expensive), bound to one username, revocable per device, optionally expiring (an expired one
  is refused like a wrong one); no more can be created once a user has 50 that are neither
  revoked nor expired.
- **Read-only app passwords**: the plugin marks the login with the group `rowv-read-only`,
  and `radicale_oauth_webview.rights`, which is otherwise `owner_only`, gives a login in
  that group read permissions only. The plugin refuses such a password where that would not
  hold (see [Radicale](#radicale)), and stores it so that an older image can't verify it.
  Before showing a new one, the web app checks that Radicale accepts it and grants it no
  write privilege on the user's home. It limits what a device can change, not what it can
  see: that is still all of the user's calendars and contacts.
- **Web app → Radicale**: `svc1:` + HMAC-SHA256(`RADICALE_APPPASS_SERVICE_SECRET`, username),
  computed per request, never stored or sent to a browser; each credential is valid only
  for its one user. In `compose.yaml` the web app sends it to Radicale's fixed address on
  the internal network, not to a name that another container could answer to. Radicale's
  owner-only rights still apply, but they don't limit someone who has the secret.
- **The service secret is a master key**: Radicale accepts the service credential from
  any client that reaches it, including through the reverse proxy that serves the DAV
  URL. Whoever has `RADICALE_APPPASS_SERVICE_SECRET` can therefore read, change and
  delete every user's calendars and contacts, and create them under any valid username,
  including people who haven't signed in yet. Besides `shared.env` (which `init.sh`
  leaves at mode 600) and its backups, anyone who can use Docker on the host
  (`docker inspect`) or run code in either container can read it. If it may have leaked:
  1. Delete `shared.env` and run `sh scripts/init.sh` to generate a new one, or put a new
     value of 32+ random characters in it, for example from
     `head -c 48 /dev/urandom | base64 | tr -d '\n/+=' | cut -c1-48`.
  2. Run `docker compose up -d --force-recreate`. Rotating this secret on its own doesn't
     affect web sessions or app passwords.
  3. Rotating doesn't undo what was already done with it. Compare `data/collections` (as
     root or uid 1000) with a backup from before the secret could have leaked (one kept
     off the host, if step 4 applies), look for users you don't know, restore if
     needed, and don't restore the old `shared.env`.
  4. If it leaked through Docker access or code running in a container, more than this
     secret is exposed, so do this instead of step 2. Code in Radicale's container sees
     app passwords as devices send them, and both containers can write to the app
     password database, so nothing in it can be trusted. Run `docker compose down`,
     rotate the secrets in `web.env` too (`WEB_SECRET_KEY`, 32+ characters made as in
     step 1, and the OIDC client secret at the identity provider, if you use one), move
     `data/apppass/apppass.db*` out of `data/` (as root or uid 1000) and never restore
     them, and run `docker compose up -d`. A new, empty database is created: every app
     password and web session ends, display settings and hidden calendar choices are
     reset, and users create new app passwords. Docker access on the host amounts to
     root on it, so treat the host, and any backups kept on it, as compromised.
- **Web app**: authorization code flow with PKCE; claim → username mapping rejects unsafe
  names and unverified emails; optional group allow-list; CSRF token on every POST
  (a POST without a signed-in session is refused before its body is read); request bodies
  capped at 64 KiB (the import form of a signed-in user: a 2 MiB file and 64 KiB around
  it), chunked ones refused;
  `Secure`/`HttpOnly`/`SameSite=Lax` session cookie, signed out 12 hours after sign-in
  however active (sign in again to continue); signing out of a signed-in session ends
  all of the user's sessions, in every browser and in any copy of the cookie; strict
  CSP with no scripts; `no-store` caching. Deleting a collection requires typing its name.
- **Web edits**: completing or reopening a task, and changing or deleting an event, is sent
  with `If-Match`, only for the version the page showed, so a change made on a device in the
  meantime is kept.
- **Usernames come from one claim** (`OIDC_USERNAME_CLAIM`): up to 128 ASCII letters,
  digits and `._@+-`, starting with a letter or digit, with at most one `@`, and not
  at the end. `+` is allowed (as in `alice+work@example.com`) because Radicale's
  default, `minimal`, for `validate_user_value` and `validate_path_value` in `[server]`
  accepts it. Setting either to `strict` refuses `+`, and then a user whose name has
  one can't use Radicale, from a device or through the web app. Whoever holds that
  value at the identity provider (and is in `OIDC_ALLOWED_GROUPS`, if set) owns the
  account here: its calendars and address books, and the right to create and revoke
  its app passwords.
  With `LOWERCASE_USERNAMES=true` (the default), values that differ only in case
  (`Alice`, `alice`) are the same account. So:
  - with the default `preferred_username`, don't let users change their own username at
    the identity provider, also not indirectly (as with Keycloak's "Email as username"),
    and don't allow two usernames that differ only in case;
  - with `email` (the only claim checked against `email_verified`), make sure the
    identity provider keeps addresses unique (also ignoring case) and sends
    `email_verified` as the boolean `true` only for an address the user has proven they
    control, including after they change it;
  - with any claim, make sure nobody else can get a name that is in use here, such as a
    former user's or one created only with `radicale-apppass`. Don't reassign it
    yourself, and make sure self-registration or a linked upstream provider can't claim
    it. The new holder would get that account's data.
- **Containers**: non-root, read-only root filesystem, all capabilities dropped,
  `no-new-privileges`, no published ports. Radicale's built-in web UI is disabled.
- **If the identity provider is down**, phones keep syncing; only the web app is unavailable.

See [SECURITY.md](SECURITY.md) to report a vulnerability.

## Quick start (Docker Compose)

Requires Docker with Compose 2.3.0 or later (earlier releases reject `compose.yaml`), a
reverse proxy that terminates TLS (examples use Traefik), and an OIDC provider.

1. **Clone** this repo on the Docker host and check out the release you run, for example
   `git checkout v0.2.1`. It holds `compose.yaml`, the Radicale config and the init
   script; the images come from Docker Hub (see [Container images](#container-images)).
2. **Create an OIDC client** at your identity provider: confidential client, redirect URI
   `https://calendar.example.com/callback`, scopes `openid profile email` (plus a groups
   claim if you use `OIDC_ALLOWED_GROUPS`).
3. **Initialize**: `sh scripts/init.sh` creates `shared.env` and `web.env` with fresh secrets
   and a `data/` folder owned by uid 1000 (the user both containers run as).
4. **Edit `web.env`**: set `OIDC_ISSUER`, `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET` and
   `RADICALE_URL`. See [Configuration](#configuration).
5. **Network**: both containers join an external Docker network named `proxy` (override with
   `PROXY_NETWORK` in `.env`, see `.env.example`). It must be the network your proxy is on.
   Every container on it must be trusted: any of them can take the `rowv-*` names your proxy
   uses. The web app reaches Radicale over the internal `backend` network at a fixed
   address, `10.231.53.2`, not by name; if `10.231.53.0/28` is taken on your host, change
   the subnet, its `ip_range` and Radicale's address in `compose.yaml`. Keep Radicale's
   address outside the `ip_range`, and the same in both places it appears: if they differ,
   the web app sends users' Radicale credentials to whatever answers at that address.
6. **Start**: `docker compose up -d` pulls the published images and starts both containers.
   To build them from your checkout instead, see [Container images](#container-images).
7. **Route** two hostnames through your proxy (below), open `https://calendar.example.com`,
   sign in, create a calendar in **Settings**, then an app password for each device.

### Traefik example (file provider)

The containers are reachable on the proxy network as `rowv-web:8000` and
`rowv-radicale:5232`.

```yaml
http:
  routers:
    rowv-web:
      rule: Host(`calendar.example.com`)
      entryPoints: [websecure]
      service: rowv-web
      middlewares: [rowv-ratelimit]
      tls: { certResolver: myresolver }
    rowv-dav:
      rule: Host(`dav.example.com`)
      entryPoints: [websecure]
      service: rowv-dav
      middlewares: [rowv-ratelimit, rowv-strip-auth-headers]
      tls: { certResolver: myresolver }
  middlewares:
    rowv-ratelimit:
      rateLimit: { average: 20, burst: 50 }
    rowv-strip-auth-headers:
      headers:
        customRequestHeaders:
          X-Remote-User: ""
          X-Remote-Addr: ""
          X-Script-Name: ""
  services:
    rowv-web:
      loadBalancer: { servers: [ { url: "http://rowv-web:8000" } ] }
    rowv-dav:
      loadBalancer: { servers: [ { url: "http://rowv-radicale:5232" } ] }
```

Add HTTP→HTTPS redirects as your setup requires. Any reverse proxy works the same way:
one host to the web container, one to Radicale. For imports it must let a request of just
over 2 MiB through to the web container (nginx stops at 1 MiB unless you raise
`client_max_body_size`).

**Single hostname instead?** Uncomment `script_name = /dav` in `config/radicale/config`,
set `RADICALE_URL=https://calendar.example.com/dav/`, and route
``Host(`calendar.example.com`) && (Path(`/dav`) || PathPrefix(`/dav/`))`` to Radicale. Clients
that skip `/.well-known` discovery then need `/dav/` typed in, so two hostnames is the default.

## Connecting devices

Create an app password in **Settings → Devices**, then:

- **Android**: [DAVx⁵](https://www.davx5.com/) → **+** → *Login with URL and user name* →
  base URL `https://dav.example.com/`, your user name, the app password. Calendars and tasks
  then appear in any calendar or tasks app (Fossify Calendar, Etar, jtx Board, Tasks.org, …).
- **iPhone / iPad**: calendars and contacts are two separate accounts. Settings → Apps →
  Calendar → Calendar Accounts → Add Account → Add Other Account → CalDAV account, and
  Settings → Apps → Contacts → Contact Accounts → Add Account → Other → Add CardDAV Account.
  Server `dav.example.com`, your user name, the app password.
- **Mac**: also two accounts. In Calendar, Calendar → Add Account → Other CalDAV Account; in
  Contacts, Contacts → Add Account → Other Contacts Account (CardDAV). Account type *Manual*,
  your user name, the app password, server address `dav.example.com`.
- **Thunderbird**: calendars: right-click the calendar list → New Calendar → On the Network,
  your user name, location `https://dav.example.com/` → Find Calendars → Subscribe. Address
  books separately: Address Book tab → the new address book button → Add CardDAV Address Book,
  same user name and location → Continue.

On a single hostname (`RADICALE_URL=https://calendar.example.com/dav/`), use the path too: on
an iPhone or iPad enter `calendar.example.com/dav/alice/` (with your user name) as the server;
on a Mac choose account type *Advanced*, server address `calendar.example.com`, server path
`/dav/alice/`, port 443, with SSL.

Menu names differ between versions. With `RADICALE_URL` set, **Settings** shows these steps
with your server address and user name filled in.

For a device that should only show your calendars and contacts, tick **Read-only** when you
create its password. The server refuses every change from it, though the app on the device
may still let you make one.

If a client is given the web address instead, `/.well-known/caldav` there redirects to `RADICALE_URL`.

## Configuration

### `web.env` (web container)

| Variable | Default | Description |
| --- | --- | --- |
| `WEB_SECRET_KEY` | *required* | Signs session cookies; 32+ characters (generated by `init.sh`). |
| `OIDC_ISSUER` | *required* | Issuer URL; `/.well-known/openid-configuration` is appended. Must be the issuer reported there, apart from a trailing slash. |
| `OIDC_CLIENT_ID` | *required* | OIDC client ID. |
| `OIDC_CLIENT_SECRET` | | Client secret (confidential clients). |
| `OIDC_SCOPES` | `openid profile email` | Requested scopes. |
| `OIDC_USERNAME_CLAIM` | `preferred_username` | Claim used as the Radicale username. See the note on `OIDC_USERNAME_CLAIM` below. |
| `OIDC_ALLOWED_GROUPS` | | Comma-separated; if set, the user must be in one of them. |
| `OIDC_GROUPS_CLAIM` | `groups` | Claim holding group names. |
| `LOWERCASE_USERNAMES` | `true` | Lowercase usernames (pair with Radicale `lc_username = True`). |
| `RADICALE_URL` | | Public DAV URL shown for device setup and used by the `/.well-known` redirect. |
| `RADICALE_INTERNAL_URL` | `http://radicale:5232` | How the web app reaches Radicale. See the note on `RADICALE_INTERNAL_URL` below. |
| `DEFAULT_TIMEZONE` | `UTC` | Until a user picks one in Settings. |
| `SITE_NAME` | `Radicale` | Header and tab title. |
| `WEB_INSECURE_COOKIES` | `false` | Allow cookies over plain HTTP. Local testing only. |

Notes on the table:

- `OIDC_USERNAME_CLAIM`: `email` requires `email_verified`. See
  [Security model](#security-model).
- `RADICALE_INTERNAL_URL`: `compose.yaml` sets it to Radicale's fixed address on the
  internal network. Any other value is only safe if no untrusted container shares a
  network with the web app. Requests to it ignore proxy settings, so it must be
  reachable directly.

### `shared.env` (both containers)

| Variable | Description |
| --- | --- |
| `RADICALE_APPPASS_SERVICE_SECRET` | 32+ characters; lets the web app act as the signed-in user; grants access to every user's data. See the note on `RADICALE_APPPASS_SERVICE_SECRET` below. |

Notes on the table:

- `RADICALE_APPPASS_SERVICE_SECRET`: anyone who has it can act as any user in Radicale
  (see [Security model](#security-model)).

### Radicale

`config/radicale/config` is mounted read-only. The plugin reads `RADICALE_APPPASS_DB` and
`RADICALE_APPPASS_SERVICE_SECRET` from the environment because Radicale rejects unknown
config options. To use the plugin in an existing Radicale install:

```ini
[auth]
type = radicale_oauth_webview.auth
lc_username = True
delay = 0

[rights]
type = radicale_oauth_webview.rights
```

`radicale_oauth_webview.rights` gives each user their own collections only, as `owner_only`
does, and keeps a read-only app password from writing. Read-only passwords need all of
these; otherwise the plugin refuses them and logs an error that names what is missing:

- Radicale 3.9 or later;
- `[rights] type = radicale_oauth_webview.rights`;
- `[group] type = none` (the default), because htgroup groups would replace the group that
  marks the login;
- `[sharing] type = none` (the default).

Other app passwords work with `owner_only` or another rights type as before. The shipped
`config/radicale/config` names this rights type, so it needs the matching Radicale image:
an older image doesn't start with it. Update the checkout and the image together.

`delay = 0` turns off Radicale's pause after a failed login, a request without
credentials or a refused one. App passwords and the service credential (made from a
random secret) are too long to guess, so the pause protects nothing here, and each
paused request holds one of `[server] max_connections` for 0.5 to 1.5 times `delay`
seconds. About `max_connections` / `delay` failing requests a second (10 with 20
connections and a delay of 2, within the Traefik example's rate limit) leave no connection
for anyone else.

The plugin pads each failed login it checks to the slowest failed login so far, between
`[auth] failed_auth_delay_min` and `failed_auth_delay_max` (0.5 and 3 seconds by
default), so how long a failure takes says little about why it failed. A failure slower
than the maximum raises the padding to the maximum, unless
`failed_auth_delay_learn_from_outliers = False`. Radicale versions newer than 3.9.2 have
these options and leave the padding to third-party backends such as this one; the plugin
reads them there. Radicale 3.9.2 and older reject them, so the plugin always uses the
defaults and they can't be changed or turned off; Radicale itself also pads failed logins
there, to the slowest one since it started, with no maximum.

Like `delay`, each padded request holds one of `[server] max_connections` while it waits.
With 20 connections, 40 failing requests a second fill them all at the 0.5 second
minimum. One check slower than the maximum, for example on a stalled disk or an
overloaded host, raises the padding to 3 seconds until Radicale restarts, and then about 7
a second are enough, well within the Traefik example's rate limit. On Radicale newer than
3.9.2, `failed_auth_delay_min = 0` and a low `failed_auth_delay_max` (or
`failed_auth_delay_learn_from_outliers = False`) keep failed logins short.

## Admin CLI

```sh
docker compose exec radicale /app/bin/radicale-apppass create alice "Laptop"
docker compose exec radicale /app/bin/radicale-apppass create alice "Guest tablet" --expires-days 30
docker compose exec radicale /app/bin/radicale-apppass create alice "Wall display" --read-only
docker compose exec radicale /app/bin/radicale-apppass list
docker compose exec radicale /app/bin/radicale-apppass revoke <id>
docker compose exec radicale /app/bin/radicale-apppass revoke-user alice
docker compose exec radicale /app/bin/radicale-apppass delete-user alice --yes
docker compose exec radicale /app/bin/radicale-apppass prune --older-than 365
```

Use it to bootstrap, or as a break-glass when the identity provider is unavailable.

Give `create` the username in lowercase. With `lc_username = True` (the reference config)
Radicale lowercases every login, so a password stored for `Alice` could never match, and
`create` refuses a name with uppercase letters. If Radicale doesn't lowercase
logins in your deployment (`lc_username = False`), pass `--keep-case` to store the name
as given.

`create --expires-days N` (N from 1 to 36500) makes a password that is refused from N days
after it was created; without it, a password never expires. In Settings the choices are
never, 30, 90 or 365 days. Expiry follows the host's clock. `list` shows when each password
expires, in UTC, and marks the ones past that as `expired`. An expired password no longer
counts toward the limit per user, and stays listed until it is revoked or pruned.

`create --read-only` makes a password that can read but not change anything, on a server
that meets the conditions under [Radicale](#radicale); `list` marks it with `ro`. Unlike
Settings, the CLI doesn't check it with Radicale. A read-only password can't create the
user's home collection either, so for a username that has never signed in or synced it finds
nothing.

Revoked and expired app passwords stay in the database (`list` shows the expired ones, and
`list --all` the revoked ones too), so you can see what stopped working and when it was
last used. `prune --older-than DAYS` (DAYS is at least 1) deletes the ones revoked or
expired more than DAYS days ago and prints how many it removed. It never touches app
passwords that still work, and the limit per user is unaffected.
Pruned rows are gone from `list --all`, so keep the age as long as you want that history.
A backup restores the rows as they were when it was taken, so pruned rows come back, and
restoring one from before a revocation makes that password work again (revoke it again
after restoring).

`delete-user USERNAME --yes` is for a user who has left. It deletes all of their rows in
the app password database (`data/apppass/apppass.db`): app password entries, revoked and
expired ones included (so their history is gone from `list --all`), display settings, hidden
calendar choices and web session key.
Their devices stop syncing and their web sessions end. Without `--yes` it deletes nothing,
shows how many rows there are and exits with status 2. Calendars and address books are not
touched; see [Removing a user](#removing-a-user).

## Audit log

The web app logs a line for each sign-in, each refused sign-in, and the changes listed
below. `docker compose logs web` shows them (they go to stderr). After the time, level and
module name, they read:

```
audit action=sign-in user="alice"
audit action=app-password-create user="alice" id="0123456789abcdef0123456789abcdef" label="Laptop" expires_days="never"
```

A real audit line has `audit action=` directly after `[time] INFO in __init__: ` at the
start of the line (`docker compose logs` puts the service name before that unless you pass
`--no-log-prefix`). Text from a request can appear later in other lines, so anchor any
search or filter to the start of the line.

| `action` | Logged when | Fields after `user` |
| --- | --- | --- |
| `sign-in` | a user signs in | none |
| `sign-in-refused` | the username or group rules refuse a sign-in | none |
| `sign-out` | a user signs out | none |
| `app-password-create` | an app password is created | `id`, `label`, `expires_days` (`never` without an expiry) |
| `app-password-revoke` | an app password is revoked | `id` |
| `collection-create` | a calendar, task list or address book is created | `id`, `kind`, `name` |
| `collection-import` | a file is imported into a new one | `id`, `name` |
| `collection-rename` | one is renamed | `id`, `name` (the new one) |
| `collection-delete` | one is deleted | `id`, `name` |
| `event-create` | an event is created in the web app | `collection`, `item` |
| `event-update` | an event is changed in the web app | `collection`, `item` |
| `event-delete` | an event is deleted in the web app | `collection`, `item` |
| `task-complete` | a task is marked done in the web app | `collection`, `item` |
| `task-reopen` | a task is reopened in the web app | `collection`, `item` |

A line is written only after the action has succeeded. If Radicale doesn't answer in time,
the change may still have been made; the log then has a `calendar server error` line
instead of an audit line.

On a `sign-in-refused` line, `user` is the value of the username claim as the identity
provider sent it, not an account here; it is empty if the claim is missing or isn't text.
Other failed sign-ins get no audit line.

Every value after `action` is in quotes. Inside them, `"`, `\` and anything that isn't
printable ASCII is written as an escape such as `\x0a`, and a value longer than 128
characters is cut there and ends in `...`.

Only what the table lists is logged. `radicale-apppass` commands, changes that devices
make over CalDAV/CardDAV, color changes and display preferences leave no audit line.
The lines carry no client address. The access log line of the same request, also in
`docker compose logs web`, starts with it, and that address is only right behind exactly
one reverse proxy.

## Removing a user

1. Remove or disable the user at the identity provider, or take them out of the groups in
   `OIDC_ALLOWED_GROUPS`. This only stops new sign-ins to the web app.
2. Then run `docker compose exec radicale /app/bin/radicale-apppass revoke-user alice`, with
   the username as the web app shows it (lowercase by default). It signs out their web
   sessions and revokes all of their app passwords, so their devices stop syncing at once.
   Without it, their devices keep syncing, and a web session that is already open lasts up
   to 12 hours. Run it after step 1, or the user can sign in again and create new ones.
3. `revoke-user` leaves their display settings, hidden calendar choices, a web session key
   and the revoked app password entries (device names, dates and password digests) in
   `data/apppass/apppass.db`. To delete those rows, run
   `docker compose exec radicale /app/bin/radicale-apppass delete-user alice --yes`. It
   also ends their web sessions and device logins, so if you don't need the record of
   their devices, you can run it in place of step 2 (likewise after step 1).
4. Their calendars and address books stay in `data/collections/collection-root/alice/`;
   no command removes them. Delete that directory to remove them (the files belong to uid
   1000, so this may need `sudo`). Don't give the name to someone else; see
   [Security model](#security-model).

## Backups

Back up `data/` (calendars, contacts and the app password database) and the env files.
The two parts of `data/` need different care.

**App password database (`data/apppass/apppass.db`).** It is a SQLite database in WAL mode,
so recent writes can sit in `apppass.db-wal` next to it. Copying `apppass.db` alone while
the containers run can miss them or give you an inconsistent file. Use one of:

- SQLite's own backup, which gives a consistent copy while the containers run. Run it on
  the host, as root or uid 1000 (the owner of the files), with the `sqlite3` command-line
  tool installed there:

  ```sh
  sqlite3 data/apppass/apppass.db ".backup '/backups/apppass.db'"
  ```

  The user running it needs write access to the destination and to `data/apppass/`,
  because SQLite writes its `-shm` file there.
- The same backup without the `sqlite3` tool, using the Python in the Radicale image. The
  root filesystem is read-only, so write the copy to the mounted volume, copy it out, and
  delete it:

  ```sh
  docker compose exec radicale python3 -c "import sqlite3; s = sqlite3.connect('/var/lib/radicale/apppass/apppass.db'); d = sqlite3.connect('/var/lib/radicale/apppass/backup.db'); s.backup(d); d.close()"
  mv data/apppass/backup.db /backups/apppass.db
  ```

  (`data/apppass` is mounted at `/var/lib/radicale/apppass`, the default
  `RADICALE_APPPASS_DB` location.)
- Stop both containers (`docker compose stop`), then copy `apppass.db` together with any
  `apppass.db-wal` and `apppass.db-shm` files beside it.

**Calendars and contacts (`data/collections`).** These are plain files that Radicale writes
as clients sync. A file copy doesn't coordinate with Radicale's writes, so a copy made while it runs is a
point-in-time snapshot that can catch a change half-written. For a copy you can rely on, run
`docker compose stop radicale` first and start it again afterwards, or take a filesystem or
volume snapshot if your storage offers one.

**Restoring.** To put the database back, stop both containers, put the restored
`apppass.db` in place, and delete any `apppass.db-wal` and `apppass.db-shm` left beside it:
a leftover `-wal` from the newer database can corrupt the older file or replay later
writes. For a backup made by copying while stopped, restore the `.db`, `-wal` and `-shm`
files together instead. A restored database from an older version is migrated at the next
start. An older image still works with a database that a newer one has migrated, because
migrations only add to it. A Radicale image from before app passwords could expire refuses
every password that has an expiry, even one still in date, and one from before read-only
passwords refuses every read-only one, so those devices can't sync until it is updated
again. Run such an image with the `config/radicale/config` of its own release.
A backup holds the app passwords as they were when it was taken. If one was
revoked after that, restoring makes it work again, so after a restore revoke it again with
`radicale-apppass revoke <id>`, or `revoke-user alice` for a user who has left. A restore
also brings back rows that `delete-user` removed, so run `delete-user alice --yes` again for
a user you deleted. See [Admin CLI](#admin-cli) for the commands and for what pruning does
to a restore. If you restore because a secret was exposed, rotate it as described under
[Security model](#security-model). Keep backups as protected as `data/`: they contain
the password digests and the web session key.

## Container images

Two images are built from this repo and published on Docker Hub for `linux/amd64` and,
after 0.1.3, `linux/arm64`:

| Image | Dockerfile | Contents |
| --- | --- | --- |
| [`hometinker12/radicale-oauth-webview-radicale`](https://hub.docker.com/r/hometinker12/radicale-oauth-webview-radicale) | `docker/radicale.Dockerfile` | Official Radicale image + plugin |
| [`hometinker12/radicale-oauth-webview-web`](https://hub.docker.com/r/hometinker12/radicale-oauth-webview-web) | `docker/web.Dockerfile` | Web app (gunicorn, non-root, uid 1000) |

Each release is tagged with its version (for example `0.2.1`) and `latest`. `compose.yaml`
uses these images by default (`IMAGE_PREFIX` and `IMAGE_TAG`, or `RADICALE_IMAGE` and
`WEB_IMAGE` to name each image in full; see `.env.example`). The
images run with `compose.yaml`, `config/radicale/config` and `scripts/init.sh` from your
checkout, so keep the checkout on the release tag that matches the images (`v0.2.1` for
`0.2.1`). To stay on one release, set `IMAGE_TAG` to its version in `.env`. To update,
check out the new tag, set `IMAGE_TAG` to it, and run
`docker compose pull && docker compose up -d`. Only the latest release gets security
fixes (see [SECURITY.md](SECURITY.md)), so watch the repository's releases. A version tag
on Docker Hub can be pushed again, so it is not a content pin; each image's
`org.opencontainers.image.revision` label (`docker image inspect`) names the commit it
was built from.

To pin the images by digest, whose content, unlike a tag's, a later push can't change,
set both `RADICALE_IMAGE` and `WEB_IMAGE` in `.env` to `<image>:<version>@sha256:<digest>`,
for the same release, and set `IMAGE_TAG` to that version too, so that an override you
leave out doesn't fall back to `latest`. Each override replaces `IMAGE_PREFIX` and
`IMAGE_TAG` for its image. Find a release's digest with
`docker buildx imagetools inspect <image>:<version> --format '{{.Manifest.Digest}}'`,
which asks Docker Hub, or, for an image you have pulled from it, with
`docker image inspect --format '{{index .RepoDigests 0}}' <image>:<version>` (it prints
`<repo>@sha256:...` without the tag, so copy the `sha256:` part; it fails for an image
you built locally). Docker pulls by digest and ignores the tag, so copy the digest of the
tag you mean. For a release after 0.1.3 it is the digest of the multi-platform index, so
it pins both `linux/amd64` and `linux/arm64`. The digest pins what Docker Hub served when
you looked it up; it doesn't prove who built it (see the check below). Run
`docker compose pull` before the first `docker compose up -d`, so that a digest that
can't be pulled (a typo, or a host the release has no image for) fails there, and then
check that each image is the release you checked out:
`docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.version"}}' <image>@sha256:<digest>`
must print that version. To update, check out the new tag, replace the version and both
digests, and run `docker compose pull && docker compose up -d`. A pinned digest gets no
security fixes until you change it.

Releases after 0.1.3 are signed on GitHub when they are built. To check that an image was
built by this repository's release workflow on `main`, without trusting Docker Hub, use the
[GitHub CLI](https://cli.github.com/), signed in with `gh auth login`. `<image>` is
`hometinker12/radicale-oauth-webview-radicale` or `hometinker12/radicale-oauth-webview-web`:

```sh
gh attestation verify oci://docker.io/<image>@sha256:<digest> \
  --repo hometinker12/radicale-oauth-webview \
  --signer-workflow hometinker12/radicale-oauth-webview/.github/workflows/release.yml \
  --source-ref refs/heads/main
```

Use the digest you pin; it must be the one `imagetools inspect` prints for the tag. The
check fails for 0.1.3 and earlier, and for images you built yourself. It shows where the
image was built, not that it has no vulnerabilities. The commit it names is the latest on
`main` when the release ran, which can be newer than the one the image was built from, so
don't add `--source-digest`; the release's tag names the commit that was built.

Observed with Docker Compose v5.7.0: `docker compose build` and `--build` fail with
"build tag cannot contain a digest" while an override has a digest, and plain
`docker compose up` reports the same error when the digest can't be pulled. To build one
image and pin the other, set `IMAGE_PREFIX=radicale-oauth-webview` too, run
`docker compose build <built service>`, then `docker compose up -d` without `--build`.
To update, run `docker compose pull <pinned service>`, `docker compose build <built service>`
and `docker compose up -d`; a plain `docker compose pull` fails on the locally built
image. Don't use `docker compose pull --ignore-buildable`: both services have a build
section, so it skips both images.

To run images built from your checkout instead, set `IMAGE_PREFIX=radicale-oauth-webview`
in `.env` and run `docker compose up -d --build`. With the default prefix, a local build
is tagged with the Docker Hub name, and the next `docker compose pull` replaces it with
the published image. If an `.env` copied from an older `.env.example` already sets that
prefix, `docker compose up -d` without `--build` keeps running your last local build. On
hosts that are neither `linux/amd64` nor `linux/arm64`, and on `linux/arm64` with a release
up to 0.1.3, the pull fails and Compose builds from the checkout under the Docker Hub name;
set the prefix there too.

CI builds both images for `linux/amd64` and scans them with Trivy, on pushes to `main` and
`dev`, on pull requests, and once a week for the default branch. The scan fails on HIGH and
CRITICAL vulnerabilities that have a fix, except any listed in
[`.trivyignore.yaml`](.trivyignore.yaml), each with a reason and the date it expires (none
now). It scans a fresh build of the repository, not the images already on Docker Hub.

Where Alpine has fixed a vulnerability that the pinned base image still holds, the
Dockerfile upgrades the affected packages with `apk upgrade`; for now these are busybox and
the SQLite library, in both images. No versions are pinned there, so a build gets what
Alpine's repository holds that day, needs to reach that repository, and two builds of one
commit can differ. Docker reuses a cached upgrade layer; build with `--no-cache` to run it
again. Releases are built without a cache.

After 0.1.3 neither image has pip. pip carries a copy of setuptools' `pkg_resources` that
the scan reports (CVE-2025-47273) and running the images doesn't need pip, so the
Dockerfiles remove it, with the wheel that `python -m ensurepip` and `python -m venv`
install it from. To add a Python package in an image of your own built `FROM` one of
these, take pip from a Python image for that one `RUN`:

```dockerfile
FROM python:3.15-alpine AS pip
FROM hometinker12/radicale-oauth-webview-radicale:<version>
USER root
RUN --mount=type=bind,from=pip,source=/usr/local/lib/python3.15/site-packages,target=/pip \
    PYTHONPATH=/pip /app/bin/python -m pip install --no-cache-dir <package>
USER radicale
```

For the web image, start from `hometinker12/radicale-oauth-webview-web:<version>`, use
`/venv/bin/python` and end with `USER web`.

Both accept `VERSION`, `REVISION` and `CREATED` build args for OCI labels. The Radicale
Dockerfile uses `RUN --mount`, so it needs BuildKit, the default builder of `docker build`
since Docker 23.0, of Compose v2 and of buildx. Each Dockerfile
pins its base image by tag and digest (`FROM image:tag@sha256:...`); to build on another
Radicale or Python release, edit the `FROM` line (both of them in `docker/web.Dockerfile`).
Base-image patches arrive through Dependabot's weekly pull requests, so merge them to get them into the images.
Both images install their build backend (setuptools) from the hashed pins in
`docker/requirements-build.txt`, and the web image also installs its Python dependencies
from those in `docker/requirements-web.txt`.
Dependabot proposes per-package bumps to them, but it does not re-resolve the whole set.
Once its tests pass, CI builds both images for each pull request, so a bump that conflicts
with another pin, or needs a dependency the set lacks, fails there. A pin the new
version no longer needs installs without complaint. After merging one, regenerate both
files from the repository root and build both images to check that the set still installs:

```sh
docker run --rm -v "$PWD:/w" -w /w python:3.15-alpine sh -c '
  pip install pip-tools &&
  pip-compile --extra web --generate-hashes --strip-extras --no-emit-index-url \
    --output-file docker/requirements-web.txt pyproject.toml &&
  pip-compile --build-deps-for wheel --allow-unsafe --generate-hashes --strip-extras \
    --no-emit-index-url --output-file docker/requirements-build.txt pyproject.toml'
docker build -f docker/web.Dockerfile -t radicale-oauth-webview-web .
docker build -f docker/radicale.Dockerfile -t radicale-oauth-webview-radicale .
```

To use the result with Compose, set `IMAGE_PREFIX=radicale-oauth-webview` in `.env` as
described above.

## Development

```sh
python -m venv .venv
. .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -e ".[test,lint]"
ruff check .
mypy
pytest
```

The tests run the plugin and the web app against a real Radicale over HTTP (OIDC is mocked):
collection management, cross-user isolation, recurrence and timezone handling, CSRF,
escaping, credential forgery and revocation.

## Roadmap

- Week and day views
- Sharing calendars between users

## License

Copyright © 2026 hometinker12

This program is free software: you can redistribute it and/or modify it under the terms
of the GNU General Public License as published by the Free Software Foundation, either
version 3 of the License, or (at your option) any later version.

This program is distributed in the hope that it will be useful, but WITHOUT ANY WARRANTY;
without even the implied warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.
See the GNU General Public License in [LICENSE.md](LICENSE.md) for more details.

[Radicale](https://github.com/Kozea/Radicale), which the auth plugin imports and the Radicale
container image is built on, is licensed under the same terms: its source files say GPL
version 3 or later.
