# PodcastPal

A personal web app that turns Dropbox audio files into podcast RSS feeds, subscribable in any podcast app (Apple Podcasts, Overcast, Pocket Casts, etc.).

---

## What it does

1. Upload audio files to Dropbox and copy their share links.
2. Create a **Feed** in PodcastPal (name, description, optional cover image, retention window).
3. Add **Episodes** to the feed — Dropbox audio URL, title, release date, and an optional **recurring** flag.
4. PodcastPal generates a valid RSS 2.0 / iTunes podcast feed at `/feed/<slug>/rss`.
5. Paste that URL into any podcast app to subscribe.

---

## Stack

| Layer | Technology | Why |
| --- | --- | --- |
| Web framework | Flask | Lightweight; fits a single-user personal app |
| Database | Supabase (PostgreSQL) | Free tier managed Postgres with PgBouncer connection pooling |
| Auth | Google OAuth 2.0 | No password management needed for a personal app |
| Audio storage | Dropbox | Free storage; direct-download links work as RSS enclosures |
| Hosting | Railway | Simple deploy from GitHub on the free tier |

---

## Key design decisions

### NullPool for SQLAlchemy

`app.py` uses `NullPool` instead of a connection pool. Supabase port `6543` is PgBouncer in **transaction mode**, which already manages pooling server-side. Adding a client-side pool on top would waste connections. NullPool opens and closes one connection per request, which is the correct pattern for a PgBouncer transaction-mode setup.

### Two-layer RSS cache

RSS generation is slow because it fetches the file size of every Dropbox audio file over HTTP (required for podcast `<enclosure>` tags). To avoid hitting Dropbox on every subscriber poll, there are two caches:

1. **`RSSCacheManager`** (`cache_manager.py`) — in-memory dict with a 24-hour safety TTL and hourly scheduled refreshes. Checked first; if it hits, no generation happens at all.
2. **`_feed_cache`** (`feed_generator.py`) — secondary in-memory dict inside the generator, also refreshed hourly.

`_invalidate_feed_caches(feed_id)` in `routes.py` clears both whenever a feed or episode is created, edited, or deleted. Both caches use `threading.RLock` because the maintenance background thread runs concurrently with request handlers.

### Recurring episodes

Episodes marked `is_recurring = True` are evergreen — designed to reappear every year (annual sermons, seasonal content, etc.). The stored `release_date` is a stable month/day/time anchor; it does not need to be edited each year. On every hourly RSS refresh, the annual scheduler advances an episode to this year's occurrence once its release time arrives. Until then, the previous year's occurrence remains in the feed so podcast clients are not given a future publication date. The year-specific GUID also changes, causing podcast clients to recognize the new annual occurrence as a new item. Recurring episodes **bypass the retention-period filter** and are always included in the feed regardless of their original date.

Generated feeds include `lastBuildDate`, a 60-minute RSS `ttl`, and HTTP cache revalidation headers. These freshness signals let existing podcast subscriptions discover annual occurrences without requiring listeners to unfollow and refollow the feed.

### Retention period

Each feed has a `retention_period` in days (default 90). Non-recurring episodes older than that window are excluded from the RSS feed. The cutoff is enforced in the SQL query (`query_optimizer.py`) so the database does the filtering, not Python. Each feed can have a different retention period — daily content (Daily Drucker, Daily Tozer) uses 30 days; Bible Biographies uses 365 days.

### Dropbox URL conversion

Dropbox share links (ending in `?dl=0`) don't serve audio directly — podcast apps need a direct-download URL. `utils.py` rewrites them to `dl.dropboxusercontent.com` URLs that stream without redirecting. Conversion happens at episode save time (stored in the DB) and again at RSS generation time as a safety net for any links that slipped through.

### Startup migrations

`app.py` runs idempotent `DO $$ ... END $$` blocks on every startup to add missing columns and drop redundant indexes. No separate migration tool (Alembic, etc.) is needed — Railway deploys just work. Adding new columns in the future means adding another `DO` block here.

### Google OAuth only

No username/password auth. The app is built for one user, so Google OAuth via `google_auth.py` is the simplest secure option.

---

## File structure

