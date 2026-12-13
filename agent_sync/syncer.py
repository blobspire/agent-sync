"""apply (repo -> this machine) and sync (this machine <-> repo <-> remote)."""

from __future__ import annotations

import json
import os
import subprocess
import traceback
from typing import Dict, List, Optional, Set, Tuple

from . import claudemd, codex, jsonutil, links, scan, settings
from .context import KINDS, AgentSyncError, Context
from .gitops import Git, GitError
from .state import Backups, State, lock, log, now

DELETE_LIMIT = 20  # more deleted files than this in one sync is held for a human
LARGE_MB = 5
STALE_INDEX_LOCK = 600  # a git index.lock older than this is left over from a killed git
CONTENT_KINDS = KINDS + ("notes",)


# ---- apply --------------------------------------------------------------------------------------


def apply(
    ctx: Context, st: State, backups: Backups, adopt: bool = False, prefer: str = "repo", dry_run: bool = False
) -> List[str]:
    """Bring ~/.claude in line with the repo. Returns report lines; records problems in `st`."""
    lines: List[str] = []
    for problem in links.ensure_repo_link(ctx, dry_run):
        lines.append("! " + problem)

    # settings.json: capture local edits first so regenerating never throws them away
    try:
        local = None
        if adopt:
            secrets, received = settings.adopt(ctx, save=not dry_run)
            if dry_run:
                local = secrets
            if secrets:
                lines.append(
                    "settings: keeping on this machine only (look like secrets): "
                    + ", ".join(jsonutil.leaf_paths(secrets))
                )
            if received:
                lines.append(f"settings: this machine {'would get' if dry_run else 'gets'} shared settings it didn't "
                             "have: " + ", ".join(received))
        else:
            captured = settings.capture(ctx, dry_run)
            if captured:
                lines.append(f"settings: kept this machine's change(s) to {_short(captured)} (hosts/{ctx.host}.json)")
        changed = settings.write(ctx, backups, dry_run, local)
        if changed:
            verb = "would change" if dry_run else "updated"
            lines.append(f"settings.json: {verb} {_short(changed)}")
        st.close_problem("settings")
    except settings.Unreadable as exc:
        st.open_problem(
            "settings",
            f"{ctx.paths.tilde(exc.path)} isn't valid JSON ({exc.detail}), so agent-sync left "
            f"{ctx.paths.tilde(settings.settings_path(ctx))} as it was.",
            "Fix the JSON; the next sync picks it up.",
        )

    # skills, commands, agents
    actions = links.plan(ctx, adopt_all=adopt, prefer=prefer)
    lines += [("would " if dry_run else "") + a.describe() for a in actions if not a.is_problem]
    problems = [a.describe() for a in actions if a.is_problem] if dry_run else links.apply(ctx, actions, backups)
    if problems:
        st.open_problem("links", " ".join(problems))
        lines += ["! " + p for p in problems]
    else:
        st.close_problem("links")

    # CLAUDE.md
    doc_path = claudemd.path(ctx)
    try:
        notes = claudemd.apply(ctx, backups, adopt=adopt, dry_run=dry_run)
        lines += [("would: " if dry_run else "") + n for n in notes]
        st.close_problem("claude-md-broken")
    except claudemd.Broken as exc:
        st.open_problem(
            "claude-md-broken",
            f"{ctx.paths.tilde(doc_path)}: {exc}, so agent-sync left the file alone.",
            "Delete the damaged agent-sync marker lines (keep other tools' blocks intact); the next sync "
            "adds a clean block.",
        )
    extra = claudemd.outside_text(doc_path.read_text(encoding="utf-8")) if doc_path.exists() else ""
    if extra and not (adopt and dry_run):
        st.open_problem(
            "claude-md",
            f"{ctx.paths.tilde(doc_path)} has {len(extra.splitlines())} line(s) outside any managed block, "
            "so they don't reach your other machines.",
            f"Move them into {ctx.paths.tilde(ctx.paths.repo_link / 'CLAUDE.md')} (every machine) or "
            f"hosts/{ctx.host}.md there (this machine only), then delete them from {ctx.paths.tilde(doc_path)}.",
        )
    else:
        st.close_problem("claude-md")

    # Codex: the same instructions and skills, where Codex is installed and the manifest asks for it
    try:
        lines += codex.apply(ctx, st, backups, dry_run=dry_run)
        st.close_problem("codex")
    except Exception as exc:  # Codex's copy must never stop the sync itself
        st.open_problem("codex", f"Couldn't update Codex's copy of the setup ({type(exc).__name__}: {exc}).",
                        f"The traceback is in {ctx.paths.tilde(ctx.paths.state_dir / 'sync.log')}.")
        log(ctx.paths.state_dir, "codex step failed:\n" + traceback.format_exc())

    if backups.used and not dry_run:
        lines.append(f"backups: {ctx.paths.tilde(backups.root)}")
    return lines


