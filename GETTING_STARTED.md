# Getting Started — the no-experience guide

This is the hand-holding version. If you've never used Docker, Postgres, or
Fluent Bit, start here. Copy-paste the commands exactly. After each step there's
a **"You should see"** so you know it worked.

For the dense reference version, see [README.md](README.md).

---

## 1. What does this thing even do?

Your Rails app writes log files. When something breaks, an error (an
"exception") gets written there, often buried in thousands of normal lines.

`log-analyzer` reads those log files, finds the errors, **groups identical errors
together** (so 500 copies of the same bug show up as one item with a count of
500), stores them in a database, and every so often writes a short summary. It
can optionally post that summary to Slack and use a local AI to explain what's
going on.

It runs entirely on your own machine. Nothing is sent to the cloud.

That's it. You don't need to understand the internals to run it.

---

## 2. What you need

Just **one** thing for the easy path:

- **Docker Desktop** — download from <https://www.docker.com/products/docker-desktop/>,
  install it, and **open it** (the whale icon should be running).

That's all. You do **not** need to install Python, Postgres, Ruby, or anything
else — Docker brings its own copies in self-contained boxes called "containers".

To check Docker is ready, open a terminal and run:

```bash
docker --version
```

**You should see** something like `Docker version 29.x.x`. If you get
"command not found", Docker isn't installed or isn't running yet.

---

## 3. Start it (3 commands)

Open a terminal, go into this project's folder, and run:

```bash
cd path/to/log-analyzer      # the folder with docker-compose.yml in it
cp .env.example .env         # creates your settings file (defaults are fine)
docker compose up -d --build
```

