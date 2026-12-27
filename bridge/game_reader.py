"""Our own reader of RE Outbreak's game state, so the bridge needs no third-party DLL.

It fills the same snapshot the tracker DLL used to (see LUA_PRELUDE / BRIDGE_SNAP in
bridge.py): same keys, same units, same `state` values. Nothing downstream changes:
the guide, the overlays, the recorder and watch_run read it as before.

Read-only. It goes through the bridge's `Ram`, which opens PCSX2 with query and read
rights only and has no write call. Every read can fail; a failed read gives None or
leaves a field out, and never stops the snapshot.

Where the addresses come from
-----------------------------
They are facts about the game's memory, in PS2 address space. Many were first
mapped by the Outbreak Tracker project (Fothsid, killme, phoe-nix, madgamer98), and
we credit them for that. Several are confirmed independently in this repo:

    player record base and stride, HP offset ... VirusEstimator.LAYOUT (disc)
    enemy roster base, 0x60 rows, count byte ... VirusEstimator.LAYOUT (disc)
    the record's +0x38/+0x40 position .......... FastPositions, live
    the record's +0x3C height .................. 11,049 recorded samples on the disc collision floor (11/19)

Everything else is checked against the DLL by shadow mode (`bridge.py --shadow`)
before this reader is trusted alone. Until a field has matched on a real run, treat
it as unconfirmed. The tally lives in _docs/bridge-standalone-plan.md.
"""
from __future__ import annotations

import os
import struct

# Two bytes that tell the discs apart: the 'S' of each executable's boot string.
FILE_PROBE = ((1, 0x2321B3), (2, 0x23DFD3))
SIG = 0x53

# Per-file layout. Offsets inside a player record are relative to its base.
LAYOUT = {
    1: dict(
        player=0x476DD0, pstride=0x10E0,
        scenario=0x3065AA, frames=0x48BF78, difficulty=0x48C01A,
        playernum=0x23BE14, hoststatus=0x62E230,
        itemrandom=0x23BB20, itemrandom2=0x23BBA1, puzzlerandom=0x23BBA0,
        virusmax=0x6E6C70, dead_inv=0x48BDE2,
        pickups=0x39680C, roomitem_ptr=0x23BD90, roomitem_stride=196,
        roster=0x71A030,
        p=dict(hp=0x544, maxhp=0x546, ctype=0xB98, status=0xBA0, virus=0xBAC,
               nameid=0xBB4, antivirus=0xBB6, speed=0xBC0, power=0xBC4,
               equipped=0xC7C, inventory=0xC84, bleed=0xC5A, act=0x54F, costume=0xBBC,
               crit=0xBB0, herb=0xBBA, avg=0xBB8),
        file2_only=False,
    ),
    2: dict(
        player=0x47BD30, pstride=0x1100,
        scenario=0x3137BA, frames=0x4912B8, difficulty=0x49135A,
        playernum=0x24AFCC, hoststatus=0x62DDF0,
        itemrandom=0x24AD30, itemrandom2=0x24ADB1, puzzlerandom=0x24ADB0,
        virusmax=0x728500, dead_inv=0x491146,
        pickups=0x397B7C, roomitem_ptr=0x24AF48, roomitem_stride=192,
        roster=0x760630,
        p=dict(hp=0x540, maxhp=0x542, ctype=0xBB0, status=0xBB8, virus=0xBC4,
               nameid=0xBC8, antivirus=0xBCA, speed=0xBD8, power=0xBDC,
               equipped=0xC8C, inventory=0xC94, bleed=0xC6A, act=0x54B, costume=0xBD0,
               crit=0xBD4, herb=0xBCE),
        file2_only=True,
    ),
}
# File 2 scenario fields. The tracker reads these on File 1 too, where they are
# whatever happens to live there; nothing uses them outside File 2's levels.
F2_EXTRA = dict(gasflag=(0x48FFFC, "<I"), gasrandom=(0x24ADB0, "<B"),
                fighttime2=(0x49124E, "<H"), killedzombies=(0x491268, "<B"))
