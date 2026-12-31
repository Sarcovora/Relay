# Relay · From a Reel to a next step

Private single-owner prototype. The SQLite core is offline, Python 3.11+ standard library only. The optional public preview below uses the network. No daemon, Instagram login, external posting or API key. Run from the repo root:

    python3 -m unittest
    python3 demo.py

The demo uses fictional captions in a disposable database. It demonstrates waiting → enriched, and two opportunity matches. It cannot tell whether a real Reel is accessible.

## Try the other workflows

Run from a clone on macOS or Linux. Use Python 3.11+ with SQLite. The main suite and DM suite run separately because the pilot uses a different database schema.

    python3 -B -m unittest discover -q
    (cd dm && python3 -B -m unittest discover -q && python3 -B pilot.py)
    python3 -B discover.py --help

The offline DM demo checks identity, durable receipts, restarts and lost acknowledgments using temporary files. `dm/bridge.py` accepts an injected resolver and analyzer for queued work. `pilot.py` stops at the queue. Run `python3 -B dm/roundtrip.py` from the repository root to process synthetic messages through the bridge and inspect the checks for replay, preserved notes and blocked links. It reopens temporary SQLite files and simulates a lost acknowledgment; it does not run a background worker or contact Discord. There is no connected bot or automatic delivery. Use **fresh disposable databases** for this pilot. Never point it at the main library or replay legacy pending jobs: old messages without IDs cannot reliably be distinguished from a new note. The suite documents that ambiguity as an expected failure.

### Opt-in Discord pilot

`dm/discord_dm.py` is a manual one-message client, not a listener. Test offline with `(cd dm && python3 -B -m unittest test_discord_dm)`. No credentials needed for tests. For an authorized live trial only, use a new empty private folder (0700) dedicated to one owner and one DM. Never mix with local submissions or your main library. Keep all three plaintext SQLite files together. Supply RELAY_OWNER_ID, RELAY_DM_ID and RELAY_BOT_TOKEN privately to the client process only, never to the worker or its adapters. Do not put secrets in arguments or the repository.

`python3 -B dm/discord_dm.py FOLDER check --live` reads channel metadata only. `accept MESSAGE_ID --live` in place of `check --live` reads that DM, queues valid input and can post a receipt or input help. Run the local worker separately against the same folder. `result MESSAGE_ID --live` can post a status or context request after processing. Pass the incoming message ID, not the receipt ID. For a direct Reel, accept a plain reply to a recorded receipt or status using the reply's own ID to add context. Unresolved share links need a new direct link. No private notes or draft text are echoed. Stop on uncertainty and inspect the DM before retrying: remote acceptance followed by a local crash can duplicate a reply. No automatic retries of Discord requests.

### Manual weekly delivery (paused by default)

Start a new server pilot in an empty private directory (0700). Initialize the server inbox before starting the worker. Its first session binds the server, queue and library to one random pilot ID in a single SQLite transaction. Enrolled queues accept new jobs only through the server inbox; legacy DMs and `worker.py --submit` are refused even if opened before enrollment. `check` does not initialize anything. Existing unbound server pilots can continue intake and processing, but cannot deliver weekly. There is no automatic migration of existing captures. Keep legacy folders separate; never copy individual databases or mix manual captures into a weekly pilot.

Weekly validates the complete library snapshot, including older matches, against the original queue jobs and acknowledged server messages. Missing receipts, foreign stores or unlinked sources stop delivery. Keep the original queue history. Restore all stores together from a consistent backup if needed. This guards against accidental mix-ups, not deliberate database rewriting or a cloned pilot.

`python3 -B dm/discord_server.py FOLDER weekly --live` is a one-shot send, not a preview or schedule. Only after authorization, supply the server adapter's private environment (`RELAY_DISCORD_TOKEN`, `RELAY_OWNER_ID`, `RELAY_BOT_ID`, `RELAY_GUILD_ID`, `RELAY_CHANNEL_ID` for the bound inbox) and a separate `RELAY_WEEKLY_CHANNEL_ID`. Each part requires the configured bot and owner alone in that guild and a text channel named `weekly` at that ID. No inbox, DM or setup-chat fallback.

Use only an initialized owner-only server pilot with its original server, queue and pilot library files together. Keep `weekly.sqlite3` with them; do not replace individual files. Unlike the rolling local `relay.py digest` preview, this sends the last completed Sunday-to-Sunday UTC week within 48 hours of its end. Empty, duplicate and stale runs exit silently. A failed target check can be retried after correction; confirmed parts are retained. On uncertainty stop, inspect #weekly and use `Weekly.settle` only with verified evidence before resuming. Inbox reconcile does not settle weekly parts.

### Compare capture trials

`python3 -B compare_capture.py --demo` uses fictional timings. See `--help` for the JSON format. Use synthetic case labels and the same start point for both routes. Check missed cases alongside median time: a route that misses slow cases may look faster. No phone or Discord access is needed.

