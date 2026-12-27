"""Outbreak Field Guide bridge -- serves the guide and feeds it live game state.

One process.  It does three things:

  1. loads lua51.dll + luaoutbreaktracker.dll and polls PCSX2 for game state
  2. serves the field guide HTML over http://localhost:8777
  3. serves that state at /live.json for the guide to read

Design law: the bridge may only ever REMOVE work from the player.  If PCSX2 is
not running, if the DLLs are missing, if the game is on the title screen -- the
guide still opens and behaves exactly as it does off disk.  Nothing here is
allowed to become a step the player has to perform.

Read-only.  luaoutbreaktracker.dll imports ReadProcessMemory and not
WriteProcessMemory; we never write a byte into the emulator.  This is what makes
the tool safe to run against the obsrv.org public server.

Usage:
    py bridge.py                 serve + open a browser
    py bridge.py --lan           also accept connections from the local network
    py bridge.py --no-browser    don't open a browser
    py bridge.py --port 9000     use a different port
    py bridge.py --probe         print one snapshot as JSON and exit
    py bridge.py --no-record     do not save the raw memory of a match to sessions/

Also served: /virus, a page for typing in a virus figure a teammate reads out.
"""
from __future__ import annotations

import argparse
import base64
import bisect
import copy
import ctypes
import gzip
import http.server
import json
import math
import os
import re
import socket
import socketserver
import struct
import sys
import threading
import time
import webbrowser
import zlib
from pathlib import Path

import game_reader
import item_ledger

APP = "Outbreak Field Guide"
MAKER = "ALYSSA:C 100%"      # the maker's pen name; build_public_repo.py checks it is still here
DEFAULT_PORT = 8777
POLL_HZ = 4.0
FAST_HZ = 15.0              # FastPositions; the game runs about 30, so every other frame
REINIT_EVERY = 5.0          # seconds between tracker.init() retries, as the tracker does

# --------------------------------------------------------------------------
# locating our pieces
# --------------------------------------------------------------------------

def data_dir() -> Path:
    """Where the packaged app keeps what it writes: downloaded guides, logs.

    Not next to the exe. A user who double-clicks it inside the zip runs it from
    a throwaway temp folder, and anything saved there is gone next time.
    """
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(base) / APP


def guide_cache() -> Path:
    return data_dir() / "guides"


def _bases() -> list[Path]:
    """Every directory we are willing to look in, best first.

    The guide is picked by version, not by folder, so the order matters only for
    the DLLs. Packaged, three guides can be in play: the one built into the exe,
    one the user dropped next to it, and one the update check downloaded. The
    newest wins.
    """
    here = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    exe = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else here
    out = [exe, here, exe / "_internal", exe / "lib", here / "lib", Path.cwd()]
    if getattr(sys, "frozen", False):
        out.append(guide_cache())
    # running from the repo: the tracker and the guide live a couple of levels up
    root = Path(__file__).resolve().parent.parent.parent
    out += [root / "Outbreak_Tracker", root / "_Field Guide", root]
    seen, uniq = set(), []
    for p in out:
        if p not in seen:
            seen.add(p)
            uniq.append(p)
    return uniq


def find_file(name: str) -> Path | None:
    for b in _bases():
        p = b / name
        if p.is_file():
            return p
    return None


_VER = re.compile(r"-v(\d+)\.(\d+)", re.I)


def find_guide() -> Path | None:
    """Highest-numbered obsrv-field-guide-v*.html we can see.

    Never assume a version: list the folder and take the newest.
    """
    best, best_key = None, ()
    for b in _bases():
        if not b.is_dir():
            continue
        for p in b.glob("obsrv-field-guide-v*.html"):
            m = _VER.search(p.name)
            key = (int(m.group(1)), int(m.group(2))) if m else (0, 0)
            if key > best_key:
                best, best_key = p, key
    return best


def find_team_overlay() -> Path | None:
    """Highest-numbered team-overlay-v*.html: built into the exe, downloaded into
    guide_cache() by OverlayUpdater, or in the repo's Stream Overlay folder.
    12/13 (friend-overlay): the stream panel a streamer adds to OBS as
    http://127.0.0.1:8777/overlay. Its settings live in that address, so a newer
    page replaces the look and never the setup."""
    best, best_key = None, ()
    root = Path(__file__).resolve().parent.parent.parent
    for b in [*_bases(), guide_cache(), root / "Stream Overlay"]:
        if not b.is_dir():
            continue
        for p in b.glob("team-overlay-v*.html"):
            key = guide_version(p)
            if key > best_key:
                best, best_key = p, key
    return best


def guide_version(p: Path | None) -> tuple[int, int]:
    m = _VER.search(p.name) if p else None
    return (int(m.group(1)), int(m.group(2))) if m else (0, 0)


# Where the packaged bridge asks whether a newer guide exists. Empty until the
# public site is up; --update-url overrides it. The address serves JSON:
#     {"version": "14.50", "url": "obsrv-field-guide-v14.50.html", "sha256": "..."}
# `url` may be relative to the JSON's own address. `sha256` is optional but checked
# when present.
UPDATE_URL = "https://outbreak-field-guide.outbreak-intel.workers.dev/guide-version.json"
UPDATE_MAX = 32 * 1024 * 1024
# 12/13: the team overlay updates the same way, from its own file beside the guide's:
#     {"version": "1.1", "url": "team-overlay-v1.1.html", "sha256": "..."}
OVERLAY_UPDATE_URL = UPDATE_URL.rsplit("/", 1)[0] + "/team-overlay-version.json"


class GuideUpdater(threading.Thread):
    """Fetches a newer guide in the background, once, at startup.

    The design law applies: this may only remove work. It never delays the guide
    opening, never asks anything, and any failure (offline, slow, a bad file) is
    silent apart from one line in the console. A downloaded guide is saved under
    guide_cache() and the handler picks it up on the next page load, because
    find_guide() re-resolves by version on every request.
    """

    daemon = True
    TIMEOUT = 6.0

    PREFIX, LABEL = "obsrv-field-guide", "Update  "

    def __init__(self, url: str, current: Path | None):
        super().__init__(name="guide-update")
        self.url, self.current = url, current
        self.result = "not run"

    def _get(self, url: str, limit: int) -> bytes:
        import urllib.request
        req = urllib.request.Request(url, headers={"User-Agent": f"{APP} bridge"})
        with urllib.request.urlopen(req, timeout=self.TIMEOUT) as r:
            body = r.read(limit + 1)
        if len(body) > limit:
            raise ValueError("too large")
        return body

    def run(self):
        import hashlib
        import urllib.parse
        try:
            if not self.url.lower().startswith("https://"):
                raise ValueError("update address must be https")
            info = json.loads(self._get(self.url, 64 * 1024).decode("utf-8"))
            m = re.fullmatch(r"(\d+)\.(\d+)", str(info.get("version", "")))
            if not m:
                raise ValueError("no version in the update file")
            have = guide_version(self.current)
            want = (int(m.group(1)), int(m.group(2)))
            if want <= have:
                self.result = f"up to date (v{have[0]}.{have[1]})"
                return
            src = urllib.parse.urljoin(self.url, str(info.get("url") or ""))
            if not src.lower().startswith("https://"):
                raise ValueError("guide address must be https")
            body = self._get(src, UPDATE_MAX)
            sha = info.get("sha256")
            if sha and hashlib.sha256(body).hexdigest() != str(sha).lower():
                raise ValueError("checksum mismatch")
            head = body[:512].removeprefix(b"\xef\xbb\xbf").lstrip().lower()   # the guide has a BOM
            if not (head.startswith(b"<!doctype html") or head.startswith(b"<html")):
                raise ValueError("not an HTML page")
            folder = guide_cache()
            folder.mkdir(parents=True, exist_ok=True)
            out = folder / f"{self.PREFIX}-v{want[0]}.{want[1]}.html"
            tmp = out.with_suffix(".part")
            tmp.write_bytes(body)
            tmp.replace(out)
            self.result = f"downloaded v{want[0]}.{want[1]}, reload the page to use it"
        except Exception as e:                      # noqa: BLE001 - offline is normal
            self.result = f"skipped ({type(e).__name__}: {e})"
        finally:
            print(f"  {self.LABEL}  {self.result}")


class OverlayUpdater(GuideUpdater):
    """The team overlay's copy of GuideUpdater (12/13): a newer team-overlay-v*.html from
    the site lands in guide_cache(), and /overlay serves the highest version it can see."""
    PREFIX, LABEL = "team-overlay", "Overlay "


def zip_trap() -> bool:
    """True when Windows is running us straight out of a zip.

    Double-clicking an exe inside a zip in Explorer extracts that one file to
    %TEMP%\\Temp1_<name>.zip\\ and runs it. Packaged as one file, the bridge
    still works from there, but nothing beside it (the share .bat, a dropped-in
    guide) does, so the banner says so.
    """
    if not getattr(sys, "frozen", False):
        return False
    tmp = os.environ.get("TEMP", "")
    if not tmp:
        return False
    p = str(Path(sys.executable).resolve()).lower()
    return p.startswith(str(Path(tmp).resolve()).lower()) and ".zip" in p


# --------------------------------------------------------------------------
# the Lua side
# --------------------------------------------------------------------------

# Serialises the tracker's tables to JSON inside Lua, so Python only ever has to
# carry one string back across the ctypes boundary.  Everything is pcall-wrapped:
# a single failing read must not cost us the whole snapshot.
LUA_PRELUDE = r"""
local fmt, byte, gsub = string.format, string.byte, string.gsub

local function esc(s)
  return (gsub(tostring(s), '[%c"\\]', function(c)
    if c == '"'  then return '\\"'  end
    if c == '\\' then return '\\\\' end
    if c == '\n' then return '\\n'  end
    if c == '\r' then return '\\r'  end
    if c == '\t' then return '\\t'  end
    return fmt('\\u%04x', byte(c))
  end))
end

local enc

local function isarray(t)
  local n = 0
  for k in pairs(t) do
    if type(k) ~= 'number' then return false end
    n = n + 1
  end
  return n == #t
end

local function val(v)
  local t = type(v)
  if t == 'number' then
    if v ~= v or v == math.huge or v == -math.huge then return 'null' end
    if v == math.floor(v) and v < 1e15 and v > -1e15 then return fmt('%d', v) end
    return fmt('%.14g', v)
  elseif t == 'boolean' then return tostring(v)
  elseif t == 'nil'     then return 'null'
  elseif t == 'table'   then return enc(v)
  else return '"' .. esc(v) .. '"' end
end

enc = function(t)
  local out = {}
  if isarray(t) then
    for i = 1, #t do out[#out + 1] = val(t[i]) end
    return '[' .. table.concat(out, ',') .. ']'
  end
  local keys = {}
  for k in pairs(t) do keys[#keys + 1] = tostring(k) end
  table.sort(keys)
  for _, k in ipairs(keys) do
    local v = t[k]
    if v == nil then v = t[tonumber(k)] end
    out[#out + 1] = '"' .. esc(k) .. '":' .. val(v)
  end
  return '{' .. table.concat(out, ',') .. '}'
end

local function try(fn, ...)
  local ok, r = pcall(fn, ...)
  if ok then return r end
  return nil
end

-- 12/22: a pickup record that holds an item, the same test as game_reader.is_item. The Handgun is item type 0,
-- so type > 0 hid every Handgun: held, it has a holder; on the floor, a world object or rounds.
function ISITEM(it)
  local c = it.count or 0
  return (it.type or 0) > 0 or (it.pick or 0) > 0 or ((it.present or 0) ~= 0) or (c > 0 and c < 0xFFFF)
end

INITED = false

function BRIDGE_INIT()
  INITED = try(tracker.init) and true or false
  return INITED
end

-- One poll.  Mirrors the tracker's own order: lobby, room, entities, then read.
function BRIDGE_SNAP()
  local out = {}

  if not INITED then
    out.state = 'no-emulator'
    return enc(out)
  end

  try(tracker.updateLobby)
  try(tracker.updateRoom)
  try(tracker.update)

  local gi = try(tracker.getGameInfo)
  if type(gi) ~= 'table' then
    out.state = 'no-game-info'
    return enc(out)
  end
  out.game = gi

  -- currentFile 255 is the tracker's "attached, but this is not Outbreak"
  local file = gi.currentFile or 0
  if file == 255 then
    out.state = 'not-outbreak'
    return enc(out)
  end
  if file == 0 then
    out.state = 'booting'
    return enc(out)
  end

  local scen   = gi.scenario or ''
  local frames = gi.frames or 0
  if scen == '' then
    out.state = (gi.hoststatus or 0) >= 3 and 'lobby' or 'menus'
    return enc(out)
  end
  if frames <= 0 then
    out.state = 'loading'
    return enc(out)
  end
  out.state = 'in-game'

  -- players -------------------------------------------------------------
  local players = {}
  for i = 1, 4 do
    local p = try(tracker.getPlayer, i)
    if type(p) == 'table' and (p.inGame or p.enabled) then
      p.slot = i
      players[#players + 1] = p
    end
  end
  out.players = players

  -- items in the room the camera is in (32 spawn slots, with pick/present) --
  local cur = try(tracker.getItem, 1)
  if type(cur) == 'table' and type(cur.roomitem) == 'table' then
    local live = {}
    for i = 1, 32 do
      local it = cur.roomitem[i]
      -- 12/22: not a type test (the Handgun is type 0): ISITEM is game_reader.is_item
      if type(it) == 'table' and it.id ~= -1 and ISITEM(it) then
        it.slot = i
        live[#live + 1] = it
      end
    end
    out.roomItems = live
  end

  -- every item placement in the level, carrying its room id ---------------
  local all = {}
  for i = 1, 255 do
    local it = try(tracker.getItem2, i)
    -- 12/22: point 255 is filed as byte 0 ((point + 1) & 0xFF); a 0 under a room is that point (game_reader._pickups)
    if type(it) == 'table' and (it.number or 0) == 0 and (it.roomid or 0) ~= 0 then it.number = 256 end
    if type(it) == 'table' and (it.number or 0) > 0 and ISITEM(it) then
      it.slot = i
      all[#all + 1] = it
    end
  end
  out.items = all

  -- the level's enemy roster ---------------------------------------------
  local en = {}
  for i = 1, 80 do
    local e = try(tracker.getEnemyList, i)
    if type(e) == 'table' and (e.maxHP or 0) > 0 then
      e.slot = i
      en[#en + 1] = e
    end
  end
  out.enemies = en

  -- getEnemy is a SEPARATE getter from getEnemyList and has never been called
  -- here. getEnemyList returns no coordinates; whether this one does is the
  -- open question behind live enemy positions, and the DLL's field-name pool
  -- is shared across every getter so it cannot be answered by inspection.
  -- Two slots, merged in only where they add a key the roster lacks, so the
  -- answer shows up in a capture without bloating every poll.
  local probe = {}
  for i = 1, 2 do
    local e = try(tracker.getEnemy, i)
    if type(e) == 'table' then
      probe[#probe + 1] = e
    end
  end
  if #probe > 0 then
    out.enemyProbe = probe
  end

  -- doors, from the getter the tracker's DoorCard draws. It lists 1 to 4 on
  -- Outbreak. Nothing has recorded these yet, so they go in the rec lines too.
  if scen == 'outbreak' then
    local doors = {}
    for i = 1, 4 do
      local d = try(tracker.getDoor, i)
      if type(d) == 'table' then
        d.id = i
        doors[#doors + 1] = d
      end
    end
    out.doors = doors
  end

  return enc(out)
end
"""


class LuaError(RuntimeError):
    pass


class Vm:
    """A Lua 5.1 state with luaoutbreaktracker loaded into it.

    Owned by exactly one thread -- the poller.  Lua states are not re-entrant and
    neither is the tracker DLL's global emulator handle.
    """

    def __init__(self, lua_dll: Path, tracker_dll: Path):
        os.add_dll_directory(str(lua_dll.parent))
        self.lua = ctypes.CDLL(str(lua_dll))
        L = self.lua
        L.luaL_newstate.restype = ctypes.c_void_p
        L.luaL_openlibs.argtypes = [ctypes.c_void_p]
        L.luaL_loadstring.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
        L.luaL_loadstring.restype = ctypes.c_int
        L.lua_pcall.argtypes = [ctypes.c_void_p] + [ctypes.c_int] * 3
        L.lua_pcall.restype = ctypes.c_int
        L.lua_tolstring.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                    ctypes.POINTER(ctypes.c_size_t)]
        L.lua_tolstring.restype = ctypes.c_void_p
        L.lua_settop.argtypes = [ctypes.c_void_p, ctypes.c_int]

        self.S = L.luaL_newstate()
        if not self.S:
            raise LuaError("could not create a Lua state")
        L.luaL_openlibs(ctypes.c_void_p(self.S))

        self.mod = ctypes.CDLL(str(tracker_dll))
        opener = getattr(self.mod, "luaopen_luaoutbreaktracker")
        opener.argtypes = [ctypes.c_void_p]
        opener.restype = ctypes.c_int
        opener(ctypes.c_void_p(self.S))

        if self.run("return type(tracker)") != "table":
            raise LuaError("luaoutbreaktracker loaded but exposed no 'tracker' table")
        self.run(LUA_PRELUDE + "\nreturn 'ok'")

    def _str(self) -> str:
        n = ctypes.c_size_t(0)
        ptr = self.lua.lua_tolstring(ctypes.c_void_p(self.S), -1, ctypes.byref(n))
        if not ptr:
            return ""
        return ctypes.string_at(ptr, n.value).decode("utf-8", "replace")

    def run(self, src: str) -> str:
        S = ctypes.c_void_p(self.S)
        if self.lua.luaL_loadstring(S, src.encode("utf-8")) != 0:
            msg = self._str()
            self.lua.lua_settop(S, 0)
            raise LuaError(f"compile: {msg}")
        if self.lua.lua_pcall(S, 0, 1, 0) != 0:
            msg = self._str()
            self.lua.lua_settop(S, 0)
            raise LuaError(f"run: {msg}")
        out = self._str()
        self.lua.lua_settop(S, 0)
        return out

    def init(self) -> bool:
        return self.run("return tostring(BRIDGE_INIT())") == "true"

    def snap(self) -> dict:
        return json.loads(self.run("return BRIDGE_SNAP()"))


# --------------------------------------------------------------------------
# a second, read-only window on the game
# --------------------------------------------------------------------------

