# Psycho TV for Home Assistant: rules for agents

Home Assistant integration `psychotv` (Python), installed from Home Assistant's Marketplace (HACS). It talks to the Psycho TV launcher (a separate, private repo) as described in `docs/protocol.md`.

- **This repo is public.** Nothing from anyone's home may be in it, also not in tests, screenshots, commit messages or history: no real addresses, host names, device names, tokens, keys or webhook ids. Examples use `192.0.2.x` and made-up names. Don't describe the launcher's source code.
- `docs/protocol.md` and `docs/protocol-vectors.json` are shared with the launcher. Don't change them on your own: a change needs the user's agreement and the same change there.
- Never connect to a real Home Assistant or a real TV unless the user asks. Test with `pytest` and the simulated TV.
- Never work on or commit to `main`. Branch `feat|fix|chore/<topic>`. Push, open pull requests and merge only when the user agrees.
- Texts in English (`translations/en.json`) and Hebrew (`translations/he.json`), kept in sync. No `strings.json`: current rules don't use it for custom integrations.
- Needs Home Assistant 2026.11 or newer.