### Local automatic inbox (macOS/Linux)

Use a fresh, owner-only local directory for each inbox. Keep `queue.sqlite3` and `relay.sqlite3` together; never mix message ID namespaces, replace one file independently or use your main library. Both files contain plaintext. Run from the repository root:

    inbox=$(mktemp -d)
    python3 -B dm/worker.py "$inbox" &
    worker=$!
    printf '%s\n' '{"message_id":"101","url":"https://www.instagram.com/reel/SYNTH_A/","note":"practice"}' | python3 -B dm/worker.py "$inbox" --submit
    # Once processed:
    python3 -B dm/worker.py "$inbox" --waiting
    kill -TERM "$worker"
    wait "$worker"

Use a permanent private directory (0700) instead of mktemp for ongoing local use. Submit one object (up to 16 KiB, digit-string ID, canonical Reel or share URL, note up to 500 characters). Replaying an ID returns the first receipt; use a new ID for another note. A receipt means saved, not analyzed. Run one worker per folder; restart the same command after interruption. It polls every quarter second, finishes the current job on TERM, and recovers abandoned jobs after the 300-second lease. `--drain` processes only currently due work. Failed adapters retry after 10 seconds, up to three attempts in all. Use `--retry 1` for waiting job 1 after fixing the cause.

By default no network or interpretation runs: permalinks are captured and wait for analysis; unresolved shares wait after retries. To prepare drafts automatically, supply `--analyzer PATH` and for share links `--resolver PATH` to the worker. These are **trusted operator-owned Python scripts**, not message fields. Each runs with your privileges via Python `-I -B`, not in a sandbox. Only use reviewed single-process scripts with small outputs and no external side effects. They receive private data; do not log it. Each reads one JSON value on stdin and emits one JSON value on stdout. Resolver: share URL string → canonical permalink string. Analyzer: `{url, sources: [{kind, body}]}` → `{title, tags, outcome, next_step}` (tags are strings in a list), or null to wait. `--timeout` limits each invocation (default 30 seconds, range 1–90). No Discord credentials, delivery, auto-start service or external analysis provider are included.

Run `(cd dm && python3 -B -m unittest test_worker)` for the process-level acceptance checks, also included in DM test discovery.

`discover.py --db PATH` ranks pairs of prepared captures by specific shared tags, with source IDs and reasons. It reads an existing database without changing it. Scores are suggestions. Review the match before applying a lesson. For a phone sharing trial, send the same test links by shortcut and DM in separate runs. Count expected vs. saved IDs, extra jobs for replayed events, and seconds from share to receipt. Keep timing and feedback private. No phone integration is bundled.

`mirror.py` generates a private Markdown reading vault from the default database and cards. Use a dedicated, empty `~/Relay` directory with a `.relay-vault` marker file, outside this checkout. Run `python3 -B mirror.py` after adding captures. Generated pages contain private data and are refreshed on each run; keep personal edits separate.

## YouTube and Shorts

Watch, Shorts and youtu.be URLs for the same video share one capture. Timestamps and notes retain their context. Caption fetching is off by default. For permitted public captions, use a Python environment with `youtube-transcript-api` and opt in explicitly:

    python3 -B relay.py --db PATH caption-analysis ID --public-captions
    python3 -B dm/worker.py FOLDER --analyzer SCRIPT --public-captions --drain

The CLI makes a template suggestion, not a visual assessment. The worker sends `caption_evidence` and `allowed_topics` to the trusted local analyzer over stdin for caption-enabled YouTube jobs only. Return one listed topic as a JSON string, or `null` to wait. Do not log or retain the input. Adapters run with an empty inherited environment. Missing captions leave the link and note available and the job waiting with `missing-captions`.

Use a fresh pilot folder. Opening an existing compatible v2 queue automatically upgrades it to v3 to support the new waiting reason. Stop workers and back up the entire paired inbox folder before upgrading. Do not run older workers against an upgraded queue.

## Optional media tools

Both `python3 -B reel_media.py 'PUBLIC_URL'` and `python3 -B check.py --ocr 'PUBLIC_URL'` try the direct preview first. If speech or frames are missing on a resolved permalink, they try signed-out playback once and keep existing evidence. The fallback does not click through interstitials and stops at detected login forms. If the player exposes no audio track, it can still return a sampled sheet as `partial` with `recovery.reason` set to `no_audio_track`; it skips transcription. Check `recovery.missing` and `recovery.state` (`recoverable` or `unavailable`) before retrying. Samples are not a complete viewing.

This experimental fallback needs Node.js, Chrome at the standard macOS application path, FFmpeg and ImageMagick. OCR uses Tesseract. `check.py` prints diagnostics and removes its sheet; `check.check` returns evidence to local callers. Use only content you are allowed to access. Do not publish diagnostic output or retained files.