The first run takes a few minutes (it's downloading and building things). The
`-d` means "run in the background".

**You should see** a list ending with lines like
`Container log-analyzer-fluent-bit-1  Started`. No big red errors.

> The project ships with a few **example log files** (in `sample-logs/`) that
> already contain some errors, so you'll see results immediately without having
> to point it at a real app yet.

---

## 4. Did it work? (check in 2 ways)

### a) Watch the workers

```bash
docker compose logs scheduler
```

**You should see** a line like:

```
aggregate: events=8 groups=6 alerts_sent=0
```

That means it read 8 error occurrences and grouped them into 6 distinct problems.

### b) Look at the actual results

```bash
docker compose exec postgres psql -U loganalyzer -d loganalyzer \
  -c "SELECT exception_class, severity, total_count FROM exceptions ORDER BY severity DESC;"
```

**You should see** a little table like:

```
        exception_class         | severity | total_count
--------------------------------+----------+-------------
 ActiveRecord::StatementInvalid | critical |           1
 Redis::CannotConnectError      | critical |           1
 Nginx::TLSError                | critical |           1
 NoMethodError                  | warning  |           2
 Nginx::ConnectionRefused       | warning  |           2
 RuntimeError                   | warning  |           1
```

🎉 That's the whole system working: errors from Rails, Sidekiq, and Nginx logs,
grouped and graded by severity. `total_count` is how many times each happened.

---

## 5. Point it at YOUR app's logs

Right now it's reading the bundled examples. To read your real logs, tell it
where they are. Edit the `.env` file and set `APP_LOG_DIR` to the folder that
contains your log files:

```bash
# in .env
APP_LOG_DIR=/var/www/myapp/current/log
```

The tool expects these filenames in that folder (the defaults Rails/Sidekiq/Nginx
use). If yours differ, edit `deploy/fluent-bit.docker.conf` and change the
`path` lines:

- `production.log`  (Rails)
- `sidekiq.log`     (Sidekiq)
- `nginx-error.log` (Nginx — you may need to copy/symlink your real
  `/var/log/nginx/error.log` here, or edit the path)

Then restart:

```bash
docker compose up -d
```

**You should see** new rows appear in the table from step 4b within a minute or
two (as long as your logs actually contain errors).

> **Nothing showing up?** Your logs might just not have errors yet (good news!),
> or the filenames/paths don't match. See troubleshooting below.

---

## 6. The AI is already on — what to know

The local AI is part of the stack you started in step 3. It runs entirely on your
machine; nothing leaves it.

The **first** boot quietly downloads an AI model (~5 GB — this takes a while and
needs disk space). While it's downloading, your summaries are written by a
simple built-in rule (you'll see `source=fallback` in the logs). Once the
download finishes, it switches to the AI on its own — no action needed.

To check the model finished downloading:

```bash
docker compose logs ollama-init      # "success" near the end = ready
```

**Don't want the AI** (e.g. on a small laptop)? Turn it off like this:

```bash
# in .env
OLLAMA_ENABLED=false
```
```bash
docker compose up -d --scale ollama=0 --scale ollama-init=0
```

Everything else keeps working — you'll just get the simple rule-based summaries.

**Want a smaller/faster model?** Set `OLLAMA_MODEL=qwen2.5:3b` (or
`llama3.2:3b`) in `.env`, then `docker compose up -d`.

---

## 7. (Optional) Get alerts in Slack

1. Create a Slack "Incoming Webhook" (Slack → your workspace → Apps → Incoming
   Webhooks → Add → copy the URL).
2. Put it in `.env`:

```bash
# in .env
SLACK_ENABLED=true
SLACK_WEBHOOK_URL=https://hooks.slack.com/services/XXX/YYY/ZZZ
```

3. Restart: `docker compose up -d`.

Now you'll get a message when a new serious error appears or an error suddenly
spikes, plus a periodic summary.

---

## 8. Everyday commands (cheat sheet)

```bash
docker compose ps                 # are the boxes running?
docker compose logs -f scheduler  # live view of the aggregate/analyze worker
docker compose logs -f fluent-bit # live view of log shipping ("HTTP status=200" = good)
docker compose stop               # pause everything (keeps your data)
docker compose start              # resume
docker compose down               # stop and remove the containers (keeps data in volumes)
docker compose down -v            # ⚠️ also delete ALL stored data and start fresh
```

Force an immediate analysis instead of waiting for the timer:

```bash
docker compose exec ingest log-analyzer aggregate
docker compose exec ingest log-analyzer analyze
```

---

## 9. "It's not working" — plain-language fixes

| What you see | What's wrong | Do this |
|--------------|--------------|---------|
| `docker: command not found` | Docker isn't installed/running | Install Docker Desktop and open it. |
| `Cannot connect to the Docker daemon` | Docker Desktop isn't running | Open the Docker Desktop app, wait for the whale to settle. |
| Step 4 table is empty | No errors in the logs yet, or wrong paths | Check your log files actually contain errors; verify `APP_LOG_DIR` and the `path` lines in `deploy/fluent-bit.docker.conf`. |
| `port is already allocated` | Something else uses that port | You probably don't publish ports by default; if you edited compose to add one, change it. |
| Fluent Bit logs show errors | Log path inside the container is wrong | Make sure `APP_LOG_DIR` points to a folder that really has the files. |
| AI summary says "fallback" | Model still downloading, or the AI is off | Wait for the first model download to finish (`docker compose logs ollama-init`); it then switches to the AI automatically. |

To start completely over (wipes stored errors):

```bash
docker compose down -v
docker compose up -d --build
```

---

## 10. Word glossary

- **Container** — a self-contained box Docker runs a program in. You don't manage
  what's inside; you just start/stop it.
- **Exception / error** — something that went wrong in the app, written to a log.
- **Ingest** — reading log lines in and saving the errors.
- **Fingerprint** — a code that's identical for identical bugs, so they group
  together (a different user id or line number doesn't split them apart).
- **Aggregate** — counting and grouping; "you have 500 of error X this hour".
- **Severity** — how bad: `info` < `warning` < `critical`.
- **Spike** — an error suddenly happening a lot more than before (often a sign a
  bad deploy just went out).
- **Postgres** — the database where everything is stored.
- **Fluent Bit** — the tool that watches your log files and feeds new lines in.
- **Ollama** — the local AI engine that writes the summaries (runs on your
  machine; can be turned off on small hosts).

---

Stuck on something this guide doesn't cover? The [README](README.md) has the full
details, the configuration reference, and a deeper troubleshooting table.
