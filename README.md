# Bookarr

Seerr and Sonarr, but for audiobooks and ebooks.

Bookarr gives your household a request page for books (search, series, authors, "Request"), then does the
work: it searches **MyAnonamouse**, picks the best release, downloads it with **qBittorrent**, and files it into
**Audiobookshelf** with clean folder names, metadata and chapters. Seeding carries on untouched because
imports are hard links. Prefer Usenet? Add your Newznab indexers or Prowlarr, and SABnzbd or NZBGet.

<p align="center"><img src="app/static/icon-192.png" width="96" alt="Bookarr"></p>

## Features

1. **Discover and request**: search the Audible catalogue (pick your store: US, UK, AU, CA and more), browse
   series and authors, see what you already own in Audiobookshelf, request audiobooks, ebooks or both.
2. **Automatic downloads**: scores MyAnonamouse releases on title, author, series number, length, format,
   language and seeders. Clear matches are grabbed automatically; unclear ones wait in **Wanted** for you to
   pick. Not found yet? It searches again on a schedule.
3. **Monitoring**: follow a series or an author and new books are requested when they come out.
4. **Clean imports**: `Author/Series/01 - Title/Title.m4b`, configurable with naming templates. Matches the
   Audiobookshelf item to the exact book you requested, and can borrow Audible chapter markers.
5. **Users**: local accounts and optional **Sign in with Plex** (anyone with access to your Plex server, like
   Seerr). Per user permissions (request, auto approve audiobooks or ebooks, manage, monitor) and request limits.
6. **MyAnonamouse friendly**: respects your unsatisfied torrent limit, keeps your seedbox IP registered, and can
   optionally buy VIP or upload credit from the bonus store, or spend freeleech wedges. All of that is off by
   default except VIP on demand, limited to once a day, and never retried.
7. **Activity, history and blocklist**, Sonarr style.
8. **Installable app** (PWA) for phones and tablets.
9. Tiny: Python standard library only, SQLite, one container.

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
| General | Application URL (needed for Plex sign-in behind a proxy), Audible store and fallbacks, default permissions for new users |
| Services | Audiobookshelf and Plex |
| Indexers | Your indexers (cards with Test) and options: minimum age, retention, maximum size |
| Download Clients | Your download clients (cards with Test) |
| Media Management | Library folders, hard link or copy, remote path mappings, folder and file naming templates |
| Rules | Preferred protocol, auto grab and review scores, clear match grabbing, retry interval, preferred formats, language, unsatisfied headroom, chapter borrowing |
| VIP | Bonus point automation for MyAnonamouse (VIP on demand, keep topped up, upload credit to protect ratio, wedges, points floor) |
| Logs, About | Recent log, version, library index rebuild, API key |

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