```text
app.py                  Flask app factory, DB init, startup migrations
main.py                 Entry point — clears conflicting PG env vars, starts Flask
models.py               SQLAlchemy models: User, Feed, Episode
routes.py               All HTTP route handlers
feed_generator.py       RSS XML generation; recurring episode year-shifting; Dropbox file-size fetching
query_optimizer.py      SQL for RSS queries (respects per-feed retention); LRU-cached count helpers
cache_manager.py        Thread-safe in-memory caches: CacheManager and RSSCacheManager
connection_manager.py   DB session context manager with 30s statement timeout and idle-transaction guard
session_manager.py      Background thread — disposes idle DB connections every 30 min
google_auth.py          Google OAuth blueprint (login, callback, logout)
utils.py                Dropbox URL rewriting helper
start_server.sh         Railway start script — unsets conflicting PG env vars, runs main.py
templates/              Jinja2 HTML templates
static/                 JS and CSS assets
```

---

## Environment variables

Set these in Railway → Variables:

| Variable | Purpose |
| --- | --- |
| `SUPABASE_DB_PASSWORD` | Used by `app.py` to build the DB connection string |
| `DATABASE_URL` | Fallback if `SUPABASE_DB_PASSWORD` is not set |
| `FLASK_SECRET_KEY` | Flask session signing key |
| `GOOGLE_OAUTH_PROD_CLIENT_ID` | Google OAuth client ID |
| `GOOGLE_OAUTH_PROD_CLIENT_SECRET` | Google OAuth client secret |
| `SESSION_SECRET` | Additional session secret |

`SUPABASE_DB_HOST`, `SUPABASE_DB_PORT`, `SUPABASE_DB_USER`, and `SUPABASE_DB_NAME` default to the current Supabase project values in `app.py` and can be overridden if the project is migrated.

---

## Database schema

| Table | Key columns |
| --- | --- |
| `user` | `id`, `google_id`, `email`, `name` |
| `feed` | `id`, `user_id`, `name`, `url_slug` (unique), `image_url`, `retention_period`, `last_rss_access` |
| `episode` | `id`, `feed_id`, `title`, `audio_url`, `release_date`, `is_recurring` |

Indexes cover every common query path: `feed.user_id`, `feed.url_slug` (unique constraint creates its own index), and composite `(episode.feed_id, episode.release_date)`.

---

## RSS feed URL

```text
https://<your-railway-domain>/feed/<url-slug>/rss
```

The slug is shown on the feed details page. Use "Regenerate URL" if you need a new one (e.g., after sharing the old one publicly).

---

## CSV bulk upload

Download the template from any feed's detail page. Columns:

```text
title, description, audio_url, release_date, is_recurring
```

- `release_date` format: `YYYY-MM-DD HH:MM` or `MM/DD/YY HH:MM`
- `is_recurring`: `TRUE` or `FALSE`
- `audio_url`: standard Dropbox share link — the app converts it automatically

---

## Integration API (publishing from TextToMP3Speech)

A small server-to-server API lets the TextToMP3Speech converter register an episode after it has uploaded the MP3 to Cloudflare R2. Existing feed URLs, GUIDs, scheduling, annual repeats, retention and Dropbox episodes are unchanged.

