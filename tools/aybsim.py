#!/usr/bin/env python3
"""Frame-accurate SWF display-list simulator.

Replays the main timeline and all nested sprite timelines on the PC, so the
device never has to know a single SWF display-list rule.  Each frame is
resolved to a flat, absolutely-positioned draw list.
"""

from dataclasses import dataclass, field

from swfparse import IDENTITY, NEUTRAL_CX, Matrix, CXForm, Place, Remove


@dataclass
class DisplayObject:
    char_id: int
    depth: int
    matrix: Matrix = IDENTITY
    cxform: CXForm = NEUTRAL_CX
    ratio: int = None
    clip_depth: int = None
    name: str = None
    instance: "SpriteInstance" = None


@dataclass
class DrawItem:
    """One resolved, absolutely-placed character in a frame's draw list."""
    char_id: int
    matrix: Matrix               # character space (twips) -> stage twips
    cxform: CXForm
    path: tuple                  # depth path, unique + z-ordered
    clip_path: tuple = None      # identity of the mask governing this item
    is_clip: bool = False        # this item *is* a mask, do not draw it


class SpriteInstance:
    __slots__ = ("sprite", "frame", "display")

    def __init__(self, sprite):
        self.sprite = sprite
        self.frame = -1
        self.display = {}

    def advance(self, sim):
        nxt = self.frame + 1
        if nxt >= self.sprite.frame_count:
            nxt = 0
        if nxt <= self.frame:
            # Looping back is a backward seek: Flash rewinds the display list.
            self.display.clear()
        self.frame = nxt
        fresh = sim.execute(self.sprite.frames[nxt], self.display)
        for depth, obj in self.display.items():
            if obj.instance is not None and depth not in fresh:
                obj.instance.advance(sim)


class Simulator:
    def __init__(self, swf, drop_chars=()):
        self.swf = swf
        self.drop = set(drop_chars)
        self.display = {}
        self.frame = -1

    # -------------------------------------------------------------- stepping

    def execute(self, controls, display):
        """Apply one frame's control tags.  Returns depths freshly created."""
        fresh = set()
        for op in controls:
            if isinstance(op, Remove):
                display.pop(op.depth, None)
            elif isinstance(op, Place):
                if op.char_id is not None:
                    if op.char_id in self.drop:
                        display.pop(op.depth, None)
                        continue
                    obj = DisplayObject(
                        char_id=op.char_id,
                        depth=op.depth,
                        matrix=op.matrix or IDENTITY,
                        cxform=op.cxform or NEUTRAL_CX,
                        ratio=op.ratio,
                        clip_depth=op.clip_depth,
                        name=op.name,
                    )
                    sprite = self.swf.sprites.get(op.char_id)
                    if sprite is not None:
                        obj.instance = SpriteInstance(sprite)
                        obj.instance.advance(self)
                    display[op.depth] = obj
                    fresh.add(op.depth)
                else:
                    obj = display.get(op.depth)
                    if obj is None:
                        continue
                    if op.matrix is not None:
                        obj.matrix = op.matrix
                    if op.cxform is not None:
                        obj.cxform = op.cxform
                    if op.ratio is not None:
                        # A ratio change on an existing sprite restarts it.
                        if obj.ratio != op.ratio and obj.instance is not None:
                            obj.instance = SpriteInstance(obj.instance.sprite)
                            obj.instance.advance(self)
                            fresh.add(op.depth)
                        obj.ratio = op.ratio
                    if op.clip_depth is not None:
                        obj.clip_depth = op.clip_depth
        return fresh

    def step(self):
        """Advance the main timeline by one frame."""
        self.frame += 1
        fresh = self.execute(self.swf.frames[self.frame], self.display)
        for depth, obj in self.display.items():
            if obj.instance is not None and depth not in fresh:
                obj.instance.advance(self)

    # ------------------------------------------------------------- flattening

    def draw_list(self, root_matrix=IDENTITY, root_cxform=NEUTRAL_CX):
        """Flatten the display tree into a z-ordered list of DrawItems."""
        out = []
        self._flatten(self.display, root_matrix, root_cxform, (), out)
        return out

    def _flatten(self, display, pmat, pcx, path, out):
        clip_stack = []          # [(until_depth, clip_path)]
        for depth in sorted(display):
            obj = display[depth]
            while clip_stack and depth > clip_stack[-1][0]:
                clip_stack.pop()
            mat = pmat * obj.matrix
            cx = pcx * obj.cxform
            here = path + (depth,)
            clip_path = clip_stack[-1][1] if clip_stack else None
            if obj.clip_depth:
                # A mask: emitted so the converter can resolve it, then it
                # governs everything up to and including clip_depth.
                out.append(DrawItem(obj.char_id, mat, cx, here, clip_path, True))
                clip_stack.append((obj.clip_depth, here))
                continue
            if obj.instance is not None:
                self._flatten(obj.instance.display, mat, cx, here, out)
            else:
                out.append(DrawItem(obj.char_id, mat, cx, here, clip_path, False))