def _short(paths: List[str], n: int = 6) -> str:
    return ", ".join(paths[:n]) + (f" +{len(paths) - n} more" if len(paths) > n else "")


# ---- what may leave this machine ----------------------------------------------------------------


GROUPED = ("skills", "commands", "agents", "notes", "hosts", "settings", "hooks", "bin")


def commit_message(host: str, pairs: List[Tuple[str, str]], first: bool) -> str:
    if first:
        return f"{host}: initial setup"
    groups = []
    for _, path in pairs:
        parts = path.split("/")
        groups.append("/".join(parts[:2]) if parts[0] in GROUPED and len(parts) > 1 else path)
    groups = jsonutil.unique(groups)
    summary = ", ".join(groups[:4]) + (f" +{len(groups) - 4} more" if len(groups) > 4 else "")
    return f"{host}: {summary}"


def _entries_by_kind(paths: List[str]) -> Dict[str, Set[str]]:
    out: Dict[str, Set[str]] = {k: set() for k in CONTENT_KINDS}
    for p in paths:
        parts = p.split("/")
        if len(parts) >= 2 and parts[0] in out and not parts[1].startswith("."):
            out[parts[0]].add(parts[1])
    return out


def outgoing_issues(git: Git, pairs: List[Tuple[str, str]], allow_deletes: bool, allow_large: bool, max_mb: float) -> List[str]:
    """Reasons to hold the staged changes instead of committing them."""
    issues = []
    findings = scan.scan_added_lines(git.staged_patch())
    if findings:
        issues.append("possible secrets: " + "; ".join(findings[:8]) + (" ..." if len(findings) > 8 else ""))

    # agent-sync's own JSON that doesn't parse would strip settings (or wedge the repo) on every machine
    # that pulls it. Other JSON (a skill's fixtures, JSONC with comments) is just content.
    bad_json = []
    for status, path in pairs:
        own = path == "agent-sync.json" or (path.endswith(".json") and path.split("/")[0] in ("settings", "hosts"))
        if own and status == "D" and path in ("agent-sync.json", "settings/base.json"):
            bad_json.append(f"{path} (deleted; it holds settings for every machine)")
        elif own and status != "D":
            try:
                text = (git.repo / path).read_text(encoding="utf-8")
                if text.strip() and not isinstance(json.loads(text), dict):
                    bad_json.append(f"{path} (must be a JSON object)")
            except (ValueError, OSError) as exc:
                bad_json.append(f"{path} ({exc})")
    if bad_json:
        issues.append("invalid JSON: " + "; ".join(bad_json))

    nested = git.staged_gitlinks()
    if nested:
        repo = "~/.claude/agent-config"
        issues.append(
            "folders with their own .git (they'd sync as empty submodules): " + ", ".join(nested[:5])
            + f". To share them as plain files: `git -C {repo} rm -r -q --cached <path>`, delete <path>/.git, "
            "then run agent-sync"
        )

    if not allow_deletes:
        deleted = [p for s, p in pairs if s == "D"]
        before = git.tracked_at_head()
        reasons = []
        if len(deleted) > DELETE_LIMIT:
            reasons.append(f"{len(deleted)} files")
        if len(deleted) >= 3 and len(deleted) * 2 > len(before):
            reasons.append(f"{len(deleted)} of {len(before)} files")
        had, has = _entries_by_kind(before), _entries_by_kind(git.tracked())
        for kind in CONTENT_KINDS:
            gone = sorted(had[kind] - has[kind])
            if len(gone) >= 2 and len(gone) * 2 > len(had[kind]):
                reasons.append(f"{len(gone)} of {len(had[kind])} {kind} ({', '.join(gone[:3])})")
        if reasons:
            issues.append("large deletion: " + "; ".join(reasons))

    big = [f"{p} ({size / 1048576:.1f} MB)" for p, size in git.staged_sizes() if size > max_mb * 1048576]
    if big and not allow_large:
        issues.append("large files: " + ", ".join(big[:5]))
    return issues


