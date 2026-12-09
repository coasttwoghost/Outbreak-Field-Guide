"""Every item in the level, followed through the run: who took it, where it was put down.

The game keeps one record per item for the whole level (the 255-row pickup table
game_reader._pickups reads, the tracker DLL's getItem2). Read off tonight's
recordings (11/20 and 11/21, 21 watch files, 11,000+ record changes), each field
behaves like this. CAPTURE-OBSERVED: consistent across every recorded change,
not traced in the game's code.

  pick    0 on the floor, else the lobby seat (1-4) holding it. A player's
          inventory slots point at these same records (inventory[i].id), and
          every held record's `pick` names the seat whose inventory holds it.
  number  the spawn point it is filed under, 1-based (number - 1 is the disc's
          spawn-point index, LIVE_MAP.i). Picking up leaves it alone. Putting an
          item down re-files it: `number` and `roomid` become a slot in the room
          it was dropped in (1,110 drops: 958 re-filed, 697 of them in a new room).
          So after a drop `number` is bookkeeping, not a place.
  roomid  the room it is filed under. A held item keeps the room it came from.
  mix     0x20 once it is gone from the world: used, or combined into another
          (the other record changes `type`, e.g. Green Herb 300 -> Mixed 305).
  count   rounds or uses. 0xFFFF marks a dead record.

New records appear when a starting item (a character's own gun, say) is put
down for the first time: it never had a pickup record before.

What this adds is the history the table forgets. A dropped item's own position
is not in the table, so it is taken from the player who put it down, at the
poll it was put down. CAPTURE-OBSERVED as fair: across 657 dropped items later
picked up again, the picker stood a median 40 units (p90 123, max 360) from
where the dropper stood; authored spawns are picked up from a median 85 units.

Output, as snap["itemLog"]:

  run      what this ledger is following ("<scenario>|<difficulty>|<t0>")
  items    {id: {type, count, state, by, room, home, moved, pos, took}}
           state  "floor" | "held" | "used"
           by     the seat holding it (held), or the last seat that held it
           spawn  its type when first seen (a herb mixed while held changes type)
           home   the spawn point it was first seen filed under (number - 1).
                  Kept after a move: it says where the item came FROM
           moved  put down since this ledger started watching it, or re-filed
                  on the floor: it is no longer at `home`
           pos    [x, z, h] in world units where it was put down, or null
           took   the seat that first took it from its spawn point
  held     {seat: [ids]} in inventory order, as the players' own records say
  events   the last EVENTS changes, oldest first:
           {f: frames, t: unix time, k: kind, id, type, from, to, room}
           kind: pickup | drop | handover | used | mixed

This module never reads memory and never writes any. It only watches the
snapshots the reader already produced.
"""
from __future__ import annotations

import time

GONE_MIX = 0x20
INV_KEYS = ("inventory", "equipped", "specialItem", "specialInventory", "status", "type")
DEAD_COUNT = 0xFFFF
EVENTS = 48


def _state(it: dict) -> str:
    if (it.get("mix") or 0) == GONE_MIX or (it.get("count") or 0) == DEAD_COUNT:
        return "used"
    return "held" if (it.get("pick") or 0) > 0 else "floor"


