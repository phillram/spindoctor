"""Generic builder for LEDBlinky ``.lwax`` animation files.

See ``docs/cabinet-architecture-reference.md`` → "LEDBlinky Animation Files
(.lwax)" for the full story. Short version:

- ``.lwax`` is XML: one ``<Frame Duration="ms">`` per animation step, each
  holding an ``<Intensity>`` (0-48 brightness) and ``<State>`` (0/1 on-off)
  element per LED controller, addressed by ``Device``/``Id``.
- Values persist frame-to-frame unless redeclared — this module only
  redeclares ``Intensity``/``State`` for a controller when its values changed
  from the previous frame, matching the format LedBlinky's own Animation
  Editor produces.
- **A file built by this module cannot be loaded by LedBlinky as-is.**
  LedBlinky Config validates a per-file signature this module cannot
  reproduce (confirmed to be content-derived but not any standard hash under
  a wide search — most likely a keyed signature baked into the LedBlinky
  binary). The one confirmed way to get a valid file: open the generated
  file in ``LEDBlinkyAnimationEditor.exe`` (ships in
  ``<ledblinky_dir>\\Plugins\\LEDBlinky\\``) and use Animation → Save As
  with no edits — the editor signs whatever it saves.
"""
from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator, Optional

from .config import Config

RGB_CHANNELS = ("R", "G", "B")


@dataclass(frozen=True)
class LwaxPort:
    """One physical output port on an LED controller."""

    number: int          # 1-indexed, matches LEDBlinkyInputMap.xml's port number=
    label: str            # control label, e.g. "P1B1", "TRACKBALL"; "" if unwired
    channel: str          # "R", "G", "B" for RGB ports; "" for single-color/unwired


@dataclass(frozen=True)
class LwaxController:
    """One LED controller (board) as declared in LEDBlinkyInputMap.xml."""

    hw_type: str          # numeric type code string, e.g. "3" (PACLED64)
    id: str                # controller id, e.g. "1", "2"
    name: str              # e.g. "PACLED64"
    ports: tuple[LwaxPort, ...]   # length = total port count on the board (e.g. 64)


def parse_input_map(path: Path) -> list[LwaxController]:
    """Parse ``LEDBlinkyInputMap.xml`` into a list of :class:`LwaxController`.

    Raises ``ValueError`` if the file is missing or malformed.
    """
    if not path.exists():
        raise ValueError(f"LEDBlinkyInputMap.xml not found at {path}")
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError as e:
        raise ValueError(f"Could not parse {path}: {e}") from e

    controllers: list[LwaxController] = []
    for ctrl_el in root.findall("ledController"):
        ports = tuple(
            LwaxPort(
                number=int(port_el.get("number", "0")),
                label=port_el.get("label", "") or "",
                channel=port_el.get("type", "") or "",
            )
            for port_el in sorted(
                ctrl_el.findall("port"), key=lambda p: int(p.get("number", "0"))
            )
        )
        controllers.append(
            LwaxController(
                hw_type=ctrl_el.get("type", ""),
                id=ctrl_el.get("id", ""),
                name=ctrl_el.get("name", ""),
                ports=ports,
            )
        )
    return controllers


# label -> list of (controller, ports-for-that-label-in-channel-order)
ControlMap = "dict[str, list[tuple[LwaxController, list[LwaxPort]]]]"


def controls_by_label(controllers: list[LwaxController]) -> ControlMap:
    """Group each controller's ports by label.

    RGB controls yield their 3 ports in R, G, B order; single-color controls
    (blank ``channel``) yield a single-element list. A label appearing on
    more than one controller (unusual, but not disallowed by the format)
    gets an entry per controller.
    """
    result: "dict[str, list[tuple[LwaxController, list[LwaxPort]]]]" = {}
    for controller in controllers:
        by_label: "dict[str, list[LwaxPort]]" = {}
        for port in controller.ports:
            if not port.label:
                continue
            by_label.setdefault(port.label, []).append(port)
        for label, ports in by_label.items():
            # Stable R, G, B order when channel info is present.
            ports_sorted = sorted(
                ports,
                key=lambda p: RGB_CHANNELS.index(p.channel) if p.channel in RGB_CHANNELS else 0,
            )
            result.setdefault(label, []).append((controller, ports_sorted))
    return result