class Ram:
    """Reads the emulated PS2 memory directly, for fields the tracker DLL does not expose.

    PCSX2 exports a pointer named EEmem to its 32 MB of PS2 RAM; this finds it
    in the running process and reads from it. The process is opened with query
    and read rights only -- there is no write call in this class, which keeps
    the bridge's promise that it never writes a byte into the emulator.

    Everything degrades to None: no emulator, a PCSX2 build without the export,
    a failed read. Callers must treat None as "not available" and carry on.
    """

    EXE = ("pcsx2-qt.exe", "pcsx2-qtx64.exe", "pcsx2-qtx64-avx2.exe")
    RETRY = 5.0             # seconds between attempts to find the emulator

    def __init__(self):
        self.h = None
        self.ee = 0
        self._tried = 0.0
        try:
            self.k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            self.psapi = ctypes.WinDLL("psapi", use_last_error=True)
            self.k32.OpenProcess.restype = ctypes.c_void_p
            self.k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
            self.k32.CloseHandle.argtypes = [ctypes.c_void_p]
            self.k32.ReadProcessMemory.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                                                   ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
            self.k32.QueryFullProcessImageNameW.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_wchar_p,
                                                            ctypes.POINTER(ctypes.c_uint32)]
            self.psapi.EnumProcesses.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32)]
            self.psapi.EnumProcessModules.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
                                                      ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32)]
        except Exception:                           # noqa: BLE001 - not Windows, or no access
            self.k32 = None

    def _raw(self, addr: int, size: int) -> bytes | None:
        buf = ctypes.create_string_buffer(size)
        n = ctypes.c_size_t()
        ok = self.k32.ReadProcessMemory(self.h, addr, buf, size, ctypes.byref(n))
        return buf.raw if ok and n.value == size else None

    def _close(self):
        if self.h:
            self.k32.CloseHandle(self.h)
        self.h, self.ee = None, 0

    def _open(self) -> bool:
        if self.k32 is None or time.time() - self._tried < self.RETRY:
            return False
        self._tried = time.time()
        self._close()
        pids = (ctypes.c_uint32 * 4096)()
        got = ctypes.c_uint32()
        if not self.psapi.EnumProcesses(pids, ctypes.sizeof(pids), ctypes.byref(got)):
            return False
        for pid in pids[:got.value // 4]:
            h = self.k32.OpenProcess(0x0410, False, pid)        # PROCESS_QUERY_INFORMATION | PROCESS_VM_READ
            if not h:
                continue
            name = ctypes.create_unicode_buffer(520)
            size = ctypes.c_uint32(520)
            if self.k32.QueryFullProcessImageNameW(h, 0, name, ctypes.byref(size)) \
                    and name.value.lower().rsplit("\\", 1)[-1] in self.EXE:
                self.h = h
                break
            self.k32.CloseHandle(h)
        if not self.h:
            return False
        try:
            self.ee = self._find_eemem()
        except Exception:                           # noqa: BLE001
            self.ee = 0
        if not self.ee:
            self._close()
        return bool(self.ee)

    def _find_eemem(self) -> int:
        """Walk the emulator's export table for EEmem and follow it."""
        mods = (ctypes.c_void_p * 4)()
        need = ctypes.c_uint32()
        if not self.psapi.EnumProcessModules(self.h, mods, ctypes.sizeof(mods), ctypes.byref(need)):
            return 0
        base = mods[0]
        u32 = lambda a: struct.unpack("<I", self._raw(a, 4))[0]
        exports = base + u32(base + u32(base + 0x3C) + 0x88)
        d = self._raw(exports, 40)
        count = struct.unpack_from("<I", d, 24)[0]
        funcs, names, ords = struct.unpack_from("<III", d, 28)
        for i in range(count):
            if (self._raw(base + u32(base + names + 4 * i), 6) or b"") == b"EEmem\0":
                o = struct.unpack("<H", self._raw(base + ords + 2 * i, 2))[0]
                return struct.unpack("<Q", self._raw(base + u32(base + funcs + 4 * o), 8))[0]
        return 0

    def read(self, addr: int, size: int) -> bytes | None:
        """`size` bytes of PS2 memory at `addr`, or None."""
        if not (0 <= addr and addr + size <= 0x2000000):
            return None
        if not self.ee and not self._open():
            return None
        b = self._raw(self.ee + addr, size)
        if b is None:                               # the emulator went away, or restarted
            self._close()
        return b

    def u8(self, addr: int) -> int | None:
        b = self.read(addr, 1)
        return b[0] if b else None

    def u16(self, addr: int) -> int | None:
        b = self.read(addr, 2)
        return struct.unpack("<H", b)[0] if b else None

    def u32(self, addr: int) -> int | None:
        b = self.read(addr, 4)
        return struct.unpack("<I", b)[0] if b else None


# --------------------------------------------------------------------------
# teammates' virus -- an estimate, because the game does not have the number
# --------------------------------------------------------------------------

class VirusEstimator:
    """Works out a virus figure for the players whose gauge this game is not running.

    Online, each player's own game runs their virus, and the gauge itself is
    never sent. What IS sent with every player update is a two-bit band of it
    -- under 50%, 50-80, 80-90, 90 and over -- and the receiving game writes a
    stand-in gauge from that: band floor x gauge size + 5 units (File 2:
    virus_band 0x63cc60, mk_gauge 0x63cce0; _docs/mips-re-notes.md,
    2026-10-11). That is why a teammate reads 0.0014% for most of a run, and
    will read 50.00x%, 80.00x% or 90.00x% later. Seen live 2026-10-11.

    So for those players the bridge adds `virusBand` (exact, from the game)
    and `virusEstimate`, which is kept inside the band and is snapped to the
    band's floor at the moment the band steps up -- the one instant a
    teammate's true figure is known. The estimate is built from what the
    bridge CAN see:

      passive   the character's own rate (2.DAT @0x1e5500: gauge units per
                one-second tick and the gauge size), run against the game's
                frame counter, which stops in room loads by itself (11/29,
                from the 11/28 recordings; until then the clock also waited
                on the local gauge, which shut it through the local player's
                own heal pauses), less the teammate's own door loads when
                this player is not loading too. The tick (0x63b1f0) was read in full on
                2026-10-11 (extracted_data/combat/virus-passive-model.json):
                condition, poison, bleeding and difficulty do NOT change it.
                What does: holding the Charm (x0.75), playing an NPC character
                (x0.5 to x1.6 by class), and two fast modes in which it runs
                every frame -- standing in gas, and being downed (x60 each,
                x120 together; x2 and x90 in Underbelly). Fractions are cut
                off on every add, as the game does. The gas and downed flags
                and the NPC class come from the teammate's record in memory
                (File 2 only); without them the plain rate is used
      hits      a sudden health drop is matched against the disc's attack
                table (attack-virus.json, both games): the enemies alive in the
                teammate's room, and which of their attacks can deal exactly
                that much on this difficulty. The virus added is the mean of
                the matching attacks' virus rows -- often zero; many attacks
                carry none. If the table is missing or nothing matches, it
                falls back to one typical hit (the median of the old table).
                File 1's rows are the ones its code reads, which are not the
                ones its data looks authored for -- unchecked in play, and the
                first thing to test there. With no living enemy listed in the room, a
                small drop is taken as bleeding or poison and adds nothing,
                and a large one still counts as a typical hit -- whether this
                machine's enemy list is current for rooms the local player is
                not in has NOT been checked

      the game's own word, where it has one (File 2, read straight from memory
      through Ram; layouts from the disc, extracted_data/combat/
      net-remote-knowledge.json, NOT yet seen on a running game, so every
      value is sanity-checked and the older rules above remain the fallback):
                when a teammate is hit their machine sends who did it. Player
                record +0x148 is the attacker's kind (2 = enemy) and +0x149
                its index in the enemy roster, whose +0x02 is the enemy type:
                the lookup is then confined to that one enemy. +0x08 says
                whether it was a strike (3) or a grab (5), which confines it
                further. A hit from another player or a partner adds nothing.
                +0xcbe is the id of the last item used on them, which catches
                cures from the herb case and cures given by someone else

    Every decision is written to virus-log.jsonl beside the bridge, one line
    per event, so a session can be read back afterwards and the rules judged
    against what the players say happened.
      cures     a teammate's inventory IS visible. When an antivirus or a
                blue herb leaves it -- and was not mixed into something or
                handed to another player in the same moment -- it is taken as
                used, and the gauge stands still for that item's time: Anti
                Virus 90 s, Anti Virus (L) 180 s, and 30 s for EVERY other
                recovery item -- herbs of any colour, mixes, sprays, pills,
                hemostat, antidote. Only Daylight does nothing. These are the
                mask bytes of item0xx.dat, identical in every File 2 scenario.
                A second dose restarts the pause, it does not extend it; and
                while a pause runs, hits add no virus either. Nothing in the
                game ever lowers the gauge. With the "pause" stamp (PAUSE_FIX,
                off by default) the teammate's own record is read for cures too:
                health rising, poison clearing, a cure-arm bit first set. With the
                "inv" stamp (INV_FIX, off by default) the item ids that leave are
                followed, and one dropped, handed over or traded is not a cure.

    File 1 differs, and has its own layout (LAYOUT) and rules: no gas mode,
    no Charm, Yoko ticks slower, the gauge always starts at 0, Daylight pins
    it at 0 for the rest of the scenario, and there is no record of the last
    item used, so File 1 cures come from the inventory alone. Jim playing
    dead (x10) is recognised on both games from his personal-action state;
    in another room the game only shows that he went down, not when the
    lying-still part began, so the x10 starts a moment early there.

    NOT modelled: the White capsule round (arms a 90 s pause on whoever it
    hits), an item dropped on the floor (reads as used, unless the ledger or, with
    INV_FIX, the item ids show the drop). Apart from File 1's
    Daylight the estimate only ever goes up. `virus` itself is left exactly
    as the game reports it.
    """

    # File 1 keeps the same gauge sizes but ticks Yoko at 30, not 45 (GAME.BIN 0x6e6c90):
    # 0.52 %/min against File 2's 0.78 -- the two figures the obsrv wiki gives for her
    YOKO_FILE1 = 30
    # character -> (gauge units added per tick, gauge size); a tick is 30 frames
    GAUGE = {"Jim": (24, 100800), "Mark": (60, 273600), "Kevin": (30, 151200),
             "George": (60, 345600), "David": (60, 345600), "Alyssa": (30, 201600),
             "Cindy": (15, 100800), "Yoko": (45, 345600)}
    # difficulty -> gauge units for one typical hit (median of the non-zero
    # attack types in extracted_data/combat/virus-table.json)
    HIT = {"easy": 900, "normal": 1500, "hard": 1800, "very hard": 2400}

    # (file, type, kind, difficulty) -> (gauge units, how many measurements).
    # Read off live runs where the game named the attacker, for the attacks
    # whose disc rows cannot be told apart by damage alone and whose matching
    # rows carry very different virus. Measured 2026-10-25 across four File 1
    # network Very Hard runs (virus-log.jsonl; sessions/rec-20261024-234925
    # and the three that follow it). These REPLACE the row average, so add a
    # line only with the samples to back it, and only for the difficulty
    # actually measured.
    #   ("1", 1, "g"): 11 samples, all 4200-5100 in 300 steps, mean 4809,
    #       median 4800. The table gave 3300 / 3825 / 4688: its [400,700] and
    #       [100,300] grab rows share a 2100-mean gradient that never fired.
    #   ("1", 19, "s"): 5 samples -- 0, 0, 0, 120, 800, mean 184. No row
    #       matched, so each fell back to HIT["very hard"] = 2400. Thin, and
    #       the spread is wide: see the ROADMAP item before trusting it.
    MEASURED = {
        ("1", 1, "g", "very hard"): (4800, 11),
        ("1", 19, "s", "very hard"): (180, 5),
    }
    # Decision W2 (2026-12-22/23), OFF unless attack-virus.json carries "virus_fix": "1222" (written by
    # _scripts/build_bridge_attack_virus.py --virus-fix-1222). Three of type 19's five samples were cure
    # pauses (a hit adds nothing while a cure timer runs); the clean 120 and 800 are steps of its two disc
    # candidates, which that build folds into the table (VH 408). With the stamp these rows are dropped
    # and the uniform-row rule in _hit_units is on. _docs/audits/virus-samples-thin-enemies-2026-12-22.md
    MEASURED_OFF_1222 = {("1", 19, "s", "very hard")}
    # Teammate cure pauses (2026-12-23), OFF unless the "virus_fix" stamp names "pause" (written by
    # build_bridge_attack_virus.py --virus-fix-pause; the stamp is "+"-joined, "1222+pause" for both).
    # A teammate's cure timers (+0xbca/+0xbcc/+0xbce; File 1 +0xbb6/+0xbb8/+0xbba) are never sent, but
    # three things a cure does ARE on the remote record (virus-passive-model.json, disc):
    #   * health rises: every item that heals (mask 0x01) also carries the 30 s pause (mask 0x02), and HP
    #     is sent. Not when the heal came through the hit path from a player, which arms nothing (a
    #     Capsule Shooter round, a First Aid Spray's splash on the players beside its user): the record
    #     then shows a player's hit (state 3) or its attacker (+0x148/+0x149) changes to a non-enemy. On
    #     the local player 20 heals looked like that, none with a timer load; none of the 368 that loaded did;
    #   * poison clears (status bit 0x01): every item that clears it carries the 30 s pause. Bleeding is
    #     left out, it wears off by itself (38 of 39 local bleed clears had no cure);
    #   * the cure-arm bits (+0xbbc, File 1 +0xba4: 0x08 90 s, 0x10 180 s, 0x20 30 s): the receive path
    #     replays the item use, which sets the bit, and only the local tick clears it, so on a remote record
    #     it is sticky. Only its first rise per class is a reading; later doses do not show. The rule takes
    #     the first rise alone, for a teammate and for the self-test's stand-in (whose bits do clear) alike.
    # Measured on the local player over the play recs (exact timers): 396 of 480 timer loads showed one of
    # the three within 75 frames before. The audit: _docs/audits/bridge-virus-fix-buildahead-2026-12-23.md
    PAUSE_FIX = "pause"
    # The inventory cure rule (2026-12-23), OFF unless the "virus_fix" stamp names "inv" (written by
    # build_bridge_attack_virus.py --virus-fix-inv). Without it a recovery item that leaves the bag is a cure
    # unless a mix product appears in the same bag, someone else gains that type, or the ledger saw that
    # seat drop or hand over that type. With it the item ids are followed as well, and an item is not a cure
    # when the id that left is (a) still in the same bag under another type (a trade: the game rewrites
    # both records' types in one poll: 11/01, a Green Herb's record became type 207 x30 as the partner's
    # became the Green Herb, which the partner used a second later),
    # (b) in another player's bag, (c) on the floor or held by another seat in the item ledger, or (d) its
    # inventory slot now holds an item the player did not have (swapped for a pickup: a full bag drops the
    # chosen item where the new one goes). Self-test, local timers as truth: 120 of the 173 inventory cures
    # had no timer load; 85 were drops (81 of them swaps), 17 trades, 10 handovers, 5 items used on another
    # player, 3 other. _docs/audits/bridge-virus-fix-buildahead-2026-12-23.md, "The inventory cure rule".
    INV_FIX = "inv"
    # Gas after a teammate's door (2026-12-23), OFF unless the "virus_fix" stamp names "door". On Desperate
    # Times the estimate runs about 5 points ahead per gassed room a teammate walks into on his own (12/19
    # David +31.45 at the 50 step over 5 entries, 12/05 George +25.14 over 5), whatever his time in gas. Why is
    # open: his gas bit agrees with the disc schedule, and his streamed position moves about 60 frames after
    # the room change, so it is not a long load. With the fix, for GAS_HOLD frames after a lone room change
    # his gas bit is not counted (his other rates are). It fits 3 of 4 DT crossings; 11/29 Jim goes +3.19 to
    # -7.20. _docs/audits/teammate-virus-2026-12-23.md.
    DOOR_FIX = "door"
    GAS_HOLD = 300          # frames, with DOOR_FIX
    GAS_HOLD_ALL = False    # True: after every room change of his; False: only one he made alone (scored best)
    # A revive on a remote record (2026-12-23), OFF unless the stamp names "revive". A recovery item used on a
    # downed teammate gets him up on his machine, but this machine's copy of his record can keep HP 0 and the
    # down bit for tens of seconds (12/18 Wild Things, Cindy: item recorded at frame 78260, down bit until
    # 80652), and the down tick (x60) ran all that time. With the fix, once a cure is counted while the down
    # bit is set, that bit is ignored until it clears; a new down after that counts again.
    REVIVE_FIX = "revive"
    # Two cures within CURE_AGAIN frames (W97, the user's yes 2026-12-27). ON; OUTBREAK_LONGER_CURE=0 turns it off.
    # One use can show in up to four ways, at different polls: the item leaves the bag, the game records its id,
    # the health rises, a cure-arm bit is set. So a second sign within 3 seconds of a counted cure is taken for the
    # same use and dropped. That also dropped a real second cure: 12/05 Decisions, Cindy used a Blue Herb (30 s),
    # then an Anti Virus (L) (180 s) under 3 seconds later, and only the herb counted (11.4 points too high after).
    # With the fix a LONGER one still counts. The pause becomes the longer of the two, never the sum, which is what
    # the game's timers do; and if both were one use after all, its real length is the longer sign. An equal or
    # shorter one is dropped as before. _docs/audits/two-cures-2026-12-26.md.
    LONGER_CURE = os.environ.get("OUTBREAK_LONGER_CURE") != "0"
    CURE_AGAIN = 90
    ARM = {0x08: 90, 0x10: 180, 0x20: 30}
    POISON = 0x01
    # item type -> seconds the gauge stands still after using it (312, Daylight, is absent: none)
    CURE = {**{k: 30 for k in (300, 301, 302, 303, 304, 305, 306, 307, 308, 309, 310, 311, 313, 314, 315)},
            316: 90, 317: 180}
    CHARM = 420             # held anywhere in the inventory: the tick is x0.75
    NPC_CLASS = (0.5, 0.7, 0.9, 1.0, 1.2, 1.4, 1.6, 1.0)     # by record +0xbd2 & 7, when +0xbc8 != 0
    START = (0.0, 0.3, 0.5, 0.8)                             # session option u8 0x308094 & 3: starting gauge
    START_OPT = 0x308094
    # herbs and medicines: one of these appearing as a cure leaves means it was mixed, not used.
    # 15-18 are the four Capsule Shooters (BLUE / RED / GREEN / WHITE): Recovery Medicine, Hemostat,
    # Mixed Herb (R+B) and Anti Virus load into them (item-combos.json, kinds 7/8/22/23, File 2), and
    # a load shows as the item leaving and the shooter's count or colour changing. 12/05 Desperate Times:
    # George loading his shooter was read as 1,260 s of cure on a crossing that came out 22.9 low.
    MIXES = set(range(300, 319)) | {15, 16, 17, 18}
    BANDS = ((0.0, 50.0), (50.0, 80.0), (80.0, 90.0), (90.0, 100.0))
    HOLD = 90               # frames a gauge must sit on a band floor to count as a teammate's
    CLOCK_GRACE = 90        # frames the clock stays open after the local gauge last moved (CLOCK "local")
    CLOCK = "frames"        # "frames": the game's frame counter alone; "local": the pre-11/29 gate
    SOLO_LOAD = 110         # frames a teammate's own door load takes off his clock (11/28: median 3.6-4.0 s)
    LOAD_TOGETHER = 150     # ... unless this player changed room this recently: loading together
    GIVEN = 90              # frames: a bag cure counts only if no one else's HP rose instead (0 = off)
    HEAL_RISE = 20          # HP: the smallest rise taken for a heal
    # frames a local door load stops this counter while a teammate who stays put ticks on. 12/12 (overnight,
    # from the recordings): wall minus counter over a lone local load, median 3.7-3.9 s on three runs
    # (WT 12/11, EotR 12/11, WT 12/06; no-door windows 0.01 s). With GIVEN: 25 crossings mean |err| 2.78 -> 1.53
    LOCAL_LOAD = 115

    def __init__(self):
        self._reset()
        self.attacks = {}
        self.fix = None         # attack-virus.json's "virus_fix" stamp, if any (MEASURED_OFF_1222)
        self.fixes = set()      # ... split on "+": "1222" (decision W2), "pause" (teammate cure pauses), "inv"
        self.told = {}          # slot -> a gauge figure a teammate read out, waiting for the next poll
        self.file = None        # which game is running: 1 or 2
        self.ram = Ram()
        self.log_path = (data_dir() if getattr(sys, "frozen", False)
                         else Path(__file__).resolve().parent) / "virus-log.jsonl"
        try:
            f = find_file("attack-virus.json")
            if f:
                doc = json.loads(f.read_text(encoding="utf-8"))
                self.attacks = doc.get("games") or {}        # "1" / "2" -> enemy type -> attacks
                self._stamp(doc.get("virus_fix"))           # "1222": decision W2's fixes are on
        except Exception:                           # noqa: BLE001 - the fallback covers it
            self.attacks = {}

    def _stamp(self, fix):
        """attack-virus.json's "virus_fix": None, or "+"-joined from "1222", "pause", "inv" ("1222+pause+inv")."""
        self.fix = fix
        self.fixes = set(str(fix).split("+")) if fix else set()

    DIFF = {"easy": 0, "normal": 1, "hard": 2, "very hard": 3}

    SMALL = 0.05            # of max health: below this, an unexplained drop is bleeding or poison

    def _log(self, snap: dict, what: str, p: dict, **more):
        """One line per decision, for reading a session back. Never allowed to fail the poll."""
        try:
            game = snap.get("game") or {}
            row = {"t": round(time.time(), 1), "what": what, "scenario": game.get("scenario"),
                   "difficulty": game.get("difficulty"), "frames": game.get("frames"),
                   "slot": p.get("slot"), "name": p.get("name") or p.get("type"),
                   "room": p.get("roomID"), "HP": p.get("HP"), "est": round(self.est.get(p.get("slot"), 0), 2)}
            row.update(more)
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(row) + "\n")
        except Exception:                           # noqa: BLE001
            pass

    # Where things are in each game's memory (runtime addresses). File 2 from
    # net-remote-knowledge.json and virus-passive-model.json, File 1 from
    # file1-remote-and-tick.json. The two games share the shape and almost none
    # of the numbers -- the status bits in particular mean different things.
    LAYOUT = {
        2: dict(rec=0x47bd30, stride=0x1100, hp=0x540, flags=0xbb8, flags2=0xbbc, item=0xcbe,
                roster=0x760630, count=0x49135e, master=0x7d7a90, start=0x308094,
                gas=0x04, down=0x08, full=0x10, daylight=0, jim=0x20, act=0x54b, npc=(0xbc8, 0xbd2)),
        1: dict(rec=0x476dd0, stride=0x10e0, hp=0x544, flags=0xba0, flags2=0xba4, item=None,
                roster=0x71a030, count=0x48c01e, master=0x825810, start=None,
                gas=0, down=0x10, full=0x400, daylight=0x1000, jim=0x16, act=0x54f, npc=None),
    }

    def _raw(self, p, snap: dict) -> dict | None:
        """What the game itself holds about this player beyond the tracker's fields, or None."""
        L = self.LAYOUT.get((snap.get("game") or {}).get("currentFile"))
        slot = p.get("slot") or 0
        if not L or not 1 <= slot <= 4:
            return None
        rec = self.ram.read(L["rec"] + (slot - 1) * L["stride"], 0xd00)
        if not rec or rec[2] != 0 or rec[3] != slot - 1:        # not a player record for this slot
            return None
        if struct.unpack_from("<h", rec, L["hp"])[0] != (p.get("HP") or 0):
            return None                                         # not the record the tracker is describing
        flags = struct.unpack_from("<I", rec, L["flags"])[0]
        flags2 = struct.unpack_from("<I", rec, L["flags2"])[0]
        # Jim playing dead: the personal action is state 2, sub-state base + character, and the tick
        # runs x10 while his action byte reads 0x41 and his step +0x0a is 3 or more (lying, getting
        # up; disc 0x63b40c). In the same room this machine runs his handler, so both bytes are real
        # and are tested as the disc does. In another room the handler is skipped: the action byte
        # stays 0 and the step holds 0 from his entry until the release message writes 0xff, and
        # 0xff then STAYS until his next state change. 11/28 End of the Road: 2,040 frames in
        # (2, 0x20) with steps 0 / 0xff and the action byte 0; the old test (step not 1, 2 or 6)
        # counted all of it, 16% of his gauge too much. So there only step 0 counts, which takes
        # in the lie-down animation (the x10 starts a moment early) and drops everything after
        # the release.
        here = rec[L["act"]] == 0x41
        out = {"state": rec[0x08], "sub": rec[0x09], "step": rec[0x0a], "sub2": rec[0x0b],
               "akind": rec[0x148], "aid": rec[0x149], "flags": flags, "room": rec[0x1e2],
               "item": struct.unpack_from("<H", rec, L["item"])[0] if L["item"] else None,
               "gas": bool(flags & L["gas"]), "down": bool(flags & L["down"]), "full": bool(flags & L["full"]),
               "daylight": bool(flags2 & L["daylight"]),
               "playdead": rec[0x08] == 2 and rec[0x09] == L["jim"]
                           and (rec[0x0a] >= 3 if here else rec[0x0a] == 0),
               "held": rec[0x08] == 1 and rec[0x09] == 0xBA}    # File 2: in enemy type 44's hold (x30)
        if L["npc"]:
            npc = struct.unpack_from("<H", rec, L["npc"][0])[0]
            out["npc"], out["cls"] = npc, rec[L["npc"][1]] & 7
        if self.PAUSE_FIX in self.fixes:
            out["arm"] = flags2 & 0x38                          # the cure-arm bits (PAUSE_FIX)
        out["master"] = self.ram.u8(L["master"] + out["room"] * 4)
        if out["akind"] == 2:
            count = self.ram.u8(L["count"]) or 0
            row = self.ram.read(L["roster"] + out["aid"] * 0x60, 0x24) if out["aid"] < count else None
            if row and row[1] != 0xff:
                out["atype"], out["aroom"] = row[2], row[0x22]
        return out

    def _hit_units(self, p, lost: int, snap: dict, raw: dict | None = None,
                   clipped: bool = False) -> tuple[float, str, list]:
        """(gauge units, rule used, enemies believed in the room) for a health drop of `lost`.

        `clipped`: the hit took health to 0 or 1, so `lost` is only what was left to take, not what the
        attack dealt; any attack that can deal at least that much fits."""
        game = snap.get("game") or {}
        diff = str(game.get("difficulty") or "").lower()
        typical = self.HIT.get(diff, 1500)
        there = [[e.get("nameID"), e.get("name"), e.get("HP")] for e in (snap.get("enemies") or [])
                 if e.get("roomID") == p.get("roomID")]
        table = self.attacks.get(str(game.get("currentFile"))) or {}
        if not table or diff not in self.DIFF:
            return typical, "typical: no table for this game", there
        col = self.DIFF[diff] + 1                   # attack rows are [kind, E, N, H, VH]
        named = raw is not None and raw["state"] in (3, 5)       # a hit or grab the game is still showing
        if named and raw["akind"] in (0, 1):
            return 0.0, "none: hit by a player or partner", there
        if named and "atype" in raw and str(raw["atype"]) in table:
            types, kind, how = {raw["atype"]}, "g" if raw["state"] == 5 else "s", "attacker named by the game"
            key = (str(game.get("currentFile")), raw["atype"], kind, diff)
            seen = self.MEASURED.get(key)
            if seen and not ("1222" in self.fixes and key in self.MEASURED_OFF_1222):    # a live reading beats averaging rows that collide
                return float(seen[0]), f"measured live, {seen[1]} samples", there
        else:
            types, kind, how = {e[0] for e in there if 0 < (e[2] or 0) < 0x8000}, None, "enemies in the room"
            if not types:
                if lost < self.SMALL * (p.get("maxHP") or 0) and not clipped:
                    return 0.0, "none: small drop, no living enemy listed", there
                return typical, "typical: large drop, no living enemy listed", there
        for want in (kind, None):                   # first strike-or-grab as the game says, then either
            fits = [a[col][2] for tid in types for a in table.get(str(tid), ())
                    if (want is None or a[0] == want) and (a[col][0] <= lost <= a[col][1]
                                                            or clipped and lost <= a[col][1])]
            if fits:
                return sum(fits) / len(fits), f"matched {len(fits)} attack(s), {how}" + \
                    (", health clipped at 0/1" if clipped else ""), there
            if kind is None:
                break
        if "1222" in self.fixes and kind is not None:     # named, and no row deals that much (two hits merged
            # in one sample, a clipped hit): if every row of this type and kind carries the same virus, the
            # damage could not have changed the answer. Only ever replaces the typical guess. (W2, G-Type)
            same = {a[col][2] for a in table.get(str(raw["atype"]), ()) if a[0] == kind}
            if len(same) == 1:
                return float(same.pop()), f"every attack of this kind carries it, {how}", there
        return typical, f"typical: no attack deals that, {how}", there

    def _reset(self):
        self.scen = None
        self.frames = None
        self.est = {}           # slot -> estimate, %
        self.hp = {}            # slot -> last HP seen
        self.bag = {}           # slot -> {item type: count} last seen
        self.calm = {}          # slot -> frames of passive still to be skipped (a cure in effect)
        self.ref_virus = None
        self.ref_moved = None   # frame the local gauge last moved
        self.seen = {}          # slot -> (gauge reading, frame it was first seen at that value)
        self.item = {}          # slot -> id of the last item used on them, as the game records it
        self.loc = None         # the local player's last reading, for _watch_local
        self.cured = {}         # slot -> frame a cure was last counted, so one use is not counted twice
        self.cured_for = {}     # slot -> seconds that cure was counted for (LONGER_CURE)
        self.band = {}          # slot -> band index last seen
        self.room = {}          # slot -> room last seen, for door loads
        self.load = {}          # slot -> frames of a teammate's own door load still to be skipped
        self.local_door = -999  # frame the local player last changed room
        self.hp_all = {}        # slot -> last HP seen, every player (for GIVEN)
        self.rose = {}          # slot -> frame that player's HP last went up by a heal's worth
        self.owed = {}          # slot -> frame of a local door load this teammate did not share (LOCAL_LOAD)
        self.mate_door = {}     # slot -> frame this teammate last changed room
        self.poison = {}        # slot -> poisoned at the last look (PAUSE_FIX)
        self.arm = {}           # slot -> cure-arm bits ever seen set this scenario (PAUSE_FIX)
        self.atk = {}           # slot -> (attacker kind, index) at the last look (PAUSE_FIX)
        self.held = {}          # slot -> the bag by item id at the last look (INV_FIX)
        self.not_cure = {}      # slot -> [(item type, why)] losses the INV_FIX rule did not count, this poll
        self.revived = {}       # slot -> a cure was counted while downed; its down bit is stale (REVIVE_FIX)
        self.gas_hold = {}      # slot -> frames left in which his gas bit is not counted (DOOR_FIX)

    def _per_frame(self, p, raw: dict | None = None, scenario: str = "") -> float | None:
        """Percent of gauge added per frame, by the tick's own arithmetic for the running game."""
        who = p.get("type") or p.get("name")
        g = self.GAUGE.get(who)
        if not g:
            return None
        one = self.file == 1
        rate = float(self.YOKO_FILE1 if who == "Yoko" and one else g[0])
        fast, mult = 0, 1.0
        if not one and self.CHARM in self._bag(p):              # File 1's tick has no Charm term
            rate *= 0.75
        if raw is not None:
            jim = who == "Jim" and raw["playdead"]
            if raw.get("npc"):
                mult = self.NPC_CLASS[raw["cls"]]
            if one:                                             # downed, or Jim playing dead; no gas mode
                fast = 10 if jim else 60 if raw["down"] else 0
            else:
                under = "underbelly" in scenario.lower()
                gas, down = raw["gas"], raw["down"]
                if raw["held"]:
                    fast = 30
                elif jim:
                    fast = (12 if under else 20) if gas else 10
                elif gas and down:
                    fast = 90 if under else 120
                elif down:
                    fast = 60
                elif gas:
                    fast = 2 if under else 60
        rate *= mult
        units = int(rate * fast / 30) if fast else int(rate) / 30.0     # every frame, or once a second
        return units * 100.0 / g[1]

    @staticmethod
    def _bag(p) -> dict:
        out = {}
        for it in (p.get("inventory") or []) + (p.get("specialInventory") or []):
            if isinstance(it, dict) and (it.get("id", -1) != -1) and (it.get("type") or 0) > 0:
                out[it["type"]] = out.get(it["type"], 0) + max(1, it.get("count") or 0)
        return out

    @staticmethod
    def _put_down(snap: dict, frames: int) -> set:
        """{(seat, item type)} the item ledger saw dropped or handed over in the last 2 s.

        11/29 Desperate Times: 12 of the 23 cures counted for the teammate from his inventory
        were a recovery item put down (a ledger drop of that type within 3 s, mostly swaps for
        something picked up), 660 s of pause that never happened. The pauses also covered 256
        of his 285 s with the gas flag set, so the gas rate was blocked too. The ledger runs
        before this on every poll."""
        log = snap.get("itemLog") or {}
        return {(e.get("from"), e.get("type")) for e in log.get("events") or []
                if e.get("k") in ("drop", "handover") and frames - 60 <= (e.get("f") or 0) <= frames}

    @staticmethod
    def _held(p) -> dict:
        """The bag by item id (INV_FIX): {"all": {id: type}, "slots": [id per inventory slot, None if empty]}."""
        out, slots = {}, []
        for where in ("inventory", "specialInventory"):
            for it in p.get(where) or []:
                ok = isinstance(it, dict) and it.get("id", -1) != -1 and (it.get("type") or 0) > 0
                if ok:
                    out[it["id"]] = it["type"]
                if where == "inventory":
                    slots.append(it["id"] if ok else None)
        return {"all": out, "slots": slots}

    def _not_used(self, s, kind: int, held: dict, items: dict) -> str | None:
        """Why the `kind` that just left seat s's bag was not used (INV_FIX), or None if one of them was.

        held: slot -> _held() now; items: the item ledger's {id: row}, or {} without one."""
        old, new = self.held.get(s), held.get(s)
        if old is None or new is None:
            return None
        gone = [i for i, t in old["all"].items() if t == kind and new["all"].get(i) != kind]
        if not gone:
            return None                                  # the count fell on a record still held: a dose used
        why = None
        for i in gone:
            row = items.get(str(i)) or {}
            j = old["slots"].index(i) if i in old["slots"] else None
            took = new["slots"][j] if j is not None and j < len(new["slots"]) else None
            if i in new["all"]:
                w = "still held under another type (traded or turned into something else)"
            elif any(i in h["all"] for o, h in held.items() if o != s):
                w = "now in another player's bag"
            elif row.get("state") == "floor":
                w = "on the floor (item ledger)"
            elif row.get("state") == "held" and row.get("by") not in (None, s):
                w = "held by another seat (item ledger)"
            elif took is not None and took not in old["all"]:
                w = "swapped for an item picked up into its slot"
            else:
                return None                              # this one was used
            why = why or w
        return why

    def _cures_used(self, players, put_down: set = frozenset(), log: dict | None = None) -> dict:
        """slot -> seconds of cure taken since the last look. Items the ledger saw put down
        or handed over (`put_down`, {(seat, type)}) are not cures. With INV_FIX, `log` is the
        item ledger's snap["itemLog"] (or None) and the item ids are followed too (_not_used)."""
        inv = self.INV_FIX in self.fixes
        held = {p.get("slot"): self._held(p) for p in players} if inv else None
        ledger = ((log or {}).get("items") or {}) if inv else None
        if inv:
            self.not_cure = {}
        now = {p.get("slot"): self._bag(p) for p in players}
        gained = {s: {k for k, v in bag.items() if v > self.bag.get(s, {}).get(k, 0)}
                  for s, bag in now.items()}
        used = {}
        for s, bag in now.items():
            old = self.bag.get(s)
            if old is None:
                continue
            for kind, secs in self.CURE.items():
                lost = old.get(kind, 0) - bag.get(kind, 0)
                if lost <= 0:
                    continue
                mixed = bool(gained[s] & self.MIXES)                       # became another herb or pill
                handed = any(kind in g for o, g in gained.items() if o != s)  # someone else now has it
                if (s, kind) in put_down:                                  # dropped or given, by the ledger
                    continue
                if not mixed and not handed and inv:
                    why = self._not_used(s, kind, held, ledger)
                    if why:
                        self.not_cure.setdefault(s, []).append((kind, why))
                        continue
                if not mixed and not handed:
                    # the three pause timers (+0xbca 30 s, +0xbcc 90 s, +0xbce 180 s) are set, not added
                    # to, and run side by side: two items at one look pause for the longer, not the sum
                    # (12/05: nine Recovery Medicines leaving at once had counted as 270 s)
                    used[s] = max(used.get(s, 0), secs)
        self.bag = now
        if inv:
            self.held = held
        return used

    def _cure_seen(self, p, raw, frames) -> tuple:
        """(seconds, how): a cure this teammate's own record shows since the last look (PAUSE_FIX)."""
        slot, secs, how = p.get("slot"), 0, ""
        by = None if raw is None else (raw["akind"], raw["aid"])
        splash = raw is not None and raw["akind"] != 2 and (raw["state"] == 3 or self.atk.get(slot, by) != by)
        if self.rose.get(slot) == frames and not splash:
            secs, how = 30, "health rose (every healing item pauses 30 s)"
        if raw is not None:
            self.atk[slot] = by
            poisoned = bool(raw["flags"] & self.POISON)
            if self.poison.get(slot) and not poisoned and secs < 30:
                secs, how = 30, "poison cleared (every item that clears it pauses 30 s)"
            self.poison[slot] = poisoned
            if "arm" in raw:
                if slot not in self.arm:
                    self.arm[slot] = raw["arm"]         # set before we looked: not a reading
                new = raw["arm"] & ~self.arm[slot]
                self.arm[slot] |= raw["arm"]
                for bit, s in self.ARM.items():
                    if new & bit and s > secs:
                        secs, how = s, f"cure-arm bit {bit:#x} first set on their record"
        return secs, how

    def _band_of(self, p, frames) -> int | None:
        """Band index if this gauge is a stand-in written from the network, else None."""
        v, slot = p.get("virus") or 0.0, p.get("slot")
        g = self.GAUGE.get(p.get("type") or p.get("name"))
        last = self.seen.get(slot)
        if last is None or last[0] != v:
            self.seen[slot] = last = (v, frames)
        if not g:
            return None
        for i, (floor, _) in enumerate(self.BANDS):
            if abs(v - (floor + 500.0 / g[1])) < 1e-4:          # floor + 5 units, as a percent
                held = frames - last[1] >= self.HOLD or slot in self.band
                return i if held else None
        return None

    # ---- the local player, whose gauge is real: the check on every rule above ----

    def _watch_local(self, ref, snap: dict, frames: int):
        """Log what the local gauge actually does, beside what the rules here would have said.

        The local player's gauge is exact, so each of their hits, heals and
        minutes in gas is a measurement: how much virus that attack really
        added, how long that item really paused the tick, what the rate
        really was. Nothing here changes what the bridge reports; it only
        writes `local-*` lines to the log for review_session.py.
        """
        who = ref.get("type") or ref.get("name")
        g = self.GAUGE.get(who)
        if not g:
            return
        units = round((ref.get("virus") or 0) / 100.0 * g[1])
        raw = self._raw(ref, snap)
        scen = str((snap.get("game") or {}).get("scenario") or "")
        key = None if raw is None else [raw["gas"], raw["down"], raw["playdead"], raw["held"]]
        charm = self.CHARM in self._bag(ref)
        L = self.loc
        if not L or L.get("slot") != ref.get("slot") or units < L["units"]:
            self.loc = L = {"slot": ref.get("slot"), "units": units, "frames": frames, "moved": frames,
                            "hp": ref.get("HP") or 0, "room": ref.get("roomID"), "bag": self._bag(ref),
                            "item": raw["item"] if raw else None, "hits": [],
                            "seg": {"frames": frames, "units": units, "key": key, "charm": charm, "hits": 0,
                                    "expect": self._per_frame(ref, raw, scen)}}
            return
        # heals: the game's own record of the item, and what left the inventory
        bag = self._bag(ref)
        gone = [k for k, v in L["bag"].items() if bag.get(k, 0) < v and k in self.MIXES]
        if raw and raw["item"] != L["item"]:
            self._log(snap, "local-item", ref, item=raw["item"], how="the game's record", units=units)
            L["last_item"], L["item_frames"] = raw["item"], frames
        elif gone:
            self._log(snap, "local-item", ref, item=gone, how="left the inventory", units=units,
                      gained=[k for k, v in bag.items() if v > L["bag"].get(k, 0)])
            L["last_item"], L["item_frames"] = gone, frames
        L["bag"], L["item"] = bag, raw["item"] if raw else None
        # stalls: how long the gauge stood still (a heal's pause, a room load, a cutscene)
        if units != L["units"]:
            still = frames - L["moved"]
            if still >= 75:
                self._log(snap, "local-stall", ref, frames=still, seconds=round(still / 30.0, 1),
                          room_from=L["room"], last_item=L.get("last_item"),
                          item_to_resume=None if "item_frames" not in L else frames - L["item_frames"])
            L["moved"], L["room"] = frames, ref.get("roomID")
        # hits: note the gauge now, look again two seconds later
        hp = ref.get("HP") or 0
        if L["hp"] - hp >= max(30, 0.02 * (ref.get("maxHP") or 0)):
            pred, rule, there = self._hit_units(ref, L["hp"] - hp, snap, raw)
            L["hits"].append({"frames": frames, "lost": L["hp"] - hp, "before": L["units"], "pred": round(pred),
                              "rule": rule, "enemies": there, "raw": raw, "pool": self._attack_pool(snap),
                              "since_item": None if "item_frames" not in L else frames - L["item_frames"]})
            L["seg"]["hits"] += 1
        for h in [h for h in L["hits"] if frames - h["frames"] >= 60]:
            L["hits"].remove(h)
            self._log(snap, "local-hit", ref, lost=h["lost"], gained=units - h["before"], span=frames - h["frames"],
                      tick=g[0], predicted=h["pred"], rule=h["rule"], enemies=h["enemies"], raw=h["raw"],
                      pool=h["pool"], since_item=h["since_item"], hit_frames=h["frames"])
        # rate: close a segment when the fast-mode flags change, or every 30 s
        seg = L["seg"]
        if key != seg["key"] or charm != seg["charm"] or frames - seg["frames"] >= 900:
            span = frames - seg["frames"]
            if span >= 60:
                self._log(snap, "local-rate", ref, frames=span, units=units - seg["units"], hits=seg["hits"],
                          per_second=round((units - seg["units"]) * 30.0 / span, 2),
                          expected_per_second=None if seg["expect"] is None
                          else round(seg["expect"] * g[1] / 100.0 * 30, 2),
                          flags=seg["key"], charm=seg["charm"])
            L["seg"] = {"frames": frames, "units": units, "key": key, "charm": charm, "hits": 0,
                        "expect": self._per_frame(ref, raw, scen)}
        L["units"], L["frames"], L["hp"] = units, frames, hp

    POOL = (0x3bc500, 64, 0x40)     # File 2: attack objects in play (+0x0c live, +0x0d record index, +0x2a table)

    def _attack_pool(self, snap: dict) -> list | None:
        """File 2: the attack records being executed right now -- the direct answer to "which attack"."""
        if (snap.get("game") or {}).get("currentFile") != 2:
            return None
        base, count, size = self.POOL
        b = self.ram.read(base, count * size)
        if not b:
            return None
        return [[i, b[i * size + 0x0d], b[i * size + 0x2a]] for i in range(count) if b[i * size + 0x0c] == 1]

    def said(self, slot: int, pct: float):
        """A teammate read their gauge out. Taken up by the next poll: logged, and the estimate reset to it."""
        self.told[int(slot)] = float(pct)

    def feed(self, snap: dict):
        game = snap.get("game") or {}
        players = snap.get("players") or []
        frames = game.get("frames") or 0
        self.file = game.get("currentFile")
        if snap.get("state") != "in-game" or not players:
            self._reset()
            return
        if game.get("scenario") != self.scen or self.frames is None or frames < self.frames:
            self._reset()
            self.scen = game.get("scenario")
        bands = {p.get("slot"): self._band_of(p, frames) for p in players}
        stuck = [p for p in players if bands[p.get("slot")] is not None]
        live = [p for p in players if bands[p.get("slot")] is None and (p.get("virus") or 0) > 0.01]
        if live:
            try:
                self._watch_local(live[0], snap, frames)
            except Exception:                       # noqa: BLE001 - a measurement must not cost the estimate
                pass
        if not stuck or not live:
            self.frames = frames
            return
        ref = live[0]

        # the clock: the game's own frame counter (0x4912b8, in the clock block 0x4912a0 the tick
        # itself counts on). It stops while a room loads -- 11/28, 253 door loads over five runs, a
        # 3.6-4.0 s load moved it about one second -- so a load needs no gate of its own. Until 11/29
        # the clock was also shut whenever the local gauge stood still, which mostly meant the LOCAL
        # player's own heal pauses (30 s and 180 s timers: 1.8 to 6.4 min a run on 11/28), when the
        # teammate's gauge goes on ticking. CLOCK = "local" keeps that old gate, for comparison only.
        if self.ref_virus is None or ref["virus"] != self.ref_virus:
            self.ref_moved = frames
        self.ref_virus = ref["virus"]
        step = frames - self.frames if self.frames is not None else 0
        self.frames = frames
        if not 0 <= step < 300:                     # 11/28: the counter jumps ~370 frames now and then
            step = 0                                # with the gauge unmoved: not time, dropped
        ticking = self.CLOCK != "local" or (ref.get("antivirustime") or 0) > 0 \
            or frames - (self.ref_moved or 0) <= self.CLOCK_GRACE
        # the teammate's own door loads: his game stops for them, this counter does not, unless
        # this player is loading too (they mostly go through doors together)
        rooms = {p.get("slot"): p.get("roomID") for p in players}
        local_moved = ref.get("slot") in self.room and rooms.get(ref.get("slot")) != self.room.get(ref.get("slot"))
        if rooms.get(ref.get("slot")) != self.room.get(ref.get("slot")):
            self.local_door = frames
            self.load = {}                          # loading together: this counter stopped as well
        for p in stuck:
            s = p.get("slot")
            if s in self.room and rooms[s] != self.room[s]:
                self.mate_door[s] = frames
                self.owed.pop(s, None)              # he followed through the door: loading together
                if frames - self.local_door > self.LOAD_TOGETHER:
                    self.load[s] = self.SOLO_LOAD
                    if self.DOOR_FIX in self.fixes:
                        self.gas_hold[s] = self.GAS_HOLD
                elif self.DOOR_FIX in self.fixes and self.GAS_HOLD_ALL:
                    self.gas_hold[s] = self.GAS_HOLD
            elif local_moved and self.LOCAL_LOAD and frames - self.mate_door.get(s, -999) > self.LOAD_TOGETHER:
                self.owed[s] = frames               # this counter stops for our load; his game does not
        self.room = rooms

        # whose health just went up (a heal), for telling a recovery item used on someone else (GIVEN)
        for p in players:
            s, hp = p.get("slot"), p.get("HP") or 0
            if s in self.hp_all and hp - self.hp_all[s] >= self.HEAL_RISE:
                self.rose[s] = frames
            self.hp_all[s] = hp
        cures = self._cures_used(players, self._put_down(snap, frames), snap.get("itemLog"))
        for p in stuck:
            slot = p.get("slot")
            raw = self._raw(p, snap)
            for kind, why in self.not_cure.get(slot, ()) if self.INV_FIX in self.fixes else ():
                self._log(snap, "not-cure", p, item=kind, why=why)
            if raw is not None and self.REVIVE_FIX in self.fixes:
                if not raw["down"]:
                    self.revived.pop(slot, None)
                elif self.revived.get(slot):
                    raw = dict(raw, down=False)             # revived on his machine; this copy is stale
            if raw is not None and self.gas_hold.get(slot, 0) > 0:
                self.gas_hold[slot] -= step
                if raw["gas"]:
                    raw = dict(raw, gas=False)              # still loading on his machine (DOOR_FIX)
            rate = self._per_frame(p, raw, str(game.get("scenario") or ""))
            if rate is None:
                continue
            secs, how = cures.get(slot, 0), "left their inventory"
            if raw is not None:
                if slot in self.item and raw["item"] != self.item[slot] and raw["item"] in self.CURE:   # File 2
                    secs, how = self.CURE[raw["item"]], "the game recorded the item used on them"
                self.item[slot] = raw["item"]
            if secs and how == "left their inventory" and self.GIVEN \
                    and frames - self.rose.get(slot, -999) > self.GIVEN \
                    and any(frames - f <= self.GIVEN for o, f in self.rose.items() if o != slot):
                # a recovery item left the bag while someone else's health went up and theirs did not:
                # used on that player, whose gauge it pauses (12/11 Wild Things, George's Green Herb on
                # Alyssa, 1 -> 2,000 HP; its 30 s pause swallowed 200 frames of his downed tick, -8.0)
                self._log(snap, "given", p, seconds=secs, to=[o for o, f in self.rose.items()
                                                                if o != slot and frames - f <= self.GIVEN])
                secs = 0
            if self.PAUSE_FIX in self.fixes:
                seen, why = self._cure_seen(p, raw, frames)
                if seen > secs:
                    secs, how = seen, why
            if secs and (frames - self.cured.get(slot, -999) > self.CURE_AGAIN
                         or self.LONGER_CURE and secs > self.cured_for.get(slot, 0)):
                self.cured[slot] = frames
                self.cured_for[slot] = secs
                self.calm[slot] = max(self.calm.get(slot, 0), secs * 30)
                self._log(snap, "cure", p, seconds=secs, how=how, raw=raw)
                if raw is not None and raw["down"] and self.REVIVE_FIX in self.fixes:
                    self.revived[slot] = True
            if slot not in self.est:
                # first sight (or the bridge was restarted mid-run): assume the
                # teammate has been ticking for as long as the local player has
                ref_rate, plain = self._per_frame(ref), self._per_frame(p)
                opt = self.ram.u8(self.START_OPT) if game.get("currentFile") == 2 else None   # File 1 starts at 0
                start = self.START[opt & 3] * 100.0 if opt is not None else 0.0
                since = max(0.0, ref["virus"] - start) / ref_rate if ref_rate else frames
                self.est[slot] = start + since * plain
            elif ticking and (p.get("antivirustime") or 0) <= 0:
                # HP 0 is downed, not dead: the tick runs x60 there (live, 2026-10-24), so no HP gate
                load = min(step, self.load.get(slot, 0))       # his door load: no time passes for him
                self.load[slot] = self.load.get(slot, 0) - load
                lost = 0
                if slot in self.owed and frames - self.owed[slot] > self.LOAD_TOGETHER:
                    lost = self.LOCAL_LOAD                      # our lone door load: he ticked through it
                    self.owed.pop(slot)
                skip = min(step + lost - load, self.calm.get(slot, 0))
                self.calm[slot] = self.calm.get(slot, 0) - skip
                self.est[slot] += (step + lost - load - skip) * rate
            hp, was = p.get("HP") or 0, self.hp.get(slot)
            # A hit that lands at 1 HP (1 -> 0, a downing blow) or takes the last few points shows a drop
            # of 1-30 HP, under the size test, yet adds the attack's whole virus: the local gauge on 12/05,
            # Alyssa 1 -> 0 at 23:50:59, +4,230 units. With the game showing a hit or grab (record +0x08
            # 3 or 5) and health now 0 or 1, it counts whatever its size. 12/05 Decisions: 11 such teammate
            # hits in one run, most of the File 1 shortfall. A drop to 0 counts too when the record has
            # already moved on to the downed state: only a strike downs (a grab tick stops at 1, disc
            # 0x63c1b4), and on a remote record the hit state is often gone by the next sample.
            clipped = was is not None and was > hp <= 1 and raw is not None \
                and (raw["state"] in (3, 5) or hp == 0 and raw["down"])
            if was is not None and (p.get("bleedtime") or 0) <= 0 \
                    and (was - hp >= max(30, 0.02 * (p.get("maxHP") or 0)) or clipped):
                units, rule, there = self._hit_units(p, was - hp, snap, raw, clipped)
                if self.calm.get(slot, 0) > 0:
                    units, rule = 0.0, "none: a cure is in effect (" + rule + ")"
                self.est[slot] += units * 100.0 / self.GAUGE[p.get("type") or p.get("name")][1]
                self._log(snap, "hit", p, lost=was - hp, units=round(units), rule=rule, enemies=there,
                          local_room=ref.get("roomID"), raw=raw)
            self.hp[slot] = hp
            if slot in self.told:                   # they read it out: that is the truth, start again from it
                heard = self.told.pop(slot)
                self._log(snap, "truth", p, said=heard, est_before=round(self.est[slot], 2), band=bands[slot], raw=raw)
                self.est[slot] = heard
            b = bands[slot]
            lo, hi = self.BANDS[b]
            if b > self.band.get(slot, b):
                self._log(snap, "band", p, band=[lo, hi], est_before=round(self.est[slot], 2))
                self.est[slot] = lo                 # the band just stepped up: they are AT its floor
            self.band[slot] = b
            self.est[slot] = min(max(self.est[slot], lo), hi - 0.1 if hi < 100 else 100.0)
            if raw is not None and raw["full"]:                 # the game says their gauge is full
                self.est[slot] = 100.0
            if raw is not None and raw["daylight"]:             # File 1: Daylight pins the gauge at zero for good
                self.est[slot] = 0.0
            p["virusEstimate"] = round(self.est[slot], 2)
            p["virusBand"] = [lo, hi]
            if self.calm.get(slot, 0) > 0:
                p["virusCalm"] = round(self.calm[slot] / 30)        # seconds of cure left


