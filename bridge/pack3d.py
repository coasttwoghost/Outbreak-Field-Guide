"""The guide's 3D pack, built on the player's PC from their own Outbreak ISOs (distribution plan task 5, 12/09).

The guide's 3D VIEW turns on when /wiremap/index.js answers. Run from the repo (`py bridge.py`) the bridge serves the
research pack, _reference/collision/pack. The packaged exe ships no game data at all: it carries the extractor code
(_scripts/, about 0.3 MB) and the small decoded tables the guide already publishes (door graph, spawn points, camera
and placement tables: pack3d-tables.zip), and builds the models, motions, textures, collision and room models from
the player's own disc into a cache:

    %LOCALAPPDATA%/Outbreak Field Guide/3d-pack/
        pack/        what /wiremap/ serves (the same files build_wire_map.py writes to _reference/collision/pack)
        work/        the extractors' workspace (OB_ROOT); its big intermediates are deleted after the build
        stamp.json   {stamp, isos}: the code stamp and the ISOs it was built from. A bridge update that changes the
                     stamp rebuilds the pack on the next start, unless pack3d-same.json lists the old stamp as proved
                     to give the same map (same_map()); so does pointing it at another ISO.
        status.json  the build's progress, written by the child process, read by the banner and /wiremap/status.json
        isos.json    the ISO paths the player picked, remembered

Not beside the exe: the read-me tells people to double-click the exe inside the zip, which runs it from a throwaway
temp folder (bridge.data_dir() says the same for the guides it downloads).

Two phases, in one child process (`<exe> --build-3d <cache>`, or `py bridge.py --build-3d <cache>`), so the bridge
stays responsive and the extractors' memory goes away with the child:
    core   collision, figures and motions, items, effects, the Motion Lab data, then the pack without room models.
           About two minutes for both discs on the dev machine. The 3D VIEW works when this is done (wires look).
    rooms  the textured room models (the ROOMS look), one level at a time, the level the guide asked for first.

The disc: the Japanese disc, fan-patched or not (the project notes, "The discs"), read straight from a plain .iso. A .chd,
.cso or .gz is recognised and named in the message (option A, a download, is a later decision). A USA disc is named
and not used: the pack and the guide's tables follow the Japanese disc the server runs.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
FROZEN = getattr(sys, "frozen", False)
MEI = Path(getattr(sys, "_MEIPASS", HERE))
REPO = HERE.parent.parent                       # research repo layout: _tools/bridge/
if (HERE.parent / "guide").is_dir():            # public repo layout: bridge/, guide/, _scripts/ at the top
    REPO = HERE.parent
SCRIPTS = REPO / "_scripts"
# The public repo has no extracted_data/: it carries the trimmed tables already zipped, beside this file
# (build_public_repo.py writes it from table_bytes()), and reads them from there.
SHIPPED = HERE / "pack3d-tables.zip"
# Older stamps whose map is proved to be the same as today's (W97, 12/27): prove_same_map.py writes it, same_map() reads it.
SAME = (MEI if FROZEN else HERE) / "pack3d-same.json"

# SYSTEM.CNF BOOT2 serial -> (file, region). Read off our discs, 12/09.
SERIALS = {
    "SLPM_654.28": (1, "jp"), "SLPM_656.92": (2, "jp"),
    "SLUS_207.65": (1, "us"), "SLUS_209.84": (2, "us"),
}
COMPRESSED = (".chd", ".cso", ".gz", ".zso", ".7z", ".zip", ".rar")
STORY = ["001", "002", "028", "035", "041", "040", "010", "015", "006", "026"]   # r001..r010, build_wire_map.STORY

# The core build: (label, module, argv, weight). Weights are seconds on the dev machine (12/09, both discs), so the
# progress bar moves at about the right speed.
CORE = [
    ("Room collision", "extract_collision", [], 2),
    ("Survivor and creature models", "extract_models", ["--all"], 15),
    ("NPC models", "extract_models", ["--npc"], 9),
    ("Borrowed creature models", "extract_borrowed_enemy_models", [], 1),   # Gigabyte draws E18_00 (12/09: was missed)
    ("Dorothy", "extract_dorothy_figure", [], 3),                         # File 2 only: cut from the ICU room model
    ("Motions", "extract_motions", ["--all"], 28),
    ("Item models", "extract_item_models", [], 6),
    ("Weapon parts", "extract_weapon_parts", [], 1),
    ("Weapon effects", "extract_effects", [], 3),
    ("Figures", "build_motion_lab", ["--data-only"], 12),
    ("Levels", "build_wire_map", ["--pack-only"], 40),
]
# What the extractors read that they do not write themselves: decoded tables (no models, motions, textures or
# collision). Found by tracing every file the chain opens (12/09); package.py zips these into pack3d-tables.zip.
TABLES = []   # filled from pack3d-tables.txt (one repo-relative path a line), see tables()
# Modules the exe must carry for the chain (package.py: --hidden-import each).
MODULES = ["disc", "iso9660", "tim2", "minipil", "extract_rdt", "extract_collision", "extract_models",
           "extract_motions", "extract_item_models", "extract_item_material_variants", "extract_weapon_parts",
           "extract_effects", "extract_room_models", "extract_borrowed_enemy_models", "extract_dorothy_figure",
           "build_motion_lab", "build_wire_map"]
# Intermediates the pack no longer needs once the core is built (room models read the disc and the small tables).
SCRATCH = ["extracted_data/models/all", "extracted_data/models/extra", "extracted_data/motions/all",
           "_reference/motion-lab/data"]


# ── the disc

def identify(path) -> dict:
    """{path, file (1|2), region ('jp'|'us'), serial, size} for an Outbreak ISO; {path, why} for anything else."""
    p = Path(str(path).strip().strip('"'))
    try:
        p = p.resolve()
    except OSError:
        pass
    out = {"path": str(p)}
    if not p.is_file():
        return {**out, "why": "not found"}
    if p.suffix.lower() in COMPRESSED:
        return {**out, "why": f"compressed ({p.suffix.lower()[1:].upper()}): the 3D map reads a plain .iso"}
    if p.suffix.lower() not in (".iso", ".bin", ".img"):
        return {**out, "why": "not a disc image"}
    sys.path.insert(0, str(SCRIPTS))
    try:
        from iso9660 import Iso
        with Iso(str(p)) as iso:
            cnf = iso.read("SYSTEM.CNF").decode("ascii", "replace")
    except Exception as e:                                       # noqa: BLE001
        return {**out, "why": f"not a readable PS2 ISO ({type(e).__name__})"}
    m = re.search(r"cdrom0:\\([A-Z]{4}_\d{3}\.\d{2})", cnf)
    serial = m.group(1) if m else "?"
    if serial not in SERIALS:
        return {**out, "serial": serial, "why": "not Resident Evil Outbreak"}
    n, region = SERIALS[serial]
    return {**out, "file": n, "region": region, "serial": serial, "size": p.stat().st_size,
            "mtime": int(p.stat().st_mtime)}


def _running_pcsx2() -> list[Path]:
    return [p for _, p in _pcsx2_procs()]


def _pcsx2_procs() -> list[tuple[int, Path]]:
    """(pid, exe path) of running PCSX2 processes (the bridge is attached to one), via EnumProcesses and
    QueryFullProcessImageNameW: query-only access, nothing read from the process's memory here."""
    if os.name != "nt":
        return []
    import ctypes
    from ctypes import wintypes as W
    try:
        k32, psapi = ctypes.WinDLL("kernel32"), ctypes.WinDLL("psapi")
        k32.OpenProcess.restype = W.HANDLE
        k32.OpenProcess.argtypes = [W.DWORD, W.BOOL, W.DWORD]
        k32.QueryFullProcessImageNameW.argtypes = [W.HANDLE, W.DWORD, W.LPWSTR, ctypes.POINTER(W.DWORD)]
        k32.CloseHandle.argtypes = [W.HANDLE]
        pids, got = (W.DWORD * 4096)(), W.DWORD()
        if not psapi.EnumProcesses(ctypes.byref(pids), ctypes.sizeof(pids), ctypes.byref(got)):
            return []
        out = []
        for pid in pids[:got.value // ctypes.sizeof(W.DWORD)]:
            h = k32.OpenProcess(0x1000, False, pid)                # PROCESS_QUERY_LIMITED_INFORMATION
            if not h:
                continue
            try:
                buf, n = ctypes.create_unicode_buffer(1024), W.DWORD(1024)
                if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
                    p = Path(buf.value)
                    if p.name.lower().startswith("pcsx2"):
                        out.append((int(pid), p))
            finally:
                k32.CloseHandle(h)
        return out
    except (OSError, AttributeError):
        return []


def open_discs(pids=None, timeout=8.0) -> list[str]:
    """Disc images a running PCSX2 holds open right now: the disc it is playing (12/09, the CHD session's idea).

    How: the system handle table (NtQuerySystemInformation class 64), only the target process's handles whose
    object type is File (the type index learned from a file this process opens itself), each copied into this
    process (DuplicateHandle, PROCESS_DUP_HANDLE only) and named with GetFinalPathNameByHandleW. Nothing in
    the emulator or the game is read or changed. Only file objects are touched: naming a pipe handle is what
    hangs such tools, and the whole look runs in a thread with a time limit anyway. Windows only; [] on any
    failure, and the folder scan carries on."""
    if os.name != "nt":
        return []
    if pids is None:
        pids = [pid for pid, _ in _pcsx2_procs()]
    if not pids:
        return []
    out: list[str] = []

    def look():
        import ctypes
        import tempfile
        from ctypes import wintypes as W
        nt, k32 = ctypes.WinDLL("ntdll"), ctypes.WinDLL("kernel32")
        k32.OpenProcess.restype = W.HANDLE
        k32.OpenProcess.argtypes = [W.DWORD, W.BOOL, W.DWORD]
        k32.GetCurrentProcess.restype = W.HANDLE
        k32.DuplicateHandle.argtypes = [W.HANDLE, W.HANDLE, W.HANDLE, ctypes.POINTER(W.HANDLE), W.DWORD, W.BOOL, W.DWORD]
        k32.GetFileType.argtypes = [W.HANDLE]
        k32.GetFinalPathNameByHandleW.argtypes = [W.HANDLE, W.LPWSTR, W.DWORD, W.DWORD]
        k32.CloseHandle.argtypes = [W.HANDLE]
        nt.NtQuerySystemInformation.argtypes = [ctypes.c_ulong, ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong)]
        nt.NtQuerySystemInformation.restype = ctypes.c_long

        class Entry(ctypes.Structure):          # SYSTEM_HANDLE_TABLE_ENTRY_INFO_EX
            _fields_ = [("Object", ctypes.c_void_p), ("Pid", ctypes.c_size_t), ("Handle", ctypes.c_size_t),
                        ("Access", ctypes.c_ulong), ("Trace", ctypes.c_ushort), ("Type", ctypes.c_ushort),
                        ("Attr", ctypes.c_ulong), ("Res", ctypes.c_ulong)]

        def table():
            size = 1 << 22
            while size <= 1 << 28:
                buf = ctypes.create_string_buffer(size)
                need = ctypes.c_ulong()
                st = nt.NtQuerySystemInformation(64, buf, size, ctypes.byref(need)) & 0xFFFFFFFF
                if st == 0:
                    n = ctypes.c_size_t.from_buffer(buf).value
                    off = 2 * ctypes.sizeof(ctypes.c_size_t)
                    return (Entry * n).from_buffer(buf, off)
                if st != 0xC0000004:            # STATUS_INFO_LENGTH_MISMATCH: grow and retry
                    return None
                size = max(size * 2, need.value + (1 << 20))
            return None

        me = os.getpid()
        with tempfile.TemporaryFile() as probe:      # a file this process holds: its type index is File's
            import msvcrt
            mine = msvcrt.get_osfhandle(probe.fileno())
            tab = table()
            if tab is None:
                return
            ftype = next((e.Type for e in tab if e.Pid == me and e.Handle == mine), None)
        if ftype is None:
            return
        cur = k32.GetCurrentProcess()
        for pid in pids:
            hp = k32.OpenProcess(0x0040, False, pid)          # PROCESS_DUP_HANDLE
            if not hp:
                continue
            try:
                for e in tab:
                    if e.Pid != pid or e.Type != ftype:
                        continue
                    dup = W.HANDLE()
                    if not k32.DuplicateHandle(hp, W.HANDLE(e.Handle), cur, ctypes.byref(dup), 0, False, 2):
                        continue
                    try:
                        if k32.GetFileType(dup) != 1:          # FILE_TYPE_DISK
                            continue
                        buf = ctypes.create_unicode_buffer(1024)
                        n = k32.GetFinalPathNameByHandleW(dup, buf, 1024, 0)
                        if 0 < n < 1024:
                            path = buf.value[4:] if buf.value.startswith("\\\\?\\") else buf.value   # strip \\?\
                            if path.lower().endswith((".iso", ".chd", ".cso", ".gz", ".bin", ".img")):
                                out.append(path)
                    finally:
                        k32.CloseHandle(dup)
            finally:
                k32.CloseHandle(hp)

    th = threading.Thread(target=lambda: _quiet(look), daemon=True)
    th.start()
    th.join(timeout)
    return list(dict.fromkeys(out))


