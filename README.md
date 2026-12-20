<img src="assets/logo.png" alt="OpenGitTracker branching mark" width="100">

# OpenGitTracker

Send GitHub push updates to email, Discord, or Slack. Get the repository, branch or tag, commit subjects, and a link to the change. Branch and tag creation, deletion and force pushes show up too.

Use [AGENT.md](AGENT.md) if you also want an assistant to set up or summarize tracking.

## Run it

You need Python 3.11 or newer, or Docker. The server uses the Python standard library and SQLite.

```sh
git clone https://github.com/joshgrul/OpenGitTracker.git
cd OpenGitTracker
cp .env.example .env
chmod 600 .env
python3 -c 'import secrets; print(secrets.token_urlsafe(32))'
```

Put the generated value in `GITHUB_WEBHOOK_SECRET` in `.env`. Set `TRACKER_REPOSITORIES` to the GitHub repository names you own or administer, for example `owner/project,owner/another-project`. Configure one or more destinations.

| Destination | Settings |
| --- | --- |
| Email | Set `SMTP_HOST`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM`, and `SMTP_TO` from your email provider. `SMTP_FROM` and `SMTP_TO` each take one address. The default uses STARTTLS on port 587. Set `SMTP_TLS=implicit` for port 465, or specify `SMTP_PORT` if your provider uses another port. |
| Discord | Sign in and create an incoming webhook in the channel you want. Paste its URL into `DISCORD_WEBHOOK_URL`. [Discord setup](https://support.discord.com/hc/en-us/articles/228383668-Intro-to-Webhooks) |
| Slack | Install a Slack app with Incoming Webhooks enabled, then authorize it for the channel you want. Paste its URL into `SLACK_WEBHOOK_URL`. [Slack setup](https://docs.slack.dev/messaging/sending-messages-using-incoming-webhooks/) |

With Docker, store delivery history in a named volume and bind the host port to localhost.

```sh
docker build -t opengittracker .
docker run --name opengittracker --restart unless-stopped \
  --env-file .env -p 127.0.0.1:3000:3000 \
  -v opengittracker-data:/data opengittracker
```

To run directly, set the same values as environment variables with your process manager. For a local shell with a trusted, shell-quoted `.env` file, use:

```sh
set -a
. ./.env
set +a
python3 -m opengittracker
```

The direct server listens on `127.0.0.1:3000` by default. `HOST` and `PORT` override that. Put `/webhooks/github` behind your HTTPS reverse proxy and allow requests up to 25 MiB. `GET /healthz` checks that the HTTP server is up. Keep the SQLite file on a persistent local disk. `TRACKER_STATE_FILE` defaults to `.data/deliveries.sqlite3` outside Docker.

## Attach a repository

1. In GitHub, open the repository’s **Settings > Webhooks > Add webhook**.
2. Point **Payload URL** at `https://your-host.example/webhooks/github`. Set **Content type** to `application/json` and paste the value of `GITHUB_WEBHOOK_SECRET` into **Secret**.
3. Keep SSL verification enabled. Select **Just the push event**, then save. GitHub sends a ping to check the connection.
4. Push a commit, then check the destination and **Recent Deliveries** in GitHub. Use the same endpoint for each repository in the allowlist. [GitHub setup](https://docs.github.com/en/webhooks/using-webhooks/creating-webhooks)

One instance sends every tracked project to the configured destinations. Run separate instances for projects that need different channels or audiences. Keep private repository updates in channels or inboxes authorized to see their commit subjects.

## Failed deliveries

The server saves each accepted push before replying to GitHub. It retries destinations that fail. After retries are exhausted, fix the destination and redeliver the push from GitHub. Successful destinations are tracked individually, so a retry normally skips them. A crash after a provider accepts a message but before the receipt is written can cause a duplicate. Use one server process per database.

## Tests

```sh
python3 -m unittest discover -s tests -v
```
