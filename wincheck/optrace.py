"""Does the switched-off build do exactly what 0.7.3 does? Records every file operation, server call and
log line, in order, for random histories with locked, vanishing and unreadable files.
usage: optrace.py OLD_TREE NEW_TREE ROOT SEEDS [value ...]"""
import hashlib, json, os, subprocess, sys
from pathlib import Path
if sys.argv[1] == "child":
    tree, root, seed, value = sys.argv[2:]; sys.path.insert(0, tree)
    import builtins, logging, random, shutil, tempfile, time
    from layrd_sync import database, sync_engine, uploader
    r = random.Random(int(seed)); T = []; on = [False]; fault = {}
    top = Path(root) / f"o{os.getpid()}"; inbox = top / "in"; inbox.mkdir(parents=True); state = Path(tempfile.mkdtemp())
    def rec(k, p):
        p = str(p)
        if on[0] and str(top) in p:
            n = p.replace(str(top), ""); T.append([k, n])
            f = fault.get(k)
            if f and n.endswith(f[0]): f[1](n)
    def wrap(mod, name):
        real = getattr(mod, name)
        def w(p=".", *a, **k): rec(name, p); return real(p, *a, **k)
        setattr(mod, name, w)
    for n in "stat lstat listdir scandir rename replace mkdir unlink".split(): wrap(os, n)
    import io; wrap(io, "open"); wrap(builtins, "open")
    class Log(logging.Handler):
        def emit(s, x): T.append(["log", x.levelname, x.name, x.getMessage().replace(str(top), "")])
    L = logging.getLogger("layrd_sync"); L.setLevel(10); L.addHandler(Log()); L.propagate = False
    class Server:
        stored, ready = set(), set()
        def upload(s, f): s.stored.add(f.file_hash); T.append(["up", f.path.name, f.file_hash, f.file_size, f.modified_at]); return uploader.UploadResult(r2.random() > .1, "x")
        def check_exists(s, h): T.append(["exists", h]); return [x for x in h if x in s.stored]
        def check_cleanup(s, h): T.append(["cleanup", h]); return [x for x in h if x in s.ready]
        def reconcile(s, h): T.append(["inbox", h]); return {}
    r2 = random.Random(1); srv = Server(); clock = 1.7e9; num = 0
    def start():
        db = database.Database(db_path=state / "s.db"); db.add_folder(str(inbox), "fax")
        if value != "unset": db.set_config("file_recheck_seconds", value)
        return sync_engine.SyncEngine(db, srv)
    e = start()
    def hashed(p): return hashlib.sha256(p.read_bytes()).hexdigest()
    def boom(n): raise PermissionError(13, "locked", n)
    for k in range(40):
        for _ in range(r.randint(0, 3)):
            files = sorted(p for p in inbox.iterdir() if p.is_file()); a = r.choice("nnnnoomcdrsbxf") if files else "n"; f = r.choice(files) if files else None
            clock += 7; num += 1
            if a in "no": p = f if a == "o" else inbox / f"n{num}{r.choice(['.pdf', '.TIF', '.txt'])}"; p.write_bytes(b"%09d" % r.randrange(10**9)); os.utime(p, (clock, clock))
            elif a == "m": f.rename(inbox / f"m{num}.pdf")
            elif a == "c": shutil.copy2(f, inbox / f"c{num}.pdf")
            elif a == "d": f.unlink()
            elif a == "r": srv.ready.add(hashed(f))
            elif a == "s": srv.stored.discard(hashed(f))
            elif a == "b": e.db.close(); e = start()
            elif a == "x": (inbox / f"dir{num}.pdf").mkdir(exist_ok=True)
            elif a == "f":  # a lock, a lost share, a failed move, or staff filing it mid-scan
                fault.clear(); w = r.choice(["open", "stat", "listdir", "rename", "gone"]); name = f.name
                if w == "gone": fault["stat"] = (name, lambda n, f=f: (on.__setitem__(0, False), f.unlink(missing_ok=True), on.__setitem__(0, True)))
                else: fault[w] = ("in" if w == "listdir" else name, boom)
        T.append(["poll", k]); on[0] = True
        try: e.run_sync_cycle()
        except OSError as x: T.append(["raised", type(x).__name__, str(x).replace(str(top), "")])
        finally: on[0] = False
        if r.random() < .1: h = [hashed(p) for p in inbox.iterdir() if p.is_file()][:2]; fault.clear(); on[0] = True; e.repair_hashes(h); on[0] = False
        if r.random() < .5: fault.clear()
    T.append(["disk", sorted(str(p.relative_to(top)) for p in top.rglob("*"))])
    rows = [list(map(str, x)) for x in e.db.conn.execute("SELECT folder_id, file_path, file_hash, file_size, modified_at, upload_status, retry_count FROM uploaded_files")]
    e.db.close(); shutil.rmtree(top); print(json.dumps([T, rows])); sys.exit()
old, new, root, seeds = sys.argv[1:5]; values = sys.argv[5:] or ["unset", "0", "abc"]
def run(tree, seed, v):
    p = subprocess.run([sys.executable, __file__, "child", tree, root, str(seed), v], capture_output=True, text=True)
    if p.returncode: raise SystemExit(p.stderr[-3000:])
    return json.loads(p.stdout)
bad = 0; ops = 0; kinds = {}
for s in range(int(seeds)):
    a = run(old, s, "unset"); ops += len(a[0])
    for x in a[0]: kinds[x[0] if x[0] != "log" else "log " + x[1]] = kinds.get(x[0] if x[0] != "log" else "log " + x[1], 0) + 1
    for v in values:
        b = run(new, s, v)
        if a != b:
            bad += 1; d = next(((i, x, y) for i, (x, y) in enumerate(zip(a[0], b[0])) if x != y), "length/rows")
            if bad < 4: print("DIFF", s, v, d)
print(f"{root}: {seeds} histories, settings {values}: {bad} differ; {ops} recorded steps {kinds}"); sys.exit(bool(bad))
