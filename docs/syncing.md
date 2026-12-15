# How syncing works

The details behind streaming, folders kept on this device, and working offline. The [README](../README.md) has the short version.

## Streaming

Turn on a drive's switch and it is mounted at `~/Cloud/Stream/<Drive>`. Browsing is instant once a folder has been listed. Files you open are cached, so reopening them is instant too. The cache is 20 GB by default; the least recently used files are evicted first. Edits upload a few seconds after you save. The card shows files still uploading, and unmounting waits for them; you can also choose _Unmount anyway_.

Drives you were streaming are mounted again when the service starts. If another program already mounted something at a drive's folder, the card says **in use elsewhere** and offers **Take over**.

Streaming and keeping folders are independent: a drive can be streamed, have local folders, both, or neither. A folder you keep is also visible inside the streamed drive. Work in the local copy; edits made through the stream reach it on the next sync.

## Folders kept on this device

On a drive card, open **Local folders** and choose **Keep a folder on this device** (a drive with none shows it right away), browse to a folder and confirm. It is downloaded to `~/Cloud/Sync/<Drive>/<path>`, or anywhere else you pick. From then on:

- **Local edits reach the cloud within about 5 seconds.** The service watches the folder and syncs once you stop typing.
- **Cloud edits arrive on a timer** (every 5 minutes by default). They also arrive when you click 󰑐, right after resume from suspend, and when the network comes back.
- **A check with nothing to do is left out, on Google Drive and Dropbox.** First the service asks the cloud whether anything changed since the last sync. Dropbox answers for the folder. On Drive the service lists the folder's items before a routine check, so that later changes elsewhere in the account don't count; a folder holding a shortcut, or whose path names more than one item, goes by the whole account. If nothing changed there and nothing changed in the folder on this device, the check is skipped and the panel still says _synced just now_. A full check still runs at least every 6 hours, after a restart, and whenever you click 󰑐. A file changed through a memory map (mmap), or through a hard link from outside the folder, sends no notice, so such a change waits for that full check. This needs the drive signed in with your own client ID (Google) or app key (Dropbox), and the folder on this computer's own disk. Drives with extra options in rclone (a shared drive, a root folder, another scope), Dropbox team spaces, and folders on network or FUSE filesystems are always checked in full.
- **Every sync compares both sides, and on a big folder that is most of the wait.** It takes one request per folder inside it on Dropbox, which has no way to list a tree at once in rclone, so tens of thousands of files can take a couple of minutes even with nothing to do. The panel shows how far it has got, measured against the folder's last sync. Excluding generated folders from a kept folder shortens this directly, and a longer sync interval leaves more room below Dropbox's limits: past them, it can make a sync wait five minutes.
- **Conflicts never lose data.** If a file changed on both sides, the newer copy wins and the other is kept next to it as `name.conflict1.ext`. The folder lists its conflicts and you get a notification.
- **Safety stop.** If most files disappear on one side (a wiped disk, an unmounted drive, a sync gone wrong), nothing is propagated. The folder asks you to choose between **Resync**, which merges both sides again and never deletes, and **Sync anyway**.
- **Replaced local files are kept** for 30 days under `~/.local/state/guacamole/backups/` (Settings → Engine → Backups).
- **Pause a folder** to keep just that one offline, or while you change many files and don't want each save uploaded. Nothing syncs and no rclone runs for it until you resume. A sync already under way finishes first. The folder still notices your edits and says _paused, changes waiting_. Resuming runs one ordinary sync at once that brings both sides together, with the same conflict copies and safety stop as any other sync.
- **Losing the network needs nothing from you.** A folder that can't reach the cloud says _waiting for network_ and the bar icon turns yellow, not red. It tries again by itself, every 30 seconds to 10 minutes, and soon after the network comes back. _Sync now_ tries at once. Edits made meanwhile stay marked as waiting, also across restarts.
- **Saving a file while it uploads needs nothing from you either.** An editor's autosave or a plugin storing its settings can land while that file is being copied. rclone then finds the copy no longer matches, and copies the file again a few seconds later, within the same sync. Should it be saved again every time, the sync stops, and the folder tries again about 10 seconds later, once your edits settle. Either way the newer version goes up, with no resync and no conflict copy. That includes another file the stopped sync did copy and that you save again before the retry. A file someone else changed in the cloud meanwhile still makes a conflict copy, as any file both sides changed does. So can, rarely, a file saved while the stopped sync was under way, after it looked at that file and before it copied it, and saved once more before the retry. If a file keeps changing under every sync, the folder says _waiting for edits to settle_ and tries less often, up to every 5 minutes. After about 10 minutes of that it shows as an error and keeps retrying, since by then the cause may be a cloud that changes files as they're uploaded.
- **A sync waits for your edits to settle**: about 4 seconds after the last save, and never longer than 30 seconds (counted from the retry, when a retry falls due mid-edit). This also holds for the regular check, so syncs rarely catch a file halfway through a save. **Sync now**, **Resync** and **Sync anyway** start at once.

