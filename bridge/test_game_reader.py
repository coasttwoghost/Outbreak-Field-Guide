"""Checks game_reader against the DLL, using runs you have already recorded.

Every sessions/rec-*.jsonl.gz line holds what the DLL said (players, enemies) and,
beside it, the raw memory those values came from (the four player records and the
enemy roster). This feeds that raw memory to our reader and compares, field by
field. It needs no game and no DLL.

    py test_game_reader.py            all recordings
    py test_game_reader.py --max 200  at most 200 lines per file (quick)
    py test_game_reader.py --dir D    recordings from another folder (a worktree has none of its own)

What it can check: player HP, room, character; enemy nameID, HP, room. What it
can't (the recorder does not save that memory): game info, items, positions,
virus. Those are left to shadow mode on a live run.

12/11 (file1-wall-hits): a damaged recording no longer stops the run. A line that is not JSON or whose saved memory
does not decode (base64 / zlib) is skipped and counted as corrupt; a file whose gzip stream breaks off keeps the
lines read before the break. Each damaged file is named at the end, with what was wrong. A reader that raises on a
good line is a reader bug, not corruption: it is counted as a mismatch ("reader error"), so it still fails the run.
"""
from __future__ import annotations

import argparse
import base64
import gzip
import json
import os
import sys
import zlib
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import game_reader                                           # noqa: E402

# Where the recorder took each block from: VirusEstimator.LAYOUT in bridge.py.
REC = {2: (0x47BD30, 0x1100, 0x760630), 1: (0x476DD0, 0x10E0, 0x71A030)}


class Corrupt(Exception):
    """One recorder line that cannot be decoded (bad JSON, base64 or zlib)."""


class RowRam:
    """A Ram that only knows the blocks one recorder line saved. Raises Corrupt if a block does not decode."""

    def __init__(self, row: dict):
        base, stride, roster = REC[row["file"]]
        self.blocks = []
        try:
            for i, b in enumerate(row.get("rec") or []):
                if b:
                    self.blocks.append((base + i * stride, zlib.decompress(base64.b64decode(b))))
            if row.get("roster"):
                self.blocks.append((roster, zlib.decompress(base64.b64decode(row["roster"]))))
        except (ValueError, TypeError, zlib.error) as e:      # binascii.Error is a ValueError
            raise Corrupt(f"saved memory: {type(e).__name__}") from e

    def read(self, addr, size):
        for a, b in self.blocks:
            if a <= addr and addr + size <= a + len(b):
                return b[addr - a: addr - a + size]
            if a <= addr < a + len(b):                       # a longer read than was saved
                return (b[addr - a:] + bytes(size))[:size]
        return None

    def u8(self, a):
        b = self.read(a, 1)
        return b[0] if b else None

    def u16(self, a):
        b = self.read(a, 2)
        return int.from_bytes(b, "little") if b else None

    def u32(self, a):
        b = self.read(a, 4)
        return int.from_bytes(b, "little") if b else None


def check(path: Path, limit: int, corrupt: dict | None = None) -> tuple[int, dict]:
    """(lines compared, mismatches). Damage goes to `corrupt` (what -> count), never stops the file."""
    lines, bad = 0, {}
    corrupt = {} if corrupt is None else corrupt

    def hurt(what):
        corrupt[what] = corrupt.get(what, 0) + 1

    try:
        with gzip.open(path, "rt", encoding="utf-8", errors="strict") as f:
            for n, line in enumerate(f):
                if limit and n >= limit:
                    break
                try:
                    row = json.loads(line)
                    if not isinstance(row, dict):
                        raise Corrupt("not an object")
                    if row.get("file") not in REC:
                        continue
                    ram = RowRam(row)
                except json.JSONDecodeError:
                    hurt("line not JSON")
                    continue
                except Corrupt as e:
                    hurt(str(e))
                    continue
                try:
                    lines += 1
                    compare(row, ram, bad)
                except Exception as e:                       # the reader failed on a line that decoded
                    bad[f"reader error {type(e).__name__}"] = bad.get(f"reader error {type(e).__name__}", 0) + 1
    except (EOFError, OSError, zlib.error, UnicodeDecodeError) as e:   # gzip.BadGzipFile is an OSError
        hurt(f"stream broke after {lines} lines: {type(e).__name__}")
    return lines, bad


