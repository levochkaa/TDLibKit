#!/usr/bin/env python3
"""Hand failed TDLib update runs to a T3 thread on this Mac.

GitHub cannot reach a local T3 server, so a LaunchAgent polls the failed runs of
.github/workflows/tdlib-update.yml and sends each new one to one fixing thread:
the thread from the previous failure while it is not archived, else a new one.

  ./scripts/ci-watch.py tick        # one poll (what the LaunchAgent runs)
  ./scripts/ci-watch.py install     # install and start the LaunchAgent
  ./scripts/ci-watch.py uninstall
  ./scripts/ci-watch.py build       # build and publish the update from this checkout now
  ./scripts/ci-watch.py local-on    # let tick do that when GitHub has no macOS runner
  ./scripts/ci-watch.py local-off   # default
"""

import datetime as dt
import fcntl
import json
import os
import plistlib
import resource
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPO = "levochkaa/TDLibKit"
WORKFLOW = "tdlib-update.yml"
LABEL = "app.lev.tdlibkit-ci-watch"
STATE_DIR = Path.home() / ".local/state/tdlibkit-ci-watch"
STATE = STATE_DIR / "state.json"
PLIST = Path.home() / f"Library/LaunchAgents/{LABEL}.plist"
LOOKBACK = dt.timedelta(days=2)
NOT_ACQUIRED = "The job was not acquired by Runner"
# The thread reruns attempts 1 and 2, so attempt 3 is the last one on GitHub.
LAST_ATTEMPT = 3
# Puts a message into the running turn of a busy thread; `t3 thread send` waits for the turn to end.
STEER = Path.home() / ".local/bin/t3-steer"
# The Xcode of the hosted macos-26 runner, so both ways publish the same kind of binary.
XCODE = Path("/Applications/Xcode-26.6.0.app")
JOBS = 6

PROMPT = """\
TDLib update CI failed: {url}
Run {run_id}, attempt {attempt}, commit {sha}, started {created}.

Fix it so the next scheduled run publishes the update:
1. `gh run view {run_id} --repo {repo} --log-failed | tail -n 300`. If a later run of
   {workflow} already succeeded, stop and say it is no longer relevant.
2. Classify: infra (runner, network, Xcode image, cache) or code (upstream TDLib build
   or schema change, our scripts, tests, size limit). README.md «Updating TDLib» explains
   update.py and release.py.
3. Infra: say what failed and rerun with `gh run rerun {run_id} --repo {repo} --failed`:
   - `The job was not acquired by Runner` (GitHub ran out of hosted macOS runners, none of our
     code ran): rerun on attempts 1-2; on attempt 3 do not rerun, report to Lev.
   - any other infra failure: rerun on attempt 1 only; on a later attempt report to Lev.
4. Code: reproduce locally with `./scripts/update.py --ref <tdlib sha from the log>`, fix,
   commit on main. Do not push and do not publish a release; report and wait for Lev.
5. If a tag or release was already published by the failed run, never move or replace it.
"""

LOCAL_PROMPT = """\
GitHub had no macOS runner for {url}, so scripts/ci-watch.py tried to build and publish the
TDLib update in {root}. It stopped: {error}
{detail}

Read the end of {log} and `git status`. Do not discard changes you did not make.
- The checkout was not ready (other branch, uncommitted or unpushed work): report to Lev.
- The build or tests failed: fix the cause, commit the fix on main without the update itself.
  Do not push and do not publish; report and wait for Lev.
- If a tag or release was already published, never move or replace it; say what is left to do.
"""


def log(message):
    print(f"{dt.datetime.now().isoformat(timespec='seconds')} {message}", flush=True)


def run(*args, stdin=None):
    return subprocess.run(args, input=stdin, check=True, text=True, capture_output=True).stdout


def load_state():
    try:
        return json.loads(STATE.read_text())
    except FileNotFoundError:
        return {"seen": {}, "thread_id": None}


def stream(*args):
    log("+ " + " ".join(map(str, args)))
    started, before = time.monotonic(), resource.getrusage(resource.RUSAGE_CHILDREN)
    try:
        subprocess.run([str(arg) for arg in args], cwd=ROOT, check=True)
    finally:
        after = resource.getrusage(resource.RUSAGE_CHILDREN)
        elapsed = time.monotonic() - started
        cpu = after.ru_utime + after.ru_stime - before.ru_utime - before.ru_stime
        log(f"took {elapsed / 60:.1f} min, {cpu / 60:.0f} CPU min, {cpu / elapsed:.1f} cores on average")


def git(*args):
    return run("git", "-C", str(ROOT), *args).strip()


def save_state(state):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state, indent=2) + "\n")


def live_thread(thread_id):
    if not thread_id:
        return False
    threads = json.loads(run("t3", "thread", "list", "--project", str(ROOT), "--json"))
    return any(thread["threadId"] == thread_id for thread in threads)


def deliver(state, failure, message=None):
    message = message or PROMPT.format(
        repo=REPO, workflow=WORKFLOW, run_id=failure["databaseId"], attempt=failure["attempt"],
        sha=failure["headSha"], created=failure["createdAt"], url=failure["url"])
    if live_thread(state["thread_id"]):
        send = [str(STEER), state["thread_id"]] if STEER.exists() else ["t3", "thread", "send", state["thread_id"], "-"]
        run(*send, stdin=message)
        log(f"sent run {failure['databaseId']} to thread {state['thread_id']}")
        return
    output = run("t3", "thread", "start", "--title", f"TDLib update failed: run {failure['databaseId']}",
                 str(ROOT), "-", stdin=message)
    state["thread_id"] = output.strip().splitlines()[-1].strip()
    log(f"started thread {state['thread_id']} for run {failure['databaseId']}")


