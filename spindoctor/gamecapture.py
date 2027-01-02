"""Record games for ``generate-media record``: a clip, its sound and a still.

Each game is launched by the launch tester (:mod:`spindoctor.gametest`), so
everything that makes a test run safe holds here too: RocketLauncher's play
statistics are put back after every game, only programs the run started are
closed, the run can be stopped, resumed, and recovered after a crash.

Once a game has run its wait without trouble, the recorder waits until the
picture moves (a loading screen usually doesn't), records the screen with
ffmpeg and the sound with :mod:`spindoctor._loopback`, and lets the tester
close the game.  By itself it presses nothing: most arcade and console games
show their own demo.  Games that sit still until someone plays (handheld
electronic games, many computer games) can be given keys: ones pressed a set
time after each game's window opens (Start, a coin), and ones pressed at random
while it waits and records, so the clip shows the game being played.  A key
can also be a click at a point of the game's window, which an emulator of a
touch-screen handheld takes for a tap of the stylus.

A take is only used when it is a moving picture of the game: a black or frozen
one, or one with another window in front, never becomes its video.  A frozen
but not black one still makes a still.

The run ends between games when its time is up, or when several games in a
row didn't start (the emulator is then most likely failing for every game),
and at once when someone uses the keyboard, a control panel or a mouse button.
"""
from __future__ import annotations

import random
import re
import shlex
import shutil
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Optional

from . import _testrun, clips, gametest, placeholders
from .config import Config
from .genmedia import GameState, PartCopy, Stage, WheelState, matching, media_file, name_matches, takes_part_video
from .not_games import NotGames
from .rl_rom_paths import _raw_game_names, _RomLookup

KIND = "capture"                # gametest run kind, in run.json
# Per game, on top of the wait and the recording: launch, analysis and close
# (about 12 s), then play statistics put back, the cleanup's check and the
# 3 s pause before the next game (about 6 s).  Measured on 84 games: 57 s each
# at --wait 3 --settle 3 with 35 s clips.
OVERHEAD_SECONDS = 18
RUN_SECONDS = 90                # per run: the quiet wait, the cleanup's listing of the folders, the report
PLAY_HOLD_MS = (120, 450)       # how long a --play key is held, at random within this
IDLE_SECONDS = 15               # nobody may have touched the PC for this long
IDLE_LIMIT = 300
STILL_SECONDS = 4               # how much is recorded when only a still is wanted

SAVED, STILL_ONLY, NOTHING = "Recorded", "Still only", "Nothing saved"
_DIDNT_START = "Game didn't start: "    # how the tester's reasons for a game that never opened begin


class CaptureError(RuntimeError):
    """Recording can't start."""


@dataclass
class CaptureSettings:
    wait: int = 20              # seconds a game runs before recording may start
    settle: int = 40            # how much longer to wait for a moving picture (a still: a lit one)
    seconds: int = 35
    minutes: int = 30           # the run starts no new game after this; 0 = no limit
    video: bool = True          # False: a still only
    sound: bool = True
    crop: str = "auto"
    size: tuple = clips.CLIP_SIZE   # the box each clip and still is fitted into (--size)
    presses: list = field(default_factory=list)     # (seconds after the window opened, key text), every game
    play: list = field(default_factory=list)        # key texts pressed at random while waiting and recording
    own_keys: list = field(default_factory=list)    # [pattern, presses, play]: games' own keys (--keys-file)
    stop_after_failures: int = 5    # the run stops after this many games in a row didn't start; 0 = never

    def own_keys_for(self, game: str, title: str = "") -> Optional[tuple[list, list]]:
        """*game*'s own presses and play keys: the first line of the keys file
        whose pattern matches its name or title (``*`` and ``?``, any case)."""
        for pattern, presses, play in self.own_keys:
            if name_matches(pattern, *filter(None, (game, title))):
                return [tuple(x) for x in presses], list(play)
        return None

    def keys_for(self, game: str, title: str = "") -> tuple[list, list]:
        """The presses and play keys for *game*: its own, else the run's."""
        own = self.own_keys_for(game, title)
        return own if own is not None else (list(self.presses), list(self.play))

    def per_game(self) -> int:
        """About how long one game takes.  A game whose picture never moves
        waits the whole settle time; one that moves at once, hardly any: half.
        A still waits only while the picture is black or nearly black, which
        hardly any game still is after its wait (none of 580 arcade games at
        20 seconds), so none of the settle time is counted for stills."""
        settle = self.settle // 2 if self.video else 0
        return self.wait + settle + (self.seconds if self.video else STILL_SECONDS) + OVERHEAD_SECONDS

    def estimate(self, games: int) -> int:
        """About how long *games* take, in seconds, time limit and the run's
        own start and end included."""
        total = games * self.per_game()
        if self.minutes:
            total = min(total, self.minutes * 60 + self.per_game())
        return total + (RUN_SECONDS if games else 0)