def _quiet(f):
    try:
        f()
    except Exception:                                             # noqa: BLE001
        pass


def _pcsx2_homes() -> list[Path]:
    """PCSX2's settings folders: beside a running PCSX2's exe when it is portable (portable.ini/.txt there, as on
    the dev machine), else Documents/PCSX2 (the installed default), plus the older %APPDATA% place."""
    homes = []
    for exe in _running_pcsx2():
        homes.append(exe.parent)
    home = Path.home()
    homes += [home / "Documents" / "PCSX2", Path(os.environ.get("APPDATA", "")) / "PCSX2"]
    out, seen = [], set()
    for h in homes:
        k = str(h).lower()
        if k not in seen and (h / "inis").is_dir():
            seen.add(k)
            out.append(h)
    return out


# PCSX2's game list cache spells the serial with a dash (SLPM-65428); SYSTEM.CNF with an underscore and a dot
_CACHE_SERIAL = re.compile(rb"[A-Z]{4}-\d{5}")
_OUTBREAK = {b"SLPM-65428", b"SLPM-65692", b"SLUS-20765", b"SLUS-20984"}
_CACHE_PATH = re.compile(rb"[A-Za-z]:\\[^\x00-\x1f]{3,400}?\.(?:iso|chd|cso|gz|bin|img)", re.I)