F2_COIN = 0x491188          # four bytes, two apart, summed
# 12/13 (friend-overlay): the rest of what the Outbreak Tracker shows, so a friend's stream panel can drop it.
# Addresses and read sizes are the tracker's own (madgamer98/OutbreakTracker, F1Addr.h / F2Addr.h / main.c,
# credited in _reference/sources/credits.json). REPORTED until shadow mode matches them against the DLL on a run:
# they are in no SKIP list, so the home bridge's dll+shadow compares every one of them.
F2_RUN = dict(cleared=(0x4912A0, "<B"), wttime=(0x491248, "<H"), escapetime=(0x491256, "<H"),
              fighttime=(0x49126C, "<I"), garagetime=(0x491270, "<I"), gastime=(0x491278, "<I"),
              passwt=(0x48FE7B, "<B"), passdt1=(0x490070, "<H"), passdt2=(0x490072, "<B"),
              passdt3=(0x48FE70, "<B"), passub1=(0x490073, "<H"), passub2=(0x490075, "<B"),
              passub3=(0x48FE76, "<B"), pass4=(0x491268, "<H"))
F1_RUN = dict(cleared=(0x48BF60, "<B"), pass1=(0x48AC13, "<B"), pass2=(0x48AC17, "<B"), pass3=(0x48AC14, "<B"),
              pass4=(0x48AC1A, "<H"), pass5=(0x48AC1B, "<B"), pass6=(0x48AC15, "<B"))
# Breakable doors: (HP u16, lock flag u16), in the tracker's order (its DoorCards pick them per level:
# File 1 Outbreak 1-4, Hellfire 5-8, Decisions 9-10; File 2 Wild Things 1-8, Underbelly 9-12, Flashback 13,
# Desperate Times 14-18, End of the Road 19, the hole).
DOORS = {
    1: [(0x472FC0, 0x48AFBC), (0x473086, 0x48AFEC), (0x4731C0, 0x48AD90), (0x473232, 0x48B058),
        (0x473504, 0x48B10C), (0x473652, 0x48B160), (0x473712, 0x48B190), (0x4737D2, 0x48B1C0),
        (0x4739B6, 0x48B238), (0x473A40, 0x48B25C)],
    2: [(0x477762, 0x490234), (0x477720, 0x490228), (0x477724, 0x49021C), (0x477726, 0x49021C),
        (0x4777E4, 0x490240), (0x4777E0, 0x490240), (0x477824, 0x490258), (0x4779E2, 0x4902B8),
        (0x4778AE, 0x4902E8), (0x4777A4, 0x490234), (0x4778AC, 0x490294), (0x4778AA, 0x490294),
        (0x477B26, 0x490300), (0x477724, 0x49021C), (0x477824, 0x49027C), (0x4777E4, 0x490300),
        (0x4779A0, 0x490294), (0x477A62, 0x4902C4), (0x477B00, 0x48FFF4)],
}
# 12/02: the scenario flag bank, 512 bits (flag f = byte f>>3, bit f&7; little-endian words, so this is the
# game's own bit order). Op 0x0B FLAG_SET groups 0/2 write it and 0xEC/0xE6 test it; the level scripts switch item
# spawn points on from it (_docs/reference/item-spawn-gates.md). DISC: the 0xEC handler builds the base on both
# discs, File 2 0x670ff0 (0x490000 - 0x10), File 1 0x65f910 (0x490000 - 0x5270). File 2 gasflag is word 3 of it.
SCN_FLAGS = {1: 0x48AD90, 2: 0x48FFF0}
SCN_FLAGS_LEN = 64

# x/y are the tracker's names: "y" is the second floor axis (world z); h is the height between them
P_COMMON = dict(enabled=0x00, ingame=0x01, x=0x38, h=0x3C, y=0x40, size=0xB4, room=0x1E2)