# --------------------------------------------------------------------------
# the recorder -- keeps the raw bytes, so a session can be re-read later
# --------------------------------------------------------------------------

class EnemyGates:
    """Which roster enemies the level's scripts have switched off: `act` 0 on those rows (2026-11-29).

    A level places every enemy it will ever use in the roster from the start, and its scripts switch
    them on and off. Two switches, both read off the decoded scripts (extract_enemy_gates.py, output
    extracted_data/scripts/enemy-gates.json):

      member  ENEMY_SET_ENABLE_LOCAL / _SYNCED(group, member, v) store v at roster +0x2e of the
              FIRST row whose +0x04 / +0x2d match (0x57d6f0 / 0x57d660). A row an op names reading 0
              is dormant. Rows no op names are live with +0x2e at 0, and so are later rows that share a
              pair (the Nyx core's body and Tyrant parts): the op never reaches them.
      group   ENEMY_GROUP_BIT_SET / _CLEAR(group), a 256-bit set at 0x490f24. A cleared group's rows
              are dormant. The set is not in any recording, so the block that cleared it is dated by
              the moment one of the members only that block enables flips 0 to 1. Every group starts on.

    Recording-confirmed on the five 11/28 runs (Analysis 11/29, _docs/reference/enemy-active-gate.md):
    2,278 entity samples of switched-off members, none moving or taking damage but the sample the
    flag flipped on; no entity of a cleared group moved after its clear. The Wild Things Titans (one
    switched off and one on at the elephant-pit trap, the boss Titan off through the Stalker fight),
    Underbelly's fleas (off until the Platform cutscene) and zombies (groups 1 and 2 cleared there),
    and the nine cleared zombies listed in Desperate Times' Front entrance through the final wave.

    The mechanism, off the disc (enemy-active-gate.md): the room-load builder 0x696610 skips a row whose
    group bit is clear (so Underbelly's fleas, groups 4 and 5, were never built before the cutscene), and
    clearing a bit despawns nothing; a row with +0x2a != 0 starts in the hold state (entity +0x08 = 5) and
    waits there for +0x2e. The member test above is the observable proxy for both.

    Display only. Nothing is dropped: the guide hides `act: 0` rows, and `gate` says why ("member",
    "group").

    2026-12-08 (run-1205-gates): the group set itself is read where it can be (GROUP_BITS, both files), and
    then it decides, not the dating. On the 12/06 Desperate Times run the dating matched the live bits on all
    3,179 samples (both changes, 02:20:20 and 02:31:01, to the second), so nothing changes there. What the
    dating could not do: a group the level start leaves off and only an undateable block sets (Hellfire's boss
    room, groups 50 Suspended and 56 Lickers, set by r002.evb slot 2 006b4, which names no member) was
    assumed on, so the boss and four Lickers showed from the first entry on 12/05 although the game had
    built none of them (roster +0x01 0xff) until the cutscene at 22:51:43. Without bits such a group now
    starts off and comes on when one of its rows is built, which the disc's build gate allows only with the
    bit set (0x696610 / File 1 0x688c40). The bits are sanity-checked: the level-start groups no block ever
    clears must read set, or the read is ignored (File 1's address is disc-traced, not yet read live)."""

    _DOC = None
    # The group set, 256 bits: File 2 0x490f24 (opcodes.json 0x164, live in rec `egroups` since 11/29), File 1
    # 0x48bbc0 (DISC, ops 0x164 0x662380 / 0x165 0x6623c0, _docs/reference/enemy-active-gate.md §4; first live read
    # 12/08 on, recorded as `egroups` too)
    GROUP_BITS = {2: 0x490f24, 1: 0x48bbc0}

    def __init__(self):
        self.key, self.level = None, None
        self.groups_off: set[int] = set()
        self.pending: set[int] = set()              # 12/08: off until a row of the group is built
        self.always: set[int] = set()               # 12/08: on from the start and never cleared (the bits' check)
        self.fired: set[int] = set()
        self.prev: dict = {}
        self.source = None                          # "bits" or "dated", for /status

    @staticmethod
    def bit_set(bits: bytes, g: int) -> bool:
        return bool(bits[g >> 3] >> (g & 7) & 1)

    @classmethod
    def doc(cls) -> dict:
        if cls._DOC is None:
            cls._DOC = {}
            f = find_file("enemy-gates.json") or \
                (Path(__file__).resolve().parent.parent.parent / "extracted_data" / "scripts" / "enemy-gates.json")
            try:
                cls._DOC = json.loads(f.read_text(encoding="utf-8")).get("levels") or {}
            except Exception:                       # noqa: BLE001 - no table: every enemy stays shown
                pass
        return cls._DOC

    def _reset(self, key):
        self.key, self.groups_off, self.fired, self.prev = key, set(), set(), {}
        self.pending, self.always = set(), set()
        scen, file = key
        L = next((v for v in self.doc().values() if v.get("scenario") == scen and v.get("file") == file), None)
        if L:
            enable = {tuple(p) for p in L.get("enable") or []}
            uses = {tuple(int(x) for x in k.split(",")): n for k, n in (L.get("uses") or {}).items()}
            start = {tuple(p) for b in L.get("blocks") or [] if b["at"].startswith("LEVEL SCRIPT") and " slot 1 " in b["at"]
                     for p in b["on"]}
            blocks, undated = [], set()
            for b in L.get("blocks") or []:
                if b["at"].startswith("LEVEL SCRIPT") and " slot 1 " in b["at"]:
                    continue                        # the level's start: everything it sets is on already
                on = [tuple(p) for p in b["on"] if tuple(p) not in start]
                keys = [p for p in on if uses.get(p, 0) == 1] or on
                if keys and b["clear"] + b["set"]:
                    blocks.append((set(keys), b["clear"], b["set"]))
                elif not keys:
                    undated |= set(b["set"])        # set somewhere a recording cannot date: assume on
            # A group the level's start does not set starts off: it is not built until a block sets it (the Nyx
            # fight's group 11, its body and Tyrant). A dateable block turns it on when its member flips; an
            # undateable one (12/08, Hellfire's 50 and 56) when a row of the group is first built. Anything
            # else starts on.
            init = set(L.get("init") or [])
            self.pending = undated - init
            self.groups_off = ({g for _k, _c, st in blocks for g in st} - init - undated) | self.pending
            self.always = init - {g for b in L.get("blocks") or [] for g in b["clear"]}
            self.level = (enable, blocks, set(L.get("touched") or []))
        else:
            self.level = None

    def mark(self, snap: dict, roster: bytes | None, bits: bytes | None = None):
        """bits: the live group set (GROUP_BITS), 32 bytes, when it was read; it then decides the group test."""
        game = snap.get("game") or {}
        key = (game.get("scenario"), game.get("currentFile"))
        if key != self.key:
            self._reset(key)
        if not self.level or not roster:
            return
        enable, blocks, touched = self.level
        n = len(roster) // 0x60
        first = {}
        for i in range(n):
            first.setdefault((roster[i * 0x60 + 4], roster[i * 0x60 + 0x2d]), i)
        cur = {p: roster[i * 0x60 + 0x2e] for p, i in first.items() if p in enable}
        if self.prev:
            for bi, (keys, clear, sets) in enumerate(blocks):
                if bi not in self.fired and any(cur.get(p) == 1 and self.prev.get(p) == 0 for p in keys):
                    self.fired.add(bi)
                    self.groups_off -= set(sets)
                    self.pending -= set(sets)
                    self.groups_off |= set(clear)
        self.prev = cur
        if self.pending:
            # 12/08: a built row proves its group's bit was set when its room loaded (the builder skips it otherwise)
            for i in range(n):
                g = roster[i * 0x60 + 4]
                if g in self.pending and roster[i * 0x60] == i and roster[i * 0x60 + 1] not in (0, 0xff):
                    self.pending.discard(g)
                    self.groups_off.discard(g)
        if bits and len(bits) >= 32 and all(self.bit_set(bits, g) for g in self.always):
            self.groups_off = {g for g in touched if not self.bit_set(bits, g)}
            self.source = "bits"
        else:
            self.source = "dated"
        for e in snap.get("enemies") or []:
            i = (e.get("slot") or 0) - 1
            if not 0 <= i < n or roster[i * 0x60] != i:
                continue
            g, m = roster[i * 0x60 + 4], roster[i * 0x60 + 0x2d]
            if (g, m) in enable and first.get((g, m)) == i and roster[i * 0x60 + 0x2e] == 0:
                e["act"], e["gate"] = 0, "member"
            elif g in self.groups_off and e.get("src") != "e":
                # the bit gates building at room load only (0x696610); clearing it despawns nothing, so an
                # enemy already built stays live until its room reloads
                e["act"], e["gate"] = 0, "group"