## Never-synced files

Editor temp files, `.DS_Store`, `Thumbs.db`, Obsidian's per-device `workspace.json` and similar files are never synced, either way, and changing them never starts a sync. Edit the list in Settings → Engine → Filters: add or remove patterns (`*.log`, `build/`, `/Exports/**`; each one is explained as you type, and nothing changes until you save), or open `~/.config/guacamole/filters.txt` itself, which stays the source and keeps any rule the widget doesn't manage.

A folder can have its own never-synced list instead of the global one: hover it, click 󰈲 and choose _Just this folder_ (it starts from a copy of the global list); a 󰈲 next to its name marks it. The folder's list **replaces** the global one, it is not added to it: patterns you later add to the global list don't reach that folder, and neither do any other rules in `filters.txt` (include rules, for instance). Emptying it, or turning it off, goes back to the global list. Whenever the rules a folder syncs with change, its next sync is a safe resync: nothing is deleted, the newer copy wins, and replaced local files still go to the backups. Files newly excluded stay where they are; files no longer excluded are brought over.

## Under the hood

This is `rclone bisync` with `--resilient --recover`, `--conflict-resolve newer`, a 50% max-delete threshold and a local backup directory. Google Docs files are skipped, since they have no real size and can't round-trip.

### Repairs and retries

Missing sync listings trigger one automatic safe resync. Like any sync, it waits for local edits to settle first. If that repair fails, or the next ordinary sync still needs a repair, the folder stops and offers **Resync** in the widget. The repair state survives restarting the daemon. Expired sign-in offers **Reconnect account**. Conflicts remain listed even if a later part of the sync fails, and **Clear** forgets the notice while keeping the files.

Network and rate-limit failures keep their delayed retries and never force a resync: a connection lost during a transfer only sets the listings aside, and the next ordinary sync carries on from them, so files deleted meanwhile stay deleted. On a backend without atomic uploads, a partly uploaded file can come back as a conflict, with both versions kept.

### A file that changes while it is copied

A file changing while it is copied (`corrupted on transfer` in the log) never forces a resync, and never counts as a failed repair. bisync copies such a file again within the sync, up to 3 times, 5 seconds apart. Each sync runs in its own rclone process, in that process's global stats group: bisync's retries clear the errors of those stats only (rclone 1.76), so in any other group they could never succeed.

When every retry meets a save, the sync stops, and the folder retries with an ordinary sync once edits settle; one forced with **Sync anyway** is retried forced, once. When something else failed in the same sync and a retry didn't fix it, such as a file that can't be read, the changing file isn't the cause, and the folder handles that failure as it would without it.

### Picking up after a stopped sync

After a sync that stopped before updating its listings, whatever stopped it, guacd puts back the listings that sync set aside, so the next one carries on from where it began. bisync's own `--recover` would go back one sync further, and every file that sync changed and you edited since would become a conflict copy.