def chord(text: str) -> list[int]:
    """The virtual-key codes of *text*: one key (``Enter``), or keys joined by
    ``+`` that are held down together (``Left+R``, for a handheld that starts
    with Start pressed while Left is held).  ``[]`` when any part isn't a key."""
    vks = [gametest.virtual_key(part) for part in text.strip().split("+")]
    return vks if all(vk >= 0 for vk in vks) else []


@dataclass(frozen=True)
class Click:
    """A click at a point of the game's window, which an emulator of a touch
    screen (DS, 3DS, PS Vita) takes for a tap: *x* and *y* in percent of the
    window's width and height (0 to 100), with the left button or the right."""
    x: float
    y: float
    right: bool = False

    def point(self, area: tuple[int, int, int, int]) -> tuple[int, int]:
        """The screen pixel of this point in *area* (``left, top, width,
        height``): 0% is its first pixel, 100% its last."""
        left, top, width, height = area
        return (left + min(max(width, 1) - 1, int(width * self.x / 100.0)),
                top + min(max(height, 1) - 1, int(height * self.y / 100.0)))


# ``Click@50%,75%`` / ``RightClick@50%,75%``; the % signs may be left out (a
# .bat file reads % as its own).
_CLICK_RE = re.compile(r"(right)?click@(\d+(?:\.\d+)?)%?,(\d+(?:\.\d+)?)%?", re.I)
_LOOKS_LIKE_CLICK = re.compile(r"(?:right)?click(?:@|$)", re.I)
# One key of a list: apart at spaces and commas, but a click keeps its own comma.
_KEY_WORD = re.compile(r"[^\s,]*?(?:right)?click@[^\s,]*,[^\s,]*|[^\s,]+", re.I)
_CLICK_HOW = ("X and Y from 0 to 100 percent of the game's window, across and down "
              "(the % signs may be left out)")


def click_of(text: str) -> Optional[Click]:
    """``Click@50%,75%`` -> ``Click(50.0, 75.0)``, ``RightClick@...`` with
    ``right``; None for anything else, keys among them."""
    m = _CLICK_RE.fullmatch(text.strip())
    if not m:
        return None
    x, y = float(m.group(2)), float(m.group(3))
    return Click(x, y, bool(m.group(1))) if x <= 100 and y <= 100 else None


def split_keys(text: str) -> list[str]:
    """The keys in *text*, apart at spaces and commas, with a click's own
    comma kept: ``"Up,Down Click@50%,75%"`` -> ``["Up", "Down", "Click@50%,75%"]``."""
    return _KEY_WORD.findall(text)


def parse_presses(texts) -> list[tuple[float, str]]:
    """``12:Enter`` -> ``(12.0, "Enter")``, ``30:Click@50%,75%`` -> ``(30.0,
    "Click@50%,75%")``; :class:`CaptureError` for anything else."""
    out = []
    for text in texts:
        at, _colon, key = text.partition(":")
        try:
            seconds = float(at)
        except ValueError:
            seconds = -1.0
        if seconds >= 0 and _LOOKS_LIKE_CLICK.match(key.strip()) and not click_of(key):
            raise CaptureError(f"{text!r} is not a click: use SECONDS:Click@X%,Y% or SECONDS:RightClick@X%,Y%, "
                               f"{_CLICK_HOW}, like 30:Click@50%,75%.")
        if seconds < 0 or not (chord(key) or click_of(key)):
            raise CaptureError(f"{text!r} is not a key press: use SECONDS:KEY, like 12:Enter or 15:F1, "
                               "or 2:Left+R for keys held together, or 30:Click@50%,75% for a click "
                               "in the game's window.")
        out.append((seconds, key.strip()))
    return sorted(out)


def parse_play(texts) -> list[str]:
    """``["Up,Down", "A"]`` or ``["Up Down A"]`` -> ``["Up", "Down", "A"]``: the
    keys ``--play`` presses at random (``Left+A`` holds two together,
    ``Click@50%,75%`` clicks in the game's window); :class:`CaptureError`
    for an unknown one."""
    keys: list[str] = []
    for text in texts:
        for key in split_keys(text):
            if _LOOKS_LIKE_CLICK.match(key) and not click_of(key):
                raise CaptureError(f"{key!r} is not a click: use Click@X%,Y% or RightClick@X%,Y%, "
                                   f"{_CLICK_HOW}, like Click@50%,75%.")
            if not (chord(key) or click_of(key)):
                raise CaptureError(f"{key!r} is not a key: use names like Up, Left, A, 1, Enter or Space, "
                                   "or Left+A for keys held together, or Click@50%,75% for a click in the "
                                   "game's window.")
            if key not in keys:
                keys.append(key)
    return keys