Color = "tuple[int, int, int]"  # (R, G, B), each 0-48


@dataclass
class LwaxFrame:
    duration_ms: int
    colors: "dict[str, Color]" = field(default_factory=dict)


class LwaxAnimation:
    """Builds a sequence of frames addressed by control label, and renders
    the raw (unsigned) ``.lwax`` XML for them.

    Frame 0 implicitly starts every control at ``(0, 0, 0)`` / off. Each
    subsequent call to :meth:`add_frame` only needs to specify the labels
    whose color changed — everything else carries forward, matching how
    LedBlinky's own animations encode holds and fades.
    """

    def __init__(self, controllers: list[LwaxController]):
        self.controllers = controllers
        self._control_map = controls_by_label(controllers)
        self.frames: list[LwaxFrame] = []

    @property
    def labels(self) -> list[str]:
        """All labels (real, wired controls) found in the input map, sorted."""
        return sorted(self._control_map.keys())

    def as_wired(self, labels: "list[str]") -> "list[str]":
        """*labels* spelled as the input map has them, whatever their case."""
        known = {label.lower(): label for label in self._control_map}
        return [known.get(label.lower(), label) for label in labels]

    def add_frame(self, duration_ms: int, colors: "Optional[dict[str, Color]]" = None) -> int:
        """Append a frame. ``colors`` maps label -> (r, g, b), 0-48 each, for
        every label whose color should change starting this frame; omitted
        labels keep whatever color they last had (or (0,0,0) if never set).

        Returns the new frame's index (0-based).
        """
        colors = colors or {}
        unknown = set(colors) - set(self._control_map)
        if unknown:
            raise ValueError(f"Unknown control label(s): {sorted(unknown)}")
        for r, g, b in colors.values():
            for v in (r, g, b):
                if not 0 <= v <= 48:
                    raise ValueError(f"Color channel out of range 0-48: {(r, g, b)}")
        self.frames.append(LwaxFrame(duration_ms=duration_ms, colors=dict(colors)))
        return len(self.frames) - 1

    def _resolved_colors(self) -> "list[dict[str, Color]]":
        """Per-frame full color map (every known label), forward-filled."""
        return list(self._iter_resolved_colors())

    def _iter_resolved_colors(self) -> Iterator[dict[str, Color]]:
        current: "dict[str, Color]" = {label: (0, 0, 0) for label in self._control_map}
        for frame in self.frames:
            current.update(frame.colors)
            yield dict(current)

    def render(self) -> str:
        """Render the raw (unsigned) ``.lwax`` XML text.

        Uses ``Device="<name>" Id="<id>"`` attributes with the real board
        IDs read from the input map — confirmed to import cleanly into
        LEDBlinkyAnimationEditor.exe, which rewrites them to its own
        ``LedHwType=`` form on Save As.
        """
        if not self.frames:
            raise ValueError("Animation has no frames; call add_frame() first.")

        resolved = self._iter_resolved_colors()
        lines = ['<?xml version="1.0" encoding="utf-8"?>', "<LEDAnimation>"]

        prev_intensity: "dict[tuple[str, str], list[int]]" = {}
        prev_state: "dict[tuple[str, str], list[int]]" = {}

        for frame_idx, (frame, colors) in enumerate(zip(self.frames, resolved)):
            lines.append(f'  <Frame Number="{frame_idx + 1}" Duration="{frame.duration_ms}">')
            for controller in self.controllers:
                key = (controller.name, controller.id)
                intensity = [0] * len(controller.ports)
                state = [0] * len(controller.ports)
                for i, port in enumerate(controller.ports):
                    if not port.label:
                        continue
                    r, g, b = colors[port.label]
                    channel_value = {"R": r, "G": g, "B": b}.get(port.channel, r)
                    intensity[i] = channel_value
                    # State just marks "this port is wired" — it stays 1 for
                    # every real port for the whole animation regardless of
                    # the port's instantaneous color value. Intensity alone
                    # carries the visible fade; this matches every confirmed
                    # real file (slowfadeupdown.lwax, the signed rgbfade2.lwax).
                    state[i] = 1

                intensity_changed = frame_idx == 0 or intensity != prev_intensity.get(key)
                state_changed = frame_idx == 0 or state != prev_state.get(key)

                if intensity_changed:
                    csv = ",".join(str(v) for v in intensity)
                    lines.append(
                        f'    <Intensity Device="{controller.name}" Id="{controller.id}" Value="{csv}"/>'
                    )
                if state_changed:
                    csv = ",".join(str(v) for v in state)
                    lines.append(
                        f'    <State Device="{controller.name}" Id="{controller.id}" Value="{csv}"/>'
                    )
                prev_intensity[key] = intensity
                prev_state[key] = state
            lines.append("  </Frame>")

        lines.append("</LEDAnimation>")
        return "\r\n".join(lines) + "\r\n"


