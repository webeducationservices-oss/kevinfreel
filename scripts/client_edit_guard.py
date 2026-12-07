#!/usr/bin/env python3
# Copied from the WES playbook (client_edit_guard.py) on 2026-12-07 so the scheduled job can run it
# without reaching another repo. The playbook copy is the original: carry changes over from there.
"""Stop a rebuild from erasing a client's edit.

On a generator-built site the client's My AI Editor edits live only in the
generated HTML. Re-running the generator rewrites the page from its own
source and the client's words are gone, with no warning (TNC Uniform
2026-10-15, MTBS 2026-10-28).

Run this in the site folder AFTER a rebuild and BEFORE you commit:

    python3 ~/Desktop/Websites/client_edit_guard.py

It compares what the rebuild changed (working tree against HEAD) with what
clients changed through the editor (commits named "Edit <file> ...",
"Inline edit: <file>", "Wizard edit: <file>") and lists every client edit
the rebuild is about to undo. It also lists pages that lost the
mae-edit-loader.js tag, which is the other thing a generator drops.

    --staged         check what is staged for commit instead of the working tree
    --restore        put the affected files back to their committed version
                     (the rebuild's change to those pages is discarded; fold the
                     client's edit into the generator, then rebuild again)
    --install-hook   install a pre-commit hook in this repo that runs the check
                     on every commit (skip once with: git commit --no-verify)

Exit code 1 when something would be lost, 0 when the rebuild is safe.

The same judgment runs hourly on the server for every site
(myaiediter app/api/cron/revert-sentinel), which emails WES after the fact.
This script is the before-the-fact half. Keep the two in step:
myaiediter lib/revert-sentinel-core.ts.
"""
import os
import re
import stat
import subprocess
import sys

CLIENT_EDIT = [
    re.compile(r"^Edit (\S+) — "),
    re.compile(r"^Edit (\S+)$"),
    re.compile(r"^Inline edit: (\S+)"),
    re.compile(r"^Wizard edit: (\S+)"),
    re.compile(r"^Create (\S+) — "),
    re.compile(r"^Wizard create: (\S+)"),
]
MAX_CLIENT_COMMITS = 12
FRAGMENT_SPLIT = re.compile(r"(?<=>)(?=<)")
BARE_TAG = re.compile(r"^</?[a-z0-9-]+\s*/?>$", re.I)


def git(*args, check=True):
    r = subprocess.run(["git", *args], capture_output=True, text=True, errors="replace")
    if check and r.returncode != 0:
        raise SystemExit(f"git {' '.join(args)} failed: {r.stderr.strip()}")
    return r.stdout


def client_edit_path(subject):
    for pat in CLIENT_EDIT:
        m = pat.match(subject.strip())
        if m and re.search(r"\.[a-z0-9]{1,6}$", m.group(1), re.I):
            return m.group(1)
    return None


def meaningful(fragment):
    t = fragment.strip()
    return len(t) >= 12 and not BARE_TAG.match(t) and re.search(r"[a-z0-9]", t, re.I) is not None


def patch_lines(patch):
    """What a unified diff really added and removed, as content fragments.

    Long lines are cut where one tag ends and the next begins, and fragments
    on both sides cancel, so a one-word edit to a page stored on one line
    still shows up as that one change.
    """
    added, removed = {}, {}
    for raw in patch.split("\n"):
        if raw.startswith("+++") or raw.startswith("---"):
            continue
        if raw.startswith("+"):
            side = added
        elif raw.startswith("-"):
            side = removed
        else:
            continue
        for frag in FRAGMENT_SPLIT.split(raw[1:]):
            frag = frag.strip()
            if frag:
                side[frag] = side.get(frag, 0) + 1
    for frag in list(added):
        common = min(added[frag], removed.get(frag, 0))
        if not common:
            continue
        for side in (added, removed):
            side[frag] -= common
            if side[frag] == 0:
                del side[frag]
    return [f for f in added if meaningful(f)], [f for f in removed if meaningful(f)]


def find_revert(client, outside, replaced_by_clients):
    c_added, c_removed = client
    o_added, o_removed = set(outside[0]), set(outside[1])
    c_added_set = set(c_added)
    lost = [l for l in dict.fromkeys(c_added) if l in o_removed and l not in o_added]
    if not lost:
        return None
    older = set(c_removed) | set(replaced_by_clients)
    came_back = [l for l in older if l in o_added and l not in c_added_set]
    if came_back:
        return ("old text is back", lost, came_back)
    if not c_removed and len(lost) * 2 >= len(c_added_set):
        return ("added content removed", lost, [])
    return None