def compare(row: dict, ram: RowRam, bad: dict):
    r = game_reader.GameReader(ram)
    L = game_reader.LAYOUT[row["file"]]
    ours_p = {p["slot"]: p for p in r._players(row["file"], L, [])}
    ours_e = {e["slot"]: e for e in r._enemies(L)}
    for slot, name, hp, _virus, room, *_ in row.get("players") or []:
        o = ours_p.get(slot)
        if o is None:
            bad["player missing"] = bad.get("player missing", 0) + 1
            continue
        for k, want, got in (("HP", hp, o["HP"]), ("roomID", room, o["roomID"]),
                             ("name", name, o["type"])):
            if want != got:
                bad[f"player.{k}"] = bad.get(f"player.{k}", 0) + 1
    # The roster count byte limits what was saved; rows past it are not compared.
    for slot, nid, hp, room in row.get("enemies") or []:
        o = ours_e.get(slot)
        if o is None:
            bad["enemy missing"] = bad.get("enemy missing", 0) + 1
            continue
        for k, want, got in (("nameID", nid, o["nameID"]), ("HP", hp, o["HP"]),
                             ("roomID", room, o["roomID"])):
            if want != got:
                bad[f"enemy.{k}"] = bad.get(f"enemy.{k}", 0) + 1


class FakeRam:
    """32 MB of zeroes with chosen values poked in, for the self-test."""

    def __init__(self):
        self.mem = bytearray(0x2000000)

    def put(self, addr, fmt, v):
        import struct
        struct.pack_into(fmt, self.mem, addr, v)

    def read(self, addr, size):
        return bytes(self.mem[addr:addr + size])

    def u8(self, a):
        return self.mem[a]

    def u16(self, a):
        return int.from_bytes(self.mem[a:a + 2], "little")

    def u32(self, a):
        return int.from_bytes(self.mem[a:a + 4], "little")