class EnemyPositions:
    """Where every enemy is, from the game's own two records of it.

    getEnemyList returns no coordinates, but the game holds them twice:

      entity  the enemy itself, run every frame, but only for the room this
              machine has loaded. Position is f32 at +0x38 (X, height, Z).
      roster  one 0x60 row per enemy in the level, kept for every room. Position
              is s32 at +0x10, written from network messages, so it moves in
              steps: median 3 s apart, 14 s at the 90th percentile, across all 15
              recordings. +0x01 is a pool index or 0xff, and 0 means never built.

    So the entity wins where there is one and the roster covers everywhere else.
    `src` says which: e is exact and current, r is the last known place, s is
    the authored spawn point of something nobody has met yet.

    The join is the game's own (File 2 0x6efe00, File 1 0x60d670): scan the pool
    for a slot in use whose roster index matches. Roster +0x01 is not used as an
    index, because that is not how the game finds it either. Everything here is
    read-only and every failure leaves `enemies` as it was.

    HP has the same two copies. `HP` stays the roster's, which is what the tracker
    shows and everything recorded so far was measured on. It covers every room but
    only moves when a hit-type message lands. `liveHP` is the entity's own, added
    only where its max equals the roster's, so a wrong offset falls back to the
    roster instead of showing a wrong number. /status `enemyHp` counts how often
    the two agree.

    `boss` is the display name of anything in BOSSES, for the overlay and the guide.
    The list is by type because HP cannot do it: Nyx's body is 2,000 on Easy and
    Fire (type 60) is 5,000 on every difficulty. Types 17, 26, 37 and 60 are 5,000
    and left out: hazards and scenery, none took a real run of damage on record.
    Gnaw (16) is left out by choice. A type 33 sharing the Stalker's room is one of
    the two lionesses in that fight, and gets a bar of its own.

    BOSS_ROOMS narrows a type to the rooms where it is the boss. 2026-12-08 (dorothy):
    Flashback places type 51 in eight rooms, but only the Intensive care unit's copy
    (room 16, behaviour 8, HP column 7, inside the plant bulb that is the room's own
    model) is the fight. The other seven (behaviour 13, column 0) are parked 10 m off
    their room's floor, have no entity until the ICU fight is over, then hop between
    fixed floor points and back; in three recorded runs none took a point of damage.
    They carry the same 9,000-14,200 HP, so before this every hall showed a full
    "Dorothy" bar on stream. DISC (enemy-placements.json) + RECORDING (rec 10/18,
    11/21, 11/29).
    """

    # base, stride, offset of the roster index, offset of HP and max HP
    POOL = {2: (0x403db0, 0xdb0, 0xbb0, 0x540), 1: (0x3ffca0, 0xd90, 0xb98, 0x544)}
    SLOTS = 50
    BOSSES = {15: "Nyx Tyrant", 19: "Queen Leech", 20: "Suspended", 29: "G-Type",
              32: "Titan", 33: "Stalker", 41: "Tyrant", 42: "Nyx Body", 43: "Thanatos",
              44: "Nyx Core", 45: "Axe Man", 51: "Dorothy", 64: "Giga Bite"}
    # 64 is "Giga Bite": the game's own English text calls the boss Giga Bite ("Defeated Giga Bite.") and the ordinary
    # fleas, type 18, Mega Bites ("Enter Mega Bite"). _docs/audits/mega-bite-name-w70-2026-12-23.md
    BOSS_ROOMS = {51: {16}}  # type -> the only rooms where it is a boss (see the docstring)
    STALKER_MIN = 4000      # type 33 is also every ordinary lioness, 800 to 2,300

    # The one door played as a fight: File 1, Outbreak, the north doors of Behind the
    # apartment, which the cop shoots. Room-door HP table 0x472f90, s16, 0x30 a room,
    # room 19 sub 16, set by r001.evb 0x518. Open is script flag 0x48ad92 & 0x80.
    # getDoor's 19 slots do not include it. _docs/combat-datamine-notes.md.
    BOSS_DOOR = (0x473340, 0x48ad92, 0x80, 19)
    BOSS_DOOR_HP = {"easy": 10500, "normal": 14000, "hard": 17500, "very hard": 30000}

    def __init__(self, ram: "Ram"):
        self.ram = ram
        self.gates = EnemyGates()

    def feed(self, snap: dict):
        file = (snap.get("game") or {}).get("currentFile")
        L, P = VirusEstimator.LAYOUT.get(file), self.POOL.get(file)
        if snap.get("state") != "in-game" or not L or not P:
            return
        count = self.ram.u8(L["count"]) or 0
        roster = self.ram.read(L["roster"], count * 0x60) if count else None
        bits = self.ram.read(EnemyGates.GROUP_BITS[file], 32) if file in EnemyGates.GROUP_BITS else None
        self.apply(snap, roster, self.ram.read(P[0], self.SLOTS * P[1]), file, self.gates, bits)
        self.boss_door(snap)
        self.game_camera(snap)
        rs = RoomStates.read(self.ram, file)     # 12/03: the game's own show/hide and collision-group state
        if rs:
            snap["roomStates"] = rs

    # 2026-11-30, the game's camera table (DISC, File 2 2.DAT loader 0x594610 and choice 0x594f00; File 1 loader
    # 0x58DE90): +0 loaded, +1 the room's camera count, +3 the camera in use (0xFF none), +0x24 the record index of
    # the player the camera follows (rec + i * stride). _docs/game-cameras.md.
    CAMERA = {2: 0x3B31D0, 1: 0x3AEF50}

    def game_camera(self, snap: dict):
        game = snap.get("game") or {}
        at = self.CAMERA.get(game.get("currentFile"))
        h = self.ram.read(at, 0x28) if at else None
        if h and h[0] and h[3] != 0xFF and h[3] < h[1]:
            snap["camera"] = {"id": h[3], "slot": h[0x24] + 1, "n": h[1]}

    def boss_door(self, snap: dict):
        game = snap.get("game") or {}
        if game.get("currentFile") != 1 or game.get("scenario") != "outbreak":
            return
        hp_at, open_at, open_bit, room = self.BOSS_DOOR
        hp, flags = self.ram.read(hp_at, 2), self.ram.u8(open_at)
        if hp and flags is not None:
            snap["bossDoor"] = {"HP": struct.unpack("<h", hp)[0], "room": room, "open": bool(flags & open_bit),
                                "maxHP": self.BOSS_DOOR_HP.get(game.get("difficulty"))}

    @classmethod
    def entities(cls, pool: bytes | None, file: int) -> list:
        """[[pool slot, roster index, x, height, z, heading, room, type, HP, max HP,
             lower motion id, lower frame, upper motion id, upper frame, loop starts x2, blocks 2-7,
             last hit, Nyx core opening], ...]

        The motion fields (2026-11-19) assume the entity keeps the player record's motion
        blocks: 0x20 bytes at +0x1E4 (lower body) and +0x204 (upper), each {f32 frame,
        f32 length, f32 loop start, u16 flags, u16 motion id, ...}. That holds for players
        on 50,000+ recorded samples (ids and lengths match the disc's motion files), and the
        entity already shares the player's +0x38 position, +0x92 facing and +0x1E2 room.
        For enemies it is unconfirmed until a live run."""
        P = cls.POOL.get(file)
        if not pool or not P:
            return []
        out = []
        for n in range(cls.SLOTS):
            b = n * P[1]
            if b + P[1] > len(pool) or not pool[b] or pool[b + 2] != 2:
                continue
            x, y, z = struct.unpack_from("<fff", pool, b + 0x38)
            if not all(math.isfinite(v) and abs(v) < 1e6 for v in (x, y, z)):
                continue                                # a torn read, or not an enemy
            out.append([n, pool[b + P[2]], round(x, 1), round(y, 1), round(z, 1),
                        struct.unpack_from("<H", pool, b + 0x92)[0],
                        struct.unpack_from("<H", pool, b + 0x1e2)[0], pool[b + 3],
                        *struct.unpack_from("<hh", pool, b + P[3]),
                        *cls.motion(pool, b), *cls.loops(pool, b), cls.extra(pool, b),
                        # 11/30: the last hit, [kind +0x141, reaction level +0x140, part +0x13E] (DISC, 0x611EC0; a firearm
                        # crit writes kind 9, the zombie head burst). Whether it stays set after the hit frame: a live run.
                        [pool[b + 0x141], pool[b + 0x140], pool[b + 0x13E]],
                        cls.opening(pool, b, file),
                        # 11/30 (game-effects): the last hit's point (+0x120, world cm) and direction (+0x12C, the shot's
                        # travel), written by the hit test (DISC 0x54A040 / 0x54A860 / 0x54ADF0). The 3D VIEW spawns
                        # the game's hit effect there; older rows play it at the chest. File 1 offsets assumed the same.
                        cls.hit_at(pool, b),
                        # 12/01 (motion-fidelity): the game's blend state for blocks 0 and 1 (cls.blend)
                        cls.blend(pool, b),
                        cls.lengths(pool, b)])                  # 12/02: [21], block lengths
        return out

    @staticmethod
    def lengths(buf: bytes, b: int = 0) -> list:
        """[lower, upper] block lengths (+0x04), 0 when unreadable.

        2026-12-02 (motion-fidelity), RECORDING, the 12/02 motion test run: under a lower id of 0 the block still runs a motion
        whose length names it (the last lower motion, or idle 100 at 200, 107 at 28); the guide resolves the legs by it."""
        out = []
        for at in (0x1E4, 0x204):
            v = struct.unpack_from("<f", buf, b + at + 4)[0] if b + at + 8 <= len(buf) else 0.0
            out.append(round(v, 1) if math.isfinite(v) and 0 <= v < 1e5 else 0.0)
        return out

    @staticmethod
    def blend(buf: bytes, b: int = 0) -> list:
        """[lower, upper]: each [step, weight, ticks left] while the block is blending into a new motion, else 0.

        2026-12-01 (motion-fidelity), RECORDING, the 11/20, 11/24 and 11/28 motion taps (raw blocks at 15 Hz): the
        second half of a motion block is the game's own blend from the pose a group had when its motion changed into
        the new motion. +0x10 f32 step, +0x14 f32 weight (the step on the motion's first tick, +step a 30 Hz tick),
        +0x18 u32 ticks left (1/step - 2 at the start, -1 a tick), flag 0x800 set while it runs. The game picks the
        step per change (survivors mostly 1/6, zombies 1/11 and 1/21, some changes none): the motion id names it 84%
        of the time, the (from, to) pair 91%, so the guide needs the block's own value. Not yet traced in the code."""
        out = []
        for at in (0x1E4, 0x204):
            if b + at + 0x1C > len(buf):
                return [0, 0]
            flags = struct.unpack_from("<H", buf, b + at + 0x0C)[0]
            step, w = struct.unpack_from("<ff", buf, b + at + 0x10)
            k = struct.unpack_from("<I", buf, b + at + 0x18)[0]
            ok = flags & 0x800 and math.isfinite(step) and 0 < step <= 1 and math.isfinite(w) and k < 100
            out.append([round(step, 4), round(w, 4), k] if ok else 0)
        return out

    @staticmethod
    def hit_at(buf: bytes, b: int):
        """[x, y, z, dx, dy, dz] of the last hit on this entity, or None while nothing has hit it (11/30)."""
        v = struct.unpack_from("<6f", buf, b + 0x120)
        if not all(math.isfinite(x) and abs(x) < 1e6 for x in v) or not any(v[3:]):
            return None
        return [round(x, 1) for x in v[:3]] + [round(x, 3) for x in v[3:]]

    @staticmethod
    def opening(buf: bytes, b: int, file: int):
        """How open Nyx's core is, 0 to 1, or None for anything else (11/30).

        DISC, File 2: the core (type 44) keeps the Tyrant's damage fraction at +0xD30 (clamp01((max - HP) / max),
        0x70FAC0) and eases +0xD28 toward it (0x70F380, step +0xD2C); +0xD28 is both the visible opening and the
        damage multiplier on the core. Each frame 0x70F594 scales the core's node 49 matrix by 0.5 + 4 x +0xD28
        while it is above 0. On the 11/28 feed +0xD28 runs 0 to 1 as the Tyrant goes 3000 to 0."""
        if file != 2 or buf[b + 3] != 44 or b + 0xD2C > len(buf):
            return None
        v = struct.unpack_from("<f", buf, b + 0xD28)[0]
        return round(min(1.0, max(0.0, v)), 3) if math.isfinite(v) else None

    @staticmethod
    def extra(buf: bytes, b: int = 0) -> list:
        """[[id, frame, loop start or -1], ...] for motion blocks 2-7, one per body group past the first two;
        [] when the creature uses none.

        2026-11-29, from the 11/28 End of the Road watch feed (raw records at 2 Hz) and the disc's shared motion
        code, which addresses entity + 0x1E4 + 0x20*k: block k drives body group k. A zombie or survivor fills
        blocks 0 and 1. Nyx (type 44) fills six (2: the 200 motions, 3: the 300s, 4 and 5: the 400s), its Body
        (42) eight and its Tyrant piece (15) four, each with its own frame and length."""
        out = []
        for k in range(2, 8):
            at = b + 0x1E4 + 0x20 * k
            if at + 0x10 > len(buf):
                break
            mid = struct.unpack_from("<H", buf, at + 0x0E)[0]
            fr, ls = struct.unpack_from("<f", buf, at)[0], struct.unpack_from("<f", buf, at + 8)[0]
            flags = struct.unpack_from("<H", buf, at + 0x0C)[0]
            out.append([mid, round(fr, 1) if math.isfinite(fr) and 0 <= fr < 1e5 else 0.0,
                        (round(ls, 1) if math.isfinite(ls) and 0 <= ls < 1e5 else 0.0) if flags & 1 else -1])
        while out and not out[-1][0]:
            out.pop()
        return out

    @staticmethod
    def loops(buf: bytes, b: int = 0) -> list:
        """[lower loop start, upper loop start] from a character record at b; -1 for a motion that does not loop.

        2026-11-22, from the 11/20-21 motion tap (feed-20261120-223242, Alyssa on End of the Road): each motion
        block is {f32 frame, f32 length, f32 loop start, u16 flags, u16 id}. Flag bit 0 is set on every motion seen
        to wrap (walk 101 128 -> 48, run 103 70 -> 24, idle 100 200 -> 0, Alyssa's backstep 300 58 -> 0) and clear
        on the one-shots (pick up 193, tackle 233, door 340/342). Measured, not traced in the code."""
        out = []
        for at in (0x1E4, 0x204):
            if b + at + 0x10 > len(buf):
                return [None, None]
            ls = struct.unpack_from("<f", buf, b + at + 8)[0]
            flags = struct.unpack_from("<H", buf, b + at + 0x0C)[0]
            out.append((round(ls, 1) if math.isfinite(ls) and 0 <= ls < 1e5 else 0.0) if flags & 1 else -1)
        return out

    @staticmethod
    def motion(buf: bytes, b: int = 0) -> list:
        """[lower id, lower frame, upper id, upper frame] from a character record at b."""
        out = []
        for at in (0x1E4, 0x204):
            if b + at + 0x10 > len(buf):
                return [None] * 4
            fr = struct.unpack_from("<f", buf, b + at)[0]
            out += [struct.unpack_from("<H", buf, b + at + 0x0E)[0],
                    round(fr, 1) if math.isfinite(fr) and 0 <= fr < 1e5 else None]
        return out

    @classmethod
    def boss(cls, e: dict) -> str | None:
        kind, top = e.get("nameID"), e.get("maxHP") or 0
        if top >= 32767 or (kind == 33 and top < cls.STALKER_MIN):
            return None                                 # 32767 is a prop: type 41 has four
        rooms = cls.BOSS_ROOMS.get(kind)
        if rooms is not None and e.get("roomID") not in rooms:
            return None                                 # Flashback's seven hall copies of type 51
        return cls.BOSSES.get(kind)

    @staticmethod
    def parked(row: bytes, q: list) -> bool:
        """True when entity q is this machine's parked copy of a roster row that is in another room.

        2026-12-08 (run-1205-gates), RECORDING + DISC: a cross-room pursuer row (roster +0x26) is built
        on every machine that loads a room of its zone (build pass 2, enemy-active-gate.md), so online
        the local game keeps a copy in the local player's room (+0x1E2) while the network moves the row
        (+0x22) with the teammates. The copy sits in hold state 5 (zombie substate 17, 'in another
        room'; Titan 5/x) with the row's coordinates from the other room, and its HP is the row's as of
        the last local room load. 12/05 runs: 9,513 of 9,531 entity samples whose room differs from the
        row's were held copies (the rest a pursuer crossing a door), and every one of the 2,114 HP
        disagreements on the Decisions runs. So the row is the truth for these: position, room and HP."""
        return len(row) >= 0x24 and len(q) > 6 and q[6] != struct.unpack_from("<H", row, 0x22)[0]

    @staticmethod
    def live_hp(e: dict, q: list) -> bool:
        """Put the entity's HP on e if q really is e. Rows recorded before 2026-11 have none."""
        if len(q) > 9 and q[9] > 0 and q[9] == e.get("maxHP"):
            e["liveHP"] = max(0, q[8])                  # s16, and a killing blow can pass zero
            return True
        return False

    @classmethod
    def apply(cls, snap: dict, roster: bytes | None, pool: bytes | None, file: int, gates: "EnemyGates | None" = None,
              bits: bytes | None = None):
        """Put x / y / z / facing / src / liveHP / boss / var on each enemy with a roster row, and act 0
        on the ones the level's scripts have switched off (EnemyGates)."""
        ents = cls.entities(pool, file)
        live = {}
        for e in ents:
            live.setdefault(e[1], e)                    # first in the pool, as the game's scan
        fix = {"entity": 0, "roster": 0, "spawn": 0}
        hp = {"entity": 0, "differs": 0}
        count = len(roster) // 0x60 if roster else 0
        lair = {e.get("roomID") for e in snap.get("enemies") or []
                if e.get("nameID") == 33 and cls.boss(e)}
        for e in snap.get("enemies") or []:
            name = cls.boss(e)
            if not name and e.get("nameID") == 33 and e.get("roomID") in lair \
                    and (e.get("maxHP") or 0) < 32767:
                name = "Lioness"
            if name:
                e["boss"] = name
            i = (e.get("slot") or 0) - 1
            if not 0 <= i < count:
                continue
            row = roster[i * 0x60:(i + 1) * 0x60]
            if row[0] != i:
                continue
            # +0x03 is the disc placement record's appearance variant (enemy-placements.json
            # _record_fields), copied into the roster: E<type>_<variant>.NBD. Wild Things 11/28: the
            # Stalker row reads 0 (E33_00), every lioness 1 (E33_01).
            e["var"] = row[3]
            q = live.get(i)
            if q and row[1] != 0xff and not cls.parked(row, q):     # 12/08: a parked copy keeps the row's
                e.update(x=q[2], y=q[3], z=q[4], facing=q[5], posRoom=q[6], src="e")
                if len(q) > 13 and q[10] is not None:
                    e["motion"] = q[10:14]              # [lower id, frame, upper id, frame]
                    if len(q) > 15:
                        e["motionLoop"] = q[14:16]      # loop starts, -1 = plays once
                    if len(q) > 16 and q[16]:
                        e["motionX"] = q[16]                    # blocks 2-7 (11/29: Nyx and its pieces)
                    if len(q) > 17 and q[17]:
                        e["hitKind"] = q[17]                   # 11/30: [kind, level, part] of the last hit
                    if len(q) > 18 and q[18] is not None:
                        e["open"] = q[18]                      # 11/30: Nyx's core opening, 0 to 1
                    if len(q) > 20 and q[20]:
                        e["motionBlend"] = q[20]               # 12/01: the game's blend state, blocks 0 and 1
                    if len(q) > 21:
                        e["motionLen"] = q[21]                 # 12/02: block lengths
                    if len(q) > 19 and q[19]:
                        e["hitAt"] = q[19]                     # 11/30: last hit point + direction
                fix["entity"] += 1
                if cls.live_hp(e, q):
                    hp["entity"] += 1
                    hp["differs"] += e["liveHP"] != e.get("HP")
                continue
            x, y, z = struct.unpack_from("<iii", row, 0x10)
            e.update(x=x, y=y, z=z, facing=struct.unpack_from("<I", row, 0x0c)[0] & 0xffff,
                     src="s" if row[1] == 0 else "r")
            fix["spawn" if row[1] == 0 else "roster"] += 1
        if gates is not None:
            gates.mark(snap, roster, bits)
            snap["enemyGates"] = gates.source
        snap["enemyFix"] = fix
        snap["enemyHp"] = hp
        if pool is not None:
            snap["entities"] = ents

    @classmethod
    def fixes(cls, roster: bytes | None, pool: bytes | None, file: int) -> list:
        """[[roster index, x, z, facing, room, height], ...], by the same tests as apply().
        Height is last so readers that index the first five are unchanged."""
        count = len(roster) // 0x60 if roster else 0
        live = {}
        for e in cls.entities(pool, file):
            live.setdefault(e[1], e)
        # motion last (2026-11-22, the guide's 3D map): [lower id, frame, upper id, frame, lower loop, upper loop]
        # 11/29: blocks 2-7 ride as the motion list's 7th entry, only for a creature that uses them
        # 12/01 (motion-fidelity): the blend state rides as the 8th entry, blocks 2-7 ([] when none) staying 7th
        return [[i, q[2], q[4], q[5], q[6], q[3], q[10:16] + [q[16] if len(q) > 16 and q[16] else [], q[20] if len(q) > 20 else 0, q[21] if len(q) > 21 else [0, 0]]]
                for i, q in sorted(live.items())
                if i < count and roster[i * 0x60] == i and roster[i * 0x60 + 1] != 0xff
                and not cls.parked(roster[i * 0x60:(i + 1) * 0x60], q)]

    HOLD_AT = 0x11C     # player record: pointer to the pool entity holding them

    @classmethod
    def holder(cls, rec: bytes | None, ents: list, file: int) -> int | None:
        """Roster index of the creature holding this survivor, or None.

        2026-11-25, from recordings (not traced in the code): while a survivor plays a held-by
        motion (lower id under 100), player record +0x11C points at a pool entity (File 2
        0x403db0 + n*0xdb0, File 1 0x3ffca0 + n*0xd90). On the 11/24 Desperate Times run it named
        the grabber on all 89 held samples, among them a dog and a crow that were not the
        nearest creature; across 21 recordings, both files, 1,556 of 1,728 held samples agree
        with the nearest creature and the rest point at one playing its own grab motion. The
        pointer stays set after the release, so it is only read while the held motion plays."""
        P = cls.POOL.get(file)
        if not P or not rec or len(rec) < 0x214:
            return None
        if not 0 < struct.unpack_from("<H", rec, 0x1E4 + 0x0E)[0] < 100:
            return None
        off = (struct.unpack_from("<I", rec, cls.HOLD_AT)[0] & 0x1FFFFFFF) - P[0]
        if off < 0 or off % P[1] or off // P[1] >= cls.SLOTS:
            return None
        n = off // P[1]
        return next((q[1] for q in ents if q[0] == n), None)