def pcsx2_discs() -> list[str]:
    """Outbreak disc paths PCSX2 already knows: its game list cache (cache/gamelist.cache) stores each scanned
    game's full path next to its serial, so no picking is needed (12/09, from the CHD session's idea: ask the
    PCSX2 the bridge is attached to). Read as bytes and matched by serial; identify() then checks the file itself."""
    out = []
    for h in _pcsx2_homes():
        try:
            b = (h / "cache" / "gamelist.cache").read_bytes()
        except OSError:
            continue
        for m in _CACHE_PATH.finditer(b):
            s = _CACHE_SERIAL.search(b, m.end(), m.end() + 96)   # the first serial after the path is its own
            if s and s.group(0) in _OUTBREAK:
                out.append(m.group(0).decode("utf-8", "replace"))
    return out


def _pcsx2_dirs() -> list[Path]:
    """The game folders PCSX2 lists (its game list settings), where most players keep their ISOs."""
    inis = [h / "inis" / "PCSX2.ini" for h in _pcsx2_homes()]
    out = []
    for ini in inis:
        try:
            text = ini.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        sec = ""
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("["):
                sec = line
            elif sec.lower() == "[gamelist]" and "=" in line:
                k, v = (x.strip() for x in line.split("=", 1))
                if k.lower() in ("paths", "recursivepaths") and v:
                    out.append(Path(v))
    return out


