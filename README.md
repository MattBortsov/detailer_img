# Detailer Image Bot

Telegram bot and Mini App for vehicle recoloring. A user sends a vehicle photo,
opens the palette, and chooses a built-in, moderated community, or AI-selected
color. The generation contract keeps vehicle geometry and identity unchanged.

## Privacy boundary

- Vehicle source files and generated results are not persisted by this
  application.
- A user-uploaded wrap-color reference is scanned, freshly rendered as a
  metadata-free PNG, stored privately, and may become visible in `User Colors`
  after moderation.
- ClamAV uses a shared Unix socket. Its TCP ports and private object volume are
  not published.

## Production configuration

Copy `.env.example` to `.env` on the server and fill the blank values.
`DATABASE_URL` must use `postgresql+psycopg` and the Compose hostname
`postgres`; percent-encode special characters in the password.

The application binds only to `127.0.0.1:8010` by default. A host reverse proxy
must terminate HTTPS and forward that public Mini App URL to this loopback
port. The existing Blogger Bot keeps port `8000`.

Custom-color limits are matched across the browser, application, and ClamAV:
one file, 8 MiB input, one frame, 20 megapixels, and a 2048 px canonical long
edge. The private volume is initialized as UID/GID `10001` with mode `0700`.

## Validate and run

```bash
docker compose config --quiet
docker compose build
docker compose up -d
docker compose ps
```

The first ClamAV start may take several minutes while its persistent signature
database is prepared. Production is fail-closed: the API waits for PostgreSQL,
migrations, private storage initialization, and a healthy ClamAV daemon.

The current Hetzner host has 3.7 GiB RAM and no swap. ClamAV documents a
3 GiB minimum and can briefly use more during signature updates. The Compose
configuration disables concurrent database reload and database load-testing
to reduce peaks, but swap or a larger server is required before treating this
host as production-safe.

## Daily Telegram statistics

Daily administrator reports are disabled by default. The `daily-stats` service
only starts when explicitly enabled:

```bash
docker compose --profile daily-stats up -d daily-stats
```

To disable a previously enabled service, run `docker compose stop daily-stats`.
Website registration notifications use a separate service and are unaffected.

## Hyperliquid wallet alerts

The `whale-watch` service observes the three public addresses in
`src/car_wrap/whales/config.json` every 30 seconds. It reports position opens,
increases, partial reductions, closes and reversals through the existing
`@detailer_img_bot` to the owner's private chat. `WHALE_TELEGRAM_CHAT_ID` optionally
overrides the recipient; no new token or paid API is required.

The first start establishes a baseline without replaying historical trades.
Executions from the same action are grouped within a polling cycle. Position
changes use signed coin quantities, not price-driven dollar valuations. The
service only sends messages; the existing bot receiver is unaffected.

SQLite cursors, deduplication and pending deliveries persist in the separate
`whale_watch_data` volume. Restarts resume from saved cursors. Hyperliquid exposes
only the latest 10,000 fills per address, so an extended outage may leave history
unavailable. Telegram delivery is at least once: an interrupted acknowledgement
can rarely cause a repeated notification. Spot trades are excluded.

Push to `main` runs the wallet regression tests in CI and then the existing CD
deploys the new image and waits for the monitor health check. A startup message
is queued after successful reads for all wallets. Container logs omit tokens.
The monitor receives only the Telegram token and recipient, without database or
image-generation credentials, and opens no inbound ports.