class Effects:
    """Live effect objects (both files): where a shot hit a wall, and every other effect drawn this tick.

    12/10 (next-run-prep). The 3D VIEW cannot draw wall hits because the shot's length and vertical aim are built at
    run time (_reference/collision/fidelity-gaps.md #10). The game's own answer sits in memory for a moment after each
    shot: the wall-hit effect object, at the hit point. Read off the disc (2.DAT, gp = 0x2510F0):

      object pool  0x3D2620, 0xA8 objects x 0x250 bytes (init 0x626500: memset, free list chained at +0x20)
      lists        heads gp-0x6168 (0x24AF88, lists 0 and 1), tails gp-0x6160; +0x20 next, +0x1C previous
                   (insert 0x626860, free 0x626970: clears +0 and +1 and unlinks)
      effect       spawn 0x627170 / 0x627180: +0x204 effect id (s16), +0x206 record, +0x44 position (f32 x, height, z,
                   world cm, the spawn's point), +0x50 a copy of the spawn's frame matrix when +0x1F0 points at it,
                   +0x0E lifetime and +0x10 frame (1/60 s, step 2 a tick), +0x200 flags, +0x18 draw 0x3463B0 (part
                   effects) or 0x345030 (the head-burst chunks, built by hand)
      wall hits    effect 40/41/42 (handguns, SMG, rifle), 43/44/45 (shotguns, Hunting Rifle), 46-49 (water); players'
                   shots only, set 1 cm off the hit point along the wall normal (fidelity-gaps #10, DISC). They live
                   12-18 frames, so the 15 Hz stream sees each one two to four times.

    Rows: [object slot, effect id, x, height, z, frame, lifetime] and, for wall-hit ids with a matrix, its first three
    rows (9 numbers). A new hit is a (slot, id) pair seen with a small frame. NEVER READ LIVE: checked on fake memory
    built to this layout only (test_effects.py); no Outbreak savestate or RAM image exists on this machine.

    12/11 (file1-wall-hits): the 12/10 heads address 0x23BB08 was gp-0x6168 taken with File 1's gp (0x241C70); File 2's
    gp is 0x2510F0 (DISC: gp-0x7FAC / -0x7F9C / -0x7F64 / -0x7F40 hold 0.1 / 0.3 / 0.01 / 0.2 in SLPM_656.92), so
    v0.13.0 walked an empty word and sent no fx on File 2. Fixed to 0x24AF88.

    File 1 (12/11, GAME.BIN at 0x540000, SUBMAIN.BIN at 0x340000, gp 0x241C70), the same code at its own places, DISC:
      object pool  0x3CE5B0, 0xA8 x 0x250 (init 0x6200C0, the File 2 init instruction for instruction)
      lists        heads gp-0x5EA0 (0x23BDD0), tails gp-0x5E98 (0x23BDD8); insert 0x620420, as File 2's
      effect       spawn 0x620DA0 / 0x620DB0: +0x204 id (0x62162C), +0x44 position, +0x50 matrix and +0x1F0, +0x200
                   flags | 0xA000, +0x18 draw 0x343030; hand-built objects (0x620BE0) draw 0x341EB0; clock updater
                   0x6217F0, +0x0E lifetime -= 2, +0x10 frame
      wall hits    room-hit table s16 0x6D7B30 (40 handguns etc., 43 shotguns), water table 0x6D7BD0 (46-49); the
                   default branch (0x5ACF24..0x5ACF58) spawns N, N+1, N+2, so the same ids 40-49 as File 2"""

    POOL = {2: (0x3D2620, 0xA8, 0x250), 1: (0x3CE5B0, 0xA8, 0x250)}
    HEADS = {2: 0x24AF88, 1: 0x23BDD0}      # list heads [0], [1]: File 2 gp-0x6168, File 1 gp-0x5EA0
    DRAWS = {2: (0x3463B0, 0x345030), 1: (0x343030, 0x341EB0)}     # part effects, hand-built (head-burst chunks)
    WALL = range(40, 50)

    @classmethod
    def read(cls, ram: "Ram", file: int) -> tuple[bytes | None, bytes | None]:
        P, H = cls.POOL.get(file), cls.HEADS.get(file)
        if not P:
            return None, None
        return ram.read(H, 8), ram.read(P[0], P[1] * P[2])

    @classmethod
    def rows(cls, heads: bytes | None, pool: bytes | None, file: int) -> list:
        P = cls.POOL.get(file)
        if not P or not heads or not pool or len(heads) < 8:
            return []
        base, n, size = P
        out, seen = [], set()
        for head in struct.unpack_from("<2I", heads, 0):
            a = head & 0x1FFFFFFF
            while a and len(seen) < n:
                off = a - base
                if off < 0 or off % size or off // size >= n or off // size in seen:
                    break                               # off the pool, or a loop: a torn read, stop this list
                k = off // size
                seen.add(k)
                b = pool[off:off + size]
                a = struct.unpack_from("<I", b, 0x20)[0] & 0x1FFFFFFF
                if struct.unpack_from("<I", b, 0x18)[0] not in cls.DRAWS[file]:
                    continue
                eid = struct.unpack_from("<h", b, 0x204)[0]
                life, frame = struct.unpack_from("<hh", b, 0x0E)
                x, y, z = struct.unpack_from("<fff", b, 0x44)
                if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(z)):
                    continue
                row = [k, eid, round(x, 1), round(y, 1), round(z, 1), frame, life]
                if eid in cls.WALL and struct.unpack_from("<I", b, 0x1F0)[0]:
                    m = struct.unpack_from("<12f", b, 0x50)
                    row += [round(v, 3) if math.isfinite(v) else None for v in m[0:3] + m[4:7] + m[8:11]]
                out.append(row)
        return out


class NpcPositions:
    """Scenario NPCs (the Desperate Times officers, ...): their own pool, outside the enemy pool.

    Decoded off the disc 11/25 (_docs/npc-entities.md): File 2 0x3EC2A0, 10 x 0x1180 (File 1
    0x3E8230 x 0x1170); +0 in use, +1 in the local player's room, +2 kind 1 = NPC, position f32
    +0x38, facing +0x92, room +0x1E2, HP/max at +0x540 (File 1 +0x544), NPC id u16 at +0xBC8
    (File 1 +0xBB4; N<id>.NBD, motion rn<scenario>_tbl.bin). Motion blocks as on players,
    disc-consistent only. Corroborated on the 11/24 run: zombies' target pointers held slot 9
    on the Rooftop and in the stairwell, where the officer was. Never read live yet.

    Rows: [slot, NPC id, x, z, facing, room, height, motion+loops, HP, max HP, in local room, held item].

    12/02 (npcs): held item = the equipped instance (+0xC8C, the player record's field; File 1 +0xC7C) and its attack id
    0x2C on, through HELD_ITEM, as for players. RECORDING (raw pool, 11/29 and 12/02 Desperate Times): the officers 18 and
    102 and Marvin read attack id 1 = item 0, the Handgun, which the script gives and equips (GIVE_ITEM_TO_NPC /
    NPC_EQUIP_ITEM, r015); every other NPC reads 0. None when nothing is equipped."""

    POOL = {2: (0x3EC2A0, 0x1180, 0xBC8, 0x540), 1: (0x3E8230, 0x1170, 0xBB4, 0x544)}
    SLOTS = 10

    @classmethod
    def read_pool(cls, ram: "Ram", file: int) -> bytes | None:
        P = cls.POOL.get(file)
        return ram.read(P[0], cls.SLOTS * P[1]) if P else None

    @staticmethod
    def held(pool: bytes, b: int, file: int):
        """The NPC's held item id (HELD_ITEM), or None."""
        eq = EQUIPPED_AT.get(file)
        if not eq or b + eq + 0x2E > len(pool) or not pool[b + eq]:
            return None
        return HELD_ITEM.get(struct.unpack_from("<H", pool, b + eq + 0x2C)[0])

    @classmethod
    def rows(cls, pool: bytes | None, file: int) -> list:
        P = cls.POOL.get(file)
        if not pool or not P:
            return []
        out = []
        for n in range(cls.SLOTS):
            b = n * P[1]
            if b + P[1] > len(pool) or not pool[b] or pool[b + 2] != 1:
                continue
            x, y, z = struct.unpack_from("<fff", pool, b + 0x38)
            if not all(math.isfinite(v) and abs(v) < 1e6 for v in (x, y, z)):
                continue
            out.append([n, struct.unpack_from("<H", pool, b + P[2])[0], round(x, 1), round(z, 1),
                        struct.unpack_from("<H", pool, b + 0x92)[0], struct.unpack_from("<H", pool, b + 0x1e2)[0],
                        # 12/02 (npcs): the motion list takes the players' tail too, [blocks 2-7, blend, lengths], so the
                        # 3D VIEW plays an NPC as it plays a survivor (NPCs run the player's frame routine, DISC)
                        round(y, 1), EnemyPositions.motion(pool, b) + EnemyPositions.loops(pool, b)
                        + [EnemyPositions.extra(pool, b), EnemyPositions.blend(pool, b), EnemyPositions.lengths(pool, b)],
                        *struct.unpack_from("<hh", pool, b + P[3]), pool[b + 1], cls.held(pool, b, file)])
        return out


class RoomObjects:
    """What moves in the room this machine has loaded: doors, push boxes, drawers (File 2 only).

    Decoded off the disc 11/25 (_reference/collision/doors-objects.md, section 4), not yet seen
    on a running game, so everything is read-only and each value is checked before it is sent:

      mask     0x477450, 4 x u32, one bit per room-model mesh slot. A set bit means the slot
               draws from the 64-byte matrix its pointer names, not its authored place.
      pointers 0x477460 + slot*4. Doors point at their door record +0x20, props at their
               entity's matrix, script tasks at the task +0x30.
      doors    0x479720 + door*0x60, 16 records for the loaded room: +1 state (0 shut,
               1 moving, 2 open), +6 slot, +7 sequence, +9 curve, +0xc tick (s16).
      door HP  0x4776e0 + room*0x40 + door*2, s16, every room. Enemies lower it; at 0 or
               below the game resets it to 500 and starts the break.

    `m` rows are [slot, the 3x3 (row by row as stored), x, height, z], world units, the
    matrix as the game stores it (translation at +0x30). The guide places the slot's piece
    with it. `d` is every door not shut; `hp` every door of the room with HP set. `r` is the
    first player's room (the loaded one in single player; online it is whoever is slot 1).
    """

    MASK, PTRS, DOORS, DOOR_HP = 0x477450, 0x477460, 0x479720, 0x4776e0
    DOOR_N, DOOR_SIZE, HP_ROOM, EE_SIZE = 16, 0x60, 0x40, 0x2000000
    USE = 0xAB8         # player record: +0 door request, +1 action (picks the sequence), +0x18 door id

    @classmethod
    def read(cls, ram, room) -> dict | None:
        mask, ptrs = ram.read(cls.MASK, 16), ram.read(cls.PTRS, 128 * 4)
        if not mask or not ptrs or len(mask) < 16 or len(ptrs) < 512:
            return None
        rows = []
        for w in range(4):
            bits = struct.unpack_from("<I", mask, w * 4)[0]
            for b in range(32):
                if not bits >> b & 1:
                    continue
                slot = w * 32 + b
                p = struct.unpack_from("<I", ptrs, slot * 4)[0] & 0x1ffffff
                m = ram.read(p, 64) if p and p + 64 <= cls.EE_SIZE else None
                if not m or len(m) < 64:
                    continue
                f = struct.unpack("<16f", m)
                if not all(math.isfinite(x) and abs(x) < 1e6 for x in f):
                    continue
                rows.append([slot] + [round(x, 4) for x in f[0:3] + f[4:7] + f[8:11]] + [round(x, 1) for x in f[12:15]])
        doors = []
        recs = ram.read(cls.DOORS, cls.DOOR_N * cls.DOOR_SIZE)
        if recs and len(recs) >= cls.DOOR_N * cls.DOOR_SIZE:
            for d in range(cls.DOOR_N):
                b = recs[d * cls.DOOR_SIZE:(d + 1) * cls.DOOR_SIZE]
                if b[1]:
                    doors.append([d, b[1], b[6], b[7], b[9], struct.unpack_from("<h", b, 0xc)[0]])
        hp = None
        if isinstance(room, int) and 0 <= room < 64:
            raw = ram.read(cls.DOOR_HP + room * cls.HP_ROOM, cls.HP_ROOM)
            if raw and len(raw) >= cls.HP_ROOM:
                hp = [[i, v] for i, v in enumerate(struct.unpack("<32h", raw)) if v]
        return {"r": room, "m": rows, "d": doors, "hp": hp}

    @classmethod
    def use(cls, ram, rec_addr) -> list | None:
        """[door request, action, door id] from a player record, or None."""
        b = ram.read(rec_addr + cls.USE, 0x1c)
        return [b[0], b[1], b[0x18]] if b and len(b) >= 0x1c else None


class RoomStates:
    """What the level's scripts have switched on and off, as the game itself holds it (12/03, event-states-2).

    DISC, both files, the same code at matching places (_docs/reference/room-states.md, "Live"):
      loaded room  u16, File 2 0x3137BC / File 1 0x3065AC; its variant u16 right after (0x3137BE / 0x3065AE)
      model state  one byte per room-model slot of the loaded room, File 2 0x475080 / File 1 0x470930 (block
                   0x4747E0 / 0x470090 + 0x8A0); slot count u16 at block + 0x872. Bit 0x80 = hidden
                   (ops 0xB1 set / 0xB0 clear; polarity disc-consistent), bit 0 = the slot is in the frame's
                   animated set (0x595130), 1 alone = an entity drives it. Slot = the .rdt t1 index, as the pack's
                   movers carry it.
      groups       every room: u32 pointer at File 2 0x8058F0 / File 1 0x84E350 + room*0xA4 -> 4 bytes, one per
                   collision group, 1 = off (0xF1 COLLISION_GROUP_OFF writes 1, 0xF0 writes 0; handlers 0x6D8A90 /
                   0x6CE9A0). Remembered for rooms nobody is in.
    Sent as {"r": room, "v": variant, "s": hex state bytes, "g": {room: "hex of 4 bytes"}}. Not yet read on a running
    game: every value is checked before it goes out, and the guide falls back on the flag rules without it.
    """

    AT = {2: (0x3137BC, 0x4747E0, 0x8058F0), 1: (0x3065AC, 0x470090, 0x84E350)}
    ROOMS, REC = 64, 0xA4

    @classmethod
    def read(cls, ram, file) -> dict | None:
        at = cls.AT.get(file)
        if not at:
            return None
        rv, blk, grp = at
        head = ram.read(rv, 4)
        n = ram.read(blk + 0x872, 2)
        if not head or len(head) < 4 or not n or len(n) < 2:
            return None
        room, var = struct.unpack("<HH", head)
        count = struct.unpack("<H", n)[0]
        out = {"r": room, "v": var}
        if 0 < count <= 128:
            s = ram.read(blk + 0x8A0, count)
            if s and len(s) == count:
                out["s"] = s.hex()
        tbl = ram.read(grp, cls.ROOMS * cls.REC)
        g = {}
        if tbl and len(tbl) == cls.ROOMS * cls.REC:
            for r in range(cls.ROOMS):
                p = struct.unpack_from("<I", tbl, r * cls.REC)[0] & 0x1FFFFFF
                if not p or p + 4 > RoomObjects.EE_SIZE:
                    continue
                b = ram.read(p, 4)
                if b and len(b) == 4 and all(x in (0, 1) for x in b):
                    g[r] = b.hex()
        if g:
            out["g"] = g
        return out if room < 256 and var < 16 else None


