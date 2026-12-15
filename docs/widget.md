# The widget

<p><img src="images/bar-states.png" width="660" alt="The bar icon: a green filled cloud when all is good, a spinner while files move, an amber outline with no network or nothing streaming, an amber crossed-out cloud while working offline, and red with a dot when something needs you"></p>

- **Bar icon.** Green when everything you asked for is healthy. Yellow when nothing is streaming, there's no network, or a folder waits for the network. A yellow crossed-out cloud while you work offline. Red with a dot when something needs you. It spins while files move. Left-click opens the panel, right-click syncs local folders now, middle-click flips the panel's _Cloud Drives_ switch.
- **Panel.** The header says the one thing worth knowing now: what needs you, syncing with its speed or how far it has got checking, offline, or up to date. The _Cloud Drives_ switch next to it works offline. The footer has _Add drive_ and buttons to sync local folders now, open `~/Cloud` and open Settings. Drives and recent files scroll as one list, and opening a dropdown scrolls it into view. Keys: `a` add a drive, `s` settings, `r` sync now, `m` work offline or go back online, `o` open `~/Cloud`, `↑` `↓` or `j` `k` scroll, `Esc` back or close.
- **Drive cards.** Each card shows:
  - a streaming switch, and one line with the drive's quota and files still uploading, or its state when it isn't streaming;
  - problems, with a one-click fix: _Retry_, _Reconnect account_, _Take over_, _Set up my own client_;
  - rename, move, your own client and remove, behind 󰇘;
  - its local folders, in a dropdown.
- **Local folders.** A drive's folders sit behind one line with how many there are and what they are doing: _all synced_, _2 syncing_, _1 needs you_. Click it to list them, one line each with its state. Hover a folder for _Sync now_, _Open_, _Pause_, _Rename_ and _Stop_, and its name for where it syncs. _Rename_ gives a folder a display name of your own; leave it empty for the folder's own name. Progress, conflicts and anything that needs you show under it. Folders with conflicts or a problem stay listed while the list is closed, so nothing that needs you is behind a click. The panel remembers which lists you opened, and adding a folder opens its drive's list.
- **Settings.** Stream and sync locations, cache size, sync interval, backup retention and notifications. The **Engine** row has:
  - _Restart_ (rclone);
  - _Log_, an in-panel viewer for Guacamole's and rclone's logs, with a problems-only filter, copy and open;
  - _Filters_, the never-synced patterns of every folder without its own list, editable in place, with a link to open `filters.txt` in your editor;
  - _Backups_, the local files syncs replaced or deleted (it says so when there are none yet).

<table>
  <tr>
    <td valign="top" width="50%"><img src="images/folder-list.png" width="400" alt="Drive keeping nine folders with its list closed: the folder needing attention remains visible with its conflict notice. Dropbox's folder is closed to one line too"></td>
    <td valign="top" width="50%"><img src="images/folder-list-open.png" width="400" alt="The same list open: nine folders one line each, two of them syncing with their progress, current file and speed, then Keep a folder on this device"></td>
  </tr>
  <tr>
    <td align="center">Local folders, closed</td>
    <td align="center">Local folders, open</td>
  </tr>
</table>

<table>
  <tr>
    <td valign="top" width="50%"><img src="images/add-drive.png" width="400" alt="Connect a cloud drive: Google Drive, Microsoft OneDrive, Dropbox, Nextcloud or ownCloud, S3, MinIO or R2, Box, pCloud, Proton Drive and WebDAV"></td>
    <td valign="top" width="50%"><img src="images/settings.png" width="400" alt="Settings: stream and sync locations, cache size, sync interval, backup retention, notifications, and the Engine row with Restart, Log, Filters and Backups"></td>
  </tr>
  <tr>
    <td align="center">Add Drive</td>
    <td align="center">Settings</td>
  </tr>
</table>

<p align="center"><img src="images/filters.png" width="400" alt="Settings with the Engine filter editor open: saved never-synced patterns, a draft build/ pattern with a plain-language explanation, and Save and Cancel controls"></p>