def candidate_dirs(extra=()) -> list[Path]:
    exe = Path(sys.executable).resolve().parent if FROZEN else HERE
    home = Path.home()
    dirs = [*map(Path, extra), exe, Path.cwd(), *_pcsx2_dirs(),
            home / "Documents" / "PCSX2", home / "Downloads", home / "Desktop", home / "Documents"]
    if not FROZEN:
        dirs.insert(0, REPO / "Game isos")
    seen, out = set(), []
    for d in dirs:
        try:
            r = d.resolve()
        except OSError:
            continue
        if r not in seen and r.is_dir():
            seen.add(r)
            out.append(r)
    return out


def scan(dirs, depth=2, budget=4000) -> list[dict]:
    """Every Outbreak-looking disc image under the folders, two levels deep, identified."""
    found, seen = [], set()

    def walk(d: Path, k: int):
        nonlocal budget
        try:
            it = list(os.scandir(d))
        except OSError:
            return
        for e in it:
            budget -= 1
            if budget < 0:
                return
            try:
                if e.is_dir(follow_symlinks=False) and k > 0 and not e.name.startswith((".", "$")):
                    walk(Path(e.path), k - 1)
                elif e.is_file() and Path(e.name).suffix.lower() in (".iso", *COMPRESSED[:4]):
                    rp = str(Path(e.path).resolve()).lower()
                    if rp not in seen:
                        seen.add(rp)
                        if Path(e.name).suffix.lower() == ".iso" or "outbreak" in e.name.lower() or "biohazard" in e.name.lower():
                            found.append(identify(e.path))
            except OSError:
                continue
    for d in dirs:
        walk(d, depth)
    return found


def choose(found: list[dict]) -> dict:
    """{1: iso, 2: iso} the Japanese discs found, plus what was passed over and why (for the message)."""
    out, passed = {}, []
    for f in found:
        if f.get("region") == "jp" and f.get("file") not in out:
            out[f["file"]] = f
        elif f.get("file") or "compressed" in f.get("why", ""):
            passed.append(f)
    return {"isos": out, "passed": [p for p in passed if p.get("region") != "jp"
                                    or out.get(p.get("file"), {}).get("path") != p["path"]]}


# ── the code stamp: a bridge update rebuilds the pack
#
# The stamp counts everything that could change the map, so nothing that matters is missed: a changed builder file
# always gives a new one. Whether the map itself changed is not guessed from the code. _scripts/prove_same_map.py
# builds both versions from the discs, compares every file, and only then lists the old stamp in pack3d-same.json,
# beside the stamp it was proved for. Any later edit gives another stamp, the list no longer applies, and players
# rebuild until it is proved again (12/27: v0.16.1 had to ship an old build_motion_lab.py to avoid a rebuild).

def stamp() -> str:
    """sha1 of the chain's code and tables. Frozen: package.py wrote it beside the bundled modules."""
    f = MEI / "pack3d-stamp.txt"
    if FROZEN and f.is_file():
        return f.read_text(encoding="utf-8").strip()
    code = lambda p: p.read_bytes().replace(b"\r\n", b"\n")     # GitHub's checkout ends lines differently (12/27)
    h = hashlib.sha1(code(HERE / "pack3d.py"))            # this file's build steps count too
    for m in MODULES:
        p = SCRIPTS / f"{m}.py"
        if p.is_file():
            h.update(code(p))
    for rel in tables():                                   # the trimmed tables, so both repo layouts stamp alike
        h.update(rel.encode() + table_bytes(rel))
    return h.hexdigest()[:16]