# player facing (u16, 0..65535 = 0..360 deg) and motion blocks (f32 frame at +0, u16 id at +0x0E):
# lower half at +0x1E4, upper at +0x204 (found 2026-11-19, in every replay since)
P_FACING, P_MOTION, MOTION_END = 0x92, (0x1E4, 0x204), 0x224   # 12/01: through the upper block's blend state


def _motion(b) -> list:
    out = []
    for at in P_MOTION:
        fr = _u("<f", b, at)
        out += [_u("<H", b, at + 0x0E), round(fr, 1) if fr is not None and fr == fr and 0 <= fr < 1e5 else None]
    return out


def _blend(b) -> list:
    """[lower, upper] blend state of the motion blocks: [step, weight, ticks left] while flag 0x800 is set, else 0."""
    out = []
    for at in P_MOTION:
        fl, step, w, k = _u("<H", b, at + 0x0C), _u("<f", b, at + 0x10), _u("<f", b, at + 0x14), _u("<I", b, at + 0x18)
        ok = fl is not None and fl & 0x800 and step is not None and step == step and 0 < step <= 1 and w == w and k is not None and k < 100
        out.append([round(step, 4), round(w, 4), k] if ok else 0)
    return out


PICKUPS, PICKUP_SIZE = 255, 60
ROSTER_ROWS, ROSTER_SIZE = 80, 0x60
ROOM_SLOTS = 32

# The strings the products match on. Kept exactly as the DLL wrote them, so a guide
# or overlay comparing against "decisions,decisions" or "very hard" keeps working.
SCENARIOS = {1: "outbreak", 2: "hellfire", 28: "the hive", 35: "below freezing point",
             41: "decisions,decisions", 40: "wild things", 10: "underbelly",
             15: "desperate times", 6: "end of the road", 26: "flashback",
             20: "training ground", 29: "elimination 1", 30: "elimination 2",
             27: "elimination 3", 21: "showdown 1", 22: "showdown 2", 23: "showdown 3"}
DIFFICULTIES = {0: "easy", 1: "normal", 2: "hard", 3: "very hard"}
CHARACTERS = ("Kevin", "Mark", "Jim", "George", "David", "Alyssa", "Yoko", "Cindy")


def status_text(file: int, s: int) -> str:
    """The player status byte as the tracker named it. The two files differ above 3."""
    if s in (0, 1, 2, 3):
        return ("OK", "Poison", "Bleed", "Poison+Bleed")[s]
    if file == 1:
        if s >= 0x80:
            return "Zombie"
        if 0x18 <= s <= 0x1C:
            return "Down"
        if s > 0x1C:
            return "Dead"
        if s == 0x04:
            return "Cleared"
        return "unknown"
    if 0x30 <= s <= 0x34:
        return "Zombie"
    if 0x08 <= s < 0x0C:
        return "Down"
    if s == 0x0C:
        return "Down+Gas"
    if s > 0x0C:
        return "Dead"
    if s == 0x04:
        return "Gas"
    if s == 0x06:
        return "Gas+Bleed"
    return "unknown"


def _u(fmt: str, b: bytes | None, off: int = 0):
    if b is None or off + struct.calcsize(fmt) > len(b):
        return None
    return struct.unpack_from(fmt, b, off)[0]


def _f(v: float | None):
    """A float the JSON encoder can carry: NaN and infinities become None."""
    if v is None or v != v or v in (float("inf"), float("-inf")):
        return None
    return v


EMPTY_ITEM = {"id": -1, "type": 0, "count": 0, "pick": 0, "present": 0}


def is_item(it: dict) -> bool:
    """12/22: a pickup record that holds an item. Not a type test: the Handgun is item type 0. A type-0 record
    is an item when someone holds it, the game has a world object for it, or it has rounds (a dead record's
    0xFFFF does not count). Left out: a never-used record (all zero) and an empty pool roll (type 0, count 0,
    the disc pools' "Handgun 0" entry), read 12/22 on a harness boot. An emptied Handgun on the floor of a room not loaded
    (count 0, no object) looks the same as an empty roll and is left out too; in the loaded room it has an object.
    The Lua prelude in bridge.py applies the same test to the DLL's rows."""
    return bool((it.get("type") or 0) > 0 or (it.get("pick") or 0) > 0 or it.get("present")
                or 0 < (it.get("count") or 0) < 0xFFFF)