class BoundMotion:
    """The motion the game has bound to a survivor's LEGS while the lower block's id reads 0 (12/02, motion-fidelity).

    DISC (_docs/motion-blend-disc.md, "Tick speed and the bound motion", File 2): a block start resolves (bank, id, group)
    to a 1-based handle H and writes it to every node of the group (node +0xD4); the block's id field (+0x0E) is written
    only when H != 0, and some callers start the legs with id 0, which binds category 0 of the selected bank. The skeleton
    hangs off the record: P = u32[ent+0x34], root = u32[u32[P]], depth-first over child +0xD0 / sibling +0xCC / parent
    +0xC8 to the first node with u16 +0xC6 == group. The motion header, hdr = u32[u32[0x2A0458] + 16*(H-1)], holds the
    length at +8 (checked against the block's +0x04 before anything is sent). H maps back to (id, group) through the three
    banks at ent +0x514 / +0x518 / +0x51C (0x1F48 bytes: u8 first group, u8 stride, u8 kind, u16 handles[2000] at +4,
    kind 1 u16 idmap[2000] at +0xFA4); the same H sits in several banks, so the answer is the non-zero id it carries.
    NOT YET SEEN ON A RUNNING GAME (written 12/02 with no emulator open): every step degrades to None, and the length check
    keeps a wrong walk from being sent."""

    RES = {2: 0x2A0458}                 # File 2 resource table pointer (File 1: not traced)
    BANKS = (0x51C, 0x518, 0x514)       # the character's own bank first
    BANK_SIZE, NODES = 0x1F48, 400

    def __init__(self, ram):
        self.ram = ram
        self.maps = {}                  # bank address -> {H: [(id, group), ...]}
        self.read_at = {}

    @staticmethod
    def _a(v):
        return v & 0x1FFFFFF if v else 0

    def _first_node(self, root: int, group: int) -> int:
        n, seen = root, 0
        while n and seen < self.NODES:
            seen += 1
            if self.ram.u16(n + 0xC6) == group:
                return n
            c = self._a(self.ram.u32(n + 0xD0))
            if c:
                n = c
                continue
            while n and n != root:
                sib = self._a(self.ram.u32(n + 0xCC))
                if sib:
                    n = sib
                    break
                n = self._a(self.ram.u32(n + 0xC8))
            else:
                return 0
        return 0

    def _bank(self, b: int, now: float) -> dict:
        if b in self.maps and now - self.read_at.get(b, 0) < 5.0:
            return self.maps[b]
        raw = self.ram.read(b, self.BANK_SIZE)
        out = {}
        if raw and len(raw) == self.BANK_SIZE:
            first, stride, kind = raw[0], raw[1] or 1, raw[2]
            h = struct.unpack_from("<2000H", raw, 4)
            if kind == 1:
                idmap = struct.unpack_from("<2000H", raw, 0xFA4)
                for mid, m in enumerate(idmap):
                    if m:
                        for part in range(stride):
                            i = (m & 0x7FFF) + part
                            if i < 2000 and h[i]:
                                out.setdefault(h[i], []).append((mid, first + part))
            else:
                for i, hh in enumerate(h):
                    if hh:
                        r = i % 200
                        out.setdefault(hh, []).append((100 * (i // 200) + r // stride, first + r % stride))
        self.maps[b], self.read_at[b] = out, now
        return out

    def lower(self, ent: int, rec: bytes, file: int, now: float | None = None) -> int | None:
        """The id bound to group 0 (LEGS), or None. Only asked while the lower block reads id 0."""
        res = self.RES.get(file)
        if not res or len(rec) < 0x520:
            return None
        now = time.time() if now is None else now
        P = self._a(struct.unpack_from("<I", rec, 0x34)[0])
        q = self._a(self.ram.u32(P)) if P else 0
        root = self._a(self.ram.u32(q)) if q else 0
        node = self._first_node(root, 0) if root else 0
        H = self.ram.u32(node + 0xD4) if node else None
        if not H:
            return None
        tab = self._a(self.ram.u32(res))
        hdr = self._a(self.ram.u32(tab + 16 * (H - 1))) if tab else 0
        b = self.ram.read(hdr + 8, 4) if hdr else None
        length = struct.unpack_from("<f", rec, 0x1E4 + 4)[0]
        if not b or abs(struct.unpack("<f", b)[0] - length) > 0.6:
            return None                 # the walk or the table is not what the disc says: send nothing
        for off in self.BANKS:
            bk = self._a(struct.unpack_from("<I", rec, off)[0])
            for mid, g in (self._bank(bk, now).get(H, []) if bk else []):
                if mid and g == 0:
                    return mid
        return None


class FastPositions(threading.Thread):
    """Enemy and player positions at FAST_HZ, on their own, for the map.

    The 4 Hz poll is a full read of the game through the tracker, and the virus
    estimator, the recorder and watch_run all hang off it, so it stays as it is.
    This reads only the coordinates, straight from memory, and pushes them down
    /pos as a stream: one connection, sent as they change, so there is no second
    clock to beat against the first and nothing to reconnect for each update.

    It has its own Ram, so it never touches the Lua state, and it reads nothing
    unless someone is listening or a run is being recorded. Losing it costs only
    the smoothness: the guide is still drawing from /live.json at 4 Hz underneath.

    While the Recorder has a run open, every changed message also goes to
    sessions/pos-<start>.jsonl.gz, the same <start> as its rec file, because
    nothing else keeps this rate. Written in batches so a killed bridge loses
    LOG_EVERY seconds at most, and --replay-rec plays the file back down /pos.
    """

    daemon = True
    LOG_EVERY = 5.0
    FRAMES_AT = {1: 0x48BF78, 2: 0x4912B8}   # the frame counter (game_reader LAYOUT "frames")

    def __init__(self, poller, ram=None):
        super().__init__(name="fast-positions")
        self.poller = poller
        self.ram = ram or Ram()
        self.viewers = 0
        self.seq = 0
        self.body = None
        self.sent = 0
        self._cv = threading.Condition()
        self.bound = BoundMotion(self.ram)   # 12/02: the legs' bound motion under lower id 0
        self._halt = threading.Event()
        self._log_path = None
        self._log_lines = []
        self._log_at = 0.0
        self._fxraw = None

    def read(self, snap: dict) -> dict | None:
        file = (snap.get("game") or {}).get("currentFile")
        L, P = VirusEstimator.LAYOUT.get(file), EnemyPositions.POOL.get(file)
        if snap.get("state") != "in-game" or not L or not P:
            return None
        count = self.ram.u8(L["count"]) or 0
        roster = self.ram.read(L["roster"], count * 0x60) if count else None
        pool = self.ram.read(P[0], EnemyPositions.SLOTS * P[1])
        ents = None
        players, holds = [], []
        for i in range(4):
            rec = self.ram.read(L["rec"] + i * L["stride"], 0x520)   # 12/02: through the bank pointers (+0x514..+0x51C); was 0x284
            if not rec or rec[2] != 0 or rec[3] != i:
                continue
            if len(rec) >= 0x214 and 0 < struct.unpack_from("<H", rec, 0x1E4 + 0x0E)[0] < 100:
                # 11/25: who holds a grabbed survivor ([slot, roster index]), for the 3D VIEW's held-by table
                ents = EnemyPositions.entities(pool, file) if ents is None else ents
                h = EnemyPositions.holder(rec, ents, file)
                if h is not None:
                    holds.append([i + 1, h])
            x, h, z = struct.unpack_from("<fff", rec, 0x38)
            if math.isfinite(x) and math.isfinite(z):
                # height, then (2026-11-22, the guide's 3D map) facing and the motion blocks with their loop
                # starts, so a figure plays the game's own motion at the stream's rate; readers that index
                # [1] and [2] are unchanged, and height stays at [3] (null when unreadable)
                row = [i + 1, round(x, 1), round(z, 1), round(h, 1) if math.isfinite(h) else None]
                if len(rec) >= 0x214:
                    # 12/01 (motion-fidelity): + blocks 2-4 (FACE, L HAND, R HAND; [] when unused) + the blend state
                    row += [struct.unpack_from("<H", rec, 0x92)[0], EnemyPositions.motion(rec) + EnemyPositions.loops(rec)
                            + [EnemyPositions.extra(rec) if len(rec) >= 0x284 else [], EnemyPositions.blend(rec),
                               EnemyPositions.lengths(rec),      # 12/02: + block lengths
                               # 12/02 late: + the motion bound to the legs while the lower id reads 0 (BoundMotion), else 0
                               (self.bound.lower(L["rec"] + i * L["stride"], rec, file) or 0)
                               if struct.unpack_from("<H", rec, 0x1E4 + 0x0E)[0] == 0 else 0]]
                    # 11/25: File 2's door use ([request, action, door id], +0xAB8), so the guide knows which door
                    if file == 2:
                        row.append(RoomObjects.use(self.ram, L["rec"] + i * L["stride"]))
                players.append(row)
        out = {"e": EnemyPositions.fixes(roster, pool, file), "p": players}
        # 12/02 (motion-fidelity): the game's own frame counter at this read, so a sample is timed on the game's clock
        # rather than on its arrival (the stamp jitters by about 0.6 motion frames; _docs/motion-fidelity.md gap 5)
        fa = self.FRAMES_AT.get(file)
        gf = self.ram.u32(fa) if fa and hasattr(self.ram, "u32") else None
        if gf is not None:
            out["gf"] = gf
        if holds:
            out["h"] = holds
        # 11/25: scenario NPCs (the cop), for the 3D VIEW once it draws them; logged with the stream
        npcs = NpcPositions.rows(NpcPositions.read_pool(self.ram, file), file)
        if npcs:
            out["n"] = npcs
        # 12/10 (next-run-prep): live effect objects, wall hits among them (Effects). The raw bytes of each wall-hit
        # object go to the pos log only (fxRaw in _log), so a wrong offset can be put right from a recording
        self._fxraw = None
        if file in Effects.POOL:
            heads, fxpool = Effects.read(self.ram, file)
            fx = Effects.rows(heads, fxpool, file)
            if fx:
                out["fx"] = fx
                base, _, size = Effects.POOL[file]
                raw = {str(r[0]): base64.b64encode(fxpool[r[0] * size:(r[0] + 1) * size]).decode("ascii")
                       for r in fx if r[1] in Effects.WALL}
                self._fxraw = raw or None
        if file == 2:
            # 11/25: what moves in the loaded room (doors, boxes, drawers), for the guide's 3D VIEW
            ps = snap.get("players") or []
            o = RoomObjects.read(self.ram, ps[0].get("roomID") if ps else None)
            if o is not None:
                out["o"] = o
        return out

    def join_stream(self, n: int):
        with self._cv:
            self.viewers += n

    def wait(self, seen: int, timeout: float) -> tuple[int, bytes | None]:
        """The newest message after `seen`, or None if nothing changed in `timeout`."""
        with self._cv:
            self._cv.wait_for(lambda: self.seq != seen, timeout)
            return self.seq, (self.body if self.seq != seen else None)

    def tick(self):
        m = self.read(self.poller.snapshot)
        body = json.dumps(m, separators=(",", ":")).encode("utf-8") if m else None
        changed = bool(body) and body != self.body
        if changed:
            with self._cv:
                self.body = body
                self.seq += 1
                self.sent += 1
                self._cv.notify_all()
        self._log(m if changed else None)

    def _recording(self) -> Path | None:
        rec = getattr(self.poller, "recorder", None)
        return rec.path if rec and rec.key else None

    def _log(self, m: dict | None):
        path = self._recording()
        if path != self._log_path:
            self.flush()
            self._log_path = path
        if path and m:
            snap = self.poller.snapshot
            raw = getattr(self, "_fxraw", None)
            self._log_lines.append(json.dumps(
                {"t": round(time.time(), 3), "frames": (snap.get("game") or {}).get("frames"),
                 "rooms": [[p.get("slot"), p.get("roomID")] for p in snap.get("players") or []],
                 **m, **({"fxRaw": raw} if raw and "fx" in m else {})}, separators=(",", ":")))
        if time.time() - self._log_at >= self.LOG_EVERY:
            self.flush()

    def flush(self):
        lines, self._log_lines = self._log_lines, []
        self._log_at = time.time()
        if lines and self._log_path:
            path = self._log_path.with_name(self._log_path.name.replace("rec-", "pos-", 1))
            with gzip.open(path, "ab") as f:
                f.write(("\n".join(lines) + "\n").encode("utf-8"))

    def stop(self):
        self._halt.set()

    def run(self):
        # A fixed schedule, not a sleep per loop: Windows rounds a wait up to its
        # 15.6 ms tick, which turned 67 ms into 78 until the overshoot was paid back.
        period = 1.0 / FAST_HZ
        due = time.time()
        while not self._halt.is_set():
            if not self.viewers and not self._recording():
                try:
                    self._log(None)                 # a run that just ended still owes its tail
                except Exception:                   # noqa: BLE001 - nor must the recording
                    pass
                self._halt.wait(0.25)
                due = time.time()
                continue
            try:
                self.tick()
            except Exception:                       # noqa: BLE001 - a position must never cost the bridge
                pass
            due = max(due + period, time.time() - period)
            self._halt.wait(max(0.0, due - time.time()))
        try:
            self.flush()
        except Exception:                           # noqa: BLE001 - nor must the recording
            pass


class Recorder:
    """Once a second, save the memory the estimator reads, as it was.

    The record layouts in VirusEstimator.LAYOUT were read off the disc and had
    not been seen on a running game when this was written. If one of them is
    wrong, a log of decoded values only shows that something is off; the bytes
    show what is right. So during a match this writes the four player records,
    the enemy roster, the room-master table and (File 2) the attack pool to
    sessions/rec-<start>.jsonl.gz beside the bridge: one JSON line a second,
    and every poll for three seconds after anyone's health changes. About
    30 MB an hour. Off in the packaged build and with --no-record.
    """

    LIMIT = 400 * 1024 * 1024       # stop a file that has somehow grown past this
    # 12/10: File 2 figure-light blocks (address, length), concatenated in "light"; peek_figure_light.READS lie inside
    FIGURE_LIGHT = ((0x284820, 0x160), (0x285460, 0x20), (0x3134AC, 0x20))
    # 12/22 (result-points-check): the results screen's scoring inputs, raw, concatenated in "score" in this order
    # (the same blocks as _scripts/check_result_points.py BLOCKS, which decodes them; changing this list means a new
    # row key, so old rows still decode). File 2: run score .. rank 0x38add4, N / K 0x490100, the N ids 0x491160,
    # mode byte / play time / done / difficulty / mode bits 0x4912a0, x0.1 0x3137ab / scenario / online 0x3137d2 /
    # HDD flag 0x313867 (network rank thresholds) in 0x3137a0, party / resume flag 0x308092 / net divisor 0x308095
    # in 0x308070, Pts totals 0x311d30 and the two per-mode records. File 1: score block 0x389654, N 0x48aea0,
    # mode byte / play time 0x48bf60, scenario / HDD flag 0x306647 in 0x3065a0. Addresses: DISC, commit 8f100aa2.
    SCORE = {2: ((0x38ADD4, 0x54), (0x490100, 0x10), (0x491160, 0x18), (0x4912A0, 0xD0), (0x3137A0, 0xD0),
                 (0x308070, 0x30), (0x311D30, 0x08), (0x311D30 + 0xE0, 0x08), (0x311D30 + 0x964 + 0xE0, 0x08)),
             1: ((0x389654, 0x54), (0x48AEA0, 0x10), (0x48BF60, 0xD0), (0x3065A0, 0xB0))}
    WALL = 1.0                      # 12/22: at most this many seconds between lines while play time stands still

    def __init__(self, ram: Ram, on: bool = True):
        self.ram, self.on = ram, on and not getattr(sys, "frozen", False)
        self.path = None
        self.key = None
        self.last = -999
        self.hot = -999
        self.hp = {}
        self.wall = 0.0

    @staticmethod
    def _pack(b: bytes | None) -> str | None:
        return base64.b64encode(zlib.compress(b, 6)).decode("ascii") if b else None

    def feed(self, snap: dict):
        game = snap.get("game") or {}
        L = VirusEstimator.LAYOUT.get(game.get("currentFile"))
        if not self.on or snap.get("state") != "in-game" or not L:
            self.key = None
            return
        frames = game.get("frames") or 0
        players = snap.get("players") or []
        key = (game.get("scenario"), game.get("currentFile"))
        if key != self.key or frames < self.last:           # a new run: a new file
            self.key = key
            folder = Path(__file__).resolve().parent / "sessions"
            folder.mkdir(exist_ok=True)
            self.path = folder / time.strftime("rec-%Y%m%d-%H%M%S.jsonl.gz")
            self.last = -999
        hp = {p.get("slot"): p.get("HP") for p in players}
        if hp != self.hp:
            self.hp, self.hot = hp, frames
        # 12/22: a wall-clock gate beside the play-time one. Play time stops when the run ends (mode byte 12), so
        # the results screen, where the score is written, got no lines at all; now it gets one a second
        now = time.time()
        if frames - self.last < 30 and frames - self.hot > 90 and now - self.wall < self.WALL:
            return
        if self.path.exists() and self.path.stat().st_size > self.LIMIT:
            return
        self.last, self.wall = frames, now
        count = self.ram.u8(L["count"]) or 0
        row = {"t": round(time.time(), 2), "frames": frames, "scenario": game.get("scenario"),
               "difficulty": game.get("difficulty"), "file": game.get("currentFile"),
               "players": [[p.get("slot"), p.get("name"), p.get("HP"), p.get("virus"), p.get("roomID"),
                            p.get("virusEstimate")] for p in players],
               "enemies": [[e.get("slot"), e.get("nameID"), e.get("HP"), e.get("roomID")]
                           for e in (snap.get("enemies") or [])],
               "rec": [self._pack(self.ram.read(L["rec"] + i * L["stride"], L["stride"])) for i in range(4)],
               "roster": self._pack(self.ram.read(L["roster"], count * 0x60)) if count else None,
               "masters": self._pack(self.ram.read(L["master"], 0x100)),
               "entities": snap.get("entities"), "doors": snap.get("doors"), "bossDoor": snap.get("bossDoor"),
               "camera": snap.get("camera"),   # 11/30, the game camera in use (game_camera)
               "killedzombies": game.get("killedzombies"), "fighttime2": game.get("fighttime2"),
               # Desperate Times' gas: without these a replay cannot tint the map
               "gasflag": game.get("gasflag"), "gasrandom": game.get("gasrandom"),
               # 12/02: the scenario flag bank (game_reader.SCN_FLAGS), so a replay can open item gates
               "flags": game.get("flags"),
               # 12/03: the game's own room states (RoomStates): loaded room's model bytes, every room's groups
               "roomStates": snap.get("roomStates"),
               # 11/25: the raw NPC pool (NpcPositions), so a wrong decode can be fixed from the bytes
               "npcPool": self._pack(NpcPositions.read_pool(self.ram, game.get("currentFile")))}
        # 11/29: the enemy group bits (ENEMY_GROUP_BIT_SET/CLEAR, 256 bits), File 2; 12/08 File 1 too (0x48bbc0).
        # EnemyGates reads them live and a replay from here
        gb = EnemyGates.GROUP_BITS.get(game.get("currentFile"))
        if gb:
            row["egroups"] = self._pack(self.ram.read(gb, 32))
        # 12/22: the scoring blocks (SCORE), only when every block reads, so a zero is never a guess
        sb = [self.ram.read(a, n) for a, n in self.SCORE.get(game.get("currentFile"), ())]
        if sb and all(sb):
            row["score"] = self._pack(b"".join(sb))
        if game.get("currentFile") == 2:
            base, n, size = VirusEstimator.POOL
            row["pool"] = self._pack(self.ram.read(base, n * size))
            # 11/25, room objects (RoomObjects): the raw door records, override mask and pointers, and the
            # door HP of every room, so a replay can rebuild doors, boxes and drawers, and a wrong decode
            # can be corrected from the bytes
            row["doorRecs"] = self._pack(self.ram.read(RoomObjects.DOORS, RoomObjects.DOOR_N * RoomObjects.DOOR_SIZE))
            row["override"] = self._pack(self.ram.read(RoomObjects.MASK, 16 + 128 * 4))
            row["doorHP"] = self._pack(self.ram.read(RoomObjects.DOOR_HP, 64 * RoomObjects.HP_ROOM))
            ps = snap.get("players") or []
            row["objects"] = RoomObjects.read(self.ram, ps[0].get("roomID") if ps else None)
            # 12/10 (next-run-prep): the figure-lighting values the 3D VIEW's figure light waits on (fidelity-gaps #3),
            # every line, so standing in a room is enough; _tools/peek_figure_light.py --rec decodes them
            lb = [self.ram.read(a, n) for a, n in self.FIGURE_LIGHT]
            if all(lb):
                row["light"] = self._pack(b"".join(lb))
        if not any(row["rec"]):
            return                                          # no emulator to read: nothing worth a line
        with gzip.open(self.path, "ab") as f:
            f.write((json.dumps(row, separators=(",", ":")) + "\n").encode("utf-8"))


# --------------------------------------------------------------------------
# the poller
# --------------------------------------------------------------------------

_ENEMY_NAMES = None


def enemy_names() -> dict[int, str]:
    """Enemy type id -> name, from extracted_data/combat/enemy-type-names.json.

    Only names the file gives; an unnamed type stays unnamed. The packaged app
    carries the file inside it. Missing file: no names, which the guide does not
    need -- it joins on nameID itself.
    """
    global _ENEMY_NAMES
    if _ENEMY_NAMES is None:
        _ENEMY_NAMES = {}
        f = find_file("enemy-type-names.json") or \
            (Path(__file__).resolve().parent.parent.parent / "extracted_data" / "combat" / "enemy-type-names.json")
        try:
            doc = json.loads(f.read_text(encoding="utf-8"))
            for k, v in (doc.get("types") or {}).items():
                if v.get("name"):
                    _ENEMY_NAMES[int(k)] = v["name"]
        except Exception:                           # noqa: BLE001
            pass
        for k, v in EnemyPositions.BOSSES.items():
            _ENEMY_NAMES.setdefault(k, v)
    return _ENEMY_NAMES


def fill_players(snap: dict, ours: dict):
    """Facing and motion onto the DLL's player rows from our own read (2026-11-22).

    The tracker DLL's players carry no facing or motion blocks (the 11/22 shadow log shows no player motion
    difference while the game's frames move, so the DLL has no such field), and in dll+shadow mode the DLL's
    snapshot is the one published: the guide's 3D map drew every survivor on a guessed idle / walk / run."""
    mine = {p.get("slot"): p for p in ours.get("players") or [] if p}
    for p in snap.get("players") or []:
        o = mine.get(p.get("slot")) if p else None
        if o:
            for k in ("facing", "motion", "motionLoop", "motionBlend", "motionLen", "wflag", "wact", "costume", "aimPitch"):   # 12/01: + motionBlend; 12/10 + costume; 12/12 + aimPitch
                if p.get(k) is None and o.get(k) is not None:
                    p[k] = o[k]
    # 12/06: the scenario flag bank too. Only our reader has it (game_reader SCN_FLAGS), so in
    # dll+shadow mode the 12/05 night published no game.flags at all and the guide's item gates
    # (v15.44) and flag-driven room states (v15.46) never opened live.
    g, og = snap.get("game"), ours.get("game") or {}
    if isinstance(g, dict) and g.get("flags") is None and og.get("flags") is not None:
        g["flags"] = og["flags"]


def fix_f1_pattern(snap: dict, ram):
    """OUTBREAK_F1_PATTERN: File 1's item pattern onto the DLL's snapshot, from the game's own byte (12/25).

    The DLL reads the same wrong address our reader copied from it, and at home the DLL's snapshot is the one
    published. Our own reader already sends the right byte when the switch is on (game_reader.F1_PATTERN)."""
    g = snap.get("game")
    if game_reader.F1_PATTERN and isinstance(g, dict) and g.get("currentFile") == 1 and g.get("itemrandom") is not None:
        v = ram.u8(game_reader.F1_PATTERN_ADDR)
        if v is not None:
            g["itemrandom"] = v


class ShadowLog:
    """Runs our reader beside the DLL and writes down where they disagree.

    This is the evidence that lets the DLL go: once a run of each file passes
    with nothing here but the known differences, our reader is trusted alone.
    In-game polls only. One line a second at most, and only when something
    differs, to sessions/shadow-<start>.jsonl.gz. Totals per field go to /status.
    """

    EVERY = 1.0

    def __init__(self):
        self.compared = 0
        self.mismatched = 0
        self.fields: dict[str, int] = {}
        self.path = None
        self.key = None
        self._last = 0.0

    @staticmethod
    def _field(path: str) -> str:
        return re.sub(r"\[\d+\]", "[]", path)

    def feed(self, dll: dict, ours: dict):
        if dll.get("state") != "in-game" and ours.get("state") != "in-game":
            return
        self.compared += 1
        d = game_reader.diff(dll, ours)
        if not d:
            return
        self.mismatched += 1
        for path, _, _ in d:
            f = self._field(path)
            self.fields[f] = self.fields.get(f, 0) + 1
        now = time.time()
        if now - self._last < self.EVERY:
            return
        self._last = now
        game = dll.get("game") or {}
        key = (game.get("scenario"), game.get("currentFile"))
        if key != self.key or self.path is None:
            self.key = key
            folder = (data_dir() if getattr(sys, "frozen", False)
                      else Path(__file__).resolve().parent) / "sessions"
            folder.mkdir(parents=True, exist_ok=True)
            self.path = folder / time.strftime("shadow-%Y%m%d-%H%M%S.jsonl.gz")
        row = {"t": round(now, 2), "frames": game.get("frames"), "scenario": game.get("scenario"),
               "file": game.get("currentFile"), "diff": d[:200], "n": len(d)}
        with gzip.open(self.path, "ab") as f:
            f.write((json.dumps(row, separators=(",", ":"), default=str) + "\n").encode("utf-8"))

    def summary(self) -> dict:
        top = sorted(self.fields.items(), key=lambda kv: -kv[1])[:25]
        return {"compared": self.compared, "mismatched": self.mismatched,
                "fields": dict(top), "log": self.path.name if self.path else None}


class Poller(threading.Thread):
    """Owns the reader (and the Lua state, if the DLL is used); publishes the newest snapshot."""

    daemon = True

    def __init__(self, lua_dll: Path | None, tracker_dll: Path | None, record: bool = True,
                 reader: str = "auto"):
        super().__init__(name="poller")
        self.reader = reader            # auto | native | dll | shadow
        self.using = None               # which reader is actually publishing
        self.shadow = None              # ShadowLog when both run
        self._lock = threading.Lock()
        self._snap = {"state": "starting"}
        self._stop = threading.Event()
        self.lua_dll, self.tracker_dll = lua_dll, tracker_dll
        self.polls = 0
        self.note = ""
        self.virus = VirusEstimator()
        self.enemy_pos = EnemyPositions(self.virus.ram)
        self.items = item_ledger.ItemLedger()      # who took what, and where it was put down
        self.recorder = Recorder(self.virus.ram, on=record)
        self.fast = FastPositions(self)

    @property
    def snapshot(self) -> dict:
        with self._lock:
            return self._snap

    def _publish(self, d: dict):
        d["t"] = time.time()
        d["polls"] = self.polls
        d["fast"] = self.fast.is_alive()
        with self._lock:
            self._snap = d

    def stop(self):
        self.fast.stop()
        self._stop.set()

    def _open_reader(self):
        """The reader that publishes, and a second one when shadowing.

        Our own reader needs nothing but the emulator, so it is always available.
        The DLL is used only when asked for, or when it is present and the mode
        is auto or shadow. A DLL that fails to load drops us to our own reader,
        never to nothing.
        """
        native = game_reader.GameReader(self.virus.ram, enemy_names())
        if self.reader == "native":
            return native, None, "native"
        dll = None
        if self.lua_dll and self.tracker_dll:
            try:
                dll = Vm(self.lua_dll, self.tracker_dll)
            except Exception as e:                  # noqa: BLE001 - degrade, never die
                self.note = f"tracker DLL did not load ({type(e).__name__}: {e}); using our reader"
        elif self.reader in ("dll", "shadow"):
            self.note = "tracker DLL not found; using our reader"
        if dll is None:
            return native, None, "native"
        if self.reader == "shadow":
            return dll, native, "dll+shadow"
        return dll, None, "dll"

    def run(self):
        vm, second, self.using = self._open_reader()
        if second is not None:
            self.shadow = ShadowLog()

        self.fast.start()
        period = 1.0 / POLL_HZ
        virus = self.virus
        last_init = 0.0
        inited = False
        while not self._stop.is_set():
            t0 = time.time()
            try:
                if not inited and t0 - last_init >= REINIT_EVERY:
                    last_init = t0
                    inited = vm.init()
                snap = vm.snap()
                self.polls += 1
                snap["reader"] = self.using
                if second is not None:
                    try:
                        ours = second.snap()
                        self.shadow.feed(snap, ours)
                        fill_players(snap, ours)
                    except Exception:               # noqa: BLE001 - a comparison must never cost the snapshot
                        pass
                fix_f1_pattern(snap, virus.ram)
                # a state that says the emulator went away -> re-init next tick
                if snap.get("state") in ("no-emulator", "not-outbreak"):
                    inited = False
                # the item ledger first: the virus estimate asks it whether an item that left a
                # teammate's inventory was put down or handed over rather than used (11/29)
                try:
                    self.items.feed(snap)
                except Exception:                   # noqa: BLE001 - nor the item ledger
                    pass
                try:
                    virus.feed(snap)
                except Exception:                   # noqa: BLE001 - an estimate must never cost the snapshot
                    pass
                try:
                    self.enemy_pos.feed(snap)
                except Exception:                   # noqa: BLE001 - nor must a position
                    pass
                try:
                    self.recorder.feed(snap)
                except Exception:                   # noqa: BLE001 - nor must the recording
                    pass
                self._publish(snap)
            except Exception as e:                  # noqa: BLE001
                self._publish({"state": "reader-error", "note": f"{type(e).__name__}: {e}"})
                inited = False
            self._stop.wait(max(0.0, period - (time.time() - t0)))


# --------------------------------------------------------------------------
# the replay -- how you test this without the game
# --------------------------------------------------------------------------

# 2026-11-29: player record offset of the equipped item instance; its attack id sits 0x2C on
EQUIPPED_AT = {2: 0xC8C, 1: 0xC7C}
# attack id (item definition +0x0F) -> item id, every scenario on both discs (extracted_data/combat/
# item-defs.json; 32 is also David's folding knife 407, the same knife)
HELD_ITEM = {1: 0, 2: 1, 3: 2, 4: 3, 5: 4, 6: 5, 7: 400, 8: 7, 9: 8, 11: 10, 12: 11, 13: 12, 14: 13, 15: 14,
             20: 20, 22: 23, 23: 24, 24: 25, 26: 27, 27: 28, 28: 29, 29: 114, 30: 31, 31: 100, 32: 101,
             33: 102, 34: 103, 35: 104, 36: 105, 37: 106, 38: 107, 40: 109, 41: 110, 42: 111, 43: 112,
             44: 113, 50: 408, 51: 401, 52: 309, 53: 115, 54: 116, 55: 117, 56: 118, 59: 157, 60: 158,
             61: 159, 62: 119, 63: 32, 64: 30, 65: 15, 66: 16, 67: 17, 68: 18, 69: 108, 70: 19}


# 2026-11-30, the guide's 3D VIEW weapon effects: the upper-body motions that start one shot or swing. Each is a
# one-shot motion that restarts per shot (11/28 End of the Road stream at 15 Hz, against Nyx's HP drops in the rec:
# Handgun 371 at 38:58 -> 4520 to 4352, Grenade Launcher 466 at 50:52 and 50:59 -> 350 each). Recording-observed,
# since disc-confirmed (11/30, _docs/weapon-effects-disc.md): the fire handler 0x64E090 starts the weapon's fire motion at
# frame 0 on the tick of the shot (SMG and Assault Rifle: one of 427 / 940 / 941 at random per shot; 461 is the Hunting Rifle).
# The aim holds (373, 411, 426, 465, 936) and raises (370, 410, 425, 464, 935) are left out.
FIRE_MOTIONS = {371, 904, 412, 427, 940, 941, 461, 466, 475, 937}
SWING_MOTIONS = {275, 276, 279, 302, 303, 596, 598, 602, 603, 604}


def shot_starts(rows) -> list:
    """[(t, slot, motion)] for every start of a fire or swing motion in pos rows ({t, p: [[slot, x, z, h, face,
    motion block, ...]]}): a new id, or the same id's frame going back. Two starts within 0.1 s are one (an
    automatic fires every 4 ticks, 0.133 s, DISC: _docs/weapon-effects-disc.md)."""
    out, last = [], {}
    for r in rows:
        for q in r.get("p") or []:
            m = q[5] if len(q) > 5 else None
            if not m or m[2] is None:
                continue
            slot, up, fr = q[0], m[2], m[3] or 0.0
            prev = last.get(slot)
            last[slot] = (up, fr)
            if up not in FIRE_MOTIONS and up not in SWING_MOTIONS:
                continue
            if prev and prev[0] == up and fr >= prev[1] - 0.5:
                continue
            if out and any(o[1] == slot and r["t"] - o[0] < 0.1 for o in out[-4:]):
                continue
            out.append((r["t"], slot, up))
    return out


class RecReplay:
    """Stand-in for Poller: plays back a real recorded run, enemies and all.

    --replay walks a player between disc spawn points. This one invents nothing:
    every position comes out of the raw memory in a sessions/rec-*.jsonl.gz, the
    players from their records at +0x38 and the enemies from the roster, so what
    moves on the map is what moved in that run. Runs recorded before 2026-10-31
    have no entity pool, so their enemies are all roster fixes and step every
    few seconds. A run recorded since carries `entities` and shows the real
    thing, and one with a pos file beside it streams /pos at the rate it had live.

    Every snapshot carries replay: true, so the guide prints REPLAY.
    """

    def __init__(self, path: Path, speed: float = 1.0, start: float = 0.0, loop: bool = True):
        self.path, self.speed, self.skip = path, max(0.1, speed), max(0.0, start)
        self.polls = 0
        self.t0 = time.time()
        # The clock: `base` seconds into the run at wall time `anchor`, moving at
        # `speed` unless paused. --review drives it (pause, seek, speed) and
        # stops at the end instead of looping; plain --replay-rec still loops.
        self.loop, self.paused = loop, False
        self.base, self.anchor = self.skip, self.t0
        self.lines, self.times = [], []
        gas = GasBackfill.for_rec(path)
        gates = EnemyGates()                            # in order, so a cleared group is dated as it was live
        with gzip.open(path, "rt", encoding="utf-8") as f:
            try:
                for line in f:
                    r = json.loads(line)
                    if gas and r.get("gasflag") is None:
                        r["gasflag"], r["gasrandom"] = gas.at(r["t"])
                    self.times.append(r["t"])
                    self.lines.append(json.dumps(self._snap(r, gates), separators=(",", ":")).encode("utf-8"))
            except (EOFError, OSError, json.JSONDecodeError):
                pass                                    # a run cut off mid-line is still a run
        if not self.lines:
            raise SystemExit(f"replay: nothing readable in {path}")
        self.span = max(1.0, self.times[-1] - self.times[0])
        self.note = f"{len(self.lines)} samples, {self.span / 60:.1f} min"
        if gas:
            self.note += f", gas from {gas.source}"
        pos = path.with_name(path.name.replace("rec-", "pos-", 1))
        self.fast = PosReplay(pos, self.at, path) if pos.is_file() else None
        self.hits = self._hit_times(self.fast.shots) if self.fast else {}
        if self.fast:
            self.note += f", {len(self.fast.times)} stream messages"
            if self.hits:
                self.note += f", {sum(len(v) for v in self.hits.values())} enemy hits timed to shots"
            if self.fast.backfilled:
                self.note += f", {self.fast.backfilled} with the grabber from the rec"
        # the item table is not in a rec file; a watch file running beside it has it
        try:
            self.itemsrc = item_ledger.WatchItems.for_rec(path, self.times[0], self.times[-1])
        except Exception:                           # noqa: BLE001 - a replay without items is still a replay
            self.itemsrc = None
        if self.itemsrc:
            self.note += f", items from {self.itemsrc.path.name}"

    @staticmethod
    def _blob(b: str | None) -> bytes | None:
        return zlib.decompress(base64.b64decode(b)) if b else None

    def _hit_times(self, shots: list) -> dict:
        """{line index: {enemy slot: (hp before, [(t, hp after, shooter slot)])}}.

        2026-11-30, for the 3D VIEW's hit effects. A rec line comes about once a second and the replay serves the
        next line early, so an enemy's HP used to drop up to a second before the shot that took it. Here each drop
        between two lines is split over the fire and swing starts (shot_starts) of the players in the enemy's room
        in that span, an equal share per shot, so the bar falls, and the guide draws the hit, on the shot. A drop
        with no shot in the span (a fall, an explosion, the network) keeps the line's time. INFERRED split: the
        rec only has the total; per-shot damage is not recorded."""
        if not shots:
            return {}
        st = [s[0] for s in shots]
        out, prev = {}, None
        for i, raw in enumerate(self.lines):
            d = json.loads(raw)
            hp = {e["slot"]: (e.get("liveHP", e.get("HP")), e.get("roomID")) for e in d.get("enemies") or []}
            rooms = {p["slot"]: p.get("roomID") for p in d.get("players") or []}
            if prev is not None:
                a, b = self.times[i - 1], self.times[i]
                lo, hi = bisect.bisect_right(st, a), bisect.bisect_right(st, b)
                for slot, (h, room) in hp.items():
                    h0 = prev.get(slot, (None, None))[0]
                    if h is None or h0 is None or not h < h0 or h0 <= 0 or h0 >= 0x8000:
                        continue
                    mine = [s for s in shots[lo:hi] if rooms.get(s[1]) == room or room is None]
                    if not mine:
                        continue
                    n = len(mine)
                    steps = [(t, round(h0 - (h0 - h) * (k + 1) / n), who) for k, (t, who, _) in enumerate(mine)]
                    steps[-1] = (steps[-1][0], h, steps[-1][2])
                    out.setdefault(i, {})[slot] = (h0, steps)
            prev = hp
        return out

    @staticmethod
    def _max_hp(roster: bytes | None, slot: int, hp: int) -> int:
        """Rec lines keep current HP only; the max is in the raw roster beside them."""
        at = (slot - 1) * 0x60 + 0x1e
        return struct.unpack_from("<H", roster, at)[0] if roster and at + 2 <= len(roster) else hp

    @classmethod
    def _snap(cls, r: dict, gates: "EnemyGates | None" = None) -> dict:
        file = r.get("file")
        L = VirusEstimator.LAYOUT.get(file) or {}
        roster = cls._blob(r.get("roster"))
        players = []
        for slot, name, hp, virus, room, est in r.get("players") or []:
            p = dict(slot=slot, name=name, HP=hp, virus=virus, roomID=room, virusEstimate=est,
                     enabled=True, inGame=True)
            rec = cls._blob((r.get("rec") or [None] * 4)[slot - 1])
            if rec and rec[2] == 0 and rec[3] == slot - 1:
                p["positionX"], p["positionHeight"], p["positionY"] = struct.unpack_from("<fff", rec, 0x38)
                p["maxHP"] = struct.unpack_from("<h", rec, L["hp"] + 2)[0]
                # 2026-11-21, for the guide's 3D map: facing (+0x92, as an enemy entity's) and the
                # record's motion blocks, the same reads build_replays.py makes
                if len(rec) > 0x224:
                    p["facing"] = struct.unpack_from("<H", rec, 0x92)[0]
                    p["motion"] = EnemyPositions.motion(rec)
                    p["motionLoop"] = EnemyPositions.loops(rec)
                    p["motionBlend"] = EnemyPositions.blend(rec)     # 12/01 (motion-fidelity)
                    p["motionLen"] = EnemyPositions.lengths(rec)     # 12/02
                # 2026-11-29, the held weapon for the guide's 3D view: the equipped instance (+0xC8C File 2,
                # +0xC7C File 1) and, 0x2C on, the equipped item's attack id (item definition +0x0F); a rec
                # has no item-instance table, so the attack id names the item (HELD_ITEM). Matched the
                # watch file's decoded inventory 13 of 13 on the 11/28 End of the Road run.
                # 12/10 (guide v15.62): the outfit, P<cc>_<vv>.NBD's _vv (game_reader "costume", DISC)
                co_at = {2: 0xBD0, 1: 0xBBC}.get(file)
                if co_at and len(rec) > co_at and rec[co_at] < 5:
                    p["costume"] = rec[co_at]
                eq_at = EQUIPPED_AT.get(file)
                if eq_at and len(rec) > eq_at + 0x2E:
                    p["equipped"] = rec[eq_at]
                    atk = struct.unpack_from("<H", rec, eq_at + 0x2C)[0]
                    p["held"] = HELD_ITEM.get(atk) if rec[eq_at] else None
                # 2026-12-01, the guide's gun parts: +0xBBC (File 1 +0xBA4) bit 0x100000, motion 403's event condition
                # (game_reader.py "wflag"); the rec line's record, so as fresh as the line (about 1 Hz, faster in fights)
                f2 = VirusEstimator.LAYOUT.get(file, {}).get("flags2")
                if f2 and len(rec) > f2 + 4:
                    p["wflag"] = bool(struct.unpack_from("<I", rec, f2)[0] & 0x100000)
                # 2026-12-01, the Rocket Launcher's aimed pose: the action byte (+0x54B, File 1 +0x54F). 0x80 in the weapon
                # state; with a class-12 weapon the attach uses a fixed pose (DISC, _docs/held-weapons.md). 11/28 rec:
                # 0x80 through Alyssa's whole aim and fire, 2664.7 to 2669.8 s.
                # 12/12 (3d-fidelity-gaps): aim pitch, File 2 only (game_reader.py "aimPitch"; DISC 0x5A7530)
                if file == 2 and len(rec) > 0xBE2:
                    p["aimPitch"] = struct.unpack_from("<h", rec, 0xBE0)[0]
                act = VirusEstimator.LAYOUT.get(file, {}).get("act")
                if act and len(rec) > act:
                    p["wact"] = rec[act]
            players.append(p)
        snap = {"state": "in-game", "replay": True,
                "game": {"currentFile": file, "scenario": r.get("scenario"),
                         "difficulty": r.get("difficulty"), "frames": r.get("frames"),
                         "killedzombies": r.get("killedzombies"), "fighttime2": r.get("fighttime2"),
                         "gasflag": r.get("gasflag"), "gasrandom": r.get("gasrandom"),
                         "flags": r.get("flags")},   # 12/02; older recordings have none
                "players": players, "items": [], "roomItems": [], "doors": r.get("doors"), "bossDoor": r.get("bossDoor"),
                "camera": r.get("camera"),
                "roomStates": r.get("roomStates"),     # 12/03 (RoomStates); older recordings have none
                "enemies": [dict(slot=s, nameID=n, name=enemy_names().get(n, ""), HP=hp, maxHP=cls._max_hp(roster, s, hp), roomID=room)
                            for s, n, hp, room in r.get("enemies") or []]}
        EnemyPositions.apply(snap, roster, None, file)
        ents = r.get("entities")
        if ents is not None:                            # written decoded, so join by hand
            live = {}
            for q in ents:
                live.setdefault(q[1], q)
            for e in snap["enemies"]:
                i = (e.get("slot") or 0) - 1
                q = live.get(i)
                if q and roster and 0 <= i < len(roster) // 0x60 \
                        and EnemyPositions.parked(roster[i * 0x60:(i + 1) * 0x60], q):
                    q = None                            # 12/08: a parked copy; the row stands
                if q:
                    e.update(x=q[2], y=q[3], z=q[4], facing=q[5], posRoom=q[6], src="e")
                    EnemyPositions.live_hp(e, q)
                    if len(q) > 13 and q[10] is not None:
                        e["motion"] = q[10:14]          # rows from 2026-11-19 on
                        if len(q) > 15:
                            e["motionLoop"] = q[14:16]  # rows from 2026-11-22 on
                        if len(q) > 16 and q[16]:
                            e["motionX"] = q[16]        # rows from 2026-11-29 on (blocks 2-7)
                        if len(q) > 17 and q[17]:
                            e["hitKind"] = q[17]       # rows from 2026-11-30 on: [kind, level, part]
                        if len(q) > 18 and q[18] is not None:
                            e["open"] = q[18]          # rows from 2026-11-30 on: Nyx's core opening
                        if len(q) > 19 and q[19]:
                            e["hitAt"] = q[19]         # rows from 2026-11-30 (game-effects) on: hit point + direction
                        if len(q) > 20 and q[20]:
                            e["motionBlend"] = q[20]   # rows from 2026-12-01 (motion-fidelity) on: blend state
        if gates is not None:
            # after the join: a built enemy is never group-hidden. 12/08: the recorded group set where the line has one
            gates.mark(snap, roster, cls._blob(r.get("egroups")))
        return snap

    def start(self):
        self.t0 = self.anchor = time.time()

    def stop(self):
        pass

    def pos(self) -> float:
        """Seconds into the run."""
        p = self.base + (0.0 if self.paused else (time.time() - self.anchor) * self.speed)
        if self.loop:
            return p % self.span
        if p >= self.span:                  # the end: hold the last frame, paused
            self.base, self.anchor, self.paused = self.span, time.time(), True
            return self.span
        return max(0.0, p)

    def set_clock(self, pos=None, speed=None, paused=None):
        """Seek, change speed, pause or play. Pressing play at the end restarts."""
        cur = self.pos()
        if pos is not None:
            cur = min(max(0.0, float(pos)), self.span)
        if speed is not None:
            self.speed = min(32.0, max(0.1, float(speed)))
        if paused is not None:
            self.paused = bool(paused)
            if not self.paused and cur >= self.span:
                cur = 0.0
        self.base, self.anchor = cur, time.time()

    def at(self) -> float:
        """Where playback is, in the recording's own time."""
        return self.times[0] + self.pos()

    @property
    def snapshot(self) -> dict:
        self.polls += 1
        i = min(bisect.bisect_left(self.times, self.at()), len(self.lines) - 1)
        d = json.loads(self.lines[i])
        fix = self.hits.get(i)
        if fix:                                         # 11/30: HP falls on the shot, not on the next line
            at = self.at()
            for e in d.get("enemies") or []:
                f = fix.get(e.get("slot"))
                if not f:
                    continue
                hp, who = f[0], None
                for t, h, s in f[1]:
                    if at >= t:
                        hp, who = h, s
                for k in ("liveHP", "HP"):
                    if e.get(k) == f[1][-1][1]:     # only a field that carries this drop (roster HP can lag)
                        e[k] = hp
                if who is not None:
                    e["hitBy"] = who
        if self.itemsrc:
            it = self.itemsrc.at(self.at())
            if it:
                d.update(it)
            inv = self.itemsrc.players_at(self.at())
            for p in d.get("players") or []:
                p.update(inv.get(str(p.get("slot"))) or {})
        d["t"] = time.time()
        d["polls"] = self.polls
        if self.fast:
            d["fast"] = True
        return d


class GasBackfill:
    """The Desperate Times gas for a recording made before rec lines carried it.

    Rec lines gained `gasflag` and `gasrandom` on 2026-11-07. Older Desperate
    Times recordings have neither, so a replay of one could never tint the map.
    The watcher (watch_run.py) logged both from /live.json, and on run nights it
    ran beside the recorder, so its snap file holds the real values for the same
    wall-clock seconds. This reads that timeline and answers by time. Nothing is
    guessed: a second the watcher did not see in Desperate Times gets None.
    """

    def __init__(self, times: list, vals: list, source: str):
        self.times, self.vals, self.source = times, vals, source

    def at(self, t: float):
        i = bisect.bisect_right(self.times, t) - 1
        if i < 0 or t - self.times[i] > 5.0:        # a gap in the watcher's view
            return None, None
        return self.vals[i]

    @classmethod
    def for_rec(cls, rec: Path) -> "GasBackfill | None":
        try:
            with gzip.open(rec, "rt", encoding="utf-8") as f:
                first = json.loads(f.readline())
        except (OSError, EOFError, json.JSONDecodeError):
            return None
        if "gasflag" in first or "desperate" not in str(first.get("scenario") or ""):
            return None
        t0 = first.get("t") or 0
        for snap in sorted(rec.parent.glob("watch-*.snap.jsonl.gz"), reverse=True):
            if snap.name[6:21] > rec.name[4:19]:    # started after this run did
                continue
            got = cls._read(snap, t0)
            if got:
                return got
        return None

    @classmethod
    def _read(cls, snap: Path, t0: float) -> "GasBackfill | None":
        game, times, vals = {}, [], []
        try:
            with gzip.open(snap, "rt", encoding="utf-8") as f:
                for line in f:
                    j = json.loads(line)
                    if isinstance(j.get("game"), dict):
                        game.update(j["game"])      # the watcher writes game as deltas
                    t = j.get("t")
                    if t is None or t < t0 - 60:
                        continue
                    if "desperate" in str(game.get("scenario") or "") and j.get("state") == "in-game":
                        times.append(t)
                        vals.append((game.get("gasflag"), game.get("gasrandom")))
        except (OSError, EOFError, json.JSONDecodeError):
            pass                                    # a watcher killed mid-line
        if not times or times[0] > t0 + 600:
            return None
        return cls(times, vals, snap.name)


class PosReplay:
    """FastPositions' place in a --replay-rec: the recorded stream, on RecReplay's clock."""

    def __init__(self, path: Path, clock, rec: Path | None = None):
        self.clock = clock
        self.times, self.bodies, self.rows_p = [], [], []
        self.viewers = self.sent = 0
        holds = self._holds(rec) if rec else []
        npch = self._npc_held(rec) if rec else []      # 12/02 (npcs): streams logged before NPC rows carried it
        npch_t = [h[0] for h in npch]
        hold_t = [h[0] for h in holds]
        with gzip.open(path, "rt", encoding="utf-8") as f:
            try:
                for line in f:
                    r = json.loads(line)
                    self.times.append(r["t"])
                    self.rows_p.append({"t": r["t"], "p": r.get("p")})
                    # everything the live stream sent (11/25: "o" room objects, "h" holds), not just e and p
                    m = {k: v for k, v in r.items() if k not in ("t", "frames", "rooms", "fxRaw")}   # 12/10: fxRaw is log-only
                    if npch and m.get("n"):
                        self._npc_held_at(m["n"], r["t"], npch, npch_t)
                    if "h" not in m and holds:
                        m.update(self._hold_at(r, holds, hold_t))
                    self.bodies.append(json.dumps(m, separators=(",", ":")).encode("utf-8"))
            except (EOFError, OSError, json.JSONDecodeError):
                pass                                    # a run cut off mid-line is still a run
        # Two writers can interleave a few rows; bisect needs them in time order.
        order = sorted(range(len(self.times)), key=self.times.__getitem__)
        self.rows_p.sort(key=lambda r: r["t"])
        self.shots = shot_starts(self.rows_p)       # 11/30: for RecReplay's hit timing
        self.rows_p = None
        self.backfilled = sum(1 for b in self.bodies if b'"h":' in b) if holds else 0

    @staticmethod
    def _npc_held(rec: Path) -> list:
        """[(t, {slot: held item})] from a rec file's raw NPC pool (npcPool, 11/25 on), for pos rows logged before the
        NPC rows carried the held item (12/02)."""
        out = []
        try:
            with gzip.open(rec, "rt", encoding="utf-8") as f:
                for line in f:
                    r = json.loads(line)
                    if not r.get("npcPool"):
                        continue
                    pool, file = RecReplay._blob(r["npcPool"]), r.get("file")
                    P = NpcPositions.POOL.get(file)
                    if not pool or not P:
                        continue
                    out.append((r["t"], {n: NpcPositions.held(pool, n * P[1], file) for n in range(NpcPositions.SLOTS)
                                         if (n + 1) * P[1] <= len(pool) and pool[n * P[1]] and pool[n * P[1] + 2] == 1}))
        except (EOFError, OSError, json.JSONDecodeError, zlib.error):
            pass
        out.sort(key=lambda h: h[0])
        return out

    @staticmethod
    def _npc_held_at(rows: list, t: float, npch: list, npch_t: list, near: float = 3.0):
        """Give each NPC row without a held item (index 11) the one of the closest rec line within `near` seconds."""
        at = bisect.bisect_left(npch_t, t)
        cand = [j for j in (at - 1, at) if 0 <= j < len(npch) and abs(npch[j][0] - t) <= near]
        if not cand:
            return
        got = npch[min(cand, key=lambda j: abs(npch[j][0] - t))][1]
        for q in rows:
            if len(q) == 11 and q[0] in got:
                q.append(got[q[0]])

    @staticmethod
    def _holds(rec: Path) -> list:
        """[(t, {slot: roster index})] from a rec file's raw player records, for streams logged
        before the bridge sent "h". Rec lines come every poll for 3 s after a health change, so a
        grab (which always hurts) is well covered."""
        out = []
        try:
            with gzip.open(rec, "rt", encoding="utf-8") as f:
                for line in f:
                    r = json.loads(line)
                    ents = r.get("entities")
                    if not ents or not r.get("rec"):
                        continue
                    got = {}
                    for i, b in enumerate(r["rec"]):
                        raw = RecReplay._blob(b)
                        h = EnemyPositions.holder(raw, ents, r.get("file"))
                        if h is not None:
                            got[i + 1] = h
                    if got:
                        out.append((r["t"], got))
        except (EOFError, OSError, json.JSONDecodeError, zlib.error):
            pass                                        # a run cut off mid-line keeps what it has
        out.sort(key=lambda h: h[0])
        return out

    @staticmethod
    def _hold_at(r: dict, holds: list, hold_t: list, near: float = 1.5) -> dict:
        """{"h": [[slot, roster index]]} for the held survivors of pos row r, from the closest rec line."""
        got = []
        for q in r.get("p") or []:
            m = q[5] if len(q) > 5 else None
            if not m or m[0] is None or not 0 < m[0] < 100:
                continue
            at = bisect.bisect_left(hold_t, r["t"])
            best = None
            for j in (at - 1, at):
                if 0 <= j < len(holds) and q[0] in holds[j][1] and abs(holds[j][0] - r["t"]) <= near:
                    if best is None or abs(holds[j][0] - r["t"]) < abs(holds[best][0] - r["t"]):
                        best = j
            if best is not None:
                got.append([q[0], holds[best][1][q[0]]])
        return {"h": got} if got else {}
        self.times = [self.times[i] for i in order]
        self.bodies = [self.bodies[i] for i in order]

    def join_stream(self, n: int):
        self.viewers += n

    def wait(self, seen: int, timeout: float) -> tuple[int, bytes | None]:
        """As FastPositions.wait; `seen` is a position in the file, and goes back on a loop."""
        end = time.time() + timeout
        owner = getattr(self.clock, "__self__", None)
        while True:
            at = bisect.bisect_right(self.times, self.clock())
            if at and at != seen:
                self.sent += 1
                return at, self.bodies[at - 1]
            # Paused under --review: keep the last frame fresh, or the guide
            # decides the stream died and drops back to the 1 Hz positions.
            if at and owner is not None and owner.paused and time.time() >= end - timeout + 0.4:
                return at, self.bodies[at - 1]
            if time.time() >= end:
                return seen, None
            time.sleep(0.01)


class Replay:
    """Stand-in for Poller: replays a saved capture with the player walking.

    Test scaffolding, not a second game reader.  It loads no DLL and never
    touches the emulator, so the entire live path -- position, room, zone, sheet
    and floor changes, FOLLOW, the stream view, the no-spawn-point message --
    can be exercised and shown with nothing running but this script.

    It invents no coordinates.  The route is walked between REAL disc item
    spawn points: world coordinates out of extracted_data/spawn-positions.json,
    joined to their room through the same Item Maps fit that the guide's own
    LIVE_MAP is built from.  So the input is the same kind of number the game
    emits, taken from the same disc, and a dot that lands wrong lands visibly
    wrong.  Levels are matched by NAME -- the three room/level code spaces in
    this project do not line up, and a name does.

    Every snapshot carries replay: true.  The guide prints REPLAY when it sees
    that, so a rehearsal can never be mistaken for a live read.

    No thread and no lock: there is nothing to poll, so the snapshot is simply
    computed from the clock when a request asks for it.
    """

    DWELL = 6.0                 # seconds spent walking one room before moving on
    WAYPOINTS = 8               # most spawn points to thread through in a room

    def __init__(self, capture: Path, players: int = 0):
        self.capture = capture
        self.players = players
        self.polls = 0
        self.note = ""
        self.t0 = time.time()
        self.base = json.loads(capture.read_text(encoding="utf-8"))
        self.route = self._route()

    # -- the plumbing Handler and main() expect of a poller ------------------

    def start(self):
        pass

    def stop(self):
        pass

    @property
    def snapshot(self) -> dict:
        self.polls += 1
        d = copy.deepcopy(self.base)
        d["replay"] = True
        d["t"] = time.time()
        d["polls"] = self.polls
        crew = d.get("players") or []
        if self.players > 1 and crew:
            one = crew[0]
            crew = []
            for i in range(self.players):
                q = copy.deepcopy(one)
                q["slot"] = i + 1
                if i:
                    q["name"] = f"PLAYER {i + 1}"
                crew.append(q)
            d["players"] = crew
        self._place(crew)
        return d

    # -- building the route --------------------------------------------------

    @staticmethod
    def _norm(s: str) -> str:
        return "".join(c for c in s.lower() if c.isalnum())

    def _repo(self) -> Path | None:
        """Where the disc-derived data lives.  Only the repo has it; the packaged
        exe does not, and a replay from there simply does not move."""
        for b in _bases():
            if (b / "Item Maps" / "data").is_dir() and (b / "extracted_data").is_dir():
                return b
        return None

    def _route(self) -> list:
        """[(room_no, [(worldX, worldZ), ...]), ...] -- the tour, in room order."""
        want = self._norm((self.base.get("game") or {}).get("scenario") or "")
        root = self._repo()
        if not want:
            self.note = "the capture names no scenario -- replaying it unmoved"
            return []
        if not root:
            self.note = "no disc data next to me -- replaying the capture unmoved"
            return []
        for p in sorted((root / "Item Maps" / "data").glob("r0*-spawn-map.json")):
            doc = json.loads(p.read_text(encoding="utf-8"))
            if self._norm(doc.get("level") or "") == want:
                return self._tour(root, doc)
        self.note = f"no item map for {want!r} -- replaying the capture unmoved"
        return []

    def _tour(self, root: Path, doc: dict) -> list:
        pos = json.loads((root / "extracted_data" / "spawn-positions.json")
                         .read_text(encoding="utf-8"))
        world = {P["pt"]: (P["x"], P["z"])
                 for P in (pos.get(doc.get("scenario")) or {}).get("points", [])
                 if P and P.get("pt") is not None}
        rooms: dict[int, list] = {}
        for f in doc.get("floors", {}).values():
            for q in f.get("points", []):
                w = world.get(q.get("pt"))
                if w:
                    rooms.setdefault(q["room_no"], []).append(w)
        route = [(n, rooms[n][:self.WAYPOINTS]) for n in sorted(rooms)]
        # A room the guide cannot place anyone in, if the level has one, so the
        # replay walks the honest "no spawn point in this room" path as well.
        blank = self._roomless(root, doc.get("scenario"), set(rooms))
        if blank and route:
            route.insert(len(route) // 2, (blank[0], []))
        self.note = (f"{doc.get('level')}: {len(route)} rooms, "
                     f"{sum(len(w) for _, w in route)} real spawn points"
                     + (f", 1 with none ({len(blank)} in the level)" if blank else ""))
        return route

    @staticmethod
    def _roomless(root: Path, scen: str, anchored: set) -> list:
        """Real rooms of this scenario that no item ever spawns in, so the guide
        has nothing to anchor a position against and says so instead of guessing.

        Straight off the disc's own room-name table, not inferred: a room number
        here is a place you can stand, whether or not anything is lying in it.
        Standing in one is the only way to rehearse that message."""
        try:
            names = json.loads((root / "extracted_data" / "room-names.json")
                               .read_text(encoding="utf-8"))
            return [r["no"] for r in names.get(scen, {}).get("rooms", [])
                    if r.get("no") and r["no"] not in anchored]
        except Exception:                           # noqa: BLE001 - optional leg
            return []

    # -- walking it ----------------------------------------------------------

    def _place(self, crew: list):
        if not (self.route and crew):
            return
        n = len(self.route)
        t = time.time() - self.t0
        for k, p in enumerate(crew):
            room, way = self.route[(int(t / self.DWELL) + k * 3) % n]
            p["roomID"] = room
            if way:                     # a room with none keeps its last fix;
                p["positionX"], p["positionY"] = \
                    self._along(way, (t % self.DWELL) / self.DWELL)

    @staticmethod
    def _along(way: list, u: float) -> tuple[float, float]:
        """Position u (0..1) of the way round the room's own spawn points."""
        if len(way) == 1:
            return way[0]
        seg = u * len(way)
        i = int(seg) % len(way)
        f = seg - int(seg)
        (x0, z0), (x1, z1) = way[i], way[(i + 1) % len(way)]
        return x0 + (x1 - x0) * f, z0 + (z1 - z0) * f


# --------------------------------------------------------------------------
# the server
# --------------------------------------------------------------------------

# A teammate reads their gauge out; the streamer types it here. One tap per reading.
VIRUS_PAGE = """<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>Teammate virus</title>
<style>
 body{background:#0a0c0f;color:#e6edf3;font:16px/1.4 'JetBrains Mono',Consolas,monospace;margin:0;padding:18px;max-width:560px}
 h1{font:400 26px 'Bebas Neue',Impact,sans-serif;letter-spacing:.1em;color:#e8a000;margin:0 0 4px}
 p{color:#8b98a8;font-size:12px;margin:0 0 16px}
 .row{display:flex;align-items:center;gap:10px;padding:10px 0;border-bottom:1px solid #1a1f28}
 .who{flex:1} .who b{font-size:19px} .who span{display:block;color:#8b98a8;font-size:12px}
 input{width:92px;background:#131920;border:1px solid #2a3340;color:#fff;font:20px inherit;padding:8px;text-align:right}
 button{background:#e8a000;border:0;color:#0a0c0f;font:700 15px inherit;padding:11px 16px;cursor:pointer}
 .ok{color:#5fd35f} .none{color:#8b98a8;padding:20px 0}
</style>
<h1>TEAMMATE VIRUS</h1>
<p>When a teammate reads their virus out, type it and press Set. It is logged against the estimate, and the estimate carries on from the real figure.</p>
<div id=list class=none>waiting for a match...</div>
<script>
 const list=document.getElementById('list'); let sig='';
 async function tick(){
   let d; try{ d=await (await fetch('/live.json',{cache:'no-store'})).json(); }catch(e){ return; }
   const ps=(d.players||[]).filter(p=>p.virusEstimate!=null);
   const s=ps.map(p=>p.slot+p.name).join();
   if(!ps.length){ if(sig!=='-'){ sig='-'; list.className='none'; list.textContent=d.state==='in-game'?'no teammates in this match':'waiting for a match...'; } return; }
   if(s!==sig){ sig=s; list.className='';
     list.innerHTML=ps.map(p=>`<div class=row><div class=who><b>P${p.slot} ${p.name}</b><span id=e${p.slot}></span></div>
       <input id=i${p.slot} inputmode=decimal placeholder="%" onkeydown="if(event.key==='Enter')set(${p.slot})"><button onclick="set(${p.slot})">Set</button></div>`).join(''); }
   ps.forEach(p=>{ const e=document.getElementById('e'+p.slot); if(e&&!e.dataset.hold) e.textContent='estimate ~'+p.virusEstimate.toFixed(1)+'%  ·  band '+p.virusBand.join('–')+'%'; });
 }
 async function set(slot){
   const i=document.getElementById('i'+slot), v=parseFloat(i.value); if(isNaN(v)||v<0||v>100) return;
   await fetch('/virus/set?slot='+slot+'&pct='+v); i.value='';
   const e=document.getElementById('e'+slot); e.dataset.hold=1; e.className='ok'; e.textContent='set to '+v+'% — logged';
   setTimeout(()=>{ delete e.dataset.hold; e.className=''; },2500);
 }
 tick(); setInterval(tick,1000);
</script>"""


class CastSettings:
    """What each stream overlay slot shows (guide v15.93, 2026-12-20).

    The guide's STREAM panel writes here (/cast/set) and the overlay page in OBS reads it
    (/cast.json) about once a second, so switching the view in the guide changes the
    overlay without touching OBS. OBS's browser shares no storage with the player's, which
    is why the bridge holds it. Kept in the data folder so a restart keeps the choice.
    A slot is any short name; the overlay's address picks one with ?cast&slot=NAME."""
    KEYS = {"view": ("map", "3d", "card"), "zoom": None, "enemies": ("1", "0"),
            "cam": ("follow", "game"), "look": ("rooms", "plan"), "show": ("both", "items", "enemies"),
            "w": None, "h": None}

    def __init__(self, path: Path):
        self.path, self.lock, self.seen = path, threading.Lock(), {}
        try:
            self.slots = json.loads(path.read_text(encoding="utf-8")).get("slots", {})
        except Exception:                            # noqa: BLE001 -- first run, or a damaged file
            self.slots = {}

    def _clean(self, k, v):
        ok = self.KEYS.get(k, ())
        if ok is None:                               # numbers: zoom .4-6, sizes 50-3840
            try:
                f = float(v)
            except ValueError:
                return None
            lo, hi = (.4, 6) if k == "zoom" else (50, 3840)
            return round(min(hi, max(lo, f)), 2) if k == "zoom" else int(min(hi, max(lo, f)))
        return v if v in ok else None

    @staticmethod
    def name(slot: str) -> str:
        return "".join(c for c in (slot or "").lower() if c.isalnum() or c in "-_")[:24]

    def _save(self):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps({"slots": self.slots}, indent=1), encoding="utf-8")
        except OSError:
            pass                                     # held in memory for this run regardless

    def set(self, slot: str, q: dict) -> dict:
        slot = self.name(slot) or "map"
        with self.lock:
            cur = self.slots.setdefault(slot, {})
            for k, v in q.items():
                c = self._clean(k, v)
                if c is not None:
                    cur[k] = c
            self._save()
            return dict(cur)

    # guide v15.94 (12/21): the panel removes and renames slots. "map" is the default address
    # (the stream layout's, the HELP's), so it is never removed or renamed.
    def remove(self, slot: str) -> bool:
        slot = self.name(slot)
        with self.lock:
            if slot == "map" or slot not in self.slots:
                return False
            del self.slots[slot]
            self.seen = {k: t for k, t in self.seen.items() if k[0] != slot}
            self._save()
            return True

    def rename(self, slot: str, to: str) -> bool:
        slot, to = self.name(slot), self.name(to)
        with self.lock:
            if "map" in (slot, to) or not to or slot not in self.slots or to in self.slots:
                return False
            self.slots = {(to if k == slot else k): v for k, v in self.slots.items()}   # keeps the order
            self._save()
            return True

    def seen_by(self, slot: str, who: str):
        with self.lock:
            self.seen[(slot, who)] = time.time()

    def snapshot(self) -> dict:
        now = time.time()
        with self.lock:
            live = [k for k, t in self.seen.items() if now - t < 5]
            watching = {}
            for slot, _ in live:
                watching[slot] = watching.get(slot, 0) + 1
            return {"slots": {k: dict(v) for k, v in self.slots.items()}, "watching": watching,
                    "ops": ["set", "remove", "rename"]}   # what this bridge can do to a slot (v15.94's panel asks)


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "OutbreakBridge/1.0"
    poller: Poller
    guide: Path | None
    pinned = False          # --guide was given: honour it, never re-resolve
    served = 0              # guide pages handed out -- proves a browser connected
    review = None           # review.Review under --review, else None
    pack3d = None           # pack3d.Pack3D: the 3D pack built from the player's ISO (the exe, or --pack3d)
    cast = None             # CastSettings: what each stream overlay slot shows (v15.93's STREAM panel)

    def log_message(self, fmt, *a):                 # quiet; the console is for the player
        pass

    def _send(self, body: bytes, ctype: str, cache: str = "no-store", extra=None):
        enc = None
        if len(body) > 1400 and "gzip" in self.headers.get("Accept-Encoding", ""):
            body, enc = gzip.compress(body, 6), "gzip"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        if enc:
            self.send_header("Content-Encoding", enc)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _stream(self, feed: FastPositions):
        """Server-sent events from FastPositions, until the browser goes away."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        # as /live.json: pages opened from disk (the 3D collision map) read this cross-origin
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        # Nagle would hold each small message for the last one's ACK
        self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        feed.join_stream(1)
        seen = 0
        try:
            while True:
                seen, body = feed.wait(seen, 1.0)
                # the comment is what finds out a closed tab while the game is idle
                self.wfile.write(b"data: " + body + b"\n\n" if body else b": \n\n")
        except OSError:
            pass                                     # the tab closed; Windows raises several kinds
        finally:
            feed.join_stream(-1)

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        try:
            if Handler.review is not None and (path == "/review" or path.startswith("/review/")):
                return Handler.review.handle(self, path)
            if path in ("/", "/guide", "/index.html"):
                return self._guide()
            if path == "/live.json":
                return self._send(
                    json.dumps(self.poller.snapshot).encode("utf-8"),
                    "application/json; charset=utf-8",
                    # the stream overlay is opened from disk (file://) and
                    # reads this cross-origin; without the header it gets nothing
                    extra={"Access-Control-Allow-Origin": "*"})
            if path in ("/cast.json", "/cast/set", "/cast/remove", "/cast/rename"):
                return self._cast(path)
            if path == "/overlay":
                return self._team_overlay()
            if path == "/stream" or path.startswith("/stream/"):
                return self._overlay(path[len("/stream"):].lstrip("/"))
            if path.startswith("/wiremap/"):
                return self._wiremap(path[len("/wiremap/"):])
            if path == "/pos" and getattr(self.poller, "fast", None):
                return self._stream(self.poller.fast)
            if path == "/virus/set":
                q = dict(kv.split("=", 1) for kv in self.path.split("?", 1)[1].split("&") if "=" in kv) \
                    if "?" in self.path else {}
                try:
                    slot, pct = int(q["slot"]), float(q["pct"])
                    assert 1 <= slot <= 4 and 0 <= pct <= 100
                except Exception:                    # noqa: BLE001
                    return self.send_error(400, "need slot=1..4 and pct=0..100")
                est = getattr(self.poller, "virus", None)
                if est is not None:
                    est.said(slot, pct)
                return self._send(b'{"ok":true}', "application/json; charset=utf-8")
            if path == "/virus":
                return self._send(VIRUS_PAGE.encode("utf-8"), "text/html; charset=utf-8")
            if path == "/status":
                s = self.poller.snapshot
                fast = getattr(self.poller, "fast", None)
                return self._send(json.dumps({
                    "app": APP,
                    "state": s.get("state"),
                    "polls": self.poller.polls,
                    "guideServed": Handler.served,
                    "note": s.get("note") or self.poller.note,
                    "enemyFix": s.get("enemyFix"),
                    "enemyHp": s.get("enemyHp"),
                    "fastFeed": fast and {"viewers": fast.viewers, "sent": fast.sent},
                    "reader": getattr(self.poller, "using", None),
                    "shadow": self.poller.shadow.summary() if getattr(self.poller, "shadow", None) else None,
                    "guide": self.guide.name if self.guide else None,
                }, indent=1).encode("utf-8"), "application/json; charset=utf-8")
        except (BrokenPipeError, ConnectionResetError):
            return                                   # browser navigated away mid-send
        self.send_error(404, "no such thing here")

    def _cast(self, path: str):
        """/cast.json: every slot's settings and how many overlays watch each.
        ?slot=NAME&who=ID marks an overlay page as watching (it asks about once a second).
        /cast/set?slot=NAME&view=3d&...: the guide's STREAM panel changes a slot.
        /cast/remove?slot=NAME and /cast/rename?slot=NAME&to=NEW (12/21): it removes or renames one;
        "ok" in the answer says whether it took (never "map", never onto a name in use)."""
        from urllib.parse import parse_qs
        q = {k: v[-1] for k, v in parse_qs(self.path.split("?", 1)[1]).items()} if "?" in self.path else {}
        if Handler.cast is None:
            Handler.cast = CastSettings(data_dir() / "cast.json")
        C = Handler.cast
        done = None
        if path == "/cast/set":
            C.set(q.pop("slot", "map"), q)
        elif path == "/cast/remove":
            done = C.remove(q.get("slot", ""))
        elif path == "/cast/rename":
            done = C.rename(q.get("slot", ""), q.get("to", ""))
        elif q.get("slot") and q.get("who"):
            C.seen_by(q["slot"], q["who"][:32])
        out = C.snapshot()
        if done is not None:
            out["ok"] = done
        self._send(json.dumps(out).encode("utf-8"), "application/json; charset=utf-8")

    def _team_overlay(self):
        """The team overlay, newest copy, at /overlay (12/13). Re-resolved per load, like the guide,
        so a downloaded update is live at the next OBS refresh. The address's ?options pass through."""
        f = find_team_overlay()
        if not f:
            return self.send_error(404, "no team overlay with this bridge")
        self._send(f.read_bytes(), "text/html; charset=utf-8", cache="no-cache")

    def _overlay(self, rel: str):
        """The Stream Overlay folder, read-only, at /stream/<file>.

        OBS 33 (CEF 150, 2026-11-20) blocks a page opened from disk from
        fetching 127.0.0.1: its origin is "http://absolute", a non-secure
        public context, and loopback is more private, so Private Network
        Access refuses it outright and no header can fix that. Served from
        here, the overlay is on loopback itself and /live.json is allowed.
        """
        import mimetypes
        from urllib.parse import unquote
        frozen = getattr(sys, "frozen", False)
        base = (Path(sys.executable).resolve().parent if frozen
                else Path(__file__).resolve().parent.parent.parent) / "Stream Overlay"
        base = base.resolve()
        if not rel:
            if not base.is_dir():
                return self.send_error(404, "no Stream Overlay folder next to the bridge")
            names = sorted(p.name for p in base.glob("*.html"))
            links = "".join(f"<li><a href='/stream/{n}'>{n}</a></li>" for n in names)
            return self._send(f"<ul>{links}</ul>".encode("utf-8"), "text/html; charset=utf-8")
        f = (base / unquote(rel)).resolve()
        if base not in f.parents or not f.is_file():
            return self.send_error(404, "no such file in Stream Overlay")
        ctype = mimetypes.guess_type(f.name)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "image/svg+xml"):
            ctype += "; charset=utf-8"
        self._send(f.read_bytes(), ctype, cache="no-cache")

    def _wiremap(self, rel: str):
        """The 3D map's pack, read-only, at /wiremap/<file>, for the guide's 3D map view (2026-11-21).
        The guide offers its 3D switch only when /wiremap/index.js answers.

        `py bridge.py`: the research pack, _reference/collision/pack (build_wire_map.py).
        The packaged exe (and `py bridge.py --pack3d`): the pack pack3d.py builds from the player's
        own ISO into %LOCALAPPDATA% (12/09, distribution plan task 5), plus
            /wiremap/status.json   the build's progress (the guide's 3D tab and the pick page poll it)
            /wiremap/pick          a page to point the bridge at an .iso; ?path=... uses one (this PC only)"""
        from urllib.parse import unquote, parse_qs
        P = Handler.pack3d
        if P is not None:
            if rel == "status.json":
                return self._send(json.dumps(P.status()).encode("utf-8"), "application/json; charset=utf-8")
            if rel == "pick":
                q = parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
                if q.get("path"):
                    if self.client_address[0] not in ("127.0.0.1", "::1"):
                        return self.send_error(403, "pick the disc on the PC running the bridge")
                    P.use(q["path"])
                    return self._send(json.dumps(P.status()).encode("utf-8"), "application/json; charset=utf-8")
                import pack3d
                return self._send(pack3d.PICK_PAGE.encode("utf-8"), "text/html; charset=utf-8")
            base = (P.cache / "pack").resolve()
        else:
            base = (Path(__file__).resolve().parent.parent.parent / "_reference" / "collision" / "pack").resolve()
        f = (base / unquote(rel)).resolve()
        # .png: the room models' textures (pack/rm/<sc>/t/, guide v15.07's ROOMS look, 2026-11-22)
        kind = {".js": "application/javascript; charset=utf-8", ".png": "image/png"}.get(f.suffix)
        if (P is None and getattr(sys, "frozen", False)) or base not in f.parents or not f.is_file() or not kind:
            if P is not None and rel.startswith("rm/"):     # a level's textured rooms are not built yet: theirs next
                P.want_rooms(rel.split("/")[1])
            return self.send_error(404, "no 3D map pack here")
        self._send(f.read_bytes(), kind, cache="max-age=3600")

    def _guide(self):
        # Re-resolve on every page load. The read-me promises a newer guide can
        # be dropped in beside the exe and picked up; pinning the answer at
        # startup quietly broke that, and the symptom is nasty -- the banner
        # keeps naming the version you replaced, and if an older process is
        # still holding the port you can be reading a build from days ago
        # without a single thing looking wrong. A glob per page load is free.
        if not Handler.pinned:
            found = find_guide()
            if found and found != self.guide:
                Handler.guide = found
                print(f"  Guide     now serving {found.name}")
        if not self.guide or not self.guide.is_file():
            msg = (f"<h1>{APP}</h1><p>The bridge is running, but no "
                   f"<code>obsrv-field-guide-v*.html</code> was found next to it."
                   f"</p><p>Live data is still available at "
                   f"<a href='/live.json'>/live.json</a>.</p>")
            return self._send(msg.encode("utf-8"), "text/html; charset=utf-8")
        Handler.served += 1
        st = self.guide.stat()
        tag = f'W/"{st.st_mtime_ns:x}-{st.st_size:x}"'
        if self.headers.get("If-None-Match") == tag:
            self.send_response(304)
            self.send_header("ETag", tag)
            self.end_headers()
            return
        self._send(self.guide.read_bytes(), "text/html; charset=utf-8",
                   cache="no-cache", extra={"ETag": tag})


class Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    # v15.93 (12/20): the default backlog of 5 refused connections when the guide and an OBS 3D overlay
    # pulled the level's textures at once (seen in testing: ERR_CONNECTION_REFUSED on /wiremap/rm/...)
    request_queue_size = 64
    # NOT on Windows. SO_REUSEADDR there does not mean "reuse a socket in
    # TIME_WAIT", it means "two processes may bind the same port", and the OS
    # then hands each connection to whichever it likes. Two copies of this
    # bridge could sit on 8777 at once, and a browser tab would read an old one
    # at random -- which happened, and cost a test run to a banner that kept
    # naming the version that had just been replaced. Off, so a second copy
    # fails to bind, bumps to the next port, and says so.
    allow_reuse_address = os.name != "nt"


def lan_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))            # no packet is sent
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def bind(host: str, port: int, tries: int = 12) -> tuple[Server, int]:
    for p in range(port, port + tries):
        try:
            return Server((host, p), Handler), p
        except OSError:
            continue
    raise SystemExit(f"could not bind any port in {port}..{port + tries - 1}")