def same_map(old: str | None) -> bool:
    """Does a pack with this stamp hold the map this version would build? Its own stamp, or one proved the same."""
    now = stamp()
    if old == now:
        return True
    try:
        d = json.loads(SAME.read_text(encoding="utf-8"))
        return bool(old) and d["stamp"] == now and old in d["same"]
    except (OSError, ValueError, KeyError, TypeError):
        return False                                     # no list, or a broken one: rebuild


def tables() -> list[str]:
    f = (MEI if FROZEN else HERE) / "pack3d-tables.txt"
    return [x.strip() for x in f.read_text(encoding="utf-8").splitlines() if x.strip() and not x.startswith("#")]


CAM_KEYS = ("type", "angles", "zone", "eye", "target", "fog", "box", "rails", "axes", "roll", "curve", "chain", "prio", "mask")   # mask: the camera's hidden meshes (cam_masks, 12/10)


def table_bytes(rel: str) -> bytes:
    """A table as the exe carries it: only what build_wire_map.py reads (12/09, to keep the exe under its 1 MB budget;
    the pack it builds is byte-for-byte the one the full tables give, checked by test_pack3d.py)."""
    if not (REPO / rel).is_file() and SHIPPED.is_file():              # public repo: already trimmed
        with zipfile.ZipFile(SHIPPED) as z:
            return z.read(rel)
    b = (REPO / rel).read_bytes()
    if rel == "extracted_data/combat/enemy-placements.json":          # level(): the creature types each level places
        d = json.loads(b)
        d = {"scenarios": {s: {"modes": {m: [{"enemies": [{k: e[k] for k in ("type", "prop") if k in e}
                                                         for e in st.get("enemies", [])]} for st in mode]
                                         for m, mode in (v.get("modes") or {}).items()}} for s, v in d["scenarios"].items()}}
    elif rel == "_reference/bestiary/bestiary-entries.json":          # creature_names(): no attack text (12/27)
        d = {"entries": [{k: e[k] for k in ("name", "match") if k in e} for e in json.loads(b)["entries"]]}
    elif rel == "extracted_data/room-cameras-nav.json":                # cams_nav()
        d = json.loads(b)
        d = {"scenarios": {s: {n: {"room": r["room"], "variant": r["variant"],
                                   "cameras": [{k: c[k] for k in CAM_KEYS if k in c} for c in (r.get("cameras") or [])],
                                   "navigation": [{k: w[k] for k in ("pos", "links") if k in w} for w in (r.get("navigation") or [])]}
                               for n, r in v.items()} for s, v in d["scenarios"].items()}}
    elif re.match(r"extracted_data/scripts/r\d+\.txt$", rel):          # scripts(): the lines it parses
        keep = [ln for ln in b.decode("utf-8").splitlines()
                if (ln.startswith("# r") and "File " in ln) or ln.startswith("## ")
                or "ROOM_VARIANT_SET(" in ln or "COLLISION_GROUP_" in ln]
        return ("\n".join(keep) + "\n").encode("utf-8")
    elif rel.endswith(".json"):
        d = json.loads(b)
    else:
        return b
    return json.dumps(d, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def write_tables_zip(dest: Path) -> int:
    """package.py: the decoded tables the chain reads, from the repo, trimmed, into one zip (LZMA: about 0.5 MB)."""
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_LZMA) as z:
        for rel in tables():        # fixed timestamps, so unchanged tables give a byte-identical zip
            z.writestr(zipfile.ZipInfo(rel, date_time=(1980, 1, 1, 0, 0, 0)), table_bytes(rel), zipfile.ZIP_LZMA)
    return dest.stat().st_size


def _seed(work: Path):
    """The tables into the workspace: the bundled zip (exe) or the same trimmed tables from the repo
    (py bridge.py --build-3d), so a repo build tests what the exe will do."""
    zp = MEI / "pack3d-tables.zip"
    if FROZEN:
        with zipfile.ZipFile(zp) as z:
            z.extractall(work)
        return
    for rel in tables():
        d = work / rel
        d.parent.mkdir(parents=True, exist_ok=True)
        d.write_bytes(table_bytes(rel))


# ── the build (the child process)

class Status:
    def __init__(self, path: Path):
        self.path, self.d = path, {"state": "building", "phase": "core", "step": "", "pct": 0, "started": int(time.time()),
                                   "rooms": {}, "log": []}

    def put(self, **kw):
        self.d.update(kw)
        self.d["at"] = int(time.time())
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.d, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)

    def log(self, line: str):
        self.d["log"] = (self.d["log"] + [line])[-30:]