def parse_keys_file(path) -> list:
    """Games' own keys (``--keys-file``): one game per line, its name or title
    (``*`` and ``?`` work), then ``--press`` and ``--play`` as on the command
    line.  ``#`` starts a comment, and a game with nothing after it gets no
    keys::

        h2hhockey  --press 6:Left+R --play "Left Right A Left+R Right+R"
        "Computer Gin"  --press 2:D --play "A B C D"
        pacman

    Returns ``[pattern, presses, play]`` lists; :class:`CaptureError` names
    the line of anything else."""
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise CaptureError(f"Can't read the keys file {path}: {exc}") from exc
    out = []
    for number, line in enumerate(text.splitlines(), 1):
        where = f"{Path(path).name}, line {number}"
        try:
            words = shlex.split(line, comments=True)
        except ValueError as exc:
            raise CaptureError(f"{where}: {exc}") from exc
        if not words:
            continue
        pattern, rest = words[0], words[1:]
        if pattern.startswith("--"):
            raise CaptureError(f"{where}: start the line with the game's name or title, then its keys.")
        presses: list[str] = []
        play: list[str] = []
        while rest:
            option = rest.pop(0)
            if option not in ("--press", "--play"):
                raise CaptureError(f"{where}: after the game come --press SECONDS:KEY and --play KEYS, "
                                   f"not {option!r}.")
            if not rest:
                raise CaptureError(f"{where}: {option} needs its keys after it.")
            (presses if option == "--press" else play).append(rest.pop(0))
        try:
            out.append([pattern, parse_presses(presses), parse_play(play)])
        except CaptureError as exc:
            raise CaptureError(f"{where}: {exc}") from exc
    return out


# ─── picking games ────────────────────────────────────────────────────────────

@dataclass
class CapturePlan:
    plan: gametest.Plan
    states: dict[tuple[str, str], GameState]    # (system, game) -> what it has
    left_hidden: int = 0
    left_stills: int = 0        # games with a still, left out by skip_stills
    problems: list[tuple[str, str]] = field(default_factory=list)   # (wheel, why nothing is recorded)
    not_games: list[tuple[str, str, str]] = field(default_factory=list)  # (wheel, title, why): never launched
    #: Later disks, sides and tapes that get their first part's video copied, not launched.
    copies: list[PartCopy] = field(default_factory=list)
    left_parts: int = 0     # later parts left out: their first part's media is no better than theirs
    got_video: list[GameState] = field(default_factory=list)    # of a run carried on: not to record any more

    @property
    def games(self) -> int:
        return len(self.plan.to_launch)

    @property
    def stills(self) -> int:
        """How many of the games to launch already show a still."""
        return sum(1 for g in self.plan.to_launch
                   if getattr(self.states.get((g.system, g.game)), "video", "") == "still")


def wants(game: GameState, video: bool, overwrite: bool = False) -> bool:
    """Whether recording would fill a gap of *game* (or, with *overwrite*,
    replace what it has)."""
    if overwrite:
        return True
    if video:
        return game.video in ("no", "placeholder", "broken", "still")
    return game.video in ("no", "placeholder", "broken")


def plan_capture(config: Config, states: list[WheelState], *, patterns=(), count: Optional[int] = None,
                 video: bool = True, show_hidden: bool = False, overwrite: bool = False,
                 copy_parts: bool = True, skip_stills: bool = False) -> CapturePlan:
    """The games to record: those with no video (a still doesn't count as
    one), or with neither when only stills are wanted, games with nothing
    first.  *skip_stills* leaves out games that already show a still (counted
    in ``left_stills``), even with *overwrite* or by name.  *patterns* names
    games, which may then also be clones that play their parent's video;
    *count* takes the first that can be launched.
    Entries that aren't games (:mod:`spindoctor.not_games`: Shut Down
    Cabinet and the like) are listed in ``not_games`` and never planned.

    A later disk, side or tape of a game whose first part has a video or
    still (``WheelState.from_part``) shows little when launched alone, so with
    *copy_parts* it isn't launched: it is in ``copies``, to get that part's
    file, or counted in ``left_parts`` when that is no better than its own
    (a still).  *count* counts only the games launched."""
    look = _RomLookup(Path(config.rocketlauncher_dir))
    nag = NotGames(look)
    out = CapturePlan(gametest.Plan(), {})
    ready = 0
    named = any(p.strip() for p in patterns)
    index = placeholders.PlaceholderIndex()
    for state in states:
        why = state.problem or state.video_problem
        if not why and gametest._hyperspin_launches_itself(config, state.system):
            why = "HyperSpin starts these games itself, not through RocketLauncher"
        if not why and look.source(state.system) is None:
            why = "RocketLauncher has no settings for this wheel"
        if why:
            out.problems.append((state.system, why))
            continue
        picked = []
        for game in matching(state.games, patterns):
            if not (wants(game, video, overwrite) or (named and game.video == "parent")):
                continue
            why = nag.why(state.system, game.name, game.title)
            if why:
                out.not_games.append((state.system, game.title or game.name, why))
                continue
            if game.hidden and not show_hidden:
                out.left_hidden += 1
                continue
            if skip_stills and game.video == "still":   # after hidden: the same games the plan's stills counts
                out.left_stills += 1
                continue
            picked.append(game)
        picked.sort(key=lambda g: g.video == "still")  # nothing at all first
        if copy_parts:
            picked = _launch_not_copy(out, state, picked, overwrite, index)
        raw = _raw_game_names(state.system, config.databases_dir)
        overrides = look.game_overrides(state.system)
        for game in picked:
            if count is not None and ready >= count:
                break
            emu, problem, fix = gametest.check_game(look, state.system, game.name.strip(), raw, overrides)
            ready += not problem
            out.plan.games.append(gametest.PlannedGame(state.system, game.name, game.title, "", emu,
                                                       problem, fix))
            out.states[(state.system, game.name)] = game
    return out