def build_color_cycle(
    controllers: list[LwaxController],
    colors: "list[Color]",
    steps_per_leg: int = 48,
    duration_ms: int = 40,
    labels: "Optional[list[str]]" = None,
) -> LwaxAnimation:
    """Fade every control (or just ``labels``, if given) through ``colors``
    in order, looping back to the first color at the end.

    ``steps_per_leg`` frames are generated per color-to-color transition,
    one intensity unit of change per frame for the smoothest possible fade.
    Needs at least 2 colors.
    """
    if len(colors) < 2:
        raise ValueError("Need at least 2 colors to cycle between.")
    animation = LwaxAnimation(controllers)
    target_labels = animation.as_wired(labels) if labels is not None else animation.labels
    unknown = set(target_labels) - set(animation.labels)
    if unknown:
        raise ValueError(f"Unknown control label(s): {sorted(unknown)}")

    num_legs = len(colors)
    for leg in range(num_legs):
        start = colors[leg]
        end = colors[(leg + 1) % num_legs]
        for step in range(steps_per_leg):
            t = step / steps_per_leg
            frame_color = tuple(
                round(start[c] + (end[c] - start[c]) * t) for c in range(3)
            )
            animation.add_frame(duration_ms, {label: frame_color for label in target_labels})
    return animation


def build_wave(
    controllers: list[LwaxController],
    groups: "list[list[str]]",
    lead_color: Color,
    trail_color: "Optional[Color]" = None,
    lag: int = 1,
    frames_per_step: int = 6,
    duration_ms: int = 40,
) -> LwaxAnimation:
    """A traveling front over ``groups``, in the order given, wrapping
    around continuously (LedBlinky loops a full animation file, confirmed
    by observing this cabinet's existing FE-active fade).

    ``groups[i]`` is the list of control labels occupying "position i" —
    e.g. one visual column for a left/right sweep, one row for up/down, or
    one concentric ring for a radial pulse. Direction is entirely encoded
    by the order of ``groups``: pass the same groups reversed to reverse
    the sweep/pulse direction, no separate flag needed.

    With ``trail_color`` set, a second color follows ``lag`` positions
    behind the leading one (a two-color chase); leave it ``None`` for a
    single traveling color with nothing following it (a bare pulse/comet).
    Every label not currently at the front or trail position is off.
    """
    animation = LwaxAnimation(controllers)
    n = len(groups)
    if n == 0:
        raise ValueError("Need at least 1 group.")
    all_labels = [label for group in groups for label in group]
    unknown = set(all_labels) - set(animation.labels)
    if unknown:
        raise ValueError(f"Unknown control label(s): {sorted(unknown)}")
    off = (0, 0, 0)

    for pos in range(n):
        for _step in range(frames_per_step):
            colors = {label: off for label in all_labels}
            for label in groups[pos % n]:
                colors[label] = lead_color
            if trail_color is not None:
                for label in groups[(pos - lag) % n]:
                    colors[label] = trail_color
            animation.add_frame(duration_ms, colors)
    return animation


