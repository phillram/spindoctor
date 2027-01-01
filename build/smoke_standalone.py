"""Smoke-test the standalone Windows EXEs, each copied alone into an empty folder.

Usage: python build/smoke_standalone.py DIST_DIR
"""
import atexit
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parent.parent
DIST = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else ROOT / "dist"
ASSETS = ROOT / "spindoctor" / "assets"
sys.path.insert(0, str(ROOT))
from spindoctor._runtime import stop_worker  # noqa: E402
from smoke_waits import gui_window_ready, owned_workers, wait_until, worker_identities  # noqa: E402

# The window's icons, and the logo of a helper that is no longer offered.
NOT_INSTALLED = {"icon.ico", "icon.png", "toolkit_reset-button-lights.png"}

work = Path(tempfile.mkdtemp(prefix="v3-smoke-"))
atexit.register(shutil.rmtree, work, ignore_errors=True)
results = {}


def failed_check(label, error, output=None):
    detail = str(error)
    if output is not None and output.exists():
        detail += "\n" + output.read_text(encoding="utf-8", errors="replace")[-2000:]
    previous = results.get(label, {}).get("error", "")
    results[label] = {"ok": False, "error": previous + detail}
    print(f"FAIL {label}: {detail}", flush=True)


def finish(proc, label):
    try:
        stop_worker(proc, timeout=30)
        proc.wait(timeout=30)
    except (OSError, subprocess.TimeoutExpired) as error:
        failed_check(label, error)
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=30)


def isolate(name):
    folder = work / f"only-{name}"
    folder.mkdir()
    exe = folder / f"{name}.exe"
    shutil.copy2(DIST / f"{name}.exe", exe)
    return exe


def make_home(label):
    home = work / f"home-{label}"
    hs, roms, rl = home / "hs", home / "roms", home / "rl"
    for d in (hs / "Databases" / "Main Menu", roms, rl, home / ".spindoctor"):
        d.mkdir(parents=True)
    (hs / "Databases" / "Main Menu" / "Main Menu.xml").write_text("<menu/>", encoding="utf-8")
    (home / ".spindoctor" / "config.json").write_text(json.dumps({
        "hyperspin_dir": str(hs), "roms_dir": str(roms), "rocketlauncher_dir": str(rl),
    }), encoding="utf-8")
    # Strip PATH of anything SpinDoctor-ish so nothing can be found there.
    env = dict(os.environ, USERPROFILE=str(home), HOME=str(home), PYTHONIOENCODING="utf-8",
               PATH=os.environ.get("SystemRoot", r"C:\Windows") + r"\System32")
    return hs, env


def run(label, argv, env, expect=0, needle=None, cwd=None):
    r = subprocess.run([str(a) for a in argv], capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=180, env=env, cwd=cwd, stdin=subprocess.DEVNULL)
    out = r.stdout + r.stderr
    ok = r.returncode == expect and (needle is None or needle in out)
    results[label] = {"exit": r.returncode, "ok": ok, "tail": out.strip()[-300:]}
    print(f"{'PASS' if ok else 'FAIL'} {label}: exit {r.returncode}", flush=True)
    if not ok:
        print(out[-2000:], flush=True)
    return out


def time_starts(name, exe, env, times=5):
    """Print how long the EXE takes to start and answer: a cabinet helper pays this at every run."""
    took = []
    for _ in range(times):
        began = time.perf_counter()
        subprocess.run([str(exe), "--version"], capture_output=True, timeout=180, env=env, stdin=subprocess.DEVNULL)
        took.append(time.perf_counter() - began)
    print(f"INFO {name}: --version takes {sorted(took)[times // 2]:.2f} s (middle of {times} runs)", flush=True)


def move_exe(source, target):
    """Rename an EXE that just ran: Windows can hold the file a moment after it exits."""
    deadline = time.monotonic() + 30
    while True:
        try:
            return source.rename(target)
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.25)


def check_media(hs, label, wheel):
    video = hs / "Media" / "Main Menu" / "Video" / f"{wheel}.mp4"
    ok = video.exists() and video.read_bytes() == (ASSETS / f"video_{wheel}.mp4").read_bytes()
    results[label] = {"ok": ok}
    print(f"{'PASS' if ok else 'FAIL'} {label}", flush=True)


