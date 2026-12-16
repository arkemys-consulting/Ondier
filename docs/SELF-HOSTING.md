# Self-hosting Ondier

## First installation

Run `bash install.sh` from the repository root. The script creates `.env` and `data/setup-key` only when they do not already exist, then builds and starts the container.

The default address is `http://localhost:8788`. The port is bound to the host’s loopback interface. The first account requires the key printed by `cat data/setup-key`; that key no longer creates accounts after setup has completed.

For another port, choose it before the first installation:

```sh
ONDIER_PORT=8790 ONDIER_ORIGIN=http://localhost:8790 bash install.sh
```

For an existing installation, edit `ONDIER_PORT` and `ONDIER_ORIGIN` in `.env`, then rerun the installer.

## HTTPS and remote access

Place a trusted HTTPS reverse proxy or a private-network HTTPS service in front of the loopback port. Set `ONDIER_ORIGIN` in `.env` to the exact HTTPS address used by your browser and clients, then run `bash install.sh` again.

Use the same address in Roan and other clients. A changed installation address requires updating those clients. Retain the installation key when moving your data.

## YouTube and video matching

RSS subscriptions and Apple Podcasts search work without a YouTube API key. To enable searching YouTube by channel name, set `QUIRE_YOUTUBE_API_KEY` in `.env` and rerun the installer. Ondier uses yt-dlp and Deno for supported YouTube media routes.

Open a show, then **Show Settings → Video Matching** to choose a YouTube channel or France.tv catalogue, provider order, and matching rules. Use **Edit Video Match** in an episode’s options for a manual override. Playback availability depends on the publisher and the viewer’s region.

## YouTube Music in Roan

The server operator configures a Google OAuth web client once per installation. Enable YouTube Data API v3 for the application, allow the intended Google accounts, and register `<ONDIER_ORIGIN>/auth/google/callback` as an exact authorized redirect URI. Use the same HTTPS origin to open Ondier. Store the downloaded web client file privately as `data/google-music-client.json`, readable only by the server owner. Keep it out of source control. Ondier checks the file when the dialog opens.

In **Settings → YouTube Music**, choose **Continue with Google**, select a Google account and approve read-only YouTube access. To add songs, select **Allow Playlist Editing** and authorize the same music account with the optional YouTube management permission (`youtube.force-ssl`). This lets clients with an Ondier account API key add videos to your playlists. Roan uses the existing Ondier API key. The server stores the grant encrypted in `data/google-music.enc`. **Disconnect Google** removes the account link for every device and leaves the application configured.

## Podcast sync devices

In **Settings → Sync Setup**, create a named app password for each gPodder reader. For Nextcloud gPodder Sync, start the connection in the reader and name the device when you approve it in Ondier. To disconnect one reader, select **Revoke** next to its name. The other readers keep their access.

After upgrading, readers already using the old shared password stay connected as **Legacy shared access**. Reconnect each reader with its own password before revoking that shared entry if you want to keep it connected.

## What is stored

`data/` contains subscriptions, playback state, indexed episode metadata, account records, API-key hashes, cached feeds, video matches, and backups. The installation key stays in `.env`.

The episode archive preserves metadata, not a permanent copy of every publisher’s audio file. A removed or expired media URL may stop playing even when its episode remains searchable.

Sync device passwords are stored as hashes in `data/sync-devices.sqlite3`, separately from backups. Restoring on the same installation retains the current devices and revocations. On a new installation, reconnect the readers after restoring.

## Backups and restore

**Settings → Download Backup** exports a signed ZIP. Daily backups are kept in `data/backups/`; only the seven most recent are retained. Store `.env` separately with your backups. Treat private RSS URLs, app passwords and backup archives as private.

Verify an archive without restoring it:

```sh
docker compose run --rm --no-deps ondier \
  python backups.py verify /data/backups/ondier-YYYY-MM-DD.zip
```

To restore a chosen backup:

```sh
docker compose stop ondier
docker compose run --rm --no-deps ondier \
  python backups.py restore /data/backups/ondier-YYYY-MM-DD.zip
docker compose up -d --no-build
```

Restoration creates a rollback backup. Sign in again afterwards. API keys that were valid at the backup date remain valid.

## Updates

Keep `.env` and `data/`, then run:

```sh
git pull
bash install.sh
```

Check `docker compose ps` for the container state and `docker compose logs --tail=100 ondier` for startup errors.