# OUTBREAK_ITEM_NUM16=1: read an item's spawn number as the 16 bits the game keeps. Off by default (12/23).
ITEM_NUM16 = os.environ.get("OUTBREAK_ITEM_NUM16") == "1"
# Three fixes, on since 12/26 (the user's yes to W91 and W92). Each goes off with its variable set to 0.
# OUTBREAK_F1_PATTERN: read File 1's item pattern where the game keeps it.
# LAYOUT's itemrandom for File 1 is the tracker's address, a slot counter that reads 2 (P3) in every recorded run. The roll
# itself, seed & 3, is stored at 0x23BB28 (DISC GAME.BIN 0x5BA6B4). _scripts/check_file1_pattern_1225.py
F1_PATTERN = os.environ.get("OUTBREAK_F1_PATTERN") != "0"
F1_PATTERN_ADDR = 0x23BB28
# OUTBREAK_HERB_CASE: send Cindy's herb case as the tracker does, four cells (green, blue, red, mixed) with the number held.
# Without it only her first four greens are sent.
HERB_CASE = os.environ.get("OUTBREAK_HERB_CASE") != "0"
# OUTBREAK_FOURTH_HELD: read the player record one byte further, so the fourth thing a personal item holds is sent too (Yoko's
# knapsack, David's tools, Alyssa's picks; Cindy's first four greens). Without it the record
# ends at the third and the list has three cells, not the tracker's four. _scripts/check_fourth_held_1225.py
FOURTH_HELD = os.environ.get("OUTBREAK_FOURTH_HELD") != "0"
HERBS = frozenset((*range(300, 309), 313))            # the item kinds with Herb in the name, plain and mixed
HERB_CELLS = ((5, 9), (14, 9), (23, 9), (32, 1))      # (offset from the bag, places): green, blue, red, mixed


