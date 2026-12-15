# Clouds Guacamole

An Omarchy bar widget and background service, built on [rclone](https://rclone.org), for your cloud drives:

- **Stream** whole drives without using disk space. Every drive shows up as a folder in `~/Cloud/Stream`, and files download when you open them.
- **Keep chosen folders on this device.** They are real local folders in `~/Cloud/Sync`, synced both ways: instant, available offline, and safe for apps that read many small files (Obsidian, git, IDEs).

It works with Google Drive, Dropbox, Microsoft OneDrive, Box, pCloud, Nextcloud and ownCloud, WebDAV, S3-compatible storage (AWS, MinIO, Cloudflare R2), Proton Drive, and any remote you have already set up with rclone.

<p align="center">
  <img src="docs/images/panel.png" width="430" alt="The Clouds Guacamole panel: Google Drive and Dropbox streaming with their quotas, Drive's two local folders listed with one syncing (progress, current file and speed), Dropbox's folder closed to one line, two files uploading, Nextcloud not streaming, and recent files">
</p>

```
~/Cloud/
├── Stream/                  one folder per drive, streamed on demand
│   ├── Drive/
│   └── Dropbox/
└── Sync/                    folders kept on this device, synced both ways
    └── Drive/Documents/Notes/
```

Both locations can be changed in Settings, and each drive or folder can also live anywhere you like.

## What you get

- **Edits go up in seconds.** A folder you keep syncs about 5 seconds after you stop typing. Cloud changes come down every 5 minutes by default, or at once when you click 󰑐.
- **Nothing is lost.** If a file changed on both sides, both copies are kept (`name.conflict1.ext`). If most files vanish on one side, the sync stops and asks you first. Replaced local files are kept for 30 days.
- **It needs no babysitting.** Lost network, a file saved mid-upload, a sync cut short: each folder recovers by itself.
- **Easy on the battery.** At idle the service uses under 10 seconds of CPU an hour (measured with a dozen kept folders). On Google Drive and Dropbox, signed in with your own client, it asks the cloud first and skips checks when nothing changed.
- **Work offline** with one switch: nothing touches the network until you turn it back on, and your edits wait.
- **Pause a folder**, give it a name of your own, or give it its own list of files never to sync (editor temp files, `.DS_Store` and Obsidian's `workspace.json` are skipped by default).

<table>
  <tr>
    <td valign="top" width="50%"><img src="docs/images/keep-folder.png" width="400" alt="Keep a folder on this device: browsing Drive, Documents, Papers, with its size (2.7 GB in 1284 files) and the local folder it will be kept in"></td>
    <td valign="top" width="50%"><img src="docs/images/conflicts.png" width="400" alt="With both drives' folder lists closed, the folders that need a look stay listed: one with two conflicts, both versions kept, and a Dropbox folder stopped by the safety stop, offering Resync, Sync anyway and Dismiss"></td>
  </tr>
  <tr>
    <td align="center">Choosing a folder to keep</td>
    <td align="center">Conflicts and the safety stop</td>
  </tr>
</table>

More: [how syncing works](docs/syncing.md) · [the widget](docs/widget.md) · [security and privacy](docs/security.md)

## Install

Requirements: Omarchy 4 (Quickshell shell), `rclone`, `fuse3`, Python 3.10 or newer (standard library only).

```bash
sudo pacman -S rclone fuse3 python
omarchy plugin add https://github.com/chickymonkeys/clouds-guacamole --enable
```

`omarchy plugin add` installs the widget and its service code; it does not install the dependencies or run `install.sh`. The widget starts the service (`guacd`, as the systemd user unit `guacamole.service`) on demand; it survives shell restarts and stops at logout. To start it at login even without the bar widget, run `guac service install`.

Remotes already in your rclone config show up as drives right away, not streamed until you turn them on.

The CLI is at `~/.config/omarchy/plugins/chickymonkeys.guacamole/bin/guac`. The local installer below also creates a `~/.local/bin/guac` shortcut, if that name is free.

From a checkout:

```bash
./install.sh           # copy into ~/.config/omarchy/plugins and enable the bar widget
./install.sh --link    # symlink instead, for development
./install.sh --uninstall
```

Running it again updates an existing install and restarts the shell and `guacd` (`--no-restart` skips that; `--no-enable` leaves the bar alone). `guacd` is left alone while files are uploading.

### Google Drive needs your own client

rclone's shared Google client stops working during 2026. Guacamole walks you through making your own, step by step, when you add the drive (or later from the drive's 󰇘 menu, or `guac set-client-id Drive`). Dropbox, OneDrive, Box and pCloud work without one, but get throttled less with it. See [your own OAuth client](docs/own-client.md).

### Update

```bash
omarchy plugin update chickymonkeys.guacamole
```

Wait for uploads and syncs to finish, run `guac stop` (with the CLI's full path), then `omarchy restart shell` so the service and the widget load the new code. From a checkout, pull and rerun `./install.sh`.

### Remove

Wait for uploads and syncs to finish first. Then:

```bash
guac=~/.config/omarchy/plugins/chickymonkeys.guacamole/bin/guac
omarchy plugin disable chickymonkeys.guacamole   # so the widget can't restart the service
$guac service uninstall                          # only if you ran guac service install
$guac stop
systemctl --user stop guacamole.service          # may say "not loaded" if already stopped
omarchy plugin remove chickymonkeys.guacamole
```

For an install from a checkout, use `./install.sh --uninstall` instead. Don't use it on an install made with `omarchy plugin add`.

Removing keeps your files, kept folders, rclone accounts, settings, backups and cache: `~/Cloud/Sync`, `~/.config/guacamole`, `~/.local/state/guacamole`, `~/.config/rclone` and `~/.cache/rclone` stay.

## Command line

```bash
guac status [--json]                    # drives, local folders, state
guac stream Drive on|off [--force]      # mount / unmount (also: guac mount|unmount Drive)
guac stream-all on|off
guac keep Drive:Documents/Notes [~/Notes]   # keep a folder on this device
guac unkeep Drive:Documents/Notes [--delete-local]
guac sync [FOLDER]                      # sync now
guac pause|resume FOLDER...             # keep just these offline; resume catches up at once
guac offline [on|off]                   # drives disconnect, folders stop; off brings back what was on
guac alias FOLDER "Team notes"          # display name; empty: the folder's own name
guac exclude [FOLDER] [--add P] [--remove P] [--global]  # never-synced patterns: global, or a folder's own
guac resolve FOLDER resync|force|dismiss
guac browse Drive:Documents             # list folders
guac size Drive:Documents/Notes
guac add-oauth Work drive --own-client  # guided own client, then browser sign-in
guac add-credentials Home nextcloud < creds.json   # {"url": ..., "user": ..., "pass": ...}
guac set-client-id Drive                # guided; or --client-id ID (secret on stdin)
guac client-guide drive|dropbox|onedrive|box|pcloud
guac reconnect Drive
guac retry|takeover Drive
guac label Drive "Google Drive" ; guac set-path Drive ~/GDrive
guac config [KEY [VALUE]]               # mount_root, local_root, cache_max_size_gb, sync_interval_min, …
guac log [-n 200] [--daemon]
guac open [Drive]
guac daemon [--ensure] | guac stop | guac watch
guac service install|uninstall
```

`FOLDER` is a folder id, its alias, `REMOTE:PATH`, or the local path.

## Files

| Path                               | What                                                                                                           |
| ---------------------------------- | -------------------------------------------------------------------------------------------------------------- |
| `~/Cloud/Stream/`, `~/Cloud/Sync/` | Streamed drives and folders kept on this device (both configurable)                                            |
| `~/.config/guacamole/config.json`  | Settings, and per drive: streaming, mount path, local folders                                                  |
| `~/.config/guacamole/filters.txt`  | Global never-synced patterns (editing it makes the next syncs safe resyncs)                                    |
| `~/.local/state/guacamole/`        | `state.json`, `daemon.log`, `rclone.log`, bisync work files, `backups/`                                        |
| `$XDG_RUNTIME_DIR/guacamole/`      | Private sockets: `daemon.sock` (widget, CLI), `rclone.sock` (rclone rc), `sync-<id>.sock` while a folder syncs |
| `~/.cache/rclone/vfs*`             | rclone's stream cache                                                                                          |

## Privacy and security

- Accounts and secrets stay in rclone's own config (`~/.config/rclone/rclone.conf`). Guacamole never writes that file and never puts a secret on a command line.
- Besides rclone, `guacd` calls a cloud directly in two cases. To skip checks with nothing to do, it reads a Google Drive or Dropbox remote's token and client from rclone's config and asks that provider only (`www.googleapis.com`, `oauth2.googleapis.com`, `api.dropboxapi.com`) over HTTPS, with no redirects and no logging of tokens; _work offline_ stops it. And right after you sign in to OneDrive or pCloud, it makes one lookup that rclone's sign-in can't (which drive, or which pCloud server).
- The widget and CLI talk to the service over private sockets that check your user ID. Cloud file names can't send escape codes to your terminal, and guacd's own files are written atomically and never through a symlink.

Full details: [security and privacy](docs/security.md).

## Contributing

See [development](docs/development.md) for the tests and checks. In short:

```bash
./install.sh --link                 # run your checkout
ruff format && ruff check && ty check
```

## License

MIT, © 2026 chickymonkeys. See [LICENSE](LICENSE).

Parts of the bar widget are derived from [ODrive](https://github.com/TiniTinyTerminator/ODrive), © 2026 TiniTinyTerminator, released under the MIT License.
