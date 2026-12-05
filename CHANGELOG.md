# Changelog

## 1.1.2 (2026-12-06)

1. The placeholder for books without cover art now shows the book's title and author, so you can tell
   what it is at a glance.

## 1.1.1 (2026-12-06)

1. Books without cover art yet (often upcoming releases) show a "No cover yet" placeholder instead of a
   broken image, and so does any cover that fails to load.

## 1.1.0 (2026-12-06)

Indexers and download clients, Sonarr style:

1. **Indexers** page: add as many as you like, each with a priority and a Test button. Types: MyAnonamouse,
   Prowlarr (searches all your Prowlarr indexers at once), Newznab (any Usenet indexer, with presets) and
   Torznab (any torrent tracker through Prowlarr or Jackett). Options for minimum age, retention and maximum size.
2. **Download Clients** page: qBittorrent, Transmission, Deluge, SABnzbd and NZBGet, each with a priority,
   categories and a Test button.
3. Usenet support end to end: search, pick, send to SABnzbd or NZBGet, import, clean up.
4. Preferred protocol (torrent, Usenet or best score), and Sonarr's failed download handling: a failed
   download is blocklisted and Bookarr searches again.
5. Remote path mappings can be limited to one host.
6. Settings from 1.0 move over automatically (your MyAnonamouse session becomes an indexer, qBittorrent a client).

Security (OWASP review of the new code):

1. Download links from Torznab and Prowlarr are only fetched from the indexer's own host (SSRF).
2. Replies from indexers and download clients are size limited.
3. Imports refuse paths inside Bookarr's config or library folders, whatever a download client reports.
4. Indexer API keys are masked in settings and never reach the browser; release names are always escaped.

## 1.0.1 (2026-12-06)

Security fixes from an OWASP Top 10 review (thanks to testing on a live install):

1. First run setup can only be changed by the admin it creates; test buttons no longer reachable by strangers (SSRF).
2. Plex sign in is tied to the browser that started it.
3. Fixed stored XSS in user names and monitors; monitor input is validated.
4. Requests look the book up again instead of trusting details sent by the browser.
5. CSRF: POSTs must be JSON from the same origin.
6. Per account sign in lockout; equal timing for unknown usernames; failed sign ins are logged.
7. Content-Security-Policy, HSTS (behind HTTPS) and Permissions-Policy headers; version hidden.
8. Session tokens stored hashed; database files owner only; request size and timeouts enforced.
9. Imports can't write outside the library folder; changing your own password needs the current one.
10. Base image pinned, Dependabot enabled, security probe runs in CI.

Bookarr fixes: author initials and roles are normalised, series numbers use Audible's real sequence,
unnumbered editions are listed once, and the unsatisfied limit guard fails closed.

## 1.0.0 (2026-12-05)

First public release.

1. Seerr style request pages for audiobooks and ebooks, using the Audible catalogue (choice of store).
2. Sonarr style automation: search MyAnonamouse, score releases, grab with qBittorrent, import into Audiobookshelf with hard links.
3. Series and author monitoring, Wanted list, manual release picking, blocklist, history.
4. Users: local accounts plus optional Sign in with Plex, per user permissions and request limits.
5. Optional MyAnonamouse VIP, upload credit and freeleech wedge automation (off unless enabled, once a day at most).
6. First run setup wizard and a Settings page for every service, folder, naming template and rule.
7. Installable as an app (PWA).
