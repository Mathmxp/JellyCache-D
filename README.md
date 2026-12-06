# JellyCache-D

JellyCache-D keeps the next five episodes of each series in one Jellyfin user's **Next Up** on an Unraid NVMe pool. The episode shown in Next Up counts as number one. The window follows Jellyfin's episode order across seasons and can be shorter at the end of a series. Every 15 minutes the service checks for changes. A dashboard on port 5757 shows the run output and managed files.

This is a focused fork of [StudioNirin/PlexCache-D](https://github.com/StudioNirin/PlexCache-D). It adapts the upstream Docker dashboard and array-backup workflow and uses the JellyCache single-user transfer journal. Jellyfin is the only media server dependency. The upstream MIT license and attribution are in [LICENSE.txt](LICENSE.txt).

## Run on Unraid

### First install using the Docker tab

1. From this checkout on the Unraid host, start the array and Docker, then run `bash install-unraid.sh template`. This builds the image and installs [the user template](templates/jellycache-d.xml) with the detected array disks. The trial mounts the disks and pool read-only.
2. Open **Docker → Add Container**, select **my-jellycache-d**, enter a dedicated Jellyfin API key and a dashboard password, then apply. The pool defaults to `/mnt/cache`. If yours has a different name, set both the container and host pool paths to `/mnt/<your-pool>`.
3. Open the dashboard on port **5757**, sign in as **admin**, and choose **Set up Jellyfin**. Enter the Jellyfin server URL and the user ID from the user's Jellyfin admin page. Confirm the paths and select **Preview next run**.

   | Setting | Example |
   | --- | --- |
   | Path shown by Jellyfin | `/data/media` |
   | Merged Unraid library | `/mnt/user/data/media` |
   | Same library on NVMe | `/mnt/cache/data/media` |

### Enable automatic caching

1. Check that the preview lists the expected episode files. Configure [CA Mover Tuning](https://github.com/masterwishx/ca.mover.tuning) to exclude the files named in `/mnt/user/appdata/jellycache-d/state/mover-exclusions.txt` on the host. Create that directory and an empty file first if your plugin requires it. This list is regenerated. All scheduled and manual Mover runs must honor it.
2. Run `bash install-unraid.sh template --enable-writes` and reapply the regenerated template. With Mover idle, try one show using the CLI example below against disposable or independently backed-up episodes. Check playback and the restore after Next Up advances.
3. Enable **Apply file changes every 15 minutes** in Settings. The service retries on the next interval after an outage or interruption. After two failed worker runs, the container health check reports unhealthy. A successful run clears that status. The dashboard logs contain the details. The default pool reserve is 10 GiB.

For a read-only trial again, rerun the installer without `--enable-writes` and reapply the template. The read-only trial can write private configuration and run reports in appdata.

### Docker Compose

Create a mode-600 `.env` in the repository root with `JELLYFIN_API_KEY` and `JELLYCACHE_PASSWORD`. Set `JELLYCACHE_POOL` if your pool is named something other than `cache`. Run `bash install-unraid.sh compose` for the read-only trial. After previewing and setting up Mover, use `bash install-unraid.sh compose --enable-writes` for live operation. Both commands build the image and start or update the service.

### Adding or removing an array disk

Once the changed array is mounted, rerun the installer with the same mode and write-access option. Compose picks up the new bindings and recreates the container as needed. For the Docker tab, select the refreshed user template, and apply it to recreate the container. Regeneration preserves other settings in the existing user template, including credentials and a custom pool mapping.

If the worker detects a change before you update the container, its run output names the affected disk and gives the refresh instructions. Preview and apply both check the mounts before processing media. Restore any episodes managed on a disk before permanently removing it.

## File lifecycle

- Jellyfin continues to use the merged filename. JellyCache-D resolves its array disk, copies to a hidden temporary file on the pool, compares SHA-256 digests, and publishes the verified copy. It then renames the array original to `Episode.mkv.jellycache`. This backup contains the full original.
- As Next Up advances, the service restores the array filename, moves the managed NVMe file to a private staging name and hashes both copies. It checks both digests against the original transfer digest before deleting the staged duplicate. Older journal entries use a direct hash comparison. An interrupted restore resumes from the journal. A journal under `/config/state` records in-progress transfers so a restart can resume them. Conflicting replacements are reported for inspection.
- Active playback is checked before modifying files. Restores for a playing series wait until playback stops. Hard-linked source files and symlinked media paths are skipped. The window covers the episode's primary video file. External subtitles and alternate encodes stay in place.
- An episode already on NVMe is included in Mover exclusions for its window. When it drops out, the service releases that exclusion and leaves relocation to Unraid. Only files recorded in the transfer journal are restored by JellyCache-D.
- To retire the service, turn off scheduled applies, use **Restore all**, wait for any active playback to finish, and verify the managed list is empty before removing its state. Keep Jellyfin available for the playback check. JellyCache-D uses its own appdata and does not import PlexCache-D state or adopt its backups. Restore upstream-managed files first if both tools would manage the same library.

## Privacy and operating limits

Dashboard pages and run controls require authentication. The UI serves its assets locally, disables browser caching, and sends no analytics. The latest run report (up to 200 lines) and transfer journal are stored in the mounted appdata directory. They can contain filenames and viewing activity. Restrict access to appdata, the Unraid template and the Docker host. Docker administrators can read container environment credentials. For encrypted credentials in transit, use HTTPS for the dashboard through your reverse proxy and for the Jellyfin server URL. Plain HTTP on a LAN is unencrypted.

A live transfer requires write access to the configured disks and pool. The writable installation also reads host process information to detect Mover. Mover detection and file checks are snapshots. They cannot serialize other software that replaces files, prevent hardware failure, or substitute for an independent backup. On a conflict, keep the journal, array file or `.jellycache` backup, and NVMe copy together for inspection.

## Command line

The same worker can run once in the container. Preview one show with its Jellyfin series ID, or omit `--series-id` for all Next Up series.

```sh
docker exec jellycache-d python jellycache.py --config /config/config.json --series-id YOUR_SERIES_ID
```

Add `--apply` to perform the proposed changes. The worker also runs directly on an Unraid host with Python 3.10+ and `JELLYFIN_API_KEY` set. Copy [docs/config.example.json](docs/config.example.json), change `state_dir` to a persistent host directory, and pass the config to `python3 jellycache.py --config /path/to/config.json`. Use a single state directory for a given library. Direct host runs discover mounted disks under `/mnt`.

## Development

Install `requirements-dev.txt` and run `python -m pytest`. The tests use temporary media files and a local Jellyfin HTTP fixture. The GitHub workflow also builds the Docker image and smoke-tests the dashboard on Linux. A published GitHub release triggers the GHCR image build.