# --------------------------------------------------------------------------

def start_pack3d(isos, dev=False):
    """The guide's 3D map from the player's own ISO (pack3d.py, 12/09): find the discs, build the pack in a child
    process if it is missing or stale, and say how it goes on the console, a line per step."""
    import pack3d
    cache = os.environ.get("OB_PACK3D_CACHE")          # tests: a throwaway folder instead of %LOCALAPPDATA%
    P = Handler.pack3d = pack3d.Pack3D(Path(cache) if cache else data_dir() / ("3d-pack-dev" if dev else "3d-pack"), isos)

    def run():
        P.start()
        last = None
        while True:
            time.sleep(2)
            s = P.status()
            line = P.banner()
            if s.get("state") == "building":
                line = f"3D map: building, {s.get('step', '')} ({s.get('pct', 0)}%)"
            if line != last:
                print(f"  {line}")
                last = line
            if s.get("state") == "failed" and not P.running():
                break
            if s.get("state") == "idle" and not P.running() and not s.get("ready"):
                # no disc yet: look again every 20 s, so starting PCSX2 (whose game list names the disc) or
                # picking one on /wiremap/pick is enough, with no restart
                for _ in range(10):
                    time.sleep(2)
                    if P.running():
                        break
                if not P.running():
                    P.start()
            if s.get("phase") == "done" and not P.running():
                break
    threading.Thread(target=run, name="pack3d", daemon=True).start()