class ItemLedger:
    def __init__(self):
        self.reset(None)

    def reset(self, run):
        self.run = run
        self.items = {}          # id -> ledger row
        self.prev = {}           # id -> last raw record
        self.events = []
        self.pos = {}            # seat -> (x, z, h, room) last known
        self.inv = {}            # seat -> [ids]
        self.frames = 0

    # -- input ------------------------------------------------------------

    def feed(self, snap: dict) -> None:
        """Follow one snapshot, and attach the ledger to it."""
        if snap.get("state") != "in-game":
            return
        g = snap.get("game") or {}
        frames = g.get("frames") or snap.get("frames") or 0
        run = f"{g.get('scenario', '')}|{g.get('difficulty', '')}"
        # a new run: another level, or the clock went back (a retry starts at 0)
        if self.run is None or not self.run.startswith(run + "|") or frames + 300 < self.frames:
            self.reset(f"{run}|{int(snap.get('t') or time.time())}")
        self.frames = frames
        self.now = snap.get("t") or time.time()
        before = dict(self.inv)
        self._players(snap.get("players") or [])
        lost = {}                 # seat -> types that left its inventory this poll
        for s, old in before.items():
            now = {i for i, _ in self.inv.get(s, [])}
            gone = [t for i, t in old if i not in now]
            if gone:
                lost[s] = gone
        items = snap.get("items")
        if items:          # an empty list is a feed without items (a replay), not an empty level
            self._items(items, frames, lost)
        snap["itemLog"] = self.out()

    def _players(self, players: list) -> None:
        for p in players:
            s = p.get("slot")
            if not s:
                continue
            x, z = p.get("positionX"), p.get("positionY")
            if x is not None and z is not None:
                self.pos[s] = (x, z, p.get("positionHeight"), p.get("roomID"))
            inv = p.get("inventory")
            if isinstance(inv, list):
                self.inv[s] = [(i.get("id"), i.get("type")) for i in inv
                               if isinstance(i, dict) and (i.get("id") or -1) > 0]

    def _items(self, items: list, frames: int, lost: dict) -> None:
        first = not self.prev
        cur = {}
        for it in items:
            if isinstance(it, dict) and it.get("id") is not None:
                cur[it["id"]] = it
        for i, b in cur.items():
            a = self.prev.get(i)
            st = _state(b)
            row = self.items.get(i)
            if row is None:
                row = self.items[i] = {
                    "type": b.get("type"), "spawn": b.get("type"), "count": b.get("count"), "state": st,
                    "by": b.get("pick") or None, "room": b.get("roomid"),
                    "home": (b.get("number") or 0) - 1 if (b.get("number") or 0) > 0 else None,
                    "moved": False, "pos": None, "took": None}
                if not first and st == "floor":
                    # a record born on the floor mid-run: a starting item put down
                    seat = next((s for s, ts in lost.items() if b.get("type") in ts), None)
                    row["home"] = None                        # it never spawned anywhere
                    self._drop(row, i, b, seat, frames, born=True)
                continue
            if a is None:
                continue
            ap, bp = a.get("pick") or 0, b.get("pick") or 0
            if st == "used" and _state(a) != "used":
                self._event(frames, "used", i, b, ap or row["by"], None, b.get("roomid"))
                row["by"] = ap or row["by"]
            elif ap == 0 and bp > 0:
                if not row["moved"] and row["took"] is None:
                    row["took"] = bp
                self._event(frames, "pickup", i, b, None, bp, b.get("roomid"))
                row["by"] = bp
            elif ap > 0 and bp == 0 and st == "floor":
                self._drop(row, i, b, ap, frames)
            elif ap > 0 and bp > 0 and ap != bp:
                self._event(frames, "handover", i, b, ap, bp, b.get("roomid"))
                row["by"] = bp
            elif bp > 0 and a.get("type") != b.get("type"):
                self._event(frames, "mixed", i, b, bp, bp, b.get("roomid"), was=a.get("type"))
            elif st == "floor" and (a.get("number") != b.get("number") or a.get("roomid") != b.get("roomid")):
                row["moved"] = True                           # re-filed on the floor: not where it spawned
            row.update(type=b.get("type"), count=b.get("count"), state=st, room=b.get("roomid"))
        # An item combined straight off the floor goes "used" with no holder, on the
        # same poll that the combiner's own item changes type (a held item keeps its
        # spawn room, so the match is on the room the combiner is standing in).
        now = [e for e in self.events if e["f"] == frames]
        for e in now:
            if e["k"] == "used" and e["from"] is None:
                mixes = [x for x in now if x["k"] == "mixed"]
                here = [x for x in mixes if (self.pos.get(x["from"]) or (0, 0, 0, None))[3] == e["room"]]
                m = (here or (mixes if len(mixes) == 1 else [None]))[0]
                if m:
                    e["from"] = m["from"]
                    row = self.items.get(e["id"])
                    if row:
                        row["by"] = m["from"]
                        if row["took"] is None and not row["moved"]:
                            row["took"] = m["from"]
        self.prev = cur

    def _drop(self, row, i, b, seat, frames, born=False):
        p = self.pos.get(seat) if seat else None
        if p is None:
            # nobody's inventory explains it: the nearest player standing in that room
            here = [q for q in self.pos.values() if q[3] == b.get("roomid")]
            p = here[0] if len(here) == 1 else None
        row["moved"] = True
        row["pos"] = [round(p[0], 1), round(p[1], 1), None if p[2] is None else round(p[2], 1)] if p else None
        row["state"], row["room"] = "floor", b.get("roomid")
        self._event(frames, "drop", i, b, seat, None, b.get("roomid"), new=born or None)

    def _event(self, frames, kind, i, b, frm, to, room, **extra):
        e = {"f": frames, "t": round(self.now, 2), "k": kind, "id": i, "type": b.get("type"),
             "from": frm or None, "to": to or None, "room": room}
        e.update({k: v for k, v in extra.items() if v is not None})
        self.events.append(e)
        del self.events[:-EVENTS]

    # -- output -----------------------------------------------------------

    def out(self) -> dict:
        return {"v": 1, "run": self.run, "items": {str(k): v for k, v in self.items.items()},
                "held": {str(s): [i for i, _ in ids] for s, ids in self.inv.items()}, "events": list(self.events)}


