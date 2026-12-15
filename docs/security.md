# Security and privacy

What Guacamole reads, what it sends where, and how it protects your files and terminal. The [README](../README.md#privacy-and-security) has the short version.

## Accounts and credentials

Accounts and credentials stay in rclone's own config (`~/.config/rclone/rclone.conf`). Secrets travel only over the private sockets and through the environment of `rclone authorize`, never on a command line, since every local user can read other processes' arguments.

## Network calls outside rclone

To skip checks with nothing to do, `guacd` also reads a Google Drive or Dropbox remote's token, client ID and secret from that file. It never writes the file: a refreshed token is kept in memory. It sends them over HTTPS only to that provider's own API and sign-in hosts (`www.googleapis.com` and `oauth2.googleapis.com`, or `api.dropboxapi.com`), follows no redirects, and logs no token or answer. Remotes with any other option set are never asked. For Dropbox, guacd first asks once per sign-in whether the account works in a team space; if it does, nothing more is asked. Folders of those remotes are always checked in full. Turning on _work offline_ stops these calls along with everything else.

Right after you sign in to a OneDrive or pCloud drive, guacd makes one more lookup with the new token, which `rclone authorize` alone can't do: which drive is yours, from `graph.microsoft.com`, or which server holds a pCloud account, from `api.pcloud.com` or `eapi.pcloud.com`. Nothing else is sent, and nothing is called again after sign-in.

## Sockets

The CLI and widget authenticate the daemon's user ID using Linux peer credentials before exchanging messages. The widget keeps one Python bridge running for this check and uses private pipes to talk to it. Socket directories must belong to your user and have mode `0700`; symlinks and unsafe parent directories are rejected. If `XDG_RUNTIME_DIR` is absent or its socket paths would be too long, `/tmp/guacamole-<uid>` is used with the same checks. An unsafe existing directory causes an error; Guacamole does not take it over or change its permissions.

## Untrusted names in the terminal and logs

Human-readable CLI output renders control characters visibly, including in cloud paths, status, errors, logs and confirmation prompts. A shared folder's name cannot send terminal escape commands such as OSC 52 clipboard writes. Bidirectional text controls and Unicode line separators are also shown explicitly. The original paths stay intact in requests and JSON output, so browsing and syncing still address the actual folders. Guacamole's daemon log keeps each message on one line and marks traceback and stack continuations with `    | `, so untrusted text cannot masquerade as a new log entry. Terminal controls are escaped too; rclone's own log is escaped when read through `guac log`.

## Writing files

Settings, state, filter updates and bisync listings guacd rewrites use exclusively created temporary files with mode `0600`, then replace the destination atomically. A pre-existing predictable `.tmp` file or symlink is left alone. Filter files managed through a dotfiles symlink still update the linked target; guacd's own files in its state directory never write through a symlink.
