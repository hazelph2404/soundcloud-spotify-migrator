# Hello Kitty Decaf: architecture overview

The app has three parts: a FastAPI server, an ARQ background worker, and a React frontend.
Postgres and Redis sit underneath both Python processes.

```
 Browser (React + Vite, :5173)
   │  fetch() with cookie, polls every 2s
   ▼
 FastAPI API (:8000) ──enqueue job──►  Redis  ◄──pull job── ARQ worker (max 4 jobs)
   │  auth + read endpoints             (job queue +          │  the slow pipeline
   │                                     PKCE verifiers)      │
   └──────────────► Postgres ◄────────────────────────────────┘
                    (users, migrations, source_items, target_playlists)

 External: Spotify Web API (OAuth, search, playlists) · SoundCloud via yt-dlp
```

## 1. Backend layers (`backend/app/`)

| Layer | Files | Role |
|---|---|---|
| Entry | `main.py` | Creates the FastAPI app, CORS, and the ARQ Redis pool at startup (`lifespan`) |
| HTTP routes | `api/auth.py`, `api/migrations.py` | Thin handlers: check ownership, read and write rows, enqueue jobs |
| Worker | `worker.py` | Runs a whole migration from start to finish |
| Domain services | `services/` | Pure logic and API clients, with no knowledge of HTTP or the database |
| Persistence | `models.py`, `db.py`, `alembic/` | SQLAlchemy 2.0 async models and migrations |
| Cross-cutting | `config.py`, `session.py`, `crypto.py` | Settings from env, the signed session cookie, Fernet encryption for tokens |

The services split up like this:

- `soundcloud.py`: wraps `yt-dlp`, which is a synchronous library, so it runs in a thread.
  It returns `RawPlaylist`/`RawTrack`, and a track that fails to load carries an `error` instead of stopping the whole playlist.
- `parser.py`: turns a raw SoundCloud title into a `ParsedTrack` (artist, title, features, version tags).
  It labels each track song, mix or unsure based on keywords and duration.
- `spotify.py`: PKCE helpers, token exchange and refresh, an async `SpotifyClient` (`me`, `search_tracks`, `create_playlist`, `add_tracks`), and `build_search_queries`.
- `matcher.py`: `decide()` scores candidates as 0.55 title + 0.35 artist + 0.10 duration.
  It penalizes the wrong version and assigns `auto_confirmed`, `substituted`, `needs_review` or `unmatched`.

The parser and matcher are pure functions, which is why they can be unit-tested without Spotify or a database (`backend/tests/`).

## 2. The migration pipeline

`POST /migrations` inserts a `Migration` row, enqueues `run_migration(id)` and returns `202` straight away.
The worker then moves through these stages, committing the status before each slow step:

```
queued → extracting → classifying → matching → committing → done
                                       │                  ↘ failed (error stored)
                                       └→ needs_review (only if auto_commit=false)
```

1. **extract**: one `SourceItem` per track.
   Tracks that couldn't be read go straight to `unavailable`.
2. **classify**: parse each title.
   Mixes become `skipped`.
3. **match**: up to 3 search queries per track, candidates de-duplicated by URI, then `decide()`.
   The worker commits after every track so the progress bar moves.
4. **commit**: create the Spotify playlist, add tracks in batches of 100 in their original order, and save a `TargetPlaylist` row.

**Progress reporting:** `_finish_item` increments the counters on the `Migration` row, so `GET /migrations/{id}` reads one row and never has to count items.

**Safe re-runs:** if the job runs again, `_reset` deletes the earlier items and counters first.
A migration that is already `done` returns immediately.

**Concurrency limit:** `max_jobs = 4` because Spotify's rate limit applies to the whole app, across all users.

## 3. Data model

```
users 1──* migrations 1──* source_items
                     1──0..1 target_playlists
```

- **users**: Spotify id and the access and refresh tokens, encrypted with Fernet.
- **migrations**: source, status, `version_preference` (settle or strict), `auto_commit`, and the counter columns.
- **source_items**: three groups of columns:
  - *raw*: straight from yt-dlp, never changed.
  - *parsed*: output of the parser.
  - *match*: status, chosen URI, confidence, and the top 5 candidates stored as JSONB for the review UI.

  The match lives on this row because each item has exactly one match.
- There is an index on `(migration_id, match_status)` to make filtered item lists fast.

## 4. Auth

- `/auth/spotify/login` creates a `state` and a PKCE verifier, stores them in Redis for 10 minutes, then redirects to Spotify.
- `/callback` swaps the code for tokens using the verifier (`GETDEL` means each one works only once).
  It then upserts the `User` row and sets the `hkd_session` cookie.
  The cookie is signed with itsdangerous, HttpOnly, SameSite=Lax, and lasts 30 days.
- `current_user_id` is a FastAPI dependency (`Depends`), roughly like Express middleware applied to a single route.
  Every migration route also checks `migration.user_id == user_id` and returns 404 rather than 403, so it doesn't reveal which ids exist.
- The worker refreshes the Spotify token if it expires within 5 minutes.

## 5. API

| Method | Path | Purpose |
|---|---|---|
| POST | `/migrations` | Create a migration and enqueue it (202) |
| GET | `/migrations/{id}` | Status, progress, buckets, playlist URL, error (polled) |
| GET | `/migrations/{id}/items?bucket=` | Items in playlist order, at most 200 |
| PATCH | `/migrations/{id}/items/{item_id}` | Pick a review candidate, or choose no match |

The request and response shapes are Pydantic models in `schemas.py`, which play the role zod would in a TypeScript project.

## 6. Frontend (`frontend/src/`)

- `App.tsx` is one component that acts as a state machine.
  You start in the hallway, enter the room, submit, poll every 2 seconds until `done` or `failed`, then fetch the items.
- `api.ts` is a typed fetch layer that sends the session cookie with each request.
  `demo.ts` has the same interface but replays a recorded run, so demo mode can swap it in without changing the UI.
- `hallway/` is the scrolling 3D hallway, built with CSS 3D and a single `requestAnimationFrame` loop.
  `fx/` holds the cursor, preloader, split text and the reduced-motion check.
- The room's color shift from orange to green comes from one CSS variable, `--p`, set to the progress fraction.

## Design principles

- **Slow work runs outside the request.**
  The API stays fast and stateless, and the worker owns the long-running work.
- **The database is the shared state.**
  The API and worker communicate only through Postgres rows (Redis is just the job queue), so either one can restart without losing a migration.
- **Pure logic is kept separate.**
  Parsing and matching don't touch I/O, which makes them easy to test.
- **Nothing is hidden.**
  Every track ends up in a named bucket, including `substituted` and `unavailable`, rather than being dropped silently.

## Gaps visible in the code (as of 2026-11-25)

- **No way to finish a `needs_review` migration.**
  When `auto_commit=false` the worker stops at `needs_review`, but nothing commits the playlist after the review choices are made.
- **No review screen yet.**
  `chooseCandidate` exists in `api.ts`, but no UI calls it.
- **Login state is trusted from the URL.**
  The frontend treats `?connected=1` as proof you're logged in.
  A `GET /auth/me` endpoint is planned to replace this.
- **Retries can leave an empty Spotify playlist.**
  `_reset` deletes the `TargetPlaylist` row, but the playlist already created on Spotify stays there.