class WatchItems:
    """Items for a replayed run, from the watch_run.py snapshot file recorded beside it.

    The recorder's rec-*.jsonl.gz has no item table, so a replay used to send
    `items: []` and the guide could not show a single pickup. watch-*.snap.jsonl.gz
    has the table, every change at 4 Hz, with the players. This plays the ledger
    over the whole watch file once, and answers "the table and the ledger at time t".
    """

    def __init__(self, path, t0: float, t1: float):
        import bisect
        import gzip
        import json
        self._bisect = bisect
        self.path, self.times, self.rows = path, [], []
        self.ptimes, self.prows, last = [], [], None    # the players' inventories, on change
        led, st = ItemLedger(), {"game": {}}
        try:
            with gzip.open(path, "rt", encoding="utf-8") as f:
                for line in f:
                    d = json.loads(line)
                    st["game"].update(d.get("game") or {})
                    for k in ("players", "items", "state"):
                        if k in d:
                            st[k] = d[k]
                    t = d.get("t") or 0
                    if t < t0 - 60 or t > t1 + 60:
                        continue
                    snap = {"t": t, "state": st.get("state"), "game": dict(st["game"], frames=d.get("frames")),
                            "players": st.get("players") or [],
                            "items": st.get("items") if "items" in d else []}
                    led.feed(snap)
                    if "players" in d:
                        inv = {str(p.get("slot")): {k: p.get(k) for k in INV_KEYS if k in p}
                               for p in d["players"] if isinstance(p, dict)}
                        js = json.dumps(inv, separators=(",", ":"))
                        if js != last:
                            last = js
                            self.ptimes.append(t)
                            self.prows.append(js)
                    if "items" in d and "itemLog" in snap:     # the ledger moves only with the table
                        self.times.append(t)
                        self.rows.append(json.dumps({"items": st.get("items") or [],
                                                     "itemLog": snap["itemLog"]},
                                                    separators=(",", ":")))
        except (EOFError, OSError, ValueError):
            pass                                    # a cut-off file still gives what it has

    def __bool__(self):
        return bool(self.rows)

    def at(self, t: float) -> dict | None:
        import json
        i = self._bisect.bisect_right(self.times, t) - 1
        return json.loads(self.rows[i]) if i >= 0 else None

    def players_at(self, t: float) -> dict:
        """{slot: {inventory, equipped, specialItem, ...}} as the watch file had them at t."""
        import json
        i = self._bisect.bisect_right(self.ptimes, t) - 1
        return json.loads(self.prows[i]) if i >= 0 else {}

    @classmethod
    def for_rec(cls, rec, t0: float, t1: float):
        """The watch file that covers this recording, if one was running."""
        import gzip
        import json
        here = rec.parent
        same = here / rec.name.replace("rec-", "watch-", 1).replace(".jsonl.gz", ".snap.jsonl.gz")
        cands = [same] if same.is_file() else []
        for p in sorted(here.glob("watch-*.snap.jsonl.gz")):
            if p == same:
                continue
            try:
                with gzip.open(p, "rt", encoding="utf-8") as f:
                    first = json.loads(f.readline()).get("t") or 0
            except (EOFError, OSError, ValueError):
                continue
            if first <= t0 + 30 and p.stat().st_mtime >= t1 - 30:
                cands.append(p)
        for p in cands:
            w = cls(p, t0, t1)
            if w:
                return w
        return None