class GameReader:
    """Same interface as the bridge's `Vm`: init() and snap()."""

    def __init__(self, ram, enemy_names: dict[int, str] | None = None):
        self.ram = ram
        self.names = enemy_names or {}

    # -- the Vm interface ----------------------------------------------------

    def init(self) -> bool:
        return self.ram.read(0, 4) is not None

    def snap(self) -> dict:
        ram = self.ram
        if ram.read(0, 4) is None:
            return {"state": "no-emulator"}
        file = self._file()
        if file is None:
            return {"state": "not-outbreak", "game": {"currentFile": 255}}
        L = LAYOUT[file]
        gi = self._game(file, L)
        out = {"game": gi}
        if gi["scenario"] == "":
            out["state"] = "lobby" if (gi.get("hoststatus") or 0) >= 3 else "menus"
            return out
        if (gi.get("frames") or 0) <= 0:
            out["state"] = "loading"
            return out
        out["state"] = "in-game"

        items = self._pickups(L)
        out["players"] = self._players(file, L, items)
        out["roomItems"] = self._room_items(L, items)
        out["items"] = [dict(it) for it in items                   # 12/22: is_item, so a Handgun (type 0) is followed
                        if (it["number"] or 0) > 0 and is_item(it)]
        out["enemies"] = self._enemies(L)
        out["doors"] = [{"id": i + 1, "HP": _u("<H", self.ram.read(hp, 2)), "flag": _u("<H", self.ram.read(fl, 2))}
                        for i, (hp, fl) in enumerate(DOORS.get(file, []))]
        return out

    # -- pieces ----------------------------------------------------------------

    def _file(self) -> int | None:
        for file, addr in FILE_PROBE:
            if self.ram.u8(addr) == SIG:
                return file
        return None

    def _game(self, file: int, L: dict) -> dict:
        r = self.ram
        sc, diff = r.u16(L["scenario"]), r.u8(L["difficulty"])
        gi = {
            "currentFile": file,
            "scenario": SCENARIOS.get(sc, "") if sc is not None else "",
            "difficulty": DIFFICULTIES.get(diff, "") if diff is not None else "",
            "frames": r.u32(L["frames"]),
            "playernum": r.u8(L["playernum"]),
            "hoststatus": r.u8(L["hoststatus"]),
            "itemrandom": r.u8(F1_PATTERN_ADDR if F1_PATTERN and file == 1 else L["itemrandom"]),
            "itemrandom2": r.u8(L["itemrandom2"]),
            "puzzlerandom": r.u8(L["puzzlerandom"]),
        }
        if L["file2_only"]:
            for k, (addr, fmt) in F2_EXTRA.items():
                gi[k] = _u(fmt, r.read(addr, struct.calcsize(fmt)))
            c = r.read(F2_COIN, 7)
            gi["coin"] = (c[0] + c[2] + c[4] + c[6]) & 0xFF if c else None
        else:
            gi.update(gasflag=0, gasrandom=0, fighttime2=0, killedzombies=0, coin=0)
        for k, (addr, fmt) in (F2_RUN if file == 2 else F1_RUN).items():
            gi[k] = _u(fmt, r.read(addr, struct.calcsize(fmt)))
        fl = r.read(SCN_FLAGS[file], SCN_FLAGS_LEN) if file in SCN_FLAGS else None
        gi["flags"] = fl.hex() if fl else None   # 128 hex chars; the guide opens item gates from it
        return gi

    def _pickups(self, L: dict) -> list[dict]:
        """The level's 255 item placements, one 60-byte record each."""
        b = self.ram.read(L["pickups"], PICKUPS * PICKUP_SIZE)
        out = []
        for i in range(PICKUPS):
            o = i * PICKUP_SIZE
            room = _u("<B", b, o + 1)
            # 12/23: the game keeps this number in 16 bits (stored with sh: 2.DAT 0x565954, GAME.BIN 0x5617a4; looked up
            # with lhu: 0x566774, 0x562544). ITEM_NUM16 reads all of it, so points 255-274 arrive as 256-275.
            num = _u("<H", b, o + 4) if ITEM_NUM16 else _u("<B", b, o + 4)
            out.append({
                "slot": i + 1, "id": i + 1,
                # 12/22: the spawn point is filed in one byte as (point + 1) & 0xFF, so End of the Road's point 255
                # (the Elevated highway's first) reads 0. A 0 under a room is that point, sent as 256; a 0 with no room
                # is a starting item never put down (no point). Points 256-274 still arrive as 1-19: the guide's
                # liveItemWrap moves those up by 256 by room. HARNESS 12/22: record 126, Survival Knife, room 63,
                # byte 0 = point 255 (its pool: Survival Knife); record 127, Shotgun 7, byte 1 = point 256.
                "number": num or (256 if room and not ITEM_NUM16 else 0), "type": _u("<H", b, o + 6),
                "count": _u("<H", b, o + 36), "pick": _u("<H", b, o + 40),
                "present": _u("<I", b, o + 32), "mix": _u("<B", b, o + 27),
                "roomid": room,
            })
        return out

    @staticmethod
    def _item(items: list[dict], idx: int | None) -> dict:
        if not idx or idx > len(items):
            return dict(EMPTY_ITEM)
        it = items[idx - 1]
        return {k: it[k] for k in ("id", "type", "count", "pick", "present")}

    def _herb_case(self, items: list[dict], bag: int) -> list[dict]:
        """Cindy's case as four cells: green, blue, red, mixed. From the bag: green +5, blue +14, red +23, nine
        places each, one mixed at +32 (DISC File 2 0x5C6478, 0x5C8838; both files' recordings). A place is a pickup
        index; a cell is the first herb held there with the number held. A used-up herb (count 0) is not counted, nor is
        anything that is not a herb: a used herb's record can be handed to the next thing picked up while the case
        still points at it (11/20 Wild Things, her mixed place on a Revolver; the tracker shows the Revolver).
        Its own read: the record read in _players stops before the case ends."""
        b, out = self.ram.read(bag, 33) or bytes(33), []
        for at, n in HERB_CELLS:
            held = [it for it in (self._item(items, x) for x in b[at:at + n] if x)
                    if it["type"] in HERBS and 0 < it["count"] < 0xFFFF]
            out.append(dict(held[0], count=len(held)) if held else dict(EMPTY_ITEM))
        return out

    def _players(self, file: int, L: dict, items: list[dict]) -> list[dict]:
        r, P = self.ram, L["p"]
        size = max(max(P.values()) + 8, MOTION_END, P["inventory"] + 9 if FOURTH_HELD else 0)
        out = []
        for i in range(4):
            b = r.read(L["player"] + i * L["pstride"], size)
            if b is None:
                continue
            enabled, ingame = b[P_COMMON["enabled"]], b[P_COMMON["ingame"]]
            if not (enabled or ingame):
                continue
            ctype = b[P["ctype"]]
            stat = status_text(file, b[P["status"]])
            cur = _u("<i", b, P["virus"])
            mx = _u("<i", r.read(L["virusmax"] + 4 * ctype, 4)) if ctype < 8 else None
            virus = cur / mx * 100.0 if (cur is not None and mx) else None
            if stat in ("Dead", "Zombie"):
                inv = r.read(L["dead_inv"] + 8 * i, 4) or b"\0\0\0\0"
            else:
                inv = bytes(b[P["inventory"]:P["inventory"] + 4])
            name = CHARACTERS[ctype] if ctype < 8 else "Unknown"
            out.append({
                "slot": i + 1,
                "enabled": bool(enabled), "inGame": bool(ingame),
                "HP": _u("<H", b, P["hp"]), "maxHP": _u("<H", b, P["maxhp"]),
                "bleedtime": _u("<H", b, P["bleed"]),
                "antivirustime": _u("<H", b, P["antivirus"]),
                # 12/13 (friend-overlay, the tracker's offsets): herb pause timer, File 1's antivirus-G timer,
                # and the coin's crit bonus (f32, the tracker prints it as a percent)
                "herbtime": _u("<H", b, P["herb"]),
                "antivirusgtime": _u("<H", b, P["avg"]) if "avg" in P else 0,
                "critBonus": _f(_u("<f", b, P["crit"])),
                "type": name,
                # The DLL named AI partners from its own table. The disc keys those
                # names through a runtime roster we have not located (see
                # extracted_data/characters.json "_open"), so a partner shows its
                # type here. Human players were always their type anyway.
                "name": name,
                "nameID": b[P["nameid"]],
                # 12/10 (guide v15.62): the outfit, the model file's _vv (P<cc>_<vv>.NBD: 0 NORMAL, 1 B ... 4 E). DISC: the
                # model loader File 2 ELF 0x1A9E60 / File 1 0x1A9A5C reads it here; _reference/collision/fidelity-gaps.md #1
                "costume": b[P["costume"]],
                "virus": _f(virus),
                "size": _f(_u("<f", b, P_COMMON["size"])),
                "speed": _f(_u("<f", b, P["speed"])),
                "power": _f(_u("<f", b, P["power"])),
                "positionX": _f(_u("<f", b, P_COMMON["x"])),
                "positionY": _f(_u("<f", b, P_COMMON["y"])),
                "positionHeight": _f(_u("<f", b, P_COMMON["h"])),
                "roomID": _u("<H", b, P_COMMON["room"]),
                # 2026-11-21, for the guide's 3D map: facing and the record's motion blocks
                # (lower, upper: id and frame), the offsets the replays read (build_replays.py)
                "facing": _u("<H", b, P_FACING),
                "motion": _motion(b),
                # 2026-11-22: each block's loop start, -1 for a motion that plays once (flag bit 0, bridge.py loops)
                "motionLoop": [(round(_u("<f", b, at + 8) or 0.0, 1) if (_u("<H", b, at + 0x0C) or 0) & 1 else -1) for at in P_MOTION],
                # 2026-12-01 (motion-fidelity): each block's blend state, [step, weight, ticks left] or 0 (bridge.py blend)
                "motionBlend": _blend(b),
                "motionLen": [(round(_u("<f", b, at + 4) or 0.0, 1)) for at in P_MOTION],   # 12/02: block lengths (bridge.py lengths)
                "status": stat,
                "equipped": b[P["equipped"]],
                # 2026-12-01, the guide's gun parts: record +0xBBC (File 1 +0xBA4, status + 4) bit 0x100000, the condition
                # of motion 403's frame-34 event (the handgun's slide release on a reload, wp action 0; disc 0x56B480).
                # What sets the bit: OPEN (recorded clear on a reload from a loaded gun, set on one other reload, 11/29 DT).
                "wflag": bool((_u("<I", b, P["status"] + 4) or 0) & 0x100000),
                # 2026-12-01: the action byte; 0x80 in the weapon state, where a Rocket Launcher takes its fixed aimed pose
                # (DISC, _docs/held-weapons.md; the guide's 3D VIEW)
                "wact": b[P["act"]],
                # 12/12 (3d-fidelity-gaps): aim pitch, s16 at +0xBE0, 65536 = 360 deg, clamped +-0x2000, up positive.
                # DISC File 2 0x5A7530 (_docs/mips-re-notes.md 12/11). File 1 is +0xBC8 plus an unread term: not sent.
                "aimPitch": _u("<h", b, 0xBE0) if file == 2 else None,
                "inventory": [self._item(items, x) for x in inv],
                # 12/13 (friend-overlay): the personal item and its four-slot list (Alyssa's picks, David's tools,
                # Yoko's knapsack, Cindy's herb case) are the four bytes after the inventory: +4 the item, +5..+8
                # its list, each an index into the pickups like the inventory's. Recording-confirmed both files:
                # 12/05 (File 1 Hellfire, DD, File 2 WT, DT), 12/11 and 12/12 nights, against the DLL's specialItem,
                # 90,000+ time-matched reads, misses only on run-start frames. The list matches the DLL for every
                # character but Cindy, whose case is four cells there and nine places a colour here (settled 12/25: HERB_CASE).
                "specialItem": self._item(items, b[P["inventory"] + 4]),
                "specialInventory": self._herb_case(items, L["player"] + i * L["pstride"] + P["inventory"]) if HERB_CASE and name == "Cindy" else
                [self._item(items, x) for x in b[P["inventory"] + 5:P["inventory"] + 9]],
            })
        return out

    def _room_items(self, L: dict, items: list[dict]) -> list[dict]:
        """The camera room's 32 item slots. Each holds a 1-based pickup index."""
        ptr = self.ram.u32(L["roomitem_ptr"])
        if not ptr:
            return []
        stride = L["roomitem_stride"]
        start = (ptr & 0x1FFFFFF) + 0x40 - stride * ROOM_SLOTS // 2
        b = self.ram.read(start, stride * ROOM_SLOTS)
        if b is None:
            return []
        out = []
        for j in range(ROOM_SLOTS):
            o = j * stride
            idx, en = b[o], _u("<H", b, o + 10)
            if not idx or en != 0xFFFF or idx > len(items):
                continue
            it = items[idx - 1]
            if it["count"] == 0xFFFF or it["mix"] == 0x20:
                continue
            # 12/22: emptiness is not a type test. The Handgun is item type 0, and `type > 0` (carried over from the
            # bridge's 08/30 Lua prelude, no reason written down) hid every Handgun on the floor. Read 12/22 (a harness boot of an EotR mod build,
            # VH, read-only): every enabled slot with type 0 was a real Handgun (count 15, a live `present` object); the
            # type-0 records that are not items (an empty pool roll: type 0, count 0; a never-used record: all zero)
            # only sat in slots whose enable word is not 0xFFFF, already skipped above. What stays out here is a record
            # that is not an item (is_item: no type, holder, world object or rounds), so an emptied Handgun on the
            # floor (count 0, an object) still shows.
            if not is_item(it):
                continue
            row = self._item(items, idx)
            row["slot"] = j + 1
            out.append(row)
        return out

    def _enemies(self, L: dict) -> list[dict]:
        b = self.ram.read(L["roster"], ROSTER_ROWS * ROSTER_SIZE)
        if b is None:
            return []
        out = []
        for i in range(ROSTER_ROWS):
            o = i * ROSTER_SIZE
            mx = _u("<H", b, o + 0x1E)
            if not mx:
                continue
            nid = b[o + 2]
            out.append({
                "slot": i + 1,
                "number": b[o], "flag": b[o + 1], "nameID": nid, "type": b[o + 3],
                "HP": _u("<H", b, o + 0x1C), "maxHP": mx,
                "roomID": b[o + 0x22], "status": b[o + 0x45],
                "name": self.names.get(nid, ""),
            })
        return out