def unpushed_findings(git: Git) -> List[str]:
    """Secrets in commits about to be pushed, whoever made them: 'commit 1a2b3c4, skills/x/a.sh:12: GitHub token'.

    Only commits the remote doesn't have yet. In a merge, only lines that neither side had."""
    findings = []
    for sha, patches in git.unpushed_patches():
        per_parent = [scan.scan_added_lines(p) for p in patches]
        findings += [f"commit {sha}, {f}" for f in per_parent[0] if all(f in other for other in per_parent[1:])]
    return findings


# ---- sync ---------------------------------------------------------------------------------------


def _reload(ctx: Context, st: State) -> bool:
    try:
        ctx.reload()
        ctx.load_error = None
        st.close_problem("repo")
        return True
    except AgentSyncError as exc:
        ctx.load_error = str(exc)
        _open_repo_problem(ctx, st)
        return False


def _open_repo_problem(ctx: Context, st: State) -> None:
    st.open_problem(
        "repo",
        f"{ctx.load_error} Until it's fixed this machine doesn't commit or push; a fix pushed from another "
        "machine still lands here.",
        f"Fix it in {ctx.paths.tilde(ctx.paths.repo_link)} and run `agent-sync`.",
    )


def sync(ctx: Context, quiet: bool = False, allow_deletes: bool = False, allow_large: bool = False,
         accept_rewrite: bool = False) -> int:
    with lock(ctx.paths.state_dir, wait=not quiet) as got:
        if not got:
            if not quiet:
                print("agent-sync: another sync is running; try again in a moment.")
            return 0 if quiet else 1
        st = State(ctx.paths.state_dir)  # read under the lock, so a waiting run never saves stale state
        lines: List[str] = []
        failed = False
        try:
            if ctx.load_error:
                _recover(ctx, st, lines, accept_rewrite)
            if not ctx.load_error:
                _sync(ctx, st, lines, allow_deletes, allow_large, accept_rewrite)
            st.close_problem("error")
        except Exception as exc:  # any failure must become a visible problem, never a silent crash
            failed = True
            detail = str(exc) if isinstance(exc, (GitError, AgentSyncError, OSError)) else f"{type(exc).__name__}: {exc}"
            hint = f"Run `agent-sync` to see it; the traceback is in {ctx.paths.tilde(ctx.paths.state_dir / 'sync.log')}."
            if (ctx.repo / ".git" / "index.lock").exists():
                hint = (f"A git process left {ctx.paths.tilde(ctx.paths.repo_link / '.git/index.lock')}. If no git is "
                        "running there, delete it (agent-sync removes it itself once it is 10 minutes old). " + hint)
            st.open_problem("error", f"Sync failed: {detail}", hint)
            lines.append(f"! sync failed: {detail}")
            log(ctx.paths.state_dir, "sync failed:\n" + traceback.format_exc())
        finally:
            try:
                _notify(ctx, st)
            except Exception as exc:
                log(ctx.paths.state_dir, f"notify failed: {exc}")
            st.data["last_run"] = now()
            st.save()
            if lines:
                log(ctx.paths.state_dir, "\n".join(lines))
        if not quiet:
            for line in lines:
                print(line)
            for p in st.problems.values():
                print(f"! {p['message']}" + (f"\n  {p['hint']}" if p.get("hint") else ""))
            if not lines and not st.problems:
                print("up to date")
        return 1 if failed else 0


def _recover(ctx: Context, st: State, lines: List[str], accept_rewrite: bool) -> None:
    """The repo's own config files don't load: never commit or push, only take in what the remote has,
    so a fix made on another machine heals this one."""
    _open_repo_problem(ctx, st)
    git = Git(ctx.repo, ctx.git_name, ctx.git_email)
    if git.busy() or not git.has_remote():
        return
    _clear_stale_index_lock(ctx, git, lines)
    if _exchange(ctx, st, git, lines, accept_rewrite, recovering=True):
        _reload(ctx, st)


