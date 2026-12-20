# Cortex

Your notes, as a brain you can ask.

**[Try the live demo](https://jamitheone.github.io/cortex/)** — no install, runs in the browser on 30 demo notes. Add it to your home screen to keep it.

![Cortex neural view recalling an answer from the demo notes](site/cortex-demo.png)

Cortex turns a folder of notes, docs and code into a searchable, living map. It reads the `[[links]]` between your notes and the imports between your source files, finds the people in them, and answers questions with the file that actually says it. It runs on your own machine, needs no account, and is plain Python with no dependencies. It works the same on macOS, Windows and Linux.

- `brain.py` builds a SQLite + FTS5 index of the folder and ranks answers.
- `brain_app.py` serves a local page with a neural view of the whole graph, plus search, note and people pages.
- `notes/` is a demo set of 30 invented notes, so the first run shows something alive.

There is no node limit. Every file is on the map. Measured on one laptop: 80,000 notes index in 38 seconds, a question comes back in about half a second, and the full map (80,000 nodes, 210,000 edges) draws in under 10 ms a frame. A real repo of 8,500 files indexes in 9 seconds.

## Run it as an app

Download the build for your system from [Releases](https://github.com/Jamitheone/cortex/releases), open it, and Cortex comes up in your browser on the demo notes. Click **Open folder** to point it at your own. It remembers the folder next time, and **Quit** stops it.

- **macOS (Apple silicon):** unzip `Cortex-mac-apple-silicon.zip` and open `Cortex.app`.
- **Windows:** run `Cortex-windows.exe`.
- **Linux:** unpack `Cortex-linux-x86_64.tar.gz` and run `./cortex`.

The builds are not code signed yet, so the first launch shows a warning. On macOS, right-click the app and choose Open (or allow it under System Settings, Privacy & Security). On Windows, choose More info, then Run anyway. If you would rather not, run it from source, it is the same app:

```bash
python3 brain_app.py --app
```

In app mode the index lives in `~/.cortex`, one small database per folder. Your folder is only ever read.

## Quickstart

```bash
git clone https://github.com/Jamitheone/cortex && cd cortex
python3 brain.py ingest
python3 brain_app.py
```

Open http://127.0.0.1:5871. Type a question in the box and press Enter to watch it recall. Try `when does the Lichen Atlas go to press` or `who is Marisol Quenby`.

Needs Python 3.9+ with the standard `sqlite3` module (FTS5 is built in on current macOS, Linux and Windows builds).

## Point it at your own folder (Obsidian vault, docs, or a code repo)

```bash
python3 brain.py --notes ~/Documents/MyVault --db ~/.cortex/vault.db ingest
python3 brain_app.py --notes ~/Documents/MyVault --db ~/.cortex/vault.db
```

Or set `CORTEX_NOTES` and `CORTEX_DB` once. Defaults are `./notes` and `./cortex.db`.

- Cortex reads notes and docs (`.md`, `.txt`, `.rst`, `.org`) and source code (Python, JavaScript, TypeScript, Go, Rust, Java, Kotlin, Swift, Ruby, PHP, C, C++, C#, shell, SQL, HTML, CSS and more) and never writes to the folder.
- Dot folders (`.obsidian`, `.git`), `node_modules`, virtual environments and files over 512 KB are skipped. Patterns in a `.gitignore` or `.cortexignore` at the top of the folder are honoured.
- For code, the functions, classes and types a file defines are indexed by name, so `where is parseInvoice defined` finds the file that defines it. Imports between files become edges. The map is file level: it does not trace calls between functions.
- `[[Note Name]]`, `[[note-name|alias]]`, `[[note#heading]]` and `[text](note.md)` links all become edges. Matching ignores case, spaces, dashes and underscores.
- A note is a person if its frontmatter says `type: person`. `name`, `role`, `org` and `aliases` are used for the people page and for "who is" questions. Without any, you still get notes, links and recall.
- A frontmatter `description:` line is indexed as a short fact about the note, and `name:` (or the first `# heading`) is its title.
- The app picks up edits live: when a file changes it syncs and the new node lights up. `python3 brain.py sync` does the same from the command line.
- `--scrub` (or `CORTEX_SCRUB=1`) redacts phone numbers and emails in everything the app shows. Handy if you screen share.
- `--host` and `--port` change where the app listens. It binds to 127.0.0.1 by default, so only your machine can reach it.

Commands: `ingest` (full rebuild), `sync` (only changed files), `ask "question"`, `search "words"`, `stats`, `--check`.

## How recall scoring works

`ask()` in `brain.py` is a small, readable ranker. No embeddings, no model, no network.

1. **Terms.** The question is lowercased, stop words are dropped, and capitalised words after the first (names, acronyms) count double.
2. **Candidates.** SQLite FTS5 runs BM25 over passages (notes are cut into 350 to 900 character windows) and over each note's `description`. Title and file name columns weigh six times the body.
3. **Re-score per note.** Each candidate's score is multiplied by:
   - a location prior (see `PRIOR` in `brain.py`; journal and daily notes mention far more than they define, so they are down-weighted, more so for "who is" questions),
   - `(0.35 + coverage)^2`, where coverage is the IDF-weighted share of question terms found in the note and in its best passage,
   - `1 + 2 x slug match`, so a note named after the thing you asked about wins,
   - a 1.5 boost for notes under `people/`, `contacts/`, `clients/` or `team/` when the question names them.
4. **"Who is" questions.** If the question names a person (or an alias), their card from frontmatter comes first, then the best notes that mention them.
5. **Evidence.** For each source, the best sentences are chosen by IDF-weighted hits, with a bonus for numbers on price questions and for dates on "when" questions. That is what you see as the snippet.

The scores that come back are the same ones the neural view uses to decide how brightly each note lights up during a recall. Tune `PRIOR`, `EXCLUDE` and the small synonym table `SYN` to fit your own vault.

## Tests

```bash
python3 brain.py --check
python3 brain_app.py --check
```

Both build throwaway databases (your real one is never touched), then run against the bundled demo notes: ingest, search, links, mentions, code symbols and imports, ignore files, incremental sync, ranking, every API route, and the scrub option.

## Build the app yourself

```bash
pip install pyinstaller
pyinstaller --windowed --name Cortex --add-data notes:notes brain_app.py
```

PyInstaller is only the wrapper. The app inside is still plain Python with no dependencies.

## Layout

```
brain.py        store, ingest, sync, ranking, CLI
brain_app.py    local web app and JSON API (stdlib http.server), one self-contained page, `--app` mode
notes/          demo corpus, 30 invented notes
site/           showcase page (cortex.html) and build_demo.py, which bakes the demo graph into site/demo.html
.github/        runs both self-tests on macOS, Windows and Linux, and builds the downloads on a version tag
```

## Privacy

Everything stays on your machine. The page loads no external scripts, fonts or images, and `brain_app.py --check` fails if that ever changes. Cortex makes no network requests of its own. The app listens on 127.0.0.1 only, refuses requests that arrive under another site's name, and only its own page can change which folder is open.

## Contributing

Help is welcome. See [CONTRIBUTING.md](CONTRIBUTING.md) for the ground rules and a list of things we would like help with.

## License

MIT. See `LICENSE`.