def switch_tests() -> list:
    """[(name, got, wanted)] for W91 and W92's switches, on unless set to 0 (12/26)."""
    import bridge
    names = ("F1_PATTERN", "HERB_CASE", "FOURTH_HELD")
    was = [getattr(game_reader, k) for k in names]
    out = [("switches on unless set to 0", was, [os.environ.get("OUTBREAK_" + k) != "0" for k in names])]
    game_reader.FOURTH_HELD = False
    try:
        # OUTBREAK_F1_PATTERN: File 1 only, in our reader and over the DLL's snapshot
        for file in (1, 2):
            L, r = game_reader.LAYOUT[file], FakeRam()
            r.put(L["itemrandom"], "<B", 2)
            r.put(game_reader.F1_PATTERN_ADDR, "<B", 1)
            for on in (False, True):
                game_reader.F1_PATTERN = on
                want = 1 if on and file == 1 else 2
                out.append((f"File {file} pattern, switch {on}", game_reader.GameReader(r)._game(file, L)["itemrandom"], want))
                dll = {"game": {"currentFile": file, "itemrandom": 2}}
                bridge.fix_f1_pattern(dll, r)
                out.append((f"File {file} pattern over the DLL, switch {on}", dll["game"]["itemrandom"], want))
                d = game_reader.diff({"game": {"currentFile": file, "itemrandom": 2}}, {"game": {"currentFile": file, "itemrandom": 1}})
                out.append((f"File {file} shadow compare, switch {on}", len(d), 0 if on and file == 1 else 1))
        for snap in ({"game": None}, {}, {"game": {"currentFile": 1}}):
            before = json.dumps(snap)
            bridge.fix_f1_pattern(snap, r)
            out.append((f"nothing to fix in {before}", json.dumps(snap), before))
        # OUTBREAK_HERB_CASE: greens in places 1, 6 and 9 (one used up), one blue, a red place
        # left pointing at a Revolver, one mixed; Cindy only
        for file in (1, 2):
            L, r = game_reader.LAYOUT[file], FakeRam()
            P, herbs = L["p"], {1: (300, 1), 2: (300, 1), 3: (300, 0), 4: (301, 1), 5: (304, 1), 6: (7, 5)}
            for i in range(1, 11):
                kind, count = herbs.get(i, (0, 0))
                r.put(L["pickups"] + (i - 1) * 60 + 6, "<H", kind)
                r.put(L["pickups"] + (i - 1) * 60 + 36, "<H", count)
            for seat, who in enumerate(("Cindy", "Yoko")):
                b = L["player"] + seat * L["pstride"]
                r.put(b, "<B", 1)
                r.put(b + 1, "<B", 1)
                r.put(b + P["ctype"], "<B", game_reader.CHARACTERS.index(who))
                for at, i in ((5, 1), (10, 2), (13, 3), (15, 4), (23, 6), (32, 5)):
                    r.put(b + P["inventory"] + at, "<B", i)
            for on in (False, True):
                game_reader.HERB_CASE = on
                rd = game_reader.GameReader(r)
                cells = [[(c["id"], c["type"], c["count"]) for c in p["specialInventory"]] for p in rd._players(file, L, rd._pickups(L))]
                first4 = [(1, 300, 1), (-1, 0, 0), (-1, 0, 0)]       # three, not four: the read ends a byte short of the last
                out.append((f"File {file} Cindy's case, switch {on}", cells[0],
                            [(1, 300, 2), (4, 301, 1), (-1, 0, 0), (5, 304, 1)] if on else first4))
                out.append((f"File {file} Yoko's knapsack, switch {on}", cells[1], first4))
        # OUTBREAK_FOURTH_HELD: four things held, on both files, beside each setting of the herb switch
        held = {"Yoko": (412, (300, 254, 309, 316)), "David": (406, (407, 408, 409, 410)), "Alyssa": (411, (414, 415, 416, 417)), "Cindy": (413, (300, 300, 300, 300))}
        for file in (1, 2):
            L, r, item = game_reader.LAYOUT[file], FakeRam(), 0
            P, want = L["p"], {}
            for seat, (who, (own, kinds)) in enumerate(held.items()):
                b = L["player"] + seat * L["pstride"]
                r.put(b, "<B", 1)
                r.put(b + 1, "<B", 1)
                r.put(b + P["ctype"], "<B", game_reader.CHARACTERS.index(who))
                for at, kind in enumerate((own, *kinds)):
                    item += 1
                    r.put(L["pickups"] + (item - 1) * 60 + 6, "<H", kind)
                    r.put(L["pickups"] + (item - 1) * 60 + 36, "<H", 1)
                    r.put(b + P["inventory"] + 4 + at, "<B", item)
                want[who] = own, [(item - 3 + k, kinds[k]) for k in range(4)]
            for fourth in (False, True):
                for herb in (False, True):
                    game_reader.FOURTH_HELD, game_reader.HERB_CASE = fourth, herb
                    rd = game_reader.GameReader(r)
                    for p in rd._players(file, L, rd._pickups(L)):
                        own, cells = want[p["name"]]
                        cells = cells if fourth else cells[:3]
                        if p["name"] == "Cindy" and herb:        # four greens in one cell, whatever the other switch says
                            cells = [cells[0], (-1, 0), (-1, 0), (-1, 0)]
                            out.append((f"File {file} greens held, fourth {fourth}", p["specialInventory"][0]["count"], 4))
                        out.append((f"File {file} {p['name']}, fourth {fourth}, herb case {herb}",
                                    (p["specialItem"]["type"], [(c["id"], c["type"]) for c in p["specialInventory"]]), (own, cells)))
    finally:
        for k, v in zip(names, was):
            setattr(game_reader, k, v)
    return out


