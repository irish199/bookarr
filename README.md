# Bookarr

Seerr and Sonarr, but for audiobooks and ebooks.

Bookarr gives your household a request page for books (search, series, authors, "Request"), then does the
work: it searches **MyAnonamouse**, picks the best release, downloads it with **qBittorrent**, and files it into
**Audiobookshelf** with clean folder names, metadata and chapters. Seeding carries on untouched because
imports are hard links. Prefer Usenet? Add your Newznab indexers or Prowlarr, and SABnzbd or NZBGet.

<p align="center"><img src="app/static/icon-192.png" width="96" alt="Bookarr"></p>

## Screenshots

| | |
| --- | --- |
| ![Discover](docs/screenshots/discover-desktop.jpg) | ![Requests](docs/screenshots/requests-desktop.jpg) |
| ![Book page](docs/screenshots/book-desktop.jpg) | ![Calendar](docs/screenshots/calendar-desktop.jpg) |
| ![Indexers](docs/screenshots/settings-indexers-desktop.jpg) | ![Download clients](docs/screenshots/settings-clients-desktop.jpg) |

<p align="center"><img src="docs/screenshots/discover-phone.jpg" width="260" alt="Discover on a phone">&nbsp;&nbsp;<img src="docs/screenshots/book-phone.jpg" width="260" alt="Book page on a phone"></p>

## Features

1. **Discover and request**: search the Audible catalogue (pick your store: US, UK, AU, CA and more), browse series and
   authors, see what you already own in Audiobookshelf, request audiobooks, ebooks or both.
2. **Any indexer, any download client**, Sonarr style: MyAnonamouse, Prowlarr, Newznab and Torznab indexers;
   qBittorrent, Transmission, Deluge, SABnzbd and NZBGet. Prowlarr can keep your indexers in sync automatically.
3. **Automatic downloads**: releases are scored on title, author, series number, length, format, language and
   seeders, filtered by your quality profile, and grabbed when the match is clear. RSS sync spots new releases
   for books you're waiting on. Failed downloads are blocklisted and searched again.
4. **Interactive search** and **manual import** when you want to choose yourself.
5. **Monitoring and lists**: follow a series or author, or connect a Goodreads shelf, Hardcover "Want to Read" or any
   RSS list, and new books are requested for you. A **calendar** (with an iCal feed for your phone) shows what's coming.
6. **Clean imports**: `Author/Series/01 - Title/Title.m4b` with naming templates, hard links so torrents keep seeding,
   exact Audiobookshelf matching and Audible chapter markers. Re-downloads keep the old copy in a recycle bin.
7. **Users**: local accounts, Sign in with Plex and single sign-on (OpenID Connect: Authentik, Authelia, Keycloak...).
   Per user permissions and request limits. People can **report a problem** with a book and you can re-download it.
8. **Notifications**: Discord, ntfy, Pushover, Telegram, Gotify, email and webhooks, for you and for requesters.
   Ebooks can go straight to a reader's **Kindle**, or into a Calibre-Web or Kavita folder.
9. **Looks after itself**: a health page, scheduled backups with one-click restore, and an update notice.
10. **MyAnonamouse friendly**: respects your unsatisfied limit, keeps your seedbox IP registered, and can optionally buy
    VIP or upload credit and spend wedges (off by default except VIP on demand, once a day at most, never retried).
11. **Installable app** (PWA) for phones and tablets. Tiny: Python standard library only, SQLite, one container.

## Requirements

