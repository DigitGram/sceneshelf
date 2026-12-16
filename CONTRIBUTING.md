# Contributing to SceneShelf

Thanks for wanting to help. Bug reports, ideas and code are all welcome.

SceneShelf is a work in progress: things still change quickly, so please check the newest `edge` image before you report a bug.

- **Found a bug or have an idea?** Open an issue with one of the templates. Please search the existing issues first.
- **A question, or something that is not a bug?** Start a discussion.
- **Code:** please open an issue before a big change, so we agree on the direction first. Small fixes can go straight to a pull request.

## Before you send a pull request

```sh
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
python -m pytest -q tests/
```

The tests must pass (CI runs the same). A change that touches files on disk goes through `SafeFS` in `src/sceneshelf/library/safefs.py`: SceneShelf never deletes or overwrites a user's file, it moves it to the trash folder.

Please keep one change per pull request and write commit messages as [Conventional Commits](https://www.conventionalcommits.org/) (`fix: ...`, `feat: ...`, `docs: ...`).

By contributing you agree that your work is published under the project's license (GPL-3.0-or-later).