def _launch_not_copy(out: CapturePlan, state: WheelState, games: list[GameState], overwrite: bool,
                     index: placeholders.PlaceholderIndex) -> list[GameState]:
    """*games* less the later parts that get their first part's video or
    still (added to ``out.copies``) or would gain nothing from it (counted in
    ``out.left_parts``): the games to launch."""
    launch = []
    for game in games:
        source = state.from_part(game)
        if source is not None:
            if not (overwrite or takes_part_video(game, source)):
                out.left_parts += 1
                continue
            found = media_file(state, source, index)
            if found is not None:
                out.copies.append(PartCopy(game, source, found))
                continue
        launch.append(game)
    return launch


# ─── one game ─────────────────────────────────────────────────────────────────

@dataclass
class _Take:
    video: Path
    sound: Optional[clips.SoundFile] = None
    sound_skip: float = 0.0
    sound_note: str = ""
    method: str = ""
    front: str = ""         # a window that got in front of the game
    error: str = ""         # what ffmpeg said when it recorded nothing


def picture_changed(before: bytes, after: bytes, share: float = 0.01) -> bool:
    """Whether enough of two thumbnails differs to call it movement."""
    if len(before) != len(after):
        return True
    step = max(4, len(after) // 4 // 4000 * 4)
    looked = changed = 0
    for i in range(0, len(after) - 2, step):
        looked += 1
        if (abs(before[i] - after[i]) + abs(before[i + 1] - after[i + 1])
                + abs(before[i + 2] - after[i + 2])) > 36:
            changed += 1
    return looked > 0 and changed >= max(1, looked * share)


def looks_dark(shot, region=None, screen=None) -> bool:
    """Whether a screen capture is black or nearly black (less than
    :data:`clips.NEARLY_BLACK` of its thumbnail lit), only the part *region*
    (``left, top, width, height`` of a *screen* of ``width, height``) covers
    when given.  No capture counts as dark."""
    if shot is None or not shot.thumb_width or not shot.thumb_height:
        return True
    tw, th = shot.thumb_width, shot.thumb_height
    x0, y0, x1, y1 = 0, 0, tw, th
    if region and screen and screen[0] > 0 and screen[1] > 0:
        left, top, width, height = region
        sx, sy = tw / screen[0], th / screen[1]
        x0, y0 = max(0, int(left * sx)), max(0, int(top * sy))
        x1, y1 = min(tw, int((left + width) * sx + 0.99)), min(th, int((top + height) * sy + 0.99))
        if x1 - x0 < 8 or y1 - y0 < 6:
            x0, y0, x1, y1 = 0, 0, tw, th
    rows = b"".join(shot.thumb[(y * tw + x0) * 4:(y * tw + x1) * 4] for y in range(y0, y1))
    return clips.lit_share(rows, 4) < clips.NEARLY_BLACK


class CaptureRunner(gametest.Runner):
    """Launches a game like the tester, records it, and stages what it got."""

    def __init__(self, config: Config, settings: gametest.RunSettings, platform, run_dir: Path, journal,
                 stop_requested: Callable[[], bool] = lambda: False, *, capture: CaptureSettings,
                 stage: Stage, states: dict, tools, sound_factory=None, inputs=None):
        super().__init__(config, settings, platform, run_dir, journal, stop_requested=self._stop_now)
        self.capture = capture
        self.stage = stage
        self.states = states
        self.tools = tools
        self.inputs = inputs
        self.halted = ""            # why the run was stopped early
        self.not_started = 0        # games in a row that didn't start
        self._opened = False        # whether this game's window opened
        self._asked = stop_requested
        self._sound_factory = sound_factory
        self._began = platform.now()
        self._take: Optional[_Take] = None
        self._pending: list = []
        self._play: list = []
        self._rng = random.Random(0)
        self._last_game = False     # "Stop after this game" was noticed

    # -- stopping

    def _stop_now(self) -> bool:
        after = self.run_dir / _testrun.STOP_AFTER_GAME
        if not self.halted and self.inputs is not None and self.inputs.used == "mouse" and not after.exists():
            self.platform.sleep(0.5)    # it may be the click on one of SpinDoctor's Stop buttons
        if self._asked():
            self.halted = self.halted or "a stop was asked for"
        elif self.inputs is not None and self.inputs.used and not after.exists():
            self._halt(f"someone used the {self.inputs.used}")
        return bool(self.halted)

    def _finish_this_one(self, proc, state) -> None:
        """Once, after "Stop after this game": the click put SpinDoctor's
        window in front, so put the game there again for its recording."""
        if self._last_game or not (self.run_dir / _testrun.STOP_AFTER_GAME).exists():
            return
        self._last_game = True
        if state.game_windows and not self._game_in_front(proc, state):
            self.platform.bring_to_front(state.game_windows[0].hwnd)
            self.platform.sleep(0.7)

    def _halt(self, why: str) -> None:
        """Stop the run after the game it is at, the way a stop request does."""
        if not self.halted:
            self.halted = why
            try:
                (self.run_dir / "stop-request").write_text(why, encoding="utf-8")
            except OSError:
                pass

    def _count_start(self, item: gametest.PlannedGame, result: gametest.LaunchResult) -> None:
        """Count the games in a row that didn't start: the tester failed them
        before their window opened (RocketLauncher closed or showed an error,
        nothing opened, a crash).  After ``stop_after_failures`` of them the
        run stops, as a stop request does: the emulator is then most likely
        failing for every game (a missing BIOS, a file it fetches online on
        first start, a broken module), and the rest would fail the same way.
        A game that opened, whatever came of it, starts the count again."""
        if self._opened or result.status != gametest.FAIL:
            self.not_started = 0
            return
        self.not_started += 1
        limit = self.capture.stop_after_failures
        if not limit or self.not_started < limit:
            return
        why = result.reason
        if why.startswith(_DIDNT_START):
            why = why[len(_DIDNT_START):]
        self._halt(f"{self.not_started} games in a row didn't start, so the emulator may not be starting any "
                   f"game. The last, {item.system} > {item.description or item.game}: {why.rstrip('. ')}. "
                   "Start one of them by hand to see what goes wrong, and fix that first")

    # -- the launch

    def launch(self, item: gametest.PlannedGame) -> Optional[gametest.LaunchResult]:
        limit = self.capture.minutes * 60
        if limit and self.platform.now() - self._began >= limit:
            self._halt(f"the {self.capture.minutes} minutes are up")
        if self._stop_now():
            return None
        self._take = None
        self._opened = False
        self._pending, self._play = self.capture.keys_for(item.game, item.description)
        self._rng = random.Random(f"{item.system}\0{item.game}")  # the same game is played the same way
        try:
            result = super().launch(item)
            if result is None:
                return None
            self._count_start(item, result)     # before _finish puts "Nothing saved" in front of the reason
            return self._finish(item, result)
        finally:
            shutil.rmtree(self.run_dir / "takes", ignore_errors=True)

    def on_poll(self, proc, state, opened_at) -> None:
        """Press the keys that are due, then (with ``play``) one at random, only
        while the game is in front.  Called about once a second."""
        self._finish_this_one(proc, state)
        if opened_at is None or state.popups:  # keys wait while its dialog box is up: for the game, not the box
            return
        self._opened = True
        while self._pending and self.platform.now() - opened_at >= self._pending[0][0]:
            _at, key = self._pending.pop(0)
            if self._game_in_front(proc, state):
                self._press(key, 80, state)
        if self._play and not self._pending and self._game_in_front(proc, state):
            key = self._rng.choice(self._play)
            self._press(key, self._rng.randint(*PLAY_HOLD_MS), state)

    def _press(self, key: str, hold_ms: int, state) -> None:
        """Press *key*, or make the click it names (the pointer goes back
        where it was afterward, so it isn't left over the picture)."""
        spot = click_of(key)
        if spot is None:
            self.platform.press_keys(chord(key), hold_ms)
            return
        x, y = spot.point(self._click_area(state))
        self.platform.click(x, y, hold_ms, spot.right)

    def _click_area(self, state) -> tuple[int, int, int, int]:
        """What a click's percentages are of: the inside (client area) of the
        game's front window, else the primary screen."""
        for win in state.game_windows:  # front first
            area = self.platform.client_rect(win.hwnd)
            if area:
                return area
        width, height = self.platform.screen_size()
        return 0, 0, width, height

    def _game_in_front(self, proc, state) -> bool:
        fg = self.platform.foreground_pid()
        return fg == proc.pid or fg in state.alive_game

    def _poll(self, proc, watch, state, fails, opened_at) -> tuple:
        """Wait a second and look again: ``(state, "", "ended" or "stopped")``."""
        p = self.platform
        p.sleep(1)
        if proc.poll() is not None:
            # It ended with a dialog box up, or just after one went: that box is why.
            fails.extend(f"Pop-up window appeared: {watch.named(w)}"
                         for w in watch.ended_with(p.list_processes(), p.list_windows(), p.now()))
            return state, "ended"
        if self.stop_requested():
            return state, "stopped"
        state = watch.update(p.list_processes(), p.list_windows(), now=p.now())
        if state.error_windows:
            fails.append(f"Pop-up window appeared: {watch.named(state.error_windows[0])}")
            return state, "ended"
        if state.crash:
            fails.append("The emulator crashed (Windows crash report appeared)")
            return state, "ended"
        self.on_poll(proc, state, opened_at)
        return state, ""

    def while_running(self, item, proc, watch, state, fails, warns):
        p, c = self.platform, self.capture
        opened_at = p.now() - self.settings.game_seconds
        if not self._game_in_front(proc, state):
            p.bring_to_front(state.game_windows[0].hwnd)
            p.sleep(0.7)
            if not self._game_in_front(proc, state):
                warns.append("Another window stayed in front of the game, so it wasn't recorded")
                return state, False
        # A loading screen: wait for a picture that isn't black and moves.  A
        # still needs no movement (a title screen often stands still), only a
        # picture that isn't black or nearly black; with --settle 0 it is taken
        # at once, as before.
        deadline = p.now() + c.settle
        before = None
        while c.video or c.settle:
            shot = p.capture(160)
            if not c.video:
                if not looks_dark(shot, self._region(state), p.screen_size()):
                    break
            else:
                black = shot is None or gametest.looks_black(shot.pixels, shot.width, shot.height)
                if not black and before is not None and picture_changed(before, shot.thumb):
                    break
                before = None if black else shot.thumb
            if p.now() >= deadline:
                break
            state, end = self._poll(proc, watch, state, fails, opened_at)
            if end:
                return self._ended(state, end, fails)
        until = p.now() + self.settings.popup_grace
        while state.popups and p.now() < until:  # one of its dialog boxes is up: wait until it goes
            state, end = self._poll(proc, watch, state, fails, opened_at)
            if end:
                return self._ended(state, end, fails)
        return self._record_take(item, proc, watch, state, fails, opened_at)

    def _record_take(self, item, proc, watch, state, fails, opened_at):
        p, c = self.platform, self.capture
        region = self._region(state)
        method = self._method(region)
        folder = self.run_dir / "takes"
        seconds = c.seconds if c.video else STILL_SECONDS
        take = _Take(folder / "take.mkv", method=method)
        sound = self._start_sound(take, folder / "sound.raw")
        try:
            recording = self.tools.start_take(method, take.video, seconds, region)
        except clips.ClipError as exc:
            if sound is not None:
                sound.stop()
            fails.append(str(exc))
            return state, False
        end, behind, last_game = "", 0, self._last_game
        deadline = p.now() + seconds + 30
        try:
            while recording.running() and not end:
                state, end = self._poll(proc, watch, state, fails, opened_at)
                if self._last_game != last_game and not end:
                    end = "again"   # SpinDoctor's window is in this one
                behind = 0 if self._game_in_front(proc, state) or p.foreground_pid() == 0 else behind + 1
                if behind >= 2 and not end:
                    take.front = "another window came in front of the game"
                if state.popups and not end:
                    take.front = f"a dialog box came up while it was being recorded: {watch.named(state.popups[0])}"
                if p.now() >= deadline:
                    break
        finally:
            if end or recording.running():
                recording.kill()
            recording.finish()
            if sound is not None:
                sound.stop()
        if end == "again":
            return self._record_take(item, proc, watch, state, fails, opened_at)
        if end:
            return self._ended(state, end, fails)
        if not take.video.is_file() or not take.video.stat().st_size:
            take.error = f"ffmpeg ({method}): {recording.error}" if recording.error else "nothing was recorded"
        if sound is not None and not sound.error and sound.started_at and take.video.is_file():
            take.sound = clips.SoundFile(sound.path, sound.format, sound.rate, sound.channels)
            first = recording.first_frame or recording.started
            take.sound_skip = max(0.0, first - sound.started_at)
        elif sound is not None and sound.error:
            take.sound_note = f"no sound: {sound.error}"
        self._take = take
        return state, False

    def _ended(self, state, end, fails):
        if end == "stopped":
            return state, True
        if not fails:
            fails.append("Game closed by itself while it was being recorded")
        return state, False

    def _region(self, state) -> Optional[tuple[int, int, int, int]]:
        """The part of the screen the game's window covers; None for all of it."""
        if not state.game_windows:
            return None
        sw, sh = self.platform.screen_size()
        w = max(state.game_windows, key=lambda win: win.width * win.height)
        left, top = max(0, w.left), max(0, w.top)
        width, height = min(w.left + w.width, sw) - left, min(w.top + w.height, sh) - top
        if width < 160 or height < 120 or (width >= sw * 0.95 and height >= sh * 0.95):
            return None
        return left, top, width, height

    def _method(self, region) -> str:
        """The way of recording that sees this game.  Desktop Duplication sees
        full-screen games a GDI copy shows frozen; it records one monitor."""
        methods = self.tools.methods()
        if self.platform.monitor_count() != 1 and len(methods) > 1:
            methods = [m for m in methods if m != "ddagrab"]
        usable = ""
        for method in methods:
            a = self.tools.probe(method, region)
            if a.problem or a.is_black:
                continue
            if not a.is_frozen:
                return method
            usable = usable or method
        return usable or methods[-1]

    def _start_sound(self, take: _Take, path: Path):
        if not (self.capture.video and self.capture.sound and self._sound_factory):
            return None
        sound = self._sound_factory(path)
        if not sound.start():
            take.sound_note = f"no sound: {sound.error}"
            return None
        return sound

    # -- what came of it

    def _finish(self, item: gametest.PlannedGame, result: gametest.LaunchResult) -> gametest.LaunchResult:
        take, why = self._take, ""
        if result.status == gametest.FAIL:
            why = result.reason
        elif take is None:
            why = result.reason if result.status == gametest.WARN else "nothing was recorded"
        elif take.error or take.front:
            why = take.error or take.front
        if why:
            return self._judged(result, gametest.FAIL, f"{NOTHING}: {why}")
        a = self.tools.analyze(take.video, self.capture.crop)     # judged on the part that is kept
        if a.problem or a.seconds < 1 or a.is_black:
            return self._judged(result, gametest.FAIL, f"{NOTHING}: {a.verdict}")
        game = self.states.get((item.system, item.game))
        title = game.title if game else item.description or item.game
        stem = game.stem if game else item.game
        crop = clips.choose_crop(self.capture.crop, a)
        size = clips.fit_size(*(crop[:2] if crop else (a.width, a.height)), box=self.capture.size)
        if not self.capture.video and self.capture.settle:
            # --settle waited for a lit picture; one still nearly black isn't the game's still.
            lit = self.tools.still_lit(take.video, crop=crop)
            if lit is not None and lit < clips.NEARLY_BLACK:
                return self._judged(result, gametest.FAIL,
                                    f"{NOTHING}: the picture was nearly black (only {lit:.1%} of it lit)")
        if self.capture.video and not a.is_frozen:
            # A loading icon on black is neither black (it is lit) nor frozen (it spins).
            spot = self.tools.video_spot(take.video, crop=crop)
            if spot is not None:
                why = (f"the picture was nearly black (only {spot:.1%} of it ever lit, in one small spot)"
                       if spot >= 0.0005 else "the picture was black")
                return self._judged(result, gametest.FAIL, f"{NOTHING}: {why}")
        try:
            if self.capture.video and not a.is_frozen:
                return self._judged(result, gametest.PASS, self._save_clip(item, title, stem, take, a, crop, size))
            why = a.verdict if self.capture.video else ""
            entry = self.stage.new_item(item.system, item.game, title, "still", "recorded", stem, ".png", why)
            self.tools.make_still(take.video, self.stage.target(entry), crop=crop, size=size)
            self.stage.add(entry)
            self.stage.save()
        except (clips.ClipError, OSError) as exc:
            return self._judged(result, gametest.FAIL, f"{NOTHING}: {exc}")
        if not why:
            return self._judged(result, gametest.PASS, "Screenshot taken")
        if game is not None and game.video == "still":
            return self._judged(result, gametest.WARN, f"{STILL_ONLY} (it has one already): {why}")
        return self._judged(result, gametest.WARN, f"{STILL_ONLY}: {why}")

    def _save_clip(self, item, title, stem, take: _Take, a, crop, size) -> str:
        mean = peak = None
        if take.sound is not None:
            mean, peak = self.tools.volume(take.sound, take.sound_skip, a.seconds)
        heard = mean is not None and mean > clips.SILENT_DB
        note = "with sound" if heard else (take.sound_note or ("no sound was heard" if take.sound else "no sound"))
        entry = self.stage.new_item(item.system, item.game, title, "video", "recorded", stem, ".mp4", note)
        self.tools.make_clip(take.video, self.stage.target(entry), crop=crop, size=size,
                             sound=take.sound if heard else None, sound_skip=take.sound_skip,
                             gain=clips.gain_db(mean, peak) if heard else 0.0, seconds=self.capture.seconds)
        self.stage.add(entry)
        self.stage.save()
        return f"{SAVED} {int(round(a.seconds))} s, {note}"

    @staticmethod
    def _judged(result, status, reason):
        result.details = [reason] + [d for d in result.details if d != reason]
        result.status, result.reason = status, reason
        return result


# ─── a whole run ──────────────────────────────────────────────────────────────

def check_ready(config: Config, platform) -> None:
    """:class:`CaptureError` when something is open that a run would disturb."""
    names = {p.name.lower() for p in platform.list_processes()}
    if "hyperspin.exe" in names:
        raise CaptureError("HyperSpin is open. Exit HyperSpin first: recording takes over the screen.")
    if gametest.rocketlauncher_running(platform):
        raise CaptureError("RocketLauncher is already running (a game is open). Close it first.")
    exe = Path(config.rocketlauncher_dir) / "RocketLauncher.exe"
    if not exe.is_file():
        raise CaptureError(f"RocketLauncher.exe not found: {exe}")


def wait_until_idle(platform, say: Callable[[str], None] = lambda _text: None,
                    seconds: int = IDLE_SECONDS, limit: int = IDLE_LIMIT) -> None:
    """Return once nobody has used the keyboard or mouse for *seconds*;
    :class:`CaptureError` when that doesn't happen within *limit*."""
    end = platform.now() + limit
    said = False
    while platform.idle_seconds() < seconds:
        if platform.now() >= end:
            raise CaptureError(f"Someone is using the PC (no {seconds} quiet seconds in "
                               f"{limit // 60} minutes). Nothing was started.")
        if not said:
            said = True
            say(f"Starting once nobody has touched the keyboard or mouse for {seconds} seconds.")
        platform.sleep(1)


@dataclass
class CaptureSummary:
    run: gametest.RunSummary
    halted: str = ""


def record(
    config: Config,
    plan: CapturePlan,
    capture: CaptureSettings,
    stage: Stage,
    platform,
    tools,
    *,
    run_dir: Optional[Path] = None,
    sound_factory=None,
    on_result=None,
    cleanup: Optional[str] = None,
) -> CaptureSummary:
    """Record every game of *plan* into *stage*.  The caller has run
    :func:`gametest.recover`, :func:`check_ready` and :func:`wait_until_idle`."""
    settings = gametest.settings_from_config(config, capture.wait)
    inputs = platform.watch_inputs()
    runners: list[CaptureRunner] = []

    def make(*args, **kwargs):
        runner = CaptureRunner(*args, capture=capture, stage=stage, states=plan.states, tools=tools,
                               sound_factory=sound_factory, inputs=inputs, **kwargs)
        runners.append(runner)
        return runner

    platform.keep_display_on(True)
    try:
        summary = gametest.run_plan(
            config, plan.plan, settings, platform, run_dir=run_dir, on_result=on_result, cleanup=cleanup,
            runner_class=make, kind=KIND,
            run_info={"stage": str(stage.folder), "capture": asdict(capture),
                      # Recorded although they had one: carrying on doesn't skip these.
                      "had_video": [list(key) for key, game in plan.states.items() if not wants(game, capture.video)]})
    finally:
        platform.keep_display_on(False)
        inputs.close()
        stage.finish()
    halted = runners[0].halted if runners else ""
    if not (halted or summary.finished) and (summary.run_dir / _testrun.STOP_AFTER_GAME).exists():
        halted = "a stop after that game was asked for"
    return CaptureSummary(summary, halted)


def unfinished_run(config: Config) -> Optional[tuple[Path, dict]]:
    """The newest recording run that didn't finish and still has its stage."""
    for folder, info in gametest.list_runs(_testrun.tests_dir(config), kind=KIND):
        if not info.get("finished") and info.get("stage") and Path(info["stage"]).is_dir():
            return folder, info
    return None


def describe_run(run_dir: Path, info: dict) -> str:
    """Which recording *run_dir* is: "NES started 2026-11-22 10:00"."""
    wheels = sorted({r.get("System", "") for r in gametest.read_csv(run_dir / "plan.csv")} - {""})
    named = ", ".join(wheels[:3]) + (f", and {len(wheels) - 3} more" if len(wheels) > 3 else "")
    started = str(info.get("started") or "")[:16].replace("T", " ")
    return " started ".join(filter(None, (named, started))) or run_dir.name


def close_run(run_dir: Path) -> None:
    """Nothing of *run_dir* is left to record: :func:`unfinished_run` passes it over."""
    gametest._save_run(run_dir, {**gametest.read_run(run_dir), "finished": True})


def resumed_settings(info: dict) -> CaptureSettings:
    """The settings a run was started with (``run.json``)."""
    saved = info.get("capture") if isinstance(info.get("capture"), dict) else {}
    known = {k: v for k, v in saved.items() if k in CaptureSettings.__dataclass_fields__}
    known["presses"] = [tuple(p) for p in known.get("presses") or []]
    known["play"] = [str(k) for k in known.get("play") or []]
    known["own_keys"] = [[str(line[0]), [tuple(p) for p in line[1]], [str(k) for k in line[2]]]
                         for line in known.get("own_keys") or [] if isinstance(line, list) and len(line) == 3]
    known["size"] = clip_box(known.get("size"))
    return CaptureSettings(**known)


def clip_box(value) -> tuple[int, int]:
    """A run's saved ``--size`` as ``(width, height)``.  A run from before
    ``--size``, or a size ``--size`` refuses, gets the usual 640x480."""
    try:
        width, height = (int(n) for n in value)
    except (TypeError, ValueError):
        return clips.CLIP_SIZE
    if not clips.valid_video_size((width, height), clips.LARGEST_CLIP):
        return clips.CLIP_SIZE
    return width, height


def resumed_plan(config: Config, run_dir: Path, states: list[WheelState]) -> CapturePlan:
    """The games of a run that didn't finish; ``run_plan`` skips the done ones
    (and entries that aren't games, which an older version may have planned).
    Games that got a video since the run started are left out.  A run from
    an older version doesn't say which had one already: it keeps them all."""
    plan = gametest.plan_from_rows(gametest.read_csv(run_dir / "plan.csv"))
    gametest.skip_not_games(config, plan)
    games = {(s.system, g.name): g for s in states for g in s.games}
    info = gametest.read_run(run_dir)
    video = resumed_settings(info).video
    keep = {tuple(key) for key in info.get("had_video") or []}
    keep |= {(r["System"], r["Game"]) for r in gametest.read_csv(run_dir / "results.csv")}
    got = [(g.system, g.game) for g in plan.games if "had_video" in info and g.launch
           and (g.system, g.game) not in keep and (g.system, g.game) in games
           and not wants(games[(g.system, g.game)], video)]
    plan.games = [g for g in plan.games if (g.system, g.game) not in got]
    return CapturePlan(plan, {(g.system, g.game): games[(g.system, g.game)] for g in plan.games
                              if (g.system, g.game) in games}, got_video=[games[key] for key in got])
