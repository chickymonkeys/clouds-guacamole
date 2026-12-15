# Your own OAuth client

Google Drive, Dropbox, OneDrive, Box and pCloud sign in through rclone's built-in OAuth client unless you give them your own. That built-in client is shared by every rclone user, so the providers throttle it. For Google Drive it is also being retired: **it stops working during 2026, so Google Drive needs a client of your own.**

Guacamole walks you through creating one, step by step, the same way for every one of these providers. The steps follow rclone's own documentation (pCloud's developer site for pCloud, which rclone doesn't cover). Each step has a button that opens the right console page and a copy button for the values to paste. At the end you paste the client ID and secret and sign in. The widget checks the format of what you paste, so a secret in the ID field or a OneDrive _Secret ID_ instead of its _Value_ is caught before signing in.

<table>
  <tr>
    <td valign="top" width="50%"><img src="images/client-guide.png" width="400" alt="Step 4 of 6 of the Google client guide: a button that opens the Data access page and the Drive scopes with a Copy button"></td>
    <td valign="top" width="50%"><img src="images/client-paste.png" width="400" alt="The last step: the pasted client ID and secret, a note about Google's unverified-app screen, and Sign in with my client"></td>
  </tr>
  <tr>
    <td align="center">Each step opens the right page and copies the values</td>
    <td align="center">Paste the client, then sign in</td>
  </tr>
</table>

- When adding any of these drives, the own-client setup is on by default (it can be switched off, except that Google Drive then warns it will stop working).
- On an existing drive, use **Set up** on the card's notice, or the drive's 󰇘 menu (_Set up my own client_). A drive that gets rate-limited offers it too.
- From a terminal: `guac set-client-id Drive` runs the same guided setup, and `guac client-guide dropbox` prints the steps.

| Provider     | Own client                                             | What you create                                                                 | Redirect URI              | rclone docs                                                                                                    |
| ------------ | ------------------------------------------------------ | ------------------------------------------------------------------------------- | ------------------------- | -------------------------------------------------------------------------------------------------------------- |
| Google Drive | **Needed** (shared client retiring, heavily throttled) | A _Desktop app_ OAuth client in Google Cloud, about 5 minutes                   | none (loopback)           | [Making your own client_id](https://rclone.org/drive/#making-your-own-client-id)                               |
| Dropbox      | Recommended                                            | A scoped app with Full Dropbox access, about 3 minutes                          | `http://localhost:53682/` | [Get your own Dropbox App ID](https://rclone.org/dropbox/#get-your-own-dropbox-app-id)                         |
| OneDrive     | Recommended                                            | An app registration in Microsoft Entra ID with a client secret, about 5 minutes | `http://localhost:53682/` | [Getting your own Client ID and Key](https://rclone.org/onedrive/#getting-your-own-client-id-and-key)          |
| Box          | Recommended                                            | A custom app with OAuth 2.0 user authentication, about 3 minutes                | `http://127.0.0.1:53682/` | [Get your own Box App ID](https://rclone.org/box/#get-your-own-box-app-id)                                     |
| pCloud       | Recommended                                            | An app with access to all folders, about 3 minutes                              | `http://localhost:53682/` | [pCloud options](https://rclone.org/pcloud/); app console: [My applications](https://docs.pcloud.com/my_apps/) |

Nextcloud, WebDAV, S3 and Proton Drive have no OAuth client to create. Except on Google Drive, the card's notice can be hidden with ×. pCloud accounts in the EU and the US both work: after sign-in Guacamole asks pCloud which server holds the account, which `rclone authorize` alone can't tell.