READER_LABEL = {"native": "our own", "dll": "tracker DLL",
                "auto": "tracker DLL if present, else our own",
                "shadow": "tracker DLL, ours compared beside it"}


def main(argv=None):
    ap = argparse.ArgumentParser(description=f"{APP} bridge")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--lan", action="store_true",
                    help="accept connections from other machines on your network")
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--no-record", action="store_true",
                    help="do not save the raw memory of a match to sessions/")
    ap.add_argument("--probe", action="store_true",
                    help="print one snapshot as JSON and exit")
    ap.add_argument("--save", type=Path, default=None,
                    help="with --probe, also write the snapshot to this file")
    ap.add_argument("--guide", type=Path, default=None)
    ap.add_argument("--update-url", default=None, metavar="URL",
                    help="check this address for a newer guide at startup "
                         "(the packaged app does this by itself once a site is set)")
    ap.add_argument("--no-update", action="store_true",
                    help="never check for a newer guide")
    ap.add_argument("--reader", choices=("auto", "native", "dll", "shadow"), default=None,
                    help="which game reader: our own (native), the tracker DLL, or both "
                         "compared (shadow). Default: shadow when the DLL is here, else native")
    ap.add_argument("--replay", type=Path, nargs="?", metavar="CAPTURE",
                    const=Path("capture.json"), default=None,
                    help="replay a saved capture with the player walking, "
                         "instead of reading the game -- no emulator needed")
    ap.add_argument("--replay-players", type=int, default=0, metavar="N",
                    help="with --replay, clone the captured player into N slots")
    ap.add_argument("--replay-rec", metavar="REC",
                    help="play back a real recorded run, enemies included: a "
                         "sessions/rec-*.jsonl.gz, or 'latest'")
    ap.add_argument("--replay-speed", type=float, default=1.0, metavar="X",
                    help="with --replay-rec, playback speed")
    ap.add_argument("--review", action="store_true",
                    help="run reviewer: pick a recorded run and a guide version, "
                         "and play it with pause, seek and speed at /review")
    ap.add_argument("--replay-from", type=float, default=0.0, metavar="SEC",
                    help="with --replay-rec, start this many seconds into the run")
    ap.add_argument("--fast-hz", type=float, default=None, metavar="HZ",
                    help="the /pos stream's read rate (default 15; 30 is the game's tick, for a motion test run, "
                         "next-test-run 48)")
    ap.add_argument("--iso", type=Path, action="append", default=[], metavar="ISO",
                    help="build the 3D map from this Outbreak .iso (File 1 or File 2; give it twice for both)")
    ap.add_argument("--pack3d", action="store_true",
                    help="from the repo: build and serve the 3D map from the ISO as the packaged exe does, "
                         "instead of serving _reference/collision/pack")
    # A disc image dropped onto the exe arrives as a bare path: a positional, so argparse gives an option's value
    # (--replay-rec rec-*.jsonl.gz) to that option first and never mistakes it for a disc.
    ap.add_argument("dropped", nargs="*", help=argparse.SUPPRESS)
    argv = list(sys.argv[1:] if argv is None else argv)
    args = ap.parse_args(argv)
    for a in args.dropped:
        if Path(a).suffix.lower() not in (".iso", ".chd", ".cso", ".gz"):
            ap.error(f"unrecognized argument: {a}")
    args.iso += [Path(a) for a in args.dropped]
    if args.fast_hz:                    # 12/02 (motion-fidelity): opt-in, the default stays 15
        global FAST_HZ
        FAST_HZ = max(1.0, min(60.0, args.fast_hz))

    try:                                # the banner is the only feedback a
        sys.stdout.reconfigure(line_buffering=True)   # double-clicked exe gives
    except (AttributeError, OSError):
        pass

    lua_dll = find_file("lua51.dll")
    tracker_dll = find_file("luaoutbreaktracker.dll")
    guide = args.guide or find_guide()
    reader = args.reader or ("shadow" if (lua_dll and tracker_dll) else "native")

    if args.probe:
        p = Poller(lua_dll, tracker_dll, record=False, reader=reader)
        p.start()
        for _ in range(40):                          # up to ~10s for init to land
            time.sleep(0.25)
            if p.snapshot.get("state") not in ("starting",):
                if p.snapshot.get("state") != "no-emulator":
                    break
        snap = p.snapshot
        text = json.dumps(snap, indent=1)
        if args.save:
            # A capture needs a running game to make, so it is not a file we are
            # allowed to overwrite. Any existing one is stepped aside first,
            # stamped with its own mtime -- the evidence keeps accumulating.
            if args.save.is_file() and args.save.stat().st_size:
                stamp = time.strftime("%Y%m%d-%H%M%S",
                                      time.localtime(args.save.stat().st_mtime))
                kept = args.save.with_name(f"{args.save.stem}-{stamp}.json")
                if not kept.exists():
                    args.save.replace(kept)
                    print(f"kept the previous capture as {kept.name}")
            args.save.write_text(text, encoding="utf-8")
            print(f"wrote {args.save}  ({len(text)} bytes)")
        print(text[:20000])
        return 0

    if args.review and not args.replay_rec:
        args.replay_rec = "latest"
    if args.replay_rec:
        cap = Path(args.replay_rec)
        if args.replay_rec == "latest":
            found = sorted((Path(__file__).resolve().parent / "sessions").glob("rec-*.jsonl.gz"))
            cap = found[-1] if found else cap
        if not cap.is_file():
            print(f"replay: no such recording -- {args.replay_rec}")
            return 2
        poller = RecReplay(cap, args.replay_speed, args.replay_from, loop=not args.review)
    elif args.replay:
        cap = args.replay if args.replay.is_file() else \
            (find_file(args.replay.name) or args.replay)
        if not cap.is_file():
            print(f"replay: no such capture -- {args.replay}")
            return 2
        poller = Replay(cap, args.replay_players)
    else:
        poller = Poller(lua_dll, tracker_dll, record=not args.no_record, reader=reader)
    Handler.poller = poller
    Handler.guide = guide
    Handler.pinned = args.guide is not None
    if args.review:
        import review                               # the reviewer lives beside us
        Handler.review = review.Review(Handler, RecReplay, _bases, find_guide, enemy_names)
        Handler.pinned = True                       # the reviewer picks the guide
        poller.paused = True                        # wait for play
    poller.start()

    host = "0.0.0.0" if args.lan else "127.0.0.1"
    srv, port = bind(host, args.port)
    url = f"http://127.0.0.1:{port}/"

    print("=" * 58)
    print(f"  {APP}")
    print(f"  Raccoon City, filed by {MAKER}")
    print("=" * 58)
    print()
    print(f"  Guide     {guide.name if guide else '(not found -- put the HTML next to me)'}")
    if args.replay or args.replay_rec:
        print(f"  Reader    REPLAY -- {cap.name}, NOT the game")
    else:
        print(f"  Reader    {READER_LABEL.get(reader, reader)}")
    print(f"  Open      {url}")
    if port != args.port:
        # Bumping quietly is how you end up reading a guide from days ago: the
        # old process keeps 8777 and the browser you already had open never
        # moved. Say it loudly, and say what to do about it.
        print()
        print(f"  !! PORT {args.port} WAS ALREADY TAKEN -- this one is on {port}.")
        print(f"  !! Something else is still serving {args.port}, probably an")
        print(f"  !! older copy of this bridge. Close it, or any browser tab")
        print(f"  !! on {args.port} is reading THAT one, not this.")
    if args.lan:
        print(f"  Friends   http://{lan_ip()}:{port}/   (same network, nothing to install)")
    if zip_trap():
        print()
        print("  Running from inside the zip.  That works, but for the share")
        print("  shortcut and your own guide files, extract the zip first.")
    print()
    if args.replay_rec:
        print("  This is a RECORDED RUN.  Everything on the map moved like this in")
        print(f"  that run.  Turn on TRACKING > ENEMIES.  {poller.note}, x{args.replay_speed:g}.")
    elif args.replay:
        print("  This is a REHEARSAL.  Nothing is being read from a game: the")
        print("  player is walked between real disc spawn points so the overlay")
        print("  can be watched moving.  The guide says REPLAY while it runs.")
        print(f"  Route     {poller.note or '(the capture, unmoved)'}")
    else:
        print("  Start PCSX2 whenever you like -- this waits and picks the game up")
        print("  on its own.  Close this window to stop.")
    print("=" * 58)
    print()

    if getattr(sys, "frozen", False) or args.pack3d or args.iso:
        start_pack3d(args.iso, dev=not getattr(sys, "frozen", False))

    update_url = args.update_url or (UPDATE_URL if getattr(sys, "frozen", False) else "")
    if update_url and not args.no_update and not args.guide:
        GuideUpdater(update_url, guide).start()
        if find_team_overlay():
            OverlayUpdater(args.update_url.rsplit("/", 1)[0] + "/team-overlay-version.json"
                           if args.update_url else OVERLAY_UPDATE_URL, find_team_overlay()).start()

    if not args.no_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url + ("review" if args.review else ""))).start()

    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nstopping.")
    finally:
        poller.stop()
        srv.server_close()
    return 0


if __name__ == "__main__":
    if "--build-3d" in sys.argv:        # the 3D pack's child process (pack3d.Pack3D.start)
        import pack3d
        raise SystemExit(pack3d.child_main(sys.argv))
    raise SystemExit(main())
