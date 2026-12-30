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

`discover.py --db PATH` ranks pairs of prepared captures by specific shared tags, with source IDs and reasons. It reads an existing database without changing it. Scores are suggestions. Review the match before applying a lesson. For a phone sharing trial, send the same test links by shortcut and DM in separate runs. Count expected vs. saved IDs, extra jobs for replayed events, and seconds from share to receipt. Keep timing and feedback private. No phone integration is bundled.

`mirror.py` generates a private Markdown reading vault from the default database and cards. Use a dedicated, empty `~/Relay` directory with a `.relay-vault` marker file, outside this checkout. Run `python3 -B mirror.py` after adding captures. Generated pages contain private data and are refreshed on each run; keep personal edits separate.

## Optional media tools

`python3 -B check.py --ocr 'PUBLIC_URL'` tries a signed-out browser when the direct preview is incomplete. This experimental fallback needs Node.js, Chrome at the standard macOS application path, FFmpeg and ImageMagick. OCR uses Tesseract. Use only content you are allowed to access. Inspect warnings and partial results: sampled frames are not a complete viewing. The CLI prints diagnostics; `check.check` returns the evidence to local callers. Do not publish diagnostic output or retained files.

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
