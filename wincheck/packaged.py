"""Run the real packaged agents, old then new then old, against a local stand-in server and an SMB folder."""
import json, os, subprocess, sys, threading, time, hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
old, new = sys.argv[1:]; ups, beats, stored = [], [], set()
class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(*a): pass
    def out(s, o): b = json.dumps(o).encode(); s.send_response(200); s.send_header("Content-Length", str(len(b))); s.end_headers(); s.wfile.write(b)
    def do_GET(s): s.out({})
    def do_POST(s):
        b = s.rfile.read(int(s.headers["Content-Length"])); k = s.path.split("/")[-1]
        if k == "upload":
            h = b.split(b'name="file_hash"')[1].split(b"\r\n\r\n")[1][:64].decode(); ups.append(h); stored.add(h); return s.out({"id": "x"})
        if k == "heartbeat":
            d = json.loads(b); beats.append(d); return s.out({"commands": cmds and [cmds.pop()] or []})
        s.out({"exists": json.loads(b).get("file_hashes", []) if k == "verify-uploads" else [], "ready": [], "reconciled_count": 0, "active_count": 0, "inbox_count": 0})
cmds = []
srv = ThreadingHTTPServer(("127.0.0.1", 39620), H); threading.Thread(target=srv.serve_forever, daemon=True).start()
box = r"\\localhost\faxes"; hs = []
for i in range(500):
    d = b"%d" % i + os.urandom(200_000); hs.append(hashlib.sha256(d).hexdigest()); open(rf"{box}\f{i}.pdf", "wb").write(d)
time.sleep(6); subprocess.run([old, "--add-folder", box, "fax"])
# --add-folder crashes on printing an arrow when its output is not a console (0.7.3 too), after saving the folder.
import sqlite3; c = sqlite3.connect(os.path.expandvars(r"%LOCALAPPDATA%\LayrdSync\LayrdSync\layrd_sync.db")); c.execute("INSERT OR REPLACE INTO config (key, value) VALUES ('setup_complete', 'true')"); c.commit(); c.close()
def io(pid):
    # PyInstaller onedir: one process
    return int(subprocess.run(["powershell", "-NoProfile", "-Command", f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}').ReadTransferCount"], capture_output=True, text=True).stdout)
bad = 0
def run(name, exe, seconds, measure=0, during=None):
    global bad
    ups.clear(); beats.clear(); p = subprocess.Popen([exe, "--headless", "--api-url", "http://127.0.0.1:39620", "--api-key", "synthetic"], stderr=open("log.txt", "wb"))
    time.sleep(seconds)
    if during: during()
    if measure: a = io(p.pid); time.sleep(measure); mb = (io(p.pid) - a) / 1e6 / measure * 3600 / 1000
    alive = p.poll() is None; v = beats and beats[-1]["agent_version"]; p.kill(); p.wait()
    print(f"{name}: running {alive}, version {v}, uploads {len(ups)}" + (f", reads {mb:.1f} GB/hour" if measure else ""), flush=True); bad += not alive
    if not alive: print(open("log.txt").read()[-3000:])
    return list(ups)
def cmd(value): cmds.append({"id": "1", "command": "set_config", "params": {"file_recheck_seconds": value}}); time.sleep(75)
def heard(value): return any(f"Remote config set: file_recheck_seconds = {value}" in l["message"] for b in beats for l in b["logs"])
def edit():
    d = b"replaced" + os.urandom(1000); open(rf"{box}\f7.pdf", "wb").write(d); run.want = hashlib.sha256(d).hexdigest(); time.sleep(75)
def on(): cmd(3600); print("switch-on confirmed in the agent's log:", heard("3600")); time.sleep(420)
def off(): edit(); cmd(None); print("null confirmed in the agent's log:", heard("None"))
bad += sorted(run("0.7.3 first run", old, 60, 90)) != sorted(hs)
bad += len(run("this build, no setting, after 7.5 minutes", new, 450, 90))
bad += len(run("this build, switched on with set_config 3600, after 8 minutes", new, 45, 90, on))
bad += len(run("this build restarted, no command, after 7.5 minutes", new, 450, 90))
u = run("one file replaced, then set_config null", new, 450, 90, off); print("only the replaced file uploaded:", u == [run.want]); bad += u != [run.want]
bad += len(run("0.7.3 again on the same database", old, 45, 60, lambda: cmd(3600)))
bad += len(run("this build after 0.7.3 was sent 3600, after 7.5 minutes", new, 450, 90))
print("FAILURES", bad); sys.exit(bool(bad))