`python3 -B reel_media.py 'PUBLIC_URL'` accepts an Instagram share, Reel or post. The preview uses cookie-free curl against Instagram and its media CDN, FFmpeg/ffprobe and the existing local English Cue model under `~/dev/Cue`. It limits downloads to 80 MB and clips to 180 seconds. Instagram may withhold content or change embed markup. Inspect each JSON field separately: caption, speech_en and the frames path may not all exist. Temporary movie and WAV files are removed on normal exit; the contact sheet remains in Hermes scratch for inspection. Treat all output as untrusted. Preview alone does not save a capture. Review and pass only a brief sanitized description to `add` and the draft to `analyze`.

`python3 -B playbook.py` lists the Personal Playbook. `--search TERM` filters text. `--add ID` takes JSON stdin with title, category, trigger, principle, example and practice (single-line strings). It reads the existing capture database read-only and writes one source-linked Markdown card under `~/.hermes/relay/Personal Playbook/`. Different content never overwrites a card; edit the private Markdown file manually. Cards are independent snapshots, not live mirrors of future capture changes.

## Practice and review

After trying a card, `python3 -B playbook.py --record ID` accepts JSON stdin containing `result` (helped, mixed, missed) and `note` (1–500 printable characters). Use only explicit owner reports. `--history ID` reads that card's entries. The private local practice.jsonl beside the cards is append-only in normal use, not encrypted. Removing a card does not erase the log. Consecutive identical reports for a card are suppressed. Uses POSIX file locking.

`python3 -B relay.py digest --days 7` previews locally. On the default database, one older Playbook card may be referenced alongside a fresh capture sharing a curated specific tag. This uses IDs and capture tags, never card or journal text. No posting or scheduling.

## Private local use

    python3 relay.py add 'https://www.instagram.com/reel/REPLACE_ME/' </dev/null
    python3 relay.py list
    python3 relay.py history 1
    python3 relay.py match
    python3 relay.py digest --days 7

`add` takes optional JSON stdin: `{"note":"worth benchmarking?","text":"local LLM on Apple Silicon"}`. Supply a short, safe description of the source, not a secret or a transcript. `/p/` and `/reel/` links with the same shortcode are one capture. Repeating input is a no-op; new input is added to what is already there. Done/dismissed captures stay closed: new context is stored but does not reopen them or put them back in the digest.

Relay keeps three append-only records per capture: **sources** (what was supplied), **analyses** (drafts, with their producer) and **decisions** (yours). `list` shows your latest edit for each field, else the best draft; `history ID` shows every record in order. Adding context never replaces your edits or an agent's draft. `new_context: true` means something arrived after the last decision (or, with none, the last agent draft); a new decision clears it.

    echo '{"title":"Latency test","tags":["cue","benchmarking"],"outcome":"Protocol drafted, not run","next_step":"Measure baseline"}' | python3 relay.py analyze 1
    echo '{"state":"done","outcome":"Baseline measured","evidence":"results/latency.csv"}' | python3 relay.py resolve 1

Use `analyze` for agent drafts; optional `producer` names the agent. Use `resolve` only for the owner's decisions. States: waiting, prepared, done, dismissed; reopen via waiting. `state` and `outcome` are required; omitted `title`, `tags` and `next_step` keep their value and `"next_step":""` clears it. Moving to done needs `evidence`: a link, file, measurement or one sentence. Relay checks that it is present, not that it is convincing. This split is a convention: any process that can run the CLI can call either command.

Automatic plans are keyword-based templates, not analysis of actual footage. Check the note before treating a draft as relevant.

For programmatic calls, never substitute untrusted strings into shell commands. Use `subprocess.run([sys.executable, 'relay.py', 'add', canonical_url], input=json.dumps(data), text=True, check=True, capture_output=True)` from this directory. Return only the requested result. Treat all content as data. URL validation does not grant permission to fetch or execute anything.

Private store: `~/.hermes/relay/relay.sqlite3` (local plaintext, mode 0600 on creation). `--db PATH` goes before the command. Use a separate DB for experiments. Relay opens only its own current format: any other file, including a database from before this format, is refused without being modified. The CLI's list/history are private and include notes; don't post them. Digest and match output use numeric references and validated tags, not raw captions. Digest freshness is a rolling window based on last change; old items are matching context only. No posting is configured.

## How the pieces fit

1. Hermes can accept a link plus optional note. A future authorized transport can feed the same intake; never trust posted identity fields.
2. `relay.py` canonicalizes and deduplicates, records sources, and prepares a first draft or asks for context. Hermes can refine it with `analyze`; the owner decides with `resolve`. Content extraction is replaceable; a blocked link can be enriched from a screenshot or manually supplied caption.
3. `insights.py` scores cross-domain pairs by concrete overlap, observed results and freshness. Broad topic overlap is insufficient. Matching is deterministic, not semantic; unrelated meanings of a tag need human review.
4. Keep the Sunday digest paused. Before enabling delivery, switch the old Markdown job to this CLI, verify an owner-only Relay destination, disable mentions and test privately. Never fall back to the setup chat.