def cure_tests() -> list:
    """[(name, got, wanted)] for OUTBREAK_LONGER_CURE (W97, 12/27): two cures close together, on a made-up teammate.

    got is (cures counted, frames of pause left at frame 900)."""
    import bridge
    V = bridge.VirusEstimator
    HERB, HERB2, SPRAY, LARGE = 300, 301, 316, 317             # 30, 30, 90 and 180 s

    def play(on, bag, uses=(), arm=(), heal=()):
        """uses: (frame, item type) leaves the bag. arm: (frame, bit) his record's cure-arm bits. heal: frames his health rises."""
        est, log = V(), []
        est.ram = type("NoRam", (), {"read": lambda *a: None, "u8": lambda *a: None})()
        est._stamp("1222+pause+inv")
        est.LONGER_CURE = on
        est._log = lambda snap, what, p, **m: log.append(m.get("seconds")) if what == "cure" else None
        base = {"state": 1, "akind": 0, "aid": 0, "flags": 0, "item": None, "gas": False, "down": False, "playdead": False, "held": False,
                "full": False, "daylight": False}
        now = [0]
        est._raw = lambda p, snap: dict(base, arm=sum(b for f, b in arm if f <= now[0]))
        for fr in range(0, 901, 15):
            now[0] = fr
            left = list(bag)
            for f, kind in uses:
                if f <= fr:
                    left.remove(kind)
            inv = [{"id": 5 + i, "type": k, "count": 1} for i, k in enumerate(bag) if k in left]
            me = {"slot": 1, "name": "Alyssa", "type": "Alyssa", "virus": 10 + fr / 1000, "HP": 2000, "maxHP": 2000, "roomID": 1, "inventory": []}
            mate = {"slot": 2, "name": "Cindy", "type": "Cindy", "virus": 500 / V.GAUGE["Cindy"][1], "maxHP": 1500, "roomID": 1,
                    "HP": 500 + 300 * sum(f <= fr for f in heal), "inventory": inv}
            est.feed({"state": "in-game", "players": [me, mate],
                      "game": {"frames": fr, "currentFile": 2, "scenario": "hellfire", "difficulty": "very hard"}})
        return len(log), est.calm.get(2, 0)

    def left(n, secs, f):
        """n cures counted, the pause being `secs` from frame f on (the poll that sees it is paused already)"""
        return n, secs * 30 - (900 - f + 15)

    out = [("longer cure: on unless set to 0", V.LONGER_CURE, os.environ.get("OUTBREAK_LONGER_CURE") != "0")]
    for name, args, off, on in (
            ("short, then long 2 s later", ([HERB, LARGE], [(600, HERB), (660, LARGE)]), left(1, 30, 600), left(2, 180, 660)),
            ("long, then short 2 s later", ([HERB, LARGE], [(600, LARGE), (660, HERB)]), left(1, 180, 600), left(1, 180, 600)),
            ("30 s, 90 s, 180 s within 3 s", ([HERB, SPRAY, LARGE], [(600, HERB), (630, SPRAY), (660, LARGE)]), left(1, 30, 600), left(3, 180, 660)),
            ("two equal ones 2 s apart", ([HERB, HERB2], [(600, HERB), (660, HERB2)]), left(1, 30, 600), left(1, 30, 600)),
            ("a second one at exactly 3 s", ([HERB, HERB2], [(600, HERB), (690, HERB2)]), left(1, 30, 600), left(1, 30, 600)),
            ("a second one just over 3 s later", ([HERB, HERB2], [(600, HERB), (705, HERB2)]), left(2, 30, 705), left(2, 30, 705)),
            ("a longer one just over 3 s later", ([HERB, LARGE], [(600, HERB), (705, LARGE)]), left(2, 180, 705), left(2, 180, 705)),
            ("one use seen twice: bag, then his record", ([LARGE], [(600, LARGE)], [(630, 0x10)]), left(1, 180, 600), left(1, 180, 600)),
            ("one use seen twice: his record, then the bag", ([LARGE], [(630, LARGE)], [(600, 0x10)]), left(1, 180, 600), left(1, 180, 600)),
            ("one use seen twice: health first, then the bag", ([HERB], [(630, HERB)], [], [600]), left(1, 30, 600), left(1, 30, 600)),
            ("one use, short sign first, then its real length", ([LARGE], [(630, LARGE)], [], [600]), left(1, 30, 600), left(2, 180, 630))):
        for switch, want in ((False, off), (True, on)):
            out.append((f"longer cure {'on' if switch else 'off'}: {name}", play(switch, *args), want))
    return out


