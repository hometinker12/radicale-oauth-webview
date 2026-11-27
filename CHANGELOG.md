# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added
- Radicale auth plugin accepting per-device app passwords and a signed per-user
  credential for the web app.
- Web app with OIDC sign-in (authorization code + PKCE), month and agenda views,
  event details, task lists, and settings for collections, app passwords and display
  preferences.
- Admin CLI (`radicale-apppass`) to create, list and revoke app passwords.
- Docker images for Radicale (with the plugin) and the web app, plus a hardened
  Compose file.
- License: GNU General Public License v3 or later, the same as Radicale (`LICENSE.md`).