def _clear_stale_index_lock(ctx: Context, git: Git, lines: List[str]) -> None:
    lock_file = git.git_dir() / "index.lock"
    try:
        if now() - lock_file.stat().st_mtime > STALE_INDEX_LOCK:
            lock_file.unlink()
            lines.append("removed a stale .git/index.lock left by an interrupted git")
    except FileNotFoundError:
        pass


def _sync(ctx: Context, st: State, lines: List[str], allow_deletes: bool, allow_large: bool,
          accept_rewrite: bool) -> None:
    git = Git(ctx.repo, ctx.git_name, ctx.git_email)
    backups = Backups(ctx.paths.state_dir, ctx.paths.claude)

    busy = git.busy()
    if busy:
        st.open_problem(
            "conflict",
            f"A git {busy} is in progress in {ctx.paths.tilde(ctx.paths.repo_link)}, so syncing is paused.",
            f"Finish it (`git -C {ctx.paths.tilde(ctx.paths.repo_link)} status` shows what's left), then run `agent-sync`.",
        )
        lines += apply(ctx, st, backups)
        return
    _clear_stale_index_lock(ctx, git, lines)

    # 1. This machine's changes into the repo: adopt new skills, capture settings edits, commit.
    lines += apply(ctx, st, backups)
    pairs = git.stage_all()
    if pairs:
        issues = outgoing_issues(git, pairs, allow_deletes, allow_large, float(ctx.manifest.get("max_file_mb", LARGE_MB)))
        if issues:
            git.unstage()
            st.open_problem(
                "held",
                "Local changes were NOT synced: " + " | ".join(issues) + ".",
                "Fix what's listed (secrets belong in your shell's environment or a secret manager). If deletions or "
                "large files are intended, run `agent-sync --allow-deletes` / `--allow-large`.",
            )
            return
        first = not git.has_commits()
        git.commit(commit_message(ctx.host, pairs, first))
        lines.append(f"committed {len(pairs)} change(s): {commit_message(ctx.host, pairs, False).split(': ', 1)[1]}")
    st.close_problem("held")

    # 2. Exchange with the remote.
    if not git.has_remote():
        st.data["last_ok"] = now()
        return
    incoming = _exchange(ctx, st, git, lines, accept_rewrite, recovering=False)
    if incoming is None:
        return
    if incoming and not _reload(ctx, st):
        return
    st.data["last_ok"] = now()
    st.data.pop("last_error", None)

    # 3. Install whatever came in.
    if incoming:
        lines += apply(ctx, st, backups)


def _rewritten_away(git: Git, branch: str) -> List[str]:
    """Commits this machine has that the remote once had and no longer does: its history was rewritten.

    The fork point (from the remote-tracking reflog) is past the merge base exactly when commits that were
    on origin have since been removed from it, by a deliberate purge or by a force-push from a stale clone.
    """
    fork = git.run("merge-base", "--fork-point", f"origin/{branch}", "HEAD", check=False)
    if fork.returncode != 0 or not fork.stdout.strip():
        return []
    fork_sha = fork.stdout.strip()
    base = git.run("merge-base", f"origin/{branch}", "HEAD", check=False).stdout.strip()
    if not base:
        # The remote shares no commit with this machine any more (a purge that rewrote the root commit,
        # filter-repo over everything, a recreated repo): everything up to the fork point was rewritten away.
        return git.out("rev-list", "--oneline", fork_sha).splitlines()
    if fork_sha == base:
        return []
    return git.out("rev-list", "--oneline", f"{base}..{fork_sha}").splitlines()