def selftest() -> int:
    """Decode a hand-built File 2 memory image and check every field lands.

    This proves the reader's plumbing (offsets wired to the right keys, filters,
    the room-item indirection), not the addresses themselves: those are checked
    against the DLL, by the recordings above and by shadow mode.
    """
    r = FakeRam()
    L = game_reader.LAYOUT[2]
    P = L["p"]
    r.put(0x23DFD3, "<B", 0x53)                          # File 2
    r.put(L["scenario"], "<H", 15)
    r.put(L["difficulty"], "<B", 3)
    r.put(L["frames"], "<I", 5000)
    r.put(L["itemrandom"], "<B", 2)
    r.put(L["puzzlerandom"], "<B", 1)
    base = L["player"] + L["pstride"]                    # slot 2
    r.put(base + 0, "<B", 1)
    r.put(base + 1, "<B", 1)
    r.put(base + P["hp"], "<H", 1500)
    r.put(base + P["maxhp"], "<H", 2000)
    r.put(base + P["ctype"], "<B", 5)                    # Alyssa
    r.put(base + P["virus"], "<i", 250)
    r.put(L["virusmax"] + 4 * 5, "<i", 1000)
    r.put(base + 0x38, "<f", 1234.5)
    r.put(base + 0x1E2, "<H", 11)
    r.put(base + P["inventory"], "<B", 3)                # holds pickup #3
    pk = L["pickups"] + 2 * 60                           # pickup #3
    r.put(pk + 1, "<B", 11)
    r.put(pk + 4, "<B", 1)
    r.put(pk + 6, "<H", 316)
    r.put(pk + 36, "<H", 1)
    ptr = 0x500000
    r.put(L["roomitem_ptr"], "<I", ptr)
    slot = ptr + 0x40 - 192 * 32 // 2 + 4 * 192          # room slot 5
    r.put(slot, "<B", 3)
    r.put(slot + 10, "<H", 0xFFFF)
    # 12/22: a Handgun on the floor is type 0 (pickup #9, 15 rounds, a world object) and must show;
    # a blank record (pickup #10, all zero) in an enabled slot must not
    hg = L["pickups"] + 8 * 60
    r.put(hg + 1, "<B", 11)
    r.put(hg + 4, "<B", 2)
    r.put(hg + 36, "<H", 15)
    r.put(hg + 32, "<I", 0x3BA040)
    r.put(slot + 192, "<B", 9)                           # room slot 6
    r.put(slot + 192 + 10, "<H", 0xFFFF)
    r.put(slot + 2 * 192, "<B", 10)                      # room slot 7
    r.put(slot + 2 * 192 + 10, "<H", 0xFFFF)
    # a Handgun in hand, emptied: pickup #11, type 0, count 0, held by seat 2 (pick 2), inventory slot 2
    hh = L["pickups"] + 10 * 60
    r.put(hh + 1, "<B", 11)
    r.put(hh + 4, "<B", 3)
    r.put(hh + 40, "<H", 2)
    r.put(base + P["inventory"] + 1, "<B", 11)
    # point 255, filed as byte 0 under room 63 (pickup #12, Survival Knife): kept, as number 256. A starting item
    # never put down (pickup #13, byte 0, no room, held by seat 2) stays out of items[], as before
    p255 = L["pickups"] + 11 * 60
    r.put(p255 + 4, "<H", 256)                           # 16 bits in the game: the low byte reads 0
    r.put(p255 + 1, "<B", 63)
    r.put(p255 + 6, "<H", 100)
    r.put(p255 + 36, "<H", 1)
    st = L["pickups"] + 12 * 60
    r.put(st + 6, "<H", 210)
    r.put(st + 36, "<H", 7)
    r.put(st + 40, "<H", 2)
    row = L["roster"] + 0x60                             # roster slot 2
    r.put(row + 2, "<B", 33)
    r.put(row + 0x1C, "<H", 900)
    r.put(row + 0x1E, "<H", 1200)
    r.put(row + 0x22, "<B", 7)

    s = game_reader.GameReader(r, {33: "Stalker"}).snap()
    g, p = s["game"], s["players"][0]
    want = [
        (s["state"], "in-game"), (g["currentFile"], 2), (g["scenario"], "desperate times"),
        (g["difficulty"], "very hard"), (g["frames"], 5000), (g["itemrandom"], 2),
        (g["puzzlerandom"], 1), (len(s["players"]), 1), (p["slot"], 2), (p["HP"], 1500),
        (p["type"], "Alyssa"), (round(p["virus"], 3), 25.0), (p["positionX"], 1234.5),
        (p["roomID"], 11), (p["status"], "OK"), (p["inventory"][0]["type"], 316),
        (p["inventory"][1]["id"], 11), (p["inventory"][1]["type"], 0), (p["inventory"][2]["id"], -1),
        (len(s["items"]), 4), (s["items"][0]["roomid"], 11), ([i["id"] for i in s["items"]], [3, 9, 11, 12]),
        (s["items"][3]["number"], 256), (s["items"][3]["roomid"], 63),
        (len(s["roomItems"]), 2), (s["roomItems"][0]["slot"], 5),
        (s["roomItems"][0]["id"], 3), (s["roomItems"][1]["slot"], 6), (s["roomItems"][1]["id"], 9),
        (s["roomItems"][1]["type"], 0), (s["roomItems"][1]["count"], 15), (len(s["enemies"]), 1), (s["enemies"][0]["slot"], 2),
        (s["enemies"][0]["name"], "Stalker"), (s["enemies"][0]["roomID"], 7),
    ]
    bad = [(i, got, exp) for i, (got, exp) in enumerate(want) if got != exp]
    # OUTBREAK_ITEM_NUM16: the whole 16-bit number, and no guess for a 0
    was, game_reader.ITEM_NUM16 = game_reader.ITEM_NUM16, True
    r.put(p255 + 4, "<H", 256)
    r.put(st + 4, "<H", 0)
    n16 = {i["id"]: i["number"] for i in game_reader.GameReader(r)._pickups(L)}
    r.put(p255 + 4, "<H", 260)
    n16b = {i["id"]: i["number"] for i in game_reader.GameReader(r)._pickups(L)}
    game_reader.ITEM_NUM16 = False
    n8 = {i["id"]: i["number"] for i in game_reader.GameReader(r)._pickups(L)}
    game_reader.ITEM_NUM16 = was
    got16 = (n16[12], n16[13], n16b[12], n8[12], [n16[i] == n8[i] for i in (3, 9, 11)])
    if got16 != (256, 0, 260, 4, [True] * 3):
        bad.append(("16-bit number", got16, None))
    switches = switch_tests() + cure_tests()
    bad += [(name, got, exp) for name, got, exp in switches if got != exp]
    r.put(0x23DFD3, "<B", 0)
    if game_reader.GameReader(r).snap()["state"] != "not-outbreak":
        bad.append(("not-outbreak", None, None))
    n = len(want) + 2 + len(switches)
    print(f"  selftest: {n - len(bad)}/{n} {'ok' if not bad else bad}")
    return 1 if bad else 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--max", type=int, default=0)
    ap.add_argument("--dir", type=Path, default=HERE / "sessions", help="folder of rec-*.jsonl.gz (default sessions/)")
    ap.add_argument("--selftest", action="store_true",
                    help="no recordings needed: decode a hand-built memory image")
    args = ap.parse_args()
    if args.selftest:
        return selftest()
    files = sorted(args.dir.glob("rec-*.jsonl.gz"))
    if not files:
        print(f"no recordings in {args.dir}")
        return 0
    total, worst, damaged = 0, 0, {}
    for p in files:
        corrupt = {}
        n, bad = check(p, args.max, corrupt)
        total += n
        worst = max(worst, sum(bad.values()))
        if corrupt:
            damaged[p.name] = corrupt
        print(f"  {p.name:34} {n:6} lines  {'OK' if not bad else bad}{'  (damaged, see below)' if corrupt else ''}")
    print(f"\n  {total} lines compared, {'all match' if not worst else 'MISMATCHES above'}")
    if damaged:
        print(f"\n  {len(damaged)} damaged recording(s), the bad lines skipped (not mismatches):")
        for name, c in damaged.items():
            print(f"    {name:34} " + ", ".join(f"{k} x{v}" if not k.startswith("stream") else k for k, v in c.items()))
    return 1 if worst else 0


if __name__ == "__main__":
    raise SystemExit(main())