def no_runner(failure):
    jobs = json.loads(run("gh", "api", f"repos/{REPO}/actions/runs/{failure['databaseId']}/jobs"))["jobs"]
    return any(NOT_ACQUIRED in note["message"]
               for job in jobs if job["conclusion"] in ("cancelled", "failure")
               for note in json.loads(run("gh", "api", f"repos/{REPO}/check-runs/{job['id']}/annotations")))


def build():
    """The update job of the workflow, run in this checkout."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with (STATE_DIR / "build.lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("another local build is running") from None
        build_locked()


def build_locked():
    if git("branch", "--show-current") != "main":
        raise RuntimeError("the checkout is not on main")
    # update.py checks and moves Vendor/td itself.
    if dirty := git("status", "--porcelain", "--untracked-files=no", "--ignore-submodules=all"):
        raise RuntimeError(f"the checkout has uncommitted changes:\n{dirty}")
    active = [item["databaseId"] for item in json.loads(run(
        "gh", "run", "list", "--repo", REPO, "--workflow", WORKFLOW, "--limit", "20",
        "--json", "databaseId,status")) if item["status"] != "completed"]
    if active:
        raise RuntimeError(f"{WORKFLOW} is still active on GitHub: {active}")
    git("fetch", "--quiet", "origin", "main")
    git("merge", "--quiet", "--ff-only", "origin/main")
    base = git("rev-parse", "HEAD")
    if base != git("rev-parse", "origin/main"):
        raise RuntimeError("main has unpushed commits, publishing would push them too")

    from native_versions import read_versions
    from update import resolve_ref
    commit = resolve_ref("master")
    if commit == read_versions()["tdlib_commit"]:
        log("already up to date")
        return
    stream("nice", "-n", "15", ROOT / "scripts/update.py", "--ref", commit, "--jobs", JOBS, "--xcode", XCODE)
    git("fetch", "--quiet", "origin", "main")
    if git("rev-parse", "origin/main") != base or git("rev-parse", "HEAD") != base:
        raise RuntimeError("main moved during the build, the prepared update is not committed")
    git("add", "-A", "versions.json", "Package.swift", "Native", "Sources", "Documentation", "Vendor/td")
    git("commit", "--quiet", "-m",
        f"feature(tdlib): update to tdlib {read_versions()['tdlib_version']}-{commit[:8]}")
    stream(ROOT / "scripts/release.py", ROOT / f".build/tdlib-update/{commit}/release.json")
    git("push", "--quiet", "origin", "HEAD:main")
    log(f"published {commit}")


def handle(state, failure):
    if not (state.get("local_builds") and failure["attempt"] >= LAST_ATTEMPT and no_runner(failure)):
        deliver(state, failure)
        return
    log(f"no GitHub runner for run {failure['databaseId']}, building here")
    try:
        build()
    except (RuntimeError, ValueError, OSError, subprocess.CalledProcessError) as error:
        detail = (getattr(error, "stderr", None) or "").strip()
        log(f"local build stopped: {error} {detail}")
        deliver(state, failure, LOCAL_PROMPT.format(url=failure["url"], root=ROOT, error=error, detail=detail,
                                                    log=STATE_DIR / "log.txt"))


def tick():
    state = load_state()
    failures = json.loads(run(
        "gh", "run", "list", "--repo", REPO, "--workflow", WORKFLOW, "--status", "failure",
        "--limit", "20", "--json", "databaseId,attempt,headSha,url,createdAt"))
    since = dt.datetime.now(dt.timezone.utc) - LOOKBACK
    for failure in sorted(failures, key=lambda item: item["createdAt"]):
        key = f"{failure['databaseId']}:{failure['attempt']}"
        created = dt.datetime.fromisoformat(failure["createdAt"].replace("Z", "+00:00"))
        if key in state["seen"] or created < since:
            continue
        handle(state, failure)
        state["seen"][key] = failure["createdAt"]
        save_state(state)
    cutoff = (since - LOOKBACK).isoformat()
    state["seen"] = {key: at for key, at in state["seen"].items() if at >= cutoff}
    save_state(state)


def local_builds(enabled):
    state = load_state()
    state["local_builds"] = enabled
    save_state(state)
    print(f"Local builds {'on' if enabled else 'off'}")


def install():
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    plist = {
        "Label": LABEL,
        "ProgramArguments": [sys.executable, str(Path(__file__).resolve()), "tick"],
        "StartInterval": 600,
        "RunAtLoad": True,
        "EnvironmentVariables": {"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
                                 "HOME": str(Path.home())},
        "StandardOutPath": str(STATE_DIR / "log.txt"),
        "StandardErrorPath": str(STATE_DIR / "log.txt"),
    }
    uninstall(quiet=True)
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    PLIST.write_bytes(plistlib.dumps(plist))
    subprocess.run(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(PLIST)], check=True)
    print(f"Installed {PLIST}; log: {STATE_DIR / 'log.txt'}")


def uninstall(quiet=False):
    subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"], capture_output=True)
    if PLIST.exists():
        PLIST.unlink()
    if not quiet:
        print(f"Removed {LABEL}")


if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) == 2 else ""
    actions = {"tick": tick, "install": install, "uninstall": uninstall, "build": build,
               "local-on": lambda: local_builds(True), "local-off": lambda: local_builds(False)}
    if command not in actions:
        sys.exit(__doc__)
    try:
        actions[command]()
    except subprocess.CalledProcessError as error:
        sys.exit(f"{' '.join(error.cmd)} failed ({error.returncode}): {(error.stderr or '').strip()}")
    except (RuntimeError, ValueError) as error:
        sys.exit(f"Stopped: {error}")