class _Tee:
    """The extractors print as they go: keep the last lines for the status page, drop the rest."""
    def __init__(self, st: Status):
        self.st, self.buf = st, ""

    def write(self, s):
        self.buf += s
        while "\n" in self.buf:
            line, self.buf = self.buf.split("\n", 1)
            if line.strip():
                self.st.log(line.rstrip()[:200])
        return len(s)

    def flush(self):
        pass


def _run(module: str, argv: list[str]):
    """One extractor or builder as if run from the command line, fresh: they read sys.argv and their
    paths at import time, so every module of the chain is forgotten first."""
    import runpy
    for k in list(sys.modules):
        if k in MODULES or k.startswith(("extract_", "build_")):
            del sys.modules[k]
    old = sys.argv
    sys.argv = [module + ".py", *argv]
    try:
        runpy.run_module(module, run_name="__main__")
    except SystemExit as e:
        if e.code not in (None, 0):
            raise RuntimeError(f"{module} stopped: {e.code}") from None
    finally:
        sys.argv = old


def child_main(argv: list[str]) -> int:
    """`--build-3d <cache> [--rooms 015,006]`: build the core (if the stamp is stale) and then the room models."""
    cache = Path(argv[argv.index("--build-3d") + 1])
    rooms_first = argv[argv.index("--rooms") + 1].split(",") if "--rooms" in argv else []
    cfg = json.loads((cache / "isos.json").read_text(encoding="utf-8"))
    isos = {int(k): v for k, v in cfg["isos"].items()}
    st = Status(cache / "status.json")
    work, pack = cache / "work", cache / "pack"
    os.environ["OB_ROOT"] = str(work)
    for n in (1, 2):
        os.environ.pop(f"OB_ISO{n}", None)
        if n in isos:
            os.environ[f"OB_ISO{n}"] = isos[n]["path"]
    os.environ["OB_DISCS"] = ",".join(str(n) for n in sorted(isos))
    if not FROZEN:
        sys.path.insert(0, str(SCRIPTS))
    real_out = sys.stdout
    sys.stdout = _Tee(st)
    want = {"stamp": stamp(), "isos": {str(n): {k: isos[n].get(k) for k in ("path", "size", "mtime", "serial")} for n in isos}}
    try:
        old = json.loads((cache / "stamp.json").read_text(encoding="utf-8")) if (cache / "stamp.json").is_file() else {}
        if not same_map(old.get("stamp")) or old.get("isos") != want["isos"] or not (pack / "index.js").is_file():
            core(cache, work, pack, st)
            (cache / "stamp.json").write_text(json.dumps(want, indent=1), encoding="utf-8")
        st.put(state="ready", phase="rooms", step="", pct=100)
        rooms(cache, work, pack, st, rooms_first, isos)
        st.put(state="ready", phase="done", step="")
        return 0
    except Exception as e:                                       # noqa: BLE001
        import traceback
        st.log(traceback.format_exc()[-1500:])
        st.put(state="failed", error=f"{type(e).__name__}: {e}")
        print(f"3D pack build failed: {e}", file=real_out)
        return 1
    finally:
        sys.stdout = real_out


def core(cache: Path, work: Path, pack: Path, st: Status):
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    _seed(work)
    total, done = sum(w for *_, w in CORE), 0
    have = os.environ.get("OB_DISCS", "1,2").split(",")
    for label, module, args, w in CORE:
        if module == "extract_dorothy_figure" and "2" not in have:
            continue
        st.put(phase="core", step=label, pct=round(100 * done / total))
        t = time.time()
        _run(module, args)
        st.log(f"{label}: {time.time() - t:.0f} s")
        done += w
    built = work / "_reference" / "collision" / "pack"
    old = cache / "pack.old"
    shutil.rmtree(old, ignore_errors=True)
    if pack.exists():
        pack.rename(old)
    built.rename(pack)
    shutil.rmtree(old, ignore_errors=True)
    for rel in SCRATCH:
        shutil.rmtree(work / rel, ignore_errors=True)
    (cache / "rooms-done.json").unlink(missing_ok=True)     # the new pack has no room models yet
    st.d["rooms"] = {}