def check_every_medium(hs, label):
    """Every media file came out of the EXE as it is in assets."""
    def digest(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    installed = {digest(path) for path in (hs / "Media").rglob("*") if path.is_file()}
    missing = [path.name for path in sorted(ASSETS.iterdir())
               if path.is_file() and path.name not in NOT_INSTALLED and digest(path) not in installed]
    results[label] = {"ok": not missing, "missing": missing}
    print(f"{'PASS' if not missing else 'FAIL'} {label} {' '.join(missing)}".rstrip(), flush=True)


for name in ("spindoctor-cli", "spindoctor"):
    exe = isolate(name)
    hs, env = make_home(name)
    pre = [exe] if name == "spindoctor-cli" else [exe, "--run-tool", "spindoctor"]
    run(f"{name}: --version", [exe, "--version"], env, needle="version")
    run(f"{name}: cli --version", pre + ["--version"], env, needle="version")
    time_starts(name, exe, env)
    for tool in ("spindoctor-fav", "spindoctor-recent", "spindoctor-stats"):
        run(f"{name}: {tool} --help", [exe, "--run-tool", tool, "--help"], env, needle="usage")
    run(f"{name}: unknown tool", [exe, "--run-tool", "calc"], env, expect=2, needle="Unknown")
    run(f"{name}: bad cli command exit code", pre + ["no-such-command"], env, expect=2)
    run(f"{name}: mainmenu add Favorites", pre + ["mainmenu", "add", "Favorites", "--apply"], env)
    check_media(hs, f"{name}: embedded Favorites media installed", "Favorites")
    (hs / "Media" / "Main Menu" / "Video" / "Favorites.mp4").unlink()
    run(f"{name}: fav rebuild worker", [exe, "--run-tool", "spindoctor-fav", "rebuild", "--apply"], env)
    check_media(hs, f"{name}: fav worker reinstalled media", "Favorites")
    for wheel in ("Most Played", "Recently Played", "Recompiled"):
        run(f"{name}: mainmenu add {wheel}", pre + ["mainmenu", "add", wheel, "--apply"], env)
    (hs / "Databases" / "Toolkit").mkdir()
    (hs / "Databases" / "Toolkit" / "Toolkit.xml").write_text("<menu/>", encoding="utf-8")
    run(f"{name}: helpers on a wheel", pre + [
        "install-tools", "--tool", ",".join(path.stem[len("toolkit_"):] for path in ASSETS.glob("toolkit_*.mp4")),
        "--add-to-system", "Toolkit", "--output-dir", hs.parent / "wheel-helpers", "--apply"], env)
    check_every_medium(hs, f"{name}: every media file installed")
    # Generated-BAT pattern: cmd must wait for the (possibly windowed) worker,
    # see its output and propagate its exit code.
    bat = exe.parent / "t.bat"
    bat.write_text(
        "@echo off\r\n"
        f'start "" /B /WAIT "{exe}" --run-tool spindoctor --version\r\n'
        "if errorlevel 1 exit /b 9\r\n"
        f'start "" /B /WAIT "{exe}" --run-tool calc\r\n'
        "exit /b %errorlevel%\r\n", encoding="utf-8")
    run(f"{name}: bat waits + propagates exit", ["cmd", "/c", bat], env, expect=2, needle="version")
    if name == "spindoctor-cli":
        # A cabinet helper still works after the EXE is moved and opened once.
        helpers = hs.parent / "helpers"
        run(f"{name}: install a cabinet helper",
            [exe, "install-tools", "--tool", "refresh-favorites", "--output-dir", helpers, "--apply"], env)
        helper = ["cmd", "/c", helpers / "Refresh Favorites.bat"]
        run(f"{name}: cabinet helper", helper, env)
        moved = hs.parent / "moved" / "renamed.exe"
        moved.parent.mkdir()
        move_exe(exe, moved)
        try:
            run(f"{name}: cabinet helper with its EXE gone", helper, env, expect=2, needle="Open it once")
            run(f"{name}: open the moved EXE", [moved, "--version"], env, needle="version")
            run(f"{name}: cabinet helper finds the moved EXE", helper, env)
        finally:
            move_exe(moved, exe)
    if name == "spindoctor":
        label = "spindoctor: window stays open"
        gui = subprocess.Popen([str(exe)], env=env)
        try:
            identities = wait_until(lambda: worker_identities(gui, exe.name), "GUI worker",
                                    proc=gui, timeout=60)
            with owned_workers(identities):
                try:
                    wait_until(lambda: gui_window_ready(gui, exe.name), "responsive GUI window",
                               proc=gui, timeout=60, stable_for=1)
                    results[label] = {"ok": True}
                    print("PASS spindoctor: responsive window stays open", flush=True)
                except (OSError, RuntimeError, TimeoutError) as error:
                    failed_check(label, error)
                finally:
                    finish(gui, label)
        except (OSError, RuntimeError, TimeoutError) as error:
            failed_check(label, error)
        finally:
            if gui.poll() is None:
                finish(gui, label)
    # Stop must end the real worker behind the one-file launcher, and the
    # launcher must then remove its temporary extraction folder.
    # A private TEMP avoids mistaking another CI job's extraction for a leak.
    temp = work / f"extract-{name}"
    temp.mkdir()
    worker_env = dict(env, TEMP=str(temp), TMP=str(temp))
    output = work / f"worker-{name}.txt"
    label = f"{name}: Stop ends worker and cleans up"
    with output.open("wb") as log:
        worker = subprocess.Popen([str(a) for a in pre + ["config", "init"]], stdin=subprocess.PIPE,
                                  stdout=log, stderr=subprocess.STDOUT, env=worker_env)
        try:
            identities = wait_until(lambda: worker_identities(worker, exe.name),
                                    "interactive worker", proc=worker, timeout=60)
            with owned_workers(identities) as alive:
                try:
                    # Prove both Python/Click readiness and extraction into
                    # our scoped TEMP before checking that Stop removes it.
                    wait_until(lambda: b"ROMs directory" in output.read_bytes()
                               and list(temp.glob("_MEI*")), "interactive worker prompt",
                               proc=worker, timeout=60)
                    unpacked = [f for f in temp.glob("_MEI*/**/*") if f.is_file()]
                    print(f"INFO {name}: a start unpacks {len(unpacked)} files, "
                          f"{sum(f.stat().st_size for f in unpacked) / 1e6:.0f} MB", flush=True)
                    finish(worker, label)
                    wait_until(lambda: not alive() and not list(temp.glob("_MEI*")),
                               "original worker exit and extraction cleanup", timeout=10)
                    orphans = alive()
                    leaked = sorted(p.name for p in temp.glob("_MEI*"))
                    if label not in results:
                        results[label] = {"ok": True, "orphans": orphans, "leaked": leaked}
                    print(f"{'PASS' if results[label]['ok'] else 'FAIL'} {label} "
                          f"{orphans} {leaked}", flush=True)
                except (OSError, RuntimeError, TimeoutError) as error:
                    failed_check(label, error, output)
                finally:
                    if worker.poll() is None:
                        finish(worker, label)
        except (OSError, RuntimeError, TimeoutError) as error:
            failed_check(label, error, output)
        finally:
            if worker.poll() is None:
                finish(worker, label)
            worker.stdin.close()
    leftovers = sorted(p.name for p in exe.parent.iterdir() if p.name not in (exe.name, "t.bat"))
    results[f"{name}: no files created beside exe"] = {"ok": not leftovers, "extra": leftovers}
    print(f"{'FAIL' if leftovers else 'PASS'} {name}: no files beside exe {leftovers}", flush=True)

sizes = {p.name: p.stat().st_size for p in DIST.glob("*.exe")}
results["sizes"] = sizes
print(json.dumps(results, indent=2))
failed = [k for k, v in results.items() if isinstance(v, dict) and v.get("ok") is False]
print("SIZES", sizes)
print("FAILED", failed)
raise SystemExit(1 if failed else 0)