def build_rain(
    controllers: list[LwaxController],
    drop_groups: "list[list[str]]",
    colors: "list[Color]",
    frames_per_step: int = 5,
    duration_ms: int = 40,
    total_frames: int = 600,
    min_gap_frames: int = 10,
    max_gap_frames: int = 60,
    seed: int = 0,
) -> LwaxAnimation:
    """Independent, randomly-timed "drops" per group, each lighting its
    labels in order (e.g. top button then bottom button) a step at a time,
    to simulate rain falling out of sync across the panel.

    ``drop_groups[i]`` is one drop's ordered label sequence (top to
    bottom). Each group gets its own randomized schedule of drop start
    times spaced ``min_gap_frames``-``max_gap_frames`` apart; drops from
    different groups overlap freely, which is what reads as "rain" rather
    than a synchronized chase. ``colors`` is a palette — each drop picks
    one at random. Deterministic given ``seed``, so a request to "make it
    slower" or "add more colors" can be regenerated exactly except for the
    requested change.
    """
    import random

    if not colors:
        raise ValueError("Need at least 1 color.")
    animation = LwaxAnimation(controllers)
    all_labels = [label for group in drop_groups for label in group]
    unknown = set(all_labels) - set(animation.labels)
    if unknown:
        raise ValueError(f"Unknown control label(s): {sorted(unknown)}")

    rng = random.Random(seed)
    off = (0, 0, 0)
    # schedule[i] = list of (start_frame, color) for drop_groups[i]
    schedule: "list[list[tuple[int, Color]]]" = []
    for _ in drop_groups:
        drops = []
        t = rng.randint(0, max_gap_frames)
        while t < total_frames:
            drops.append((t, colors[rng.randrange(len(colors))]))
            t += rng.randint(min_gap_frames, max_gap_frames)
        schedule.append(drops)

    for frame in range(total_frames):
        frame_colors = {label: off for label in all_labels}
        for group, drops in zip(drop_groups, schedule):
            for start, color in drops:
                elapsed = frame - start
                step = elapsed // frames_per_step
                if 0 <= step < len(group):
                    frame_colors[group[step]] = color
        animation.add_frame(duration_ms, frame_colors)
    return animation


def build_rainbow_scroll(
    controllers: list[LwaxController],
    groups: "list[list[str]]",
    total_frames: int = 96,
    cycles: int = 1,
    duration_ms: int = 40,
    saturation: float = 1.0,
    value: float = 1.0,
) -> LwaxAnimation:
    """A continuous hue gradient across ``groups`` that scrolls over time,
    instead of one solid color sweeping.

    Takes ordered label-groups (same convention as :func:`build_wave` —
    ``groups[i]`` is "whatever occupies position i") rather than a flat
    label list, so labels that share a physical position (e.g. a Start
    button lit at the same spot as an action button) get the identical
    hue instead of two slightly-different neighboring ones.

    Each position's hue is offset from its neighbors by ``1 / len(groups)``
    of the color wheel; every frame nudges the whole gradient forward by
    ``1 / total_frames`` of a cycle, so after ``total_frames`` frames it has
    scrolled exactly ``cycles`` full trips around the wheel and loops
    seamlessly.
    """
    import colorsys

    if not groups:
        raise ValueError("Need at least 1 group.")
    animation = LwaxAnimation(controllers)
    all_labels = [label for group in groups for label in group]
    unknown = set(all_labels) - set(animation.labels)
    if unknown:
        raise ValueError(f"Unknown control label(s): {sorted(unknown)}")

    n = len(groups)
    for frame in range(total_frames):
        phase = (frame / total_frames) * cycles
        colors = {}
        for i, group in enumerate(groups):
            hue = ((i / n) + phase) % 1.0
            r, g, b = colorsys.hsv_to_rgb(hue, saturation, value)
            color = (round(r * 48), round(g * 48), round(b * 48))
            for label in group:
                colors[label] = color
        animation.add_frame(duration_ms, colors)
    return animation