def rooms(cache: Path, work: Path, pack: Path, st: Status, first: list[str], isos: dict):
    """The textured room models, a level at a time; the levels the guide asked for (the bridge passes them,
    and adds to cache/rooms-want.txt while this runs) first."""
    sys.argv = ["build_wire_map.py"]
    done_f = cache / "rooms-done.json"
    done = set(json.loads(done_f.read_text(encoding="utf-8"))) if done_f.is_file() else set()
    # every level the pack holds (the story levels first, then Showdowns and training maps), on the discs we have
    ix = json.loads((pack / "index.js").read_text(encoding="utf-8").split("]=", 1)[1].rstrip().rstrip(";"))
    lv = {L["sc"]: int(L["disc"]) for L in ix["levels"]}
    order = [sc for sc in STORY if sc in lv] + sorted(sc for sc in lv if sc not in STORY)
    todo = [sc for sc in order if lv[sc] in isos and sc not in done]
    while todo:
        want = cache / "rooms-want.txt"
        asked = [x for x in (want.read_text(encoding="utf-8").split() if want.is_file() else []) + first if x in todo]
        sc = asked[0] if asked else todo[0]
        todo.remove(sc)
        st.d["rooms"] = {"done": sorted(done), "now": sc, "left": len(todo) + 1}
        st.put(phase="rooms", step=f"Rooms {sc}")
        for k in list(sys.modules):
            if k in MODULES or k.startswith(("extract_", "build_")):
                del sys.modules[k]
        import build_wire_map as bwm
        tmp = cache / "rooms-tmp"                        # built aside, moved in whole: the guide never reads a half file
        shutil.rmtree(tmp, ignore_errors=True)
        bwm.PACK = tmp
        bwm.room_models([sc])
        dest = pack / "rm" / sc
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.rmtree(dest, ignore_errors=True)
        if (tmp / "rm" / sc).is_dir():
            (tmp / "rm" / sc).rename(dest)
        shutil.rmtree(tmp, ignore_errors=True)
        done.add(sc)
        done_f.write_text(json.dumps(sorted(done)), encoding="utf-8")
    st.d["rooms"] = {"done": sorted(done), "now": None, "left": 0}


# ── the bridge side

class Pack3D:
    """Owned by the bridge: finds the discs, starts and watches the child build, answers /wiremap/."""

    def __init__(self, cache: Path, argv_isos=(), say=print):
        self.cache, self.say = cache, say
        self.cache.mkdir(parents=True, exist_ok=True)
        self.proc = None
        self.lock = threading.Lock()
        self.found = {"isos": {}, "passed": []}
        self.note = ""
        self.extra = [str(Path(p).parent) for p in argv_isos]
        self.argv_isos = [identify(p) for p in argv_isos]

    # what the player gave us, then what we remember, then a scan
    def discover(self) -> dict:
        remembered = []
        try:
            cfg = json.loads((self.cache / "isos.json").read_text(encoding="utf-8"))
            remembered = [identify(v["path"]) for v in cfg.get("isos", {}).values()]
        except (OSError, ValueError):
            pass
        # what the PCSX2 the player runs already knows (its game list), before any folder scan
        found = self.argv_isos + [identify(p) for p in open_discs()] + remembered +             [identify(p) for p in pcsx2_discs()]
        have = choose(found)["isos"]
        if len(have) < 2:
            found += scan(candidate_dirs(self.extra))
        self.found = choose(found)
        return self.found

    def use(self, paths) -> dict:
        """The player picked these (the /wiremap/pick page or a drag onto the exe): remember and rebuild."""
        self.argv_isos = [identify(p) for p in paths] + self.argv_isos
        self.start()
        return self.found

    def status(self) -> dict:
        try:
            s = json.loads((self.cache / "status.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            s = {"state": "idle"}
        if s.get("state") == "building" and not self.running():
            s["state"] = "failed"
            s.setdefault("error", "the build stopped")
        s["isos"] = {str(k): {"path": v["path"], "serial": v.get("serial")} for k, v in self.found["isos"].items()}
        s["passed"] = [{"path": p["path"], "why": p.get("why") or ("USA disc: the 3D map is built from the Japanese disc"
                                                                    if p.get("region") == "us" else "")}
                       for p in self.found["passed"]]
        s["note"] = self.note
        s["ready"] = (self.cache / "pack" / "index.js").is_file() and s.get("state") != "building" or \
            (s.get("phase") == "rooms" and (self.cache / "pack" / "index.js").is_file())
        return s

    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self, rooms_first=()):
        with self.lock:
            if self.running():
                return
            found = self.discover()
            if not found["isos"]:
                comp = [p for p in found["passed"] if "compressed" in (p.get("why") or "")]
                us = [p for p in found["passed"] if p.get("region") == "us"]
                self.note = ("Your Outbreak disc is compressed (" + Path(comp[0]["path"]).name + "). The 3D map reads a "
                             "plain .iso." if comp else
                             "Only a USA disc was found. The 3D map is built from the Japanese disc the server runs."
                             if us else "No Outbreak .iso found yet. Load Outbreak in PCSX2 and the 3D map finds the disc by itself, "
                             "or drop the .iso onto Outbreak Field Guide.exe, or pick it at http://localhost:8777/wiremap/pick")
                if self.note != getattr(self, "said", None):   # the bridge retries while waiting: say it once
                    self.say(f"  3D map    {self.note}")
                    self.said = self.note
                return
            self.note = ""
            (self.cache / "isos.json").write_text(json.dumps({"isos": {str(k): v for k, v in found["isos"].items()}},
                                                             indent=1), encoding="utf-8")
            if FROZEN:
                cmd = [sys.executable, "--build-3d", str(self.cache)]
            else:
                cmd = [sys.executable, str(HERE / "bridge.py"), "--build-3d", str(self.cache)]
            if rooms_first:
                cmd += ["--rooms", ",".join(rooms_first)]
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            log = open(self.cache / "build.log", "w", encoding="utf-8")
            self.proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                         creationflags=flags)
            files = " + ".join(f"File {k}" for k in sorted(found["isos"]))
            self.say(f"  3D map    building from your {files} disc{'s' if len(found['isos']) > 1 else ''} "
                     f"(first start, about 2 minutes; the guide works meanwhile)")

    def want_rooms(self, sc: str):
        """The guide asked for a room model of a level not built yet: put it first in line."""
        f = self.cache / "rooms-want.txt"
        try:
            cur = f.read_text(encoding="utf-8").split() if f.is_file() else []
            if sc not in cur:
                f.write_text(" ".join([sc] + cur), encoding="utf-8")
        except OSError:
            pass

    def banner(self) -> str:
        s = self.status()
        if s.get("state") == "building":
            return f"3D map: building {s.get('pct', 0)}% ({s.get('step', '')})"
        if s.get("state") == "failed":
            return f"3D map: build failed ({s.get('error', '')}), see {self.cache / 'build.log'}"
        if s.get("ready"):
            r = s.get("rooms") or {}
            return "3D map: ready" + (f", textured rooms: level {r['now']} ({r['left']} to go)" if r.get("now") else "")
        return f"3D map: {self.note or 'off'}"


