"""Build check: how many outside connections does Edge try to open in its first
60 s with a fresh app profile, with the old and with the current window flags?
A local proxy logs and refuses every connection, so nothing is downloaded."""
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.getcwd())
os.environ["LOCALAPPDATA"] = tempfile.mkdtemp()
import app  # noqa: E402

OLD = ["--no-first-run", "--no-default-browser-check", "--disable-features=Translate"]


def measure(flags):
    seen = []
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(100)

    def serve():
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return
            try:
                line = c.recv(4096).split(b"\r\n")[0].decode(errors="replace")
                seen.append(line.split(" ")[1].split(":")[0] if " " in line else line)
            except OSError:
                pass
            finally:
                c.close()

    threading.Thread(target=serve, daemon=True).start()
    httpd, url = app.serve()
    prof = tempfile.mkdtemp()
    p = subprocess.Popen([app.find_edge(), f"--app={url}", f"--user-data-dir={prof}",
                          f"--proxy-server=127.0.0.1:{srv.getsockname()[1]}", "--proxy-bypass-list=<-loopback>",
                          *flags])
    time.sleep(60)
    subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)
    httpd.shutdown()
    srv.close()
    time.sleep(3)
    shutil.rmtree(prof, ignore_errors=True)
    hosts = {}
    for h in seen:
        if h not in ("127.0.0.1", "localhost"):
            hosts[h] = hosts.get(h, 0) + 1
    return hosts


for label, flags in (("old flags", OLD), ("new flags", app.QUIET_BROWSER_FLAGS)):
    hosts = measure(flags)
    print(f"{label}: {sum(hosts.values())} outside connection attempts to {len(hosts)} hosts")
    for h, n in sorted(hosts.items(), key=lambda kv: -kv[1]):
        print(f"    {n:4}  {h}")