def _smoothstep(t: float) -> float:
    t = 0.0 if t < 0 else 1.0 if t > 1 else t
    return t * t * (3 - 2 * t)


def _fade_frames(color: Color, frames: int, rising: bool) -> "list[Color]":
    """``frames`` smoothstep-eased steps of ``color`` between off and full,
    leaving out both ends (the frames on each side of the fade hold them)."""
    out = []
    for k in range(1, frames + 1):
        u = _smoothstep(k / (frames + 1))
        if not rising:
            u = 1 - u
        out.append(tuple(round(c * u) for c in color))
    return out


def build_fill(
    controllers: list[LwaxController],
    groups: "list[list[str]]",
    fill_color: Color,
    flash_color: "Optional[Color]" = (48, 48, 48),
    frames_per_step: int = 4,
    duration_ms: int = 40,
    hold_frames: int = 20,
    flash_cycles: int = 2,
    flash_frames: int = 6,
    fade_reset_frames: int = 0,
    fade_reset_dark_frames: int = 6,
) -> LwaxAnimation:
    """Fills ``groups`` in order (each already-lit group stays lit as the
    next one joins — an accumulating bar, not a moving dot), holds at full
    for ``hold_frames``, flashes ``flash_color`` a few times, then the whole
    animation loops back to empty and starts filling again.

    Pass ``flash_color=None`` to skip the flash and just hold, then reset.

    ``fade_reset_frames`` above 0 ends the loop without any flash or hard
    cut: after the hold, the full bar fades out over that many eased frames
    and stays dark for ``fade_reset_dark_frames`` before filling again.
    ``flash_color`` is ignored then. The default (0) keeps the flash.
    """
    if not groups:
        raise ValueError("Need at least 1 group.")
    animation = LwaxAnimation(controllers)
    all_labels = [label for group in groups for label in group]
    unknown = set(all_labels) - set(animation.labels)
    if unknown:
        raise ValueError(f"Unknown control label(s): {sorted(unknown)}")

    off = (0, 0, 0)
    lit_so_far: "list[str]" = []
    for group in groups:
        lit_so_far.extend(group)
        for _ in range(frames_per_step):
            colors = {label: off for label in all_labels}
            for label in lit_so_far:
                colors[label] = fill_color
            animation.add_frame(duration_ms, colors)

    full = {label: fill_color for label in all_labels}
    empty = {label: off for label in all_labels}
    for _ in range(hold_frames):
        animation.add_frame(duration_ms, full)

    if fade_reset_frames > 0:
        for color in _fade_frames(fill_color, fade_reset_frames, rising=False):
            animation.add_frame(duration_ms, {label: color for label in all_labels})
        for _ in range(fade_reset_dark_frames):
            animation.add_frame(duration_ms, empty)
    elif flash_color is not None:
        flash = {label: flash_color for label in all_labels}
        for _ in range(flash_cycles):
            for _ in range(flash_frames):
                animation.add_frame(duration_ms, flash)
            for _ in range(flash_frames):
                animation.add_frame(duration_ms, empty)
    return animation


