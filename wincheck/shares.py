"""Released 0.7.3 code against this branch, on local disk, an SMB share, FAT32 and FAT32 over SMB."""
import json, os, random, shutil, statistics as st, subprocess, sys, tempfile, time, types
from pathlib import Path
HERE = Path(__file__).resolve().parent
if len(sys.argv) > 1:
    tree, inbox_root, job, seed = sys.argv[1:]
    sys.path.insert(0, tree)
    import logging; logging.disable(50)
    from layrd_sync import database, watcher
    from layrd_sync.sync_engine import SyncEngine
    from layrd_sync.uploader import UploadResult
    mono = [1000.0]; new = False
    try:
        from layrd_sync import hash_cache; new = True
        hash_cache.time = types.SimpleNamespace(monotonic=lambda: mono[0], time_ns=time.time_ns)
    except ImportError: pass
    reads = [0]; real = database.hash_file
    def counted(p, *a): reads[0] += 1; return real(p, *a)
    watcher.hash_file = counted
    class Server:
        def __init__(s): s.stored, s.ready, s.log = set(), set(), []
        def upload(s, f): s.stored.add(f.file_hash); s.log.append(["up", f.path.name, f.file_hash]); return UploadResult(True, "x")
        def check_exists(s, h): return [x for x in h if x in s.stored]
        def check_cleanup(s, h): return [x for x in h if x in s.ready]
        def reconcile(s, h): s.log.append(["inbox", sorted(h)]); return {}
    inbox = Path(inbox_root) / f"i{os.getpid()}"; inbox.mkdir(); state = Path(tempfile.mkdtemp())
    server = Server()
    def start():
        db = database.Database(db_path=state / "s.db"); db.add_folder(str(inbox), "fax"); return SyncEngine(db, server)
    e = start(); clock = time.time() - 900_000
    def put(p, data):
        global clock
        clock += 7; p.write_bytes(data); os.utime(p, (clock, clock))
    if job == "history":
        r = random.Random(int(seed)); n = 0; out = []
        for _ in range(40):
            for _ in range(r.randint(0, 3)):
                n += 1; files = sorted(p for p in inbox.iterdir() if p.is_file()); a = r.choice("nnnnomcdrsb") if files else "n"; f = r.choice(files) if files else None
                if a == "n": put(inbox / f"n{n}.pdf", b"%05d" % n)
                elif a == "o": put(f, b"%05d" % n)
                elif a == "m": f.rename(inbox / f"m{n}.pdf")
                elif a == "c": shutil.copy2(f, inbox / f"c{n}.pdf")
                elif a == "d": f.unlink()
                elif a == "r": server.ready.add(real(f))
                elif a == "s": server.stored.discard(real(f))
                elif a == "b": e.db.close(); e = start()
            server.log.clear(); e.run_sync_cycle(); mono[0] += r.choice([30, 30, 30, 400]); rec = inbox / "layrd_recycle"
            out.append([sorted(map(json.dumps, server.log)), sorted(p.name for p in inbox.iterdir()), sorted(p.name.split("_")[0].split(".")[0] for p in rec.iterdir()) if rec.exists() else []])
        print(json.dumps({"out": out, "reads": reads[0]}))
    else:
        for i in range(500): put(inbox / f"f{i}.pdf", b"%d" % i + os.urandom(200_000))
        e.run_sync_cycle(); mono[0] += 400; e.run_sync_cycle(); T = []; reads[0] = 0
        for _ in range(5): t = time.perf_counter(); e.run_sync_cycle(); T.append(time.perf_counter() - t)
        print(json.dumps({"ms": [round(st.median(T) * 1e3), round(min(T) * 1e3), round(max(T) * 1e3)], "reads_per_poll": reads[0] / 5}))
    e.db.close(); shutil.rmtree(inbox); sys.exit()

def sub(tree, root, job, seed=0):
    p = subprocess.run([sys.executable, __file__, str(tree), root, job, str(seed)], capture_output=True, text=True)
    if p.returncode: print(p.stderr[-3000:]); raise SystemExit("child failed")
    return json.loads(p.stdout)
NEW, OLD = HERE.parent, HERE.parent / "old"
sys.path.insert(0, str(NEW))
from layrd_sync import hash_cache
from layrd_sync.database import hash_file
Path("C:/local").mkdir(exist_ok=True); fail = 0
for name, root in {"local NTFS": "C:/local", "SMB": r"\\localhost\faxes", "FAT32": "T:/", "FAT32 over SMB": r"\\localhost\fatfaxes"}.items():
    diff = rn = ro = 0
    for seed in range(3):
        a, b = sub(OLD, root, "history", seed), sub(NEW, root, "history", seed); diff += a["out"] != b["out"]; ro += a["reads"]; rn += b["reads"]
        if a["out"] != b["out"]: print("DIFF", seed, [(x, y) for x, y in zip(a["out"], b["out"]) if x != y][:1])
    print(f"{name}: 12 histories, {diff} differ; file reads old {ro} new {rn}"); fail += diff
    print(f"{name}: idle poll 500 files old {sub(OLD, root, 'idle')} new {sub(NEW, root, 'idle')}")
    p = Path(root) / "probe.pdf"; p.write_bytes(b"x"); s1 = hash_cache._signature(p); same = all(hash_cache._signature(p) == s1 for _ in range(50))
    os.utime(p, (1_700_000_001.123456, 1_700_000_001.123456)); print(f"{name}: signature stable {same}; 1700000001.123456 is stored as {p.stat().st_mtime_ns}; file id {p.stat().st_ino}")
    # A writer that keeps the file open: is each step seen by details, and is the hash ever wrong while settling?
    clock = [0.0]; hash_cache.time = types.SimpleNamespace(monotonic=lambda: clock[0], time_ns=time.time_ns); wrong = unseen = 0; cache = hash_cache.HashCache(hash_file)
    with open(p, "r+b", buffering=0) as w:
        w.truncate(100_000)
        for i in range(20):
            before = hash_cache._signature(p); w.seek(i * 1000); w.write(b"%d" % i); time.sleep(0.3)
            unseen += hash_cache._signature(p) == before; wrong += cache.get(p, 3600) != hash_file(p); clock[0] += 30
    time.sleep(0.3); wrong += cache.get(p, 3600) != hash_file(p); print(f"{name}: open writer, 20 writes: {unseen} not shown by size or date, {wrong} wrong hashes"); fail += wrong
    time.sleep(2.5)  # FAT32 rounds dates up to 2 seconds ahead
    # Settled file, then a writer edits in place and closes.
    for _ in range(3): cache.get(p, 3600); clock[0] += 400
    known = str(p) in cache._known; time.sleep(2.1)
    with open(p, "r+b") as w: w.write(b"changed")
    time.sleep(0.2); ok = cache.get(p, 3600) == hash_file(p); print(f"{name}: settled {known}, in-place edit found {ok}"); fail += not ok
    # Explorer-style copy over a settled file, keeping the source's older date.
    src = Path("C:/local/src.pdf"); src.write_bytes(b"z" * p.stat().st_size); os.utime(src, (1_600_000_000, 1_600_000_000))
    for _ in range(3): cache.get(p, 3600); clock[0] += 400
    subprocess.run(["powershell", "-NoProfile", "-Command", f"Copy-Item -Force '{src}' '{p}'"], check=True); ok = cache.get(p, 3600) == hash_file(p); print(f"{name}: copy with an old date found {ok}"); fail += not ok
    p.unlink()
print("FAILURES", fail); sys.exit(bool(fail))