def plain(fragment, limit=150):
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", fragment)).strip() or fragment.strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def install_hook():
    top = git("rev-parse", "--show-toplevel").strip()
    hooks = git("rev-parse", "--git-path", "hooks").strip()
    hooks = hooks if os.path.isabs(hooks) else os.path.join(top, hooks)
    os.makedirs(hooks, exist_ok=True)
    path = os.path.join(hooks, "pre-commit")
    line = f'python3 "{os.path.abspath(__file__)}" --staged || exit 1\n'
    existing = open(path).read() if os.path.exists(path) else ""
    if "client_edit_guard.py" in existing:
        print(f"Already installed: {path}")
        return
    with open(path, "w") as f:
        f.write(existing if existing else "#!/bin/sh\n")
        if existing and not existing.endswith("\n"):
            f.write("\n")
        f.write("# Refuse a commit that would erase a client's My AI Editor edit.\n" + line)
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    print(f"Installed: {path}")


def main():
    args = set(sys.argv[1:])
    unknown = args - {"--staged", "--restore", "--install-hook", "-h", "--help"}
    if unknown or args & {"-h", "--help"}:
        print(__doc__)
        return 2 if unknown else 0
    if git("rev-parse", "--is-inside-work-tree", check=False).strip() != "true":
        raise SystemExit("Run this inside the site's git folder.")
    if "--install-hook" in args:
        install_hook()
        return 0

    staged = "--staged" in args
    os.chdir(git("rev-parse", "--show-toplevel").strip())

    # A client's edit you have not pulled is one this check cannot see, and
    # the rebuild was made from pages that are already out of date.
    subprocess.run(["git", "fetch", "-q"], capture_output=True, timeout=60)
    behind = git("rev-list", "--count", "HEAD..@{u}", check=False).strip()
    if behind.isdigit() and int(behind) > 0:
        print(f"Your copy is {behind} commit(s) behind the server, and some may be client edits.")
        print("Discard this rebuild, run git pull, then rebuild and check again.")
        return 1
    diff_base = ["diff", "--cached"] if staged else ["diff", "HEAD"]
    changed = [f for f in git(*diff_base, "--name-only").split("\n") if f]
    if not changed:
        print("Nothing changed, nothing to check.")
        return 0

    # Every client edit in history, by the file its commit subject names.
    by_path = {}
    for row in git("log", "--format=%H%x09%cs%x09%s").split("\n"):
        parts = row.split("\t", 2)
        if len(parts) == 3:
            path = client_edit_path(parts[2])
            if path:
                by_path.setdefault(path, []).append(parts)

    problems, loader_lost = [], []
    for path in changed:
        if path.endswith((".html", ".htm")):
            before = git("show", f"HEAD:{path}", check=False)
            after_src = git("show", f":{path}", check=False) if staged else (
                open(path, errors="replace").read() if os.path.exists(path) else "")
            if "mae-edit-loader" in before and after_src and "mae-edit-loader" not in after_src:
                loader_lost.append(path)

        commits = by_path.get(path, [])[:MAX_CLIENT_COMMITS]
        if not commits:
            continue
        if not staged and not os.path.exists(path):
            problems.append((path, commits[0], "file deleted", ["(the whole file)"], []))
            continue
        outside = patch_lines(git(*diff_base, "-U0", "--", path))
        if not outside[1]:
            continue
        patches = [(c, patch_lines(git("show", "--format=", "-U0", c[0], "--", path))) for c in commits]
        pool = {l for _, p in patches for l in p[1]}
        for commit, patch in patches:
            hit = find_revert(patch, outside, pool)
            if hit:
                problems.append((path, commit, *hit))
                break

    if not problems and not loader_lost:
        edited = sum(1 for p in changed if p in by_path)
        print(f"Safe: {len(changed)} changed files, {edited} of them edited by a client before, no client edit undone.")
        return 0

    for path, commit, kind, lost, came_back in problems:
        sha, day, subject = commit
        print(f"\n{path}: {kind}")
        print(f"  client edit {sha[:7]} on {day}: {subject[:110]}")
        for l in lost[:4]:
            print(f"  client wrote:  {plain(l)}")
        for l in came_back[:4]:
            print(f"  now back to:   {plain(l)}")
    for path in loader_lost:
        print(f"\n{path}: the mae-edit-loader.js tag is gone, so the client can no longer click to edit this page")

    files = sorted({p[0] for p in problems} | set(loader_lost))
    if "--restore" in args:
        if staged:
            git("restore", "--staged", "--worktree", "--source=HEAD", "--", *files)
        else:
            git("checkout", "HEAD", "--", *files)
        print(f"\nRestored {len(files)} file(s) to the committed version: {', '.join(files)}")
        print("Now put the client's edit into the generator (its client fixes table) and rebuild.")
        return 1
    print(f"\n{len(problems)} client edit(s) would be undone and {len(loader_lost)} page(s) would lose the editor loader.")
    print("Do not commit this. Put each client edit into the generator so the rebuild keeps it,")
    print("or run again with --restore to put these files back as they were.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