# --------------------------------------------------------------------------
# shadow mode: both readers, every disagreement written down
# --------------------------------------------------------------------------

# Fields the DLL carried that nothing reads. Not compared, because this reader
# does not produce them.
SKIP = {"t", "polls", "fast", "note", "enemyProbe", "doors",
        # 12/13: produced now (_players); the list stays out of the compare while Cindy's herb case disagrees
        "specialInventory", "hosttime",
        # 12/13: critBonus, herbtime, antivirusgtime, cleared, the level timers and the pass bytes are ours
        # now (F2_RUN / F1_RUN), so shadow mode compares them. On File 2 the DLL reads pass1/2/3/5/6 from File 1
        # addresses, junk there; ours leaves them out, so those stay skipped.
        "hostdifficulty", "hostmaxplayer", "hostplayer", "hostscenario",
        "pass1", "pass2", "pass3", "pass5", "pass6", "mix",
        # Names are ours by design (see _players / _enemies); compared by id instead.
        "name",
        # The bridge stamps which reader served the snapshot before the compare, so the
        # two sides always differ on it (11/28: 13,035 of 13,035 comparisons "mismatched").
        "reader"}
FILE2_GAME = set(F2_EXTRA) | {"coin"}


def diff(dll: dict, ours: dict, path: str = "", out: list | None = None,
         file: int | None = None) -> list:
    """Every leaf where the two snapshots disagree, as (path, dll, ours)."""
    if out is None:
        out = []
        file = (dll.get("game") or {}).get("currentFile")
    if isinstance(dll, dict) and isinstance(ours, dict):
        for k in dll:
            if k in SKIP or k.startswith("virusEstimate") or (
                    path == "game" and file == 1 and (k in FILE2_GAME or (F1_PATTERN and k == "itemrandom"))):
                continue
            if k not in ours:
                out.append((f"{path}.{k}".lstrip("."), dll[k], "<missing>"))
                continue
            diff(dll[k], ours[k], f"{path}.{k}".lstrip("."), out, file)
    elif isinstance(dll, list) and isinstance(ours, list):
        if len(dll) != len(ours):
            out.append((f"{path}#len", len(dll), len(ours)))
        for i, (a, b) in enumerate(zip(dll, ours)):
            diff(a, b, f"{path}[{i}]", out, file)
    elif isinstance(dll, float) or isinstance(ours, float):
        if dll is None or ours is None or abs(float(dll) - float(ours)) > 1e-3 * max(1.0, abs(float(dll))):
            if not (dll is None and ours is None):
                out.append((path, dll, ours))
    elif dll != ours:
        out.append((path, dll, ours))
    return out
