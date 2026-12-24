# slack-dm-cleaner (simple version)

**English** | [한국어](README.ko.md)

> A Rust app that keeps running in the menu bar, without a terminal, is in a separate repository: [slack-dm-cleaner-app](https://github.com/thisbok/slack-dm-cleaner-app). Both share the same key and schedule, so do not run them at the same time.

Deletes the Slack direct messages and group DMs that you sent, including thread replies. It runs on macOS with `/usr/bin/python3` (included in the Xcode Command Line Tools) and needs no extra packages.

The command output and the browser UI are in Korean.

## 1. Get a token (once)

1. Open https://api.slack.com/apps → **Create New App** → **From a manifest** → choose your workspace
2. Paste the manifest (YAML) below and create the app
3. Click **Install to Workspace**, then copy the **User OAuth Token** (`xoxp-...`) from **OAuth & Permissions**

```yaml
display_information:
  name: app test
oauth_config:
  scopes:
    user:
      - chat:write
      - im:read
      - im:history
      - mpim:read
      - mpim:history
      - users:read
settings:
  org_deploy_enabled: false
  socket_mode_enabled: false
  token_rotation_enabled: false
```

## 2. Usage

Save the key with the `login` command or in **설정** (Settings) in the browser UI. Either way it is stored in the macOS Keychain.

```sh
./slack_dm_cleaner.py login                                # save the token in the Keychain
./slack_dm_cleaner.py ui                                   # pick and delete messages in the browser
./slack_dm_cleaner.py list                                 # list DMs
./slack_dm_cleaner.py delete --to "Jane Doe"               # preview
./slack_dm_cleaner.py delete --to "Jane Doe" --execute     # actually delete
./slack_dm_cleaner.py delete --deactivated                 # preview 1:1 DMs with deactivated accounts
./slack_dm_cleaner.py delete --all --older-than 90         # preview messages older than 90 days
./slack_dm_cleaner.py delete --all --after 2026-01-01 --before 2026-07-01
./slack_dm_cleaner.py logout                               # remove the token
```

- `delete` only previews unless you add `--execute`. Even then it asks you to type the number of messages to confirm.
- `--after` includes the given day and `--before` **does not**. The end date in the browser UI includes the given day.

## Automatic deletion

In the browser UI, choose conversations and click **자동 삭제** (Auto delete) to delete matching messages once on a chosen date, daily or weekly. Match either messages older than N days, or messages sent within a date range (the start date is optional, and the end date includes that day).

```sh
./slack_dm_cleaner.py schedule         # status and last result
./slack_dm_cleaner.py schedule --off   # turn off
```

- It runs while the `ui` command is running. You can close the browser tab.
- A run missed while the program was off or the Mac was asleep happens once, after the program starts or the Mac wakes.
- It turns itself off when you switch to another account's key or delete the key.

## Performance and rate limits

Speed is set by [Slack's rate limits](https://docs.slack.dev/apis/web-api/rate-limits), not by this program or its language. Limits are counted per workspace, per app and per API method, in one-minute windows.

| Task | Slack limit | This program |
|---|---|---|
| Delete a message (`chat.delete`) | 50+ per minute | One every 1.2 s = **about 0.83 per second, at most 50 per minute** |
| Read messages (`conversations.history`) | 50+ per minute | Up to 200 per request, 4 conversations at a time |
| Read thread replies (`conversations.replies`) | 50+ per minute | At least one request per thread that may contain your reply |
| List DMs (`conversations.list`) | 20+ per minute | Up to 200 per request |
| Look up names (`users.info` / `users.list`) | 100+ / 20+ per minute | One by one (4 at a time) for up to 50 people, in bulk above that |

Minimum time to delete, calculated from the request interval:

| Messages | Time |
|---|---|
| 100 | about 2 minutes |
| 1,000 | about 20 minutes |
| 10,000 | about 3 hours 20 minutes |

- Messages are deleted one at a time. Slack has no API for deleting your DMs in bulk.
- When a limit is hit (HTTP 429), the program waits as long as Slack asks and then continues.
- Network and server errors are retried after 2, 4, 8 and 16 seconds. The fifth failure is reported as an error.
- Search time depends more on the number of threads than on the number of messages. Threads that certainly contain no reply of yours are skipped.
- These limits apply to an internal Slack app that you create yourself. Apps distributed outside your workspace without Marketplace approval can read messages only about once per minute, 15 at a time, so create your own app in your own workspace.

## Stored data

- Key: macOS Keychain
- Message counts: `~/Library/Application Support/slack-dm-cleaner/counts.json` (account ID, conversation IDs, counts, and the period and time of the search; never message text). Removed when you change or delete the key.
- Automatic deletion: `schedule.json` (account ID, conversation IDs and names, retention period, run time) and `last-run.json` (last result) in the same folder

## Tests

```sh
/usr/bin/python3 -m unittest   # uses a fake Slack server, never your key or the real Slack
```

## Limitations

- You cannot delete messages sent by other people.
- Conversations that Slack does not let you open (such as `channel_not_found`) are skipped and listed by name. The rest are still processed.
- Deletion cannot be undone.
- Only messages are deleted. Files you attached stay in Slack.
- If your workspace restricts message deletion or app installation, you need an administrator's approval.

## License

[MIT](LICENSE)
