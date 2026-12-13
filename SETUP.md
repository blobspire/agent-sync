# Setting up agent-sync (instructions for an agent)

You're setting up agent-sync for a user so their Claude Code setup (skills, commands, agents, settings,
global instructions, notes) is shared across their computers through a private git repo. Work through the
steps in order. Run commands yourself where you can. When a step needs the user's hands (a login, a
password, choosing a name), tell them exactly what to run and wait.

Ground rules:

- Ask before installing software, and before anything that needs `sudo`.
- Never put the config repo anywhere public. It holds the user's settings and notes.
- Don't edit `~/.claude.json`, and don't log in or answer trust prompts for the user.
- Use `--dry-run` first and show the user what will change before running for real.

## 1. Install agent-sync

```bash
if [ -d ~/.local/share/agent-sync/.git ]; then
  git -C ~/.local/share/agent-sync pull --ff-only
else
  git clone https://github.com/blobspire/agent-sync ~/.local/share/agent-sync
fi
~/.local/share/agent-sync/install.sh
agent-sync --version
```

## 2. Git access to the config repo

The config repo is private, so git on this machine needs credentials for it. With GitHub, the simplest
is the GitHub CLI: the user runs `gh auth login`, then `gh auth setup-git`. Check with
`git ls-remote <repo-url>`.

## 3a. First machine: create the config repo

Ask the user for a short name for this computer (e.g. `laptop`) and create an **empty private** repo
(`gh repo create agent-config --private`). Then:

```bash
agent-sync new --host laptop --remote <repo-url> --dry-run
```

Go through the list with the user, since everything under "would share" is pushed. Anything listed as
"look like secrets" or under "would stay on this machine" stays out of the repo, but the scan misses some
secrets, so look at the files too. Then run it without `--dry-run`. It moves the current skills, commands and
agents into the repo, links them back, copies the settings to `hosts/laptop.json`, moves the CLAUDE.md text to
`hosts/laptop.md`, and pushes.

Settings and instructions are still the laptop's own at this point. To share them, ask the user which ones
belong on every machine, then:

- Run `agent-sync settings factor` to move all settings into `settings/base.json`, and put the ones only this
  machine needs back under `"settings"` in `hosts/laptop.json`.
- In `~/.claude/agent-config`, move the rules that hold everywhere from `hosts/laptop.md` to `CLAUDE.md`.
- Run `agent-sync`.

## 3b. Another machine: join the existing config repo

Pick a name that isn't in the repo's `hosts/` yet. If this same computer was set up before (a reinstall), use
its old name and add `--same-machine`.

```bash
agent-sync init <repo-url> --host desktop --adopt --dry-run
```

Show the user the plan:

- `replace local copy with link (local copy differs; backed up)`: this machine has its own version of a
  shared skill. Compare them first. If the local one is better, either rerun with `--prefer local`, or merge
  the improvements into the repo version after installing.
- `adopt into repo`: a skill only this machine had will now be shared with every machine.
- `this machine would get shared settings it didn't have: ...`: these come from `settings/base.json`. To keep
  one off here, set it to `null` in this host's overlay after installing.
- `settings.json: would change ...`: with `--adopt`, only those and agent-sync's own SessionStart hook.

Then run it for real (without `--dry-run`).

## 4. Fill the gaps

```bash
agent-sync doctor
```

`FAIL` lines name hook scripts, status-line commands, plugins, or `requires` entries this machine lacks.
Install them (ask first), or, if a setting doesn't apply on this machine, override it in this host's
overlay (`hosts/<host>.json`, `"settings": {"key": null}` deletes a key) and run `agent-sync`.

## 5. Turn on automatic syncing

```bash
agent-sync timer install
agent-sync status
```

If a permission system blocks installing a background service, give the user the command to run
themselves.

## 6. Confirm

- `ls -l ~/.claude/skills` shows links into `~/.local/share/agent-config`.
- `agent-sync doctor` has no `FAIL` lines.
- Edit nothing else by hand: from now on, change shared things in `~/.claude/agent-config/` (or through
  the links) and run `agent-sync`.
