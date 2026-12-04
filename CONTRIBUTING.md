# Contributing to Cortex

Thanks for wanting to help. Cortex is two Python files and a folder of demo notes, so it is easy to read all of it before you change it.

## Run the tests

```bash
python3 brain.py --check
python3 brain_app.py --check
```

Both should end in `OK`. They build throwaway databases and never touch your own. Please run them before you open a pull request.

## Ground rules

- **Standard library only.** No pip installs. If Python ships it, we can use it.
- **Local only.** No network calls, no analytics, no accounts. The app page loads no outside scripts or fonts, and the check fails if it does.
- **Notes are read, never written.** Cortex must never change a file in the notes folder.
- **Invented data only.** The demo notes are fiction. Never commit real names, emails or phone numbers.
- **Ranking changes come with a check.** If you change `ask()`, add an assert that shows what got better.
- **Small pull requests.** One change, described in plain words, with what you tested.

## Things we would like help with

- A call graph for code. Today the map is file level: symbols are indexed and imports are edges, calls between functions are not.
- A real layout for big maps. Above 6,000 nodes the map is a static cluster layout. A simulation in a worker would bring the physics back.
- Signed builds, an Intel Mac build, and testing the Windows and Linux apps on real machines.
- More languages for symbol and import detection (see `SYMBOL` and `IMPORT` in `brain.py`).
- More link styles: block references, embeds, tags as nodes.
- Faster first ingest on very large vaults.
- Keyboard navigation and screen reader labels in the app.
- A light theme.
- Recall quality: more question shapes, better evidence sentences.

## Reporting a bug

Open an issue with your Python version, your OS, the command you ran and what happened. If recall gave a bad answer, the question and the note you expected are the most useful things to include.

## Sending a change

1. Fork the repo and make a branch.
2. Make the change and add or update a check.
3. Run both checks. If you changed the app page or the demo notes, run `python3 site/build_demo.py` too.
4. Open a pull request.

By contributing you agree that your work is released under the MIT license in this repo.