1. [Audiobookshelf](https://www.audiobookshelf.org) with an audiobook library (and optionally an ebook library).
2. At least one **download client**: qBittorrent, Transmission or Deluge for torrents; SABnzbd or NZBGet for Usenet.
3. At least one **indexer**: a [MyAnonamouse](https://www.myanonamouse.net) account, Prowlarr, any Newznab
   (Usenet) indexer, or any Torznab tracker through Prowlarr or Jackett.
4. Plex is optional.

## Indexers and download clients

Like Sonarr, Bookarr keeps a list of each, under **Settings, Indexers** and **Settings, Download Clients**.
Press **+**, pick a type, fill it in and press **Test**.

| Indexer type | Protocol | Notes |
| --- | --- | --- |
| MyAnonamouse | Torrent | Adds MAM's unsatisfied limit guard, VIP, wedge and IP keepalive options |
| Prowlarr | Both | Searches every indexer in your Prowlarr at once |
| Newznab | Usenet | Any Usenet indexer; presets for NZBgeek, DrunkenSlug, NZBFinder and more |
| Torznab | Torrent | Any tracker through Prowlarr or Jackett |

| Download client | Protocol |
| --- | --- |
| qBittorrent, Transmission, Deluge | Torrent |
| SABnzbd, NZBGet | Usenet |

**Settings, Rules, Preferred protocol** decides between a torrent and an NZB when both are good matches.
If a download fails, Bookarr blocklists that release and searches again.

### Prowlarr

Either add Prowlarr as an indexer (one entry searches all your Prowlarr indexers), or let Prowlarr manage
Bookarr's indexers: in Prowlarr go to **Settings, Apps, +, Readarr**, set the Readarr server to Bookarr's address
and the API key to Bookarr's (Settings, System, Show). Prowlarr then adds, updates and removes them for you.

## Notifications

**Settings, Connect**: add Discord, ntfy, Pushover, Telegram, Gotify, email or a webhook, and pick the events
(request needs approval, grabbed, available, failed, needs a pick, problem reported, health issue, update).
Turn on **Also tell the requester** and people can add their own email, Pushover key, ntfy topic, Telegram chat
or Discord id under their avatar, **Notifications**, to hear about their own requests. They can also add their
Kindle address there for **Send to Kindle** (needs an email connection; Kindle accepts EPUB and PDF).

## Lists and the calendar

**Settings, Lists** connects reading lists: a Goodreads shelf (public profile), your Hardcover "Want to Read",
or any RSS feed of books. New books are matched to Audible and requested automatically, once each.
The **Calendar** shows releases from the series and authors you monitor and your upcoming requests; press
**Subscribe** for a private iCal link for your phone or computer.

## Single sign-on

**Settings, Services, Single sign-on**: works with Authentik, Authelia, Keycloak, Pocket ID and other OpenID
Connect providers. Set the Application URL (Settings, General), create an OAuth2/OpenID app in your provider
with the redirect URI that **Test** shows (`https://bookarr.example.com/api/auth/oidc/callback`), then fill in the
issuer, client id and secret. Optionally limit sign in to one group and make another group admins.

## Backups, health and updates

**Settings, System** shows health checks (indexers failing, clients unreachable, folders not writable, low disk
space, MAM session problems), scheduled backups of settings and the database (download, or restore from a
file), and whether a new version is out. Admins see a banner when something needs attention.

## Install

### Docker Compose

```yaml
services:
  bookarr:
    image: ghcr.io/irish199/bookarr:latest
    container_name: bookarr
    environment:
      - PUID=1000
      - PGID=1000
      - UMASK=002
      - TZ=Etc/UTC
    volumes:
      - ./bookarr:/config
      - /path/to/data:/data
    ports:
      - 8767:8767
    restart: unless-stopped
```

A fuller example with qBittorrent and Audiobookshelf is in [docker-compose.yml](docker-compose.yml).

### Unraid

Bookarr is in **Community Applications**: open the **Apps** tab, search for **bookarr** and click Install.
Set **Data** to the share that holds both your downloads and your book folders (see
[Folders and hard links](#folders-and-hard-links)), then open the web UI to run the setup wizard.

The template lives in [irish199/unraid-templates](https://github.com/irish199/unraid-templates).

### Environment variables

| Variable | Default | Meaning |
| --- | --- | --- |
| `PUID` / `PGID` | 1000 | User and group that own imported books and the config folder |
| `UMASK` | 002 | File permission mask for new files (Unraid users often use 000) |
| `TZ` | UTC | Time zone for logs |
| `PORT` | 8767 | Port inside the container |

## First run

Open `http://your-server:8767`. A setup wizard walks you through:

1. **Admin account**.
2. **Audiobookshelf**: URL and API key (Audiobookshelf: Settings, API Keys). Press Test, then pick your
   audiobook library and, if you want ebooks, your ebook library.
3. **Download client**: add at least one (qBittorrent, Transmission, Deluge, SABnzbd or NZBGet).
4. **Indexer**: add MyAnonamouse, Prowlarr, a Newznab indexer or a Torznab feed. For MyAnonamouse you need a
   session cookie: on MAM go to Preferences, Security, create a session locked to your ASN (or IP) and tick
   **Allow session to set dynamic seedbox**, then paste the `mam_id` value.
5. **Folders**: your audiobook and ebook folders as Bookarr sees them, and your Audible store.
6. **Plex** (optional): turn on Sign in with Plex and give your Plex server URL.

Everything can be changed later under **Settings**.

## Folders and hard links

Bookarr asks qBittorrent to download into a category folder, then hard links the finished files into your
library. A hard link is a second name for the same file: no extra space, and qBittorrent keeps seeding.

Hard links only work inside one filesystem, and Docker only sees them when both folders come from **one
mount**. So mount a single parent folder into Bookarr and qBittorrent at the **same path**, e.g.

```
/data
├── downloads/torrents/audiobooks   <- qBittorrent category "audiobooks"
├── downloads/torrents/ebooks       <- qBittorrent category "ebooks"
├── audiobooks                      <- Audiobookshelf audiobook library
└── ebooks                          <- Audiobookshelf ebook library
```

If a download client sees downloads under a different path (say `/downloads`), add a **remote path mapping**
under Settings, Media Management (`/downloads` → `/data/downloads`), optionally limited to that client's host. If hard links aren't possible, set
**Import using** to copy.

## Settings reference

| Tab | What's there |
| --- | --- |
| General | Application URL, Audible store and fallbacks, default permissions for new users |
| Services | Audiobookshelf, Plex sign in, single sign-on |
| Indexers | Your indexers (cards with Test) and options: minimum age, retention, maximum size, RSS sync interval |
| Download Clients | Your download clients (cards with Test) |
| Lists | Goodreads, Hardcover and RSS reading lists |
| Connect | Notifications |
| Media Management | Library folders, hard link or copy, remote path mappings, naming templates, recycle bin, extra ebook folder |
| Rules | Preferred protocol, scores, retry interval, formats, language, unsatisfied headroom, chapters, quality profile |
| VIP | Bonus point automation for MyAnonamouse |
| System, Logs | Health, backups and restore, updates, API key, library index; recent log |

Naming tokens: `{author}` `{series}` `{seq}` `{title}` `{year}` `{narrator}`, plus `{part}` for multi file books.

Settings live in `/config/config.json` (readable by the container user only). Secrets are never sent back to
the browser.

## Using MyAnonamouse responsibly

Bookarr is a tool for members to manage their own downloads. You are responsible for following the
[MyAnonamouse rules](https://www.myanonamouse.net/rules.php), including seeding what you download and keeping
within your unsatisfied limit. Bookarr:

1. only uses MAM's documented JSON endpoints and your own session,
2. checks your unsatisfied count before every download,
3. never automates gifting or sending wedges,
4. buys from the bonus store only when you enable it, at most once a day per kind of purchase.

Bookarr is not affiliated with MyAnonamouse, Audible, Audiobookshelf, qBittorrent or Plex.

## Exposing it to the internet

Put it behind HTTPS (reverse proxy or Cloudflare Tunnel) and set the **Application URL**. Sessions are
HttpOnly cookies (Secure behind HTTPS), sign in is rate limited, and the API key is refused for requests that
come through a proxy, so it only works on your LAN.

## API

Everything the UI does goes through a JSON API under `/api/`. For scripts on your LAN send the API key (from
`config.json`) as `X-Api-Key`. `GET /health` returns status and version without signing in, for uptime monitors.

## Development

```sh
cd app
CONFIG_DIR=./dev-config DATA_DIR=/path/to/data python3 server.py
```

No dependencies beyond Python 3.11 or newer. The UI is a single file (`app/index.html`).

## Licence

[MIT](LICENSE)