Endpoints (all require `Authorization: Bearer <PODCASTPAL_INTEGRATION_TOKEN>`):

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/api/integration/v1/feeds` | `{"feeds":[{"id","name"}],"mode","can_create_feeds"}` – feeds the integration may publish to (queried fresh every call) |
| `POST` | `/api/integration/v1/feeds` | Create a feed under the integration owner (idempotent; opt-in, `all_owned` mode only) |
| `POST` | `/api/integration/v1/episodes` | Create an episode (idempotent) |

`POST` body (JSON): `publishing_id` (UUID, the idempotency key), `feed_id`, `title` (≤200), `description`, `media_url`, `file_size` (positive integer bytes, ≤ 2³¹−1), `release_at` (ISO 8601 **with UTC offset**), `is_recurring` (bool).

- **201** `created: true` on first save; **200** `created: false` with the same episode if `publishing_id` was already saved (a retry never makes a second episode). **409** if that `publishing_id` belongs to another feed.
- `release_at` is converted to Pacific wall time, which is how `Episode.release_date` is stored everywhere else. A past or current time publishes now; a future time is scheduled (the feed refreshes hourly, so it appears at the first refresh after that time).
- `media_url` must be `https`, on a host in `PODCASTPAL_MEDIA_HOSTS`, with no credentials/port/query/fragment and a plain `.mp3` path. The server never fetches it; the supplied `file_size` is stored in `Episode.file_size` and emitted as the enclosure `length`. `feed_generator.ALLOWED_HOSTS` (Dropbox/Google Drive) is intentionally unchanged.
- The affected feed's RSS caches are invalidated after the commit.

### Environment variables

| Name | Required | Meaning |
| --- | --- | --- |
| `PODCASTPAL_INTEGRATION_TOKEN` | yes | Bearer secret, ≥32 chars (e.g. `openssl rand -hex 32`). Unset/short disables the API (503). |
| `PODCASTPAL_INTEGRATION_USER_EMAIL` | yes | Email of the PodcastPal user whose feeds the token may touch. Ownership is enforced server-side. |
| `PODCASTPAL_MEDIA_HOSTS` | yes | Comma-separated approved media hostnames, e.g. `audio.example.com`. |
| `PODCASTPAL_INTEGRATION_FEED_SCOPE` | no | Unset or `restricted` (default): only the feeds in `PODCASTPAL_INTEGRATION_FEED_IDS`. `all_owned`: every feed owned by `PODCASTPAL_INTEGRATION_USER_EMAIL`, including feeds created later. Any other value denies everything (503). |
| `PODCASTPAL_INTEGRATION_FEED_IDS` | in `restricted` mode | Comma-separated positive feed IDs. **Empty, blank, or malformed (e.g. `15,abc`, `15;16`, trailing comma) is a configuration error that denies everything (503), never full access.** Ignored in `all_owned` mode. |
| `PODCASTPAL_INTEGRATION_ALLOW_FEED_CREATION` | no | `true` lets the integration create feeds. Honored only in `all_owned` mode (a feed created in `restricted` mode would be unreachable). |

### Pilot / rollout

Enable this only on **staging**, with `PODCASTPAL_INTEGRATION_FEED_IDS` set to the throwaway feed. Leave `PODCASTPAL_INTEGRATION_TOKEN` unset in production: the API then answers 503 and cannot create anything. Annual episodes created through the API are ordinary recurring episodes: one row, one media URL, GUID `episode_<id>_<year>`; the feed shows only the prior occurrence until the release, then only the new one (regression-tested in `tests/test_feed_lifecycle.py`). Ordinary episodes still age out by the feed's `retention_period`; feeds with `all_recurring` on never age anything out, so keep it off on the pilot feed.

### Feed discovery and feed creation

- **Discovery (`all_owned`)**: `GET /feeds` returns every feed the owner has, queried fresh each time, so a feed made in the dashboard (or via the API) is visible immediately with no config change. Ownership is enforced in the query used by **both** listing and `POST /episodes`; another user's feed is a 404, indistinguishable from a nonexistent one.
- **Creating feeds**: `POST /feeds` with JSON `{creation_id (UUID), name (≤200), description (≤4000, optional), retention_period (1-3650, default 30), all_recurring (bool, default false)}`. The feed is always created under the integration owner (any owner field in the body is ignored). `201` on creation, `200` with the same feed when `creation_id` is replayed (so double-clicks, retries and timeouts can't duplicate it; the first request's values win). `409 feed_name_exists` if the owner already has a feed with that name (case-insensitive) under a *different* `creation_id`. `403` if creation isn't enabled. It creates a feed only: no episodes, no changes to existing feeds.
- **Restricted** stays the default so existing installs behave as before, with one tightening: an empty/malformed `PODCASTPAL_INTEGRATION_FEED_IDS` used to mean "all of the owner's feeds"; it now denies everything.

### Database change

`feed.creation_id VARCHAR(64)` (nullable) with unique index `ix_feed_creation_id`, added automatically and idempotently at startup (NULL for existing feeds), alongside `episode.publishing_id` below.

`episode.publishing_id VARCHAR(64)` (nullable) plus unique index `ix_episode_publishing_id`. Applied automatically and idempotently by the startup migration in `app.py`; existing rows get `NULL`.

### Tests

`TEST_DATABASE_URL=postgresql://user@host/scratch python -m unittest tests.test_integration_api tests.test_feed_lifecycle tests.test_feed_discovery` (needs a throwaway Postgres; skipped otherwise).