def _exchange(ctx: Context, st: State, git: Git, lines: List[str], accept_rewrite: bool,
              recovering: bool) -> Optional[bool]:
    """Fetch, then pull and push. Returns whether anything came in, or None when syncing had to stop
    (the reason is recorded as a problem). While recovering, only fast-forward; never push."""
    try:
        git.fetch()
    except GitError as exc:
        st.data["last_error"] = str(exc)
        lines.append(f"remote unreachable, will retry: {exc}")
        if not st.data.get("last_ok"):
            st.open_problem(
                "remote",
                f"This machine has never reached its remote: {exc}.",
                f"Check the URL (`git -C {ctx.paths.tilde(ctx.paths.repo_link)} remote -v`) and git credentials.",
            )
        return None
    st.close_problem("remote")
    branch = git.branch()
    incoming = False
    for _attempt in range(3):
        dropped = _rewritten_away(git, branch)
        if dropped and not accept_rewrite:
            repo = ctx.paths.tilde(ctx.paths.repo_link)
            st.open_problem(
                "rewrite",
                f"The remote's history was rewritten (force-pushed): {len(dropped)} commit(s) this machine already "
                f"synced are no longer on it ({'; '.join(dropped[:3])}). Syncing is paused so nothing is lost or "
                "pushed back by mistake.",
                f"If the rewrite was deliberate (say, purging a secret), run `agent-sync --accept-rewrite` to drop "
                f"them here too. If it was a mistake, restore them: `cd {repo} && git rebase origin/{branch}`, "
                "then `agent-sync`.",
            )
            return None
        if dropped:
            conflicted = git.rebase_onto_remote(branch, fork_point=True)
            if conflicted:
                _open_conflict(ctx, st, conflicted)
                return None
            lines.append(f"dropped {len(dropped)} commit(s) the remote's rewritten history no longer has")
            incoming = True
        st.close_problem("rewrite")

        ahead, behind = git.ahead_behind(branch)
        if behind:
            if recovering:
                if ahead or git.run("merge", "--ff-only", "-q", f"origin/{branch}", check=False).returncode != 0:
                    lines.append("couldn't fast-forward to the remote yet (local commits or overlapping edits)")
                    return incoming
            else:
                conflicted = git.rebase_onto_remote(branch)
                if conflicted:
                    _open_conflict(ctx, st, conflicted)
                    return None
            lines.append(f"pulled {behind} change(s)")
            incoming = True
            ahead, _ = git.ahead_behind(branch)
        if not recovering:
            st.close_problem("conflict")
        if recovering:
            return incoming
        findings = unpushed_findings(git) if ahead else []
        if findings:
            repo = ctx.paths.tilde(ctx.paths.repo_link)
            undo = f"reset -q --soft origin/{branch}" if git.remote_branch_exists(branch) else "update-ref -d HEAD"
            st.open_problem(
                "unpushed",
                "Local commits were NOT pushed: possible secrets: " + "; ".join(findings[:8])
                + (" ..." if len(findings) > 8 else "") + ".",
                f"They're still only on this machine. `git -C {repo} {undo}` undoes the unpushed commits but keeps the "
                f"files. Take the secret out (or add `{scan.ALLOW}` to the line if it isn't one), then run `agent-sync`.",
            )
            return None
        st.close_problem("unpushed")
        if not ahead:
            return incoming
        try:
            if git.push(branch):
                lines.append(f"pushed {ahead} commit(s)")
                st.close_problem("push")
                return incoming
        except GitError as exc:
            st.open_problem("push", f"Couldn't push to the remote: {exc}.", "Check git credentials for the remote.")
            return None
        git.fetch()  # someone pushed first: integrate and try again
    st.open_problem("push", "The remote kept moving while pushing; will retry next run.")
    return None


def _open_conflict(ctx: Context, st: State, files: List[str]) -> None:
    repo = ctx.paths.tilde(ctx.paths.repo_link)
    st.open_problem(
        "conflict",
        f"This machine's changes to {', '.join(files[:5])} conflict with changes from another machine, so "
        "syncing is paused (local commits are kept).",
        f"Resolve it: `cd {repo} && git pull --rebase`, merge the conflicted files keeping both sides' intent, "
        "`git add` them, `git rebase --continue`, then run `agent-sync`.",
    )


def _notify(ctx: Context, st: State) -> None:
    command = ctx.manifest.get("notify")
    if not command:
        return
    after = float(ctx.manifest.get("notify_after_hours", 6)) * 3600
    for key, problem in list(st.problems.items()):
        if now() - problem["since"] < after or key in st.data["notified"]:
            continue
        env = dict(
            os.environ,
            AGENT_SYNC_HOST=ctx.host,
            AGENT_SYNC_PROBLEM=problem["message"],
            AGENT_SYNC_HINT=problem.get("hint", ""),
        )
        try:
            result = subprocess.run(command, shell=True, env=env, capture_output=True, text=True, timeout=60)
            ok = result.returncode == 0
            detail = (result.stderr or result.stdout).strip()
        except (OSError, subprocess.TimeoutExpired) as exc:
            ok, detail = False, str(exc)
        if ok:
            st.data["notified"][key] = now()
        else:
            log(ctx.paths.state_dir, f"notify failed for {key}: {detail}")
