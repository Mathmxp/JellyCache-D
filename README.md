# JellyCache-D

JellyCache-D keeps the next five episodes of each series in one Jellyfin user's **Next Up** on an Unraid NVMe pool. The episode shown in Next Up counts as number one. The window follows Jellyfin's episode order across seasons and can be shorter at the end of a series. Every 15 minutes the service checks for changes. A dashboard on port 5757 shows the run output and managed files.

This is a focused fork of [StudioNirin/PlexCache-D](https://github.com/StudioNirin/PlexCache-D). It adapts the upstream Docker dashboard and array-backup workflow and uses the JellyCache single-user transfer journal. Jellyfin is the only media server dependency. The upstream MIT license and attribution are in [LICENSE.txt](LICENSE.txt).

## Run on Unraid

1. Clone this fork and open the directory containing this README. Edit [docker/docker-compose.yml](docker/docker-compose.yml) to mount **every array data disk** at its real host path. The example includes disk1. Add disk2, disk3, etc. as applicable. If your NVMe pool has a different name, change both sides of the pool bind. The read-only parent bind exposes the mounted disk inventory and the merged share. The service checks that the pool and each discovered disk have writable binds. A read-only host process mount lets it detect Mover. Recreate the container after changing the pool or disk configuration.
2. In Jellyfin's admin dashboard, create an API key and copy the user ID from the URL of the user you watch as. Create a mode-600 file named `.env` in the repository root with these entries, replacing both values. Keep this dashboard on your trusted LAN or behind HTTPS.

   ```dotenv
   JELLYFIN_API_KEY=your-jellyfin-api-key
   JELLYCACHE_PASSWORD=your-local-dashboard-password
   ```

3. From the repository root, build and start the service.

   ```sh
   docker compose --env-file .env -f docker/docker-compose.yml up --build -d
   ```

   For Unraid's Docker tab, build the image with `docker build -t jellycache-d:local -f docker/Dockerfile .` and import [the Unraid template](templates/jellycache-d.xml) into your user templates. Add each additional array disk there as well.
4. Open `http://YOUR-UNRAID-IP:5757`, sign in as **admin** with the dashboard password, then enter the Jellyfin server URL and user ID. Use a URL reachable from inside the container. Set the three media paths to your actual mounts. These defaults assume a share named **data** and a pool named **cache**.

   | Setting | Example |
   | --- | --- |
   | Path shown by Jellyfin | `/data/media` |
   | Merged Unraid library | `/mnt/user/data/media` |
   | Same library on NVMe | `/mnt/cache/data/media` |

5. Save settings and run **Preview**. Check the listed paths. Configure [CA Mover Tuning](https://github.com/masterwishx/ca.mover.tuning) to exclude files named in `/mnt/user/appdata/jellycache-d/state/mover-exclusions.txt` on the host. Create that directory and an empty file first if your plugin requires it. This file is regenerated, so keep unrelated exclusions separately. The service checks for active Mover processes, but the two programs do not share a lock. All Mover runs must honor the exclusions.
6. With Mover idle, select **Apply now** for a first live run. Check playback in Jellyfin, advance Next Up, and check the next run's restore. Enable **Apply file changes every 15 minutes** when ready. The default schedule previews. The default free-space reserve is 10 GiB.

## File lifecycle

- Jellyfin continues to use the merged filename. JellyCache-D resolves its array disk, copies to a hidden temporary file on the pool, compares SHA-256 digests, and publishes the verified copy. It then renames the array original to `Episode.mkv.jellycache`. This backup contains the full original.
- As Next Up advances, the service restores the array filename and verifies the recorded file before deleting the managed NVMe copy. A journal under `/config/state` records in-progress transfers so a restart can resume them. Conflicting replacements are reported for inspection.
- Active playback is checked before modifying files. Restores for a playing series wait until playback stops. Hard-linked source files and symlinked media paths are skipped. The window covers the episode's primary video file. External subtitles and alternate encodes stay in place.
- An episode already on NVMe is included in Mover exclusions for its window. When it drops out, the service releases that exclusion and leaves relocation to Unraid. Only files recorded in the transfer journal are restored by JellyCache-D.
- To retire the service, turn off scheduled applies, use **Restore all**, wait for any active playback to finish, and verify the managed list is empty before removing its state. Keep Jellyfin available for the playback check. JellyCache-D uses its own appdata and does not import PlexCache-D state or adopt its backups. Restore upstream-managed files first if both tools would manage the same library.

## Command line

The same worker can run once in the container. Preview one show with its Jellyfin series ID, or omit `--series-id` for all Next Up series.

```sh
docker exec jellycache-d python jellycache.py --config /config/config.json --series-id YOUR_SERIES_ID
```

Add `--apply` to perform the proposed changes. The worker also runs directly on an Unraid host with Python 3.10+ and `JELLYFIN_API_KEY` set. Copy [docs/config.example.json](docs/config.example.json), change `state_dir` to a persistent host directory, and pass the config to `python3 jellycache.py --config /path/to/config.json`. Use a single state directory for a given library. Direct host runs discover mounted disks under `/mnt`.

## Development

Install `requirements-dev.txt` and run `python -m pytest`. The tests use temporary media files and a local Jellyfin HTTP fixture. The GitHub workflow also builds the Docker image and smoke-tests the dashboard on Linux. A published GitHub release triggers the GHCR image build.