guacd also records in them what the stopped sync had copied (each file it had to copy whose last word in its output is `Copied`; for a download that replaced a file here, only after that file went into the backups), as bisync would have had it finished, so a later save is a change on one side only. The version recorded is the one the sync listed as it began; a file saved between that and its copy (a copy that succeeded on a retry, say) isn't the version recorded, and saved once more it looks changed on both sides, as it would without the record. A file another device changed meanwhile still looks changed on both sides, and bisync keeps both.

Listings rewritten before the sync stopped stay set aside for `--recover`: bisync deletes its new listings before checking the rewritten ones, so their absence marks that case.

## Work offline

The _Cloud Drives_ switch at the top of the panel covers everything. Turn it off when you won't have a network, or don't want one used, and it stays off until you turn it back on.

- **Nothing reaches the cloud by itself.** Every drive disconnects, no rclone runs for any folder, and quotas stop refreshing, also across restarts. Only something you start yourself, like adding a drive, still connects. Streamed files aren't reachable meanwhile, not even cached ones: keep what you'll need as a local folder.
- **Off means off within seconds.** A running sync winds down at once, through bisync's graceful shutdown, so nothing is lost and the next sync is an ordinary one. A drive stays connected until its uploads are out, then disconnects by itself. If a file is open in it, or there's no network to finish on, its card says so and offers _Unmount anyway_. Uploads left over stay in the cache and continue when the drive reconnects.
- **Folders keep noticing your edits** and say _offline, changes waiting_, and the header counts how many have some.
- **Turning it back on brings back exactly what was on.** The drives you were streaming reconnect. A folder with edits waiting, a stopped or failing sync, or a check that fell due meanwhile catches up at once with one ordinary sync, with the same conflict copies and safety stop as any other sync. A folder that hasn't missed anything keeps its place in the schedule, so a quick trip offline costs nothing. A drive you weren't streaming stays off and a folder you paused stays paused. Each drive's own switch is dimmed while you're offline, and `guac stream DRIVE off` still takes one out of what comes back.

With nothing to go offline from, no drive streaming and no local folder, the same switch streams every drive.

<p align="center"><img src="images/work-offline.png" width="400" alt="Working offline: the Cloud Drives switch is off, the header says Working offline with 2 with changes, drives say offline, Nextcloud says not streaming, and every local folder says offline, two with changes waiting. Sync now is dimmed"></p>

## Why it stays fast

- **One long-running service.** `guacd` runs one `rclone rcd` that hosts every mount, and gives each running sync its own short-lived rclone process. The widget keeps one socket open and the service **pushes** changes, so nothing is polled and no process starts when the panel opens: it shows current data instantly.
- **Opening the panel never touches the network.** Recent files come from rclone's local cache records and from your local folders, leaving out what a folder's rules exclude. A folder is read again when something in it changes, and otherwise only every 30 minutes. Quotas refresh in the background.
- **Idle means idle.** With the panel closed and nothing moving, the service looks at rclone every 10 seconds, every 3 while the panel is open and every second while files move. Measured with a dozen kept folders, its own CPU use at idle is under 10 seconds an hour.
- **Nothing blocks on a stalled mount.** The service never probes a mount on the main path; health comes from rclone's API and `/proc`, and the few unavoidable filesystem calls run on separate threads with timeouts. rclone itself gives up on a dead connection after 60 seconds.
- **Drives mount in parallel**, and mounting returns as soon as the mount is up.
- **Folders sync in parallel**, up to three at once, including several folders of the same drive. Each sync runs in its own rclone process, so its log, conflicts and errors are never mixed up with another folder's.
- **Tuned caching.** On backends that report changes (Google Drive, Dropbox, OneDrive, Box), folder listings stay cached for days and are refreshed by change notifications every 30 seconds. After mounting, the first two folder levels are prefetched in the background, so the file manager opens instantly.