PICK_PAGE = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>3D map: your discs</title>
<style>body{background:#0a0c0f;color:#c8d6e0;font:15px/1.5 'Barlow Condensed',Segoe UI,sans-serif;max-width:46em;margin:2em auto;padding:0 16px}
h1{font:28px 'Bebas Neue',Impact,sans-serif;letter-spacing:.04em;color:#00b4a0;margin:0 0 .4em}code,input{font:13px 'JetBrains Mono',Consolas,monospace}
input{width:100%;box-sizing:border-box;background:#0d1117;color:#c8d6e0;border:1px solid #1e2a35;padding:.5em}button{margin-top:.6em;background:#00b4a0;color:#0a0c0f;border:0;padding:.45em 1.2em;cursor:pointer;font:600 12px 'JetBrains Mono',Consolas,monospace;letter-spacing:.08em;text-transform:uppercase}#st{overflow-wrap:anywhere}
.k{color:#e8a000}.bad{color:#c0392b}li{margin:.2em 0}</style>
<h1>3D map: your Outbreak discs</h1>
<p>The 3D VIEW is built on this computer from your own Outbreak discs. Nothing is downloaded. It needs the Japanese disc
(the one the obsrv.org server runs, with or without the English patch) as a plain <code>.iso</code> file. With Outbreak
loaded in PCSX2 the bridge finds that disc by itself; this page is for when it does not.</p>
<div id="st">Checking...</div>
<p>Paste the full path of your File 1 or File 2 <code>.iso</code> (in File Explorer: Shift + right-click the file, Copy as path):</p>
<form id="f"><input id="p" placeholder="D:\\Games\\Biohazard - Outbreak - File 2 (Japan).iso"><button>Use this disc</button></form>
<p>Or drop the <code>.iso</code> onto <code>Outbreak Field Guide.exe</code>.</p>
<script>
const st=document.getElementById('st');
function show(s){let h='';const f=s.isos||{};
 h+='<ul>'+[1,2].map(n=>'<li>File '+n+': '+(f[n]?'<span class="k">'+f[n].path.replace(/</g,'&lt;')+'</span>':'not found')+'</li>').join('')+'</ul>';
 (s.passed||[]).forEach(p=>{h+='<p class="bad">'+p.path.replace(/</g,'&lt;')+': '+p.why+'</p>'});
 if(s.state==='building')h+='<p>Building: '+s.pct+'% ('+s.step+')</p>';else if(s.ready)h+='<p class="k">Ready. Open the guide and press 3D VIEW.</p>';
 else if(s.state==='failed')h+='<p class="bad">The build failed: '+(s.error||'')+'</p>';if(s.note)h+='<p>'+s.note+'</p>';st.innerHTML=h}
function poll(){fetch('/wiremap/status.json',{cache:'no-store'}).then(r=>r.json()).then(s=>{show(s);setTimeout(poll,s.state==='building'?1500:5000)}).catch(()=>setTimeout(poll,5000))}
document.getElementById('f').onsubmit=e=>{e.preventDefault();const p=document.getElementById('p').value.trim().replace(/^"|"$/g,'');if(!p)return;
 fetch('/wiremap/pick?path='+encodeURIComponent(p),{method:'POST'}).then(r=>r.json()).then(s=>{show(s);setTimeout(poll,800)})};
poll();
</script>
"""
