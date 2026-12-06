# JellyCache-D

JellyCache-D keeps the next five episodes of each series in one Jellyfin user's **Next Up** on an Unraid NVMe pool. The episode shown in Next Up counts as number one. The window follows Jellyfin's episode order across seasons and can be shorter at the end of a series. Every 15 minutes the service checks for changes. A dashboard on port 5757 shows the run output and managed files.

This is a focused fork of [StudioNirin/PlexCache-D](https://github.com/StudioNirin/PlexCache-D). It adapts the upstream Docker dashboard and array-backup workflow and uses the JellyCache single-user transfer journal. Jellyfin is the only media server dependency. The upstream MIT license and attribution are in [LICENSE.txt](LICENSE.txt).

## Run on Unraid

1. Clone this fork on the Unraid host and open its directory in the Unraid terminal. Start the array and Docker. The installer reads the host mount table, discovers mounted array data disks such as `/mnt/disk1` and `/mnt/disk3`, and generates their writable Docker bindings. The parent `/mnt` bind remains read-only. Jellyfin keeps using its existing media path.
2. In Jellyfin's admin dashboard, create an API key and copy the user ID from the URL of the user you watch as. For Docker Compose, create a mode-600 file named `.env` in the repository root with these entries, replacing both values. If your NVMe pool has a different name, set `JELLYCACHE_POOL` to that name. For the Docker tab, enter the credentials and pool mapping when applying the template. Keep the dashboard on a trusted LAN or behind HTTPS.

   ```dotenv
   JELLYFIN_API_KEY=your-jellyfin-api-key
   JELLYCACHE_PASSWORD=your-local-dashboard-password
   JELLYCACHE_POOL=cache
   ```

3. Choose your installation method and run its command from the repository root.

   | Installation | Command | Result |
   | --- | --- | --- |
   | Docker Compose | `bash install-unraid.sh` | Builds the image, generates the Compose disk override, and starts or updates the service. |
   | Unraid Docker tab | `bash install-unraid.sh template` | Builds the image and writes `my-jellycache-d.xml` to Unraid's user templates. In **Docker → Add Container**, select that user template, set credentials, verify the host and container NVMe paths, and apply. |

   For subsequent Compose commands, include the generated override, for example `docker compose --env-file .env -f docker/docker-compose.yml -f docker/docker-compose.disks.json ps`.
4. Open `http://YOUR-UNRAID-IP:5757`, sign in as **admin** with the dashboard password, then enter the Jellyfin server URL and user ID. Use a URL reachable from inside the container. Set the three media paths to your actual mounts. These defaults assume a share named **data** and a pool named **cache**.

   | Setting | Example |
   | --- | --- |
   | Path shown by Jellyfin | `/data/media` |
   | Merged Unraid library | `/mnt/user/data/media` |
   | Same library on NVMe | `/mnt/cache/data/media` |

5. Save settings and run **Preview**. Check the listed paths. Configure [CA Mover Tuning](https://github.com/masterwishx/ca.mover.tuning) to exclude files named in `/mnt/user/appdata/jellycache-d/state/mover-exclusions.txt` on the host. Create that directory and an empty file first if your plugin requires it. This file is regenerated, so keep unrelated exclusions separately. The service checks for active Mover processes, but the two programs do not share a lock. All Mover runs must honor the exclusions.
6. With Mover idle, select **Apply now** for a first live run. Check playback in Jellyfin, advance Next Up, and check the next run's restore. Enable **Apply file changes every 15 minutes** when ready. The default schedule previews. The default free-space reserve is 10 GiB.

### Adding or removing an array disk

Once the changed array is mounted, rerun the same installer command. Compose picks up the new bindings and recreates the container as needed. For the Docker tab, rerun `bash install-unraid.sh template`, select the refreshed user template, and apply it to recreate the container. Regeneration preserves other settings in the existing user template, including credentials and a custom pool mapping.

If the worker detects a change before you update the container, its run output names the affected disk and gives the refresh instructions. Preview and apply both check the mounts before processing media. Restore any episodes managed on a disk before permanently removing it.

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
