# JellyCache-D

JellyCache-D keeps the next five episodes of each series in one Jellyfin user's **Continue Watching** on an Unraid NVMe pool. The partially watched episode counts as number one, followed by up to four episodes. If a series has multiple unfinished episodes, the most recently played one starts its window. The window follows Jellyfin's episode order across seasons and can be shorter at the end of a series. Every 12 hours the service checks for changes. A dashboard on port 5757 shows the run output and managed files. Selection uses Jellyfin’s resumable episode list. The dashboard resolves the username to the internal user ID when saving, and existing configurations with an ID remain supported. A series qualifies while it has a partially watched episode for the configured user. Once that episode is finished and the series leaves Continue Watching, its managed files become eligible for restore. Active playback still protects the series.

This is a focused fork of [StudioNirin/PlexCache-D](https://github.com/StudioNirin/PlexCache-D). It adapts the upstream Docker dashboard and array-backup workflow and uses the JellyCache single-user transfer journal. Jellyfin is the only media server dependency. The upstream MIT license and attribution are in [LICENSE.txt](LICENSE.txt).

## Run on Unraid

The container uses PlexCache-D's storage layout. Set the following host paths to the same container paths.

| Mapping | Access | Purpose |
| --- | --- | --- |
| `/mnt/user/appdata/jellycache-d` → `/config` | Read/Write | Settings, journal and latest run report |
| `/mnt/user0` → `/mnt/user0` | Read/Write | Array originals and full `.jellycache` backups |
| `/mnt/cache` → `/mnt/cache` | Read/Write | NVMe pool |
| `/mnt/user` → `/mnt/user` | Read Only | Check the merged paths used by Jellyfin |
| `/proc` → `/host/proc` | Read Only | Detect active Unraid Mover processes |

If your NVMe pool has a different name, set both sides of that mapping to `/mnt/<your-pool>`. Unraid documents `/mnt/user0` as deprecated. This fork deliberately uses it for compatibility with the original project's installation. If it is unavailable, the worker reports the missing mount and stops.

### Install using the Docker tab

1. After publishing a container release, save [templates/jellycache-d.xml](templates/jellycache-d.xml) on Unraid as `/boot/config/plugins/dockerMan/templates-user/my-jellycache-d.xml`. In **Docker → Add Container**, select **my-jellycache-d**.
2. The Repository field is `ghcr.io/mathmxp/jellycache-d:latest`. Enter a dedicated Jellyfin API key and a dashboard password, check the paths above, and click **Apply**.
3. Open the dashboard on port **5757**, sign in as **admin**, and open **Settings**. Enter the Jellyfin URL and your Jellyfin username, for example `mathmxp`. Confirm the three media paths and select **Preview next run**.

   | Setting | Example |
   | --- | --- |
   | Path shown by Jellyfin | `/data/media` |
   | Merged Unraid library | `/mnt/user/data/media` |
   | Same library on NVMe | `/mnt/cache/data/media` |

### Enable automatic caching

1. Check that the preview lists the expected episode files. Configure [CA Mover Tuning](https://github.com/masterwishx/ca.mover.tuning) to exclude the files named in `/mnt/user/appdata/jellycache-d/state/mover-exclusions.txt` on the host. Create that directory and an empty file first if your plugin requires it. This list is regenerated. All scheduled and manual Mover runs must honor it.
2. With Mover idle, use **Apply now** for a trial with disposable or independently backed-up episodes. Check playback and the restore after Continue Watching advances.
3. Enable **Apply file changes every 12 hours** in Settings. The first scheduled run is 12 hours after the container starts, followed by one run every 12 hours. Restarting the container starts a new interval. **Apply now** remains available between scheduled runs. After an outage or interruption, the service retries on the next interval. Two consecutive failed worker runs mark container health unhealthy. A successful run clears that status. The dashboard logs contain details. The default pool reserve is 10 GiB.

The stock template permits manual file changes and starts with scheduled previews. Set `JELLYCACHE_WRITE_MODE` to `preview` in the container settings to disable every apply and restore entry point. For filesystem-enforced read-only access during a trial, also change the Array and Cache mappings to Read Only.

### Docker Compose and local builds

Save `JELLYFIN_API_KEY` and `JELLYCACHE_PASSWORD` in a mode-600 `.env` file in the repository root. Set `JELLYCACHE_POOL` if your pool is named something other than `cache`. Start the published image with `docker compose --env-file .env -f docker/docker-compose.yml up -d`. For development, append `--build` to build this checkout locally.

Array disks are included through `/mnt/user0` as Unraid mounts them. The Docker template uses the same fixed mappings when you add a disk. Restore managed episodes before permanently removing their source disk.

### Upgrading from a per-disk installation

Keep `/config` pointed at the existing JellyCache-D appdata. Replace the old per-disk mappings and mount-inventory file with the mappings above. The worker accepts earlier journals that record `diskN`, resolves them through `/mnt/user0`, and verifies any changed array inode against the original SHA-256 digest before resuming. Entries lacking that digest stop on an identity change for inspection. Keep the original appdata and media copies if a conflict is reported.

## File lifecycle

- Jellyfin continues to use the merged filename. JellyCache-D reads the original through the array-only `/mnt/user0` view, copies to a hidden temporary file on the pool, compares SHA-256 digests, and publishes the verified copy. It then renames the array original to `Episode.mkv.jellycache`. This backup contains the full original.
- File renames never replace an existing destination. When Unraid's `shfs` does not support an exclusive rename, the worker creates an exclusive hard link, persists it, and removes the old name. The journal recovers interruptions between these steps by checking that both names identify the recorded file. Unrelated files are retained for inspection.
- As the Continue Watching window advances or a series leaves that list, the service restores the array filename, moves the managed NVMe file to a private staging name and hashes both copies. It checks both digests against the original transfer digest before deleting the staged duplicate. Older journal entries use a direct hash comparison. An interrupted restore resumes from the journal. A journal under `/config/state` records in-progress transfers so a restart can resume them. Conflicting replacements are reported for inspection.
- Active playback is checked before modifying files. Restores for a playing series wait until playback stops. Hard-linked source files and symlinked media paths are skipped. The window covers the episode's primary video file. External subtitles and alternate encodes stay in place.
- An episode already on NVMe is included in Mover exclusions for its window. When it drops out, the service releases that exclusion and leaves relocation to Unraid. Only files recorded in the transfer journal are restored by JellyCache-D.
- To retire the service, turn off scheduled applies, use **Restore all**, wait for any active playback to finish, and verify the managed list is empty before removing its state. Keep Jellyfin available for the playback check. JellyCache-D uses its own appdata and does not import PlexCache-D state or adopt its backups. Restore upstream-managed files first if both tools would manage the same library.

## Privacy and operating limits

Dashboard pages and run controls require authentication. The UI serves its assets locally, disables browser caching, and sends no analytics. The latest run report (up to 200 lines) and transfer journal are stored in the mounted appdata directory. They can contain filenames and viewing activity. Restrict access to appdata, the Unraid template and the Docker host. Docker administrators can read container environment credentials. For encrypted credentials in transit, use HTTPS for the dashboard through your reverse proxy and for the Jellyfin server URL. Plain HTTP on a LAN is unencrypted.

A live transfer requires write access to the configured disks and pool. The writable installation also reads host process information to detect Mover. Mover detection and file checks are snapshots. They cannot serialize other software that replaces files, prevent hardware failure, or substitute for an independent backup. On a conflict, keep the journal, array file or `.jellycache` backup, and NVMe copy together for inspection.

## Command line

The same worker can run once in the container. Preview one show with its Jellyfin series ID, or omit `--series-id` for all Continue Watching series.

```sh
docker exec jellycache-d python jellycache.py --config /config/config.json --series-id YOUR_SERIES_ID
```

Add `--apply` to perform the proposed changes. The worker also runs directly on an Unraid host with Python 3.10+ and `JELLYFIN_API_KEY` set. Copy [docs/config.example.json](docs/config.example.json), change `state_dir` to a persistent host directory, and pass the config to `python3 jellycache.py --config /path/to/config.json`. Use a single state directory for a given library. Direct host runs use the same `/mnt/user0` array view.

## Development

Install `requirements-dev.txt` and run `python -m pytest`. The tests use temporary media files and a local Jellyfin HTTP fixture. The GitHub workflow also builds the Docker image, tests the fixed storage mounts and smoke-tests the dashboard on Linux. A published GitHub release triggers the GHCR image build.


## Updating an existing installation

Publish a new GitHub release to build the container image. Update or force-update JellyCache-D in Unraid. Use **Preview next run** to review the Continue Watching selection and proposed restores before applying it. Existing settings and transfer journals remain compatible.