def build_drain(
    controllers: list[LwaxController],
    groups: "list[list[str]]",
    fill_color: Color,
    flash_color: "Optional[Color]" = (48, 0, 0),
    frames_per_step: int = 4,
    duration_ms: int = 40,
    hold_full_frames: int = 15,
    hold_empty_frames: int = 10,
    flash_cycles: int = 2,
    flash_frames: int = 6,
    fade_reset_frames: int = 0,
) -> LwaxAnimation:
    """The inverse of :func:`build_fill`: starts fully lit, then extinguishes
    ``groups`` one at a time in the order given — a countdown/fuse-burning-down
    effect — holds empty, flashes ``flash_color`` a few times as an alert,
    then the whole animation loops back to full and starts draining again.

    Pass ``flash_color=None`` to skip the flash and just hold empty, then reset.

    ``fade_reset_frames`` above 0 ends the loop without any flash or hard
    cut: after the empty hold, the whole panel fades back up to full over
    that many eased frames, straight into the full hold the loop starts
    with. ``flash_color`` is ignored then. The default (0) keeps the flash.
    """
    if not groups:
        raise ValueError("Need at least 1 group.")
    animation = LwaxAnimation(controllers)
    all_labels = [label for group in groups for label in group]
    unknown = set(all_labels) - set(animation.labels)
    if unknown:
        raise ValueError(f"Unknown control label(s): {sorted(unknown)}")

    off = (0, 0, 0)
    full = {label: fill_color for label in all_labels}
    empty = {label: off for label in all_labels}

    for _ in range(hold_full_frames):
        animation.add_frame(duration_ms, full)

    remaining = list(all_labels)
    for group in groups:
        for label in group:
            remaining.remove(label)
        for _ in range(frames_per_step):
            colors = {label: off for label in all_labels}
            for label in remaining:
                colors[label] = fill_color
            animation.add_frame(duration_ms, colors)

    for _ in range(hold_empty_frames):
        animation.add_frame(duration_ms, empty)

    if fade_reset_frames > 0:
        for color in _fade_frames(fill_color, fade_reset_frames, rising=True):
            animation.add_frame(duration_ms, {label: color for label in all_labels})
    elif flash_color is not None:
        flash = {label: flash_color for label in all_labels}
        for _ in range(flash_cycles):
            for _ in range(flash_frames):
                animation.add_frame(duration_ms, flash)
            for _ in range(flash_frames):
                animation.add_frame(duration_ms, empty)
    return animation


def build_alternate(
    controllers: list[LwaxController],
    group_a: "list[str]",
    group_b: "list[str]",
    color_a: Color,
    color_b: Color,
    hold_ms: int = 400,
    cycles: int = 6,
) -> LwaxAnimation:
    """A synchronized two-phase color swap between ``group_a`` and
    ``group_b`` — no motion, just a rhythmic alternation (e.g. a
    checkerboard blink: half the panel is ``color_a`` while the other half
    is ``color_b``, then they swap, in lockstep).
    """
    animation = LwaxAnimation(controllers)
    all_labels = list(group_a) + list(group_b)
    unknown = set(all_labels) - set(animation.labels)
    if unknown:
        raise ValueError(f"Unknown control label(s): {sorted(unknown)}")

    phase1 = {**{label: color_a for label in group_a}, **{label: color_b for label in group_b}}
    phase2 = {**{label: color_b for label in group_a}, **{label: color_a for label in group_b}}
    for _ in range(cycles):
        animation.add_frame(hold_ms, phase1)
        animation.add_frame(hold_ms, phase2)
    return animation


def merge_animations(animation: LwaxAnimation, *others: LwaxAnimation) -> LwaxAnimation:
    """Combine frame-synchronized animations (same controllers, same frame
    count and per-frame durations) into one, by layering each frame's
    per-label colors — later animations' non-off colors take precedence on
    a shared label. Useful for independent effects meant to play at once,
    e.g. two waves racing outward from a shared center in opposite
    directions with different colors.
    """
    all_animations = (animation, *others)
    lengths = {len(a.frames) for a in all_animations}
    if len(lengths) != 1:
        raise ValueError(f"All animations must have the same frame count, got {sorted(lengths)}")

    merged = LwaxAnimation(animation.controllers)
    resolved_lists = [a._resolved_colors() for a in all_animations]
    off = (0, 0, 0)
    for i in range(len(animation.frames)):
        # Start every label at off: add_frame carries unspecified labels
        # forward from the previous frame, so layering only the sources'
        # non-off colors would leave a darkened label lit forever.
        combined: "dict[str, Color]" = {label: off for label in merged.labels}
        for resolved in resolved_lists:
            combined.update({k: v for k, v in resolved[i].items() if v != off})
        merged.add_frame(animation.frames[i].duration_ms, combined)
    return merged


def resolve_input_map_path(config: Config) -> Path:
    if not config.ledblinky_dir:
        raise ValueError(
            "ledblinky_dir not configured. Run: spindoctor config set ledblinky_dir <path>"
        )
    return Path(config.ledblinky_dir) / "LEDBlinkyInputMap.xml"
