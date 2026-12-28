"""upload.py PORT PATH MIB PIDFILTER : one Content-Length upload; prints RSS before/peak and time."""
import socket, sys, time, threading, hashlib, subprocess, json
port, path, mib = int(sys.argv[1]), sys.argv[2], int(sys.argv[3])
pids = subprocess.run(["pgrep","-f",f"runbolt.*--port {port} "],capture_output=True,text=True).stdout.split()
def field(name): 
    return max(int(l.split()[1]) for p in pids for l in open(f"/proc/{p}/status") if l.startswith(name))//1024
def health():
    s=socket.create_connection(("127.0.0.1",port)); s.sendall(b"GET /health HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
    while s.recv(4096): pass
health(); before=field("VmRSS")
for p in pids: open(f"/proc/{p}/clear_refs","w").write("5")   # reset VmHWM
block=bytes(range(256))*4096; h=hashlib.sha256()
s=socket.create_connection(("127.0.0.1",port)); t=time.time()
s.sendall(f"POST {path} HTTP/1.1\r\nHost: x\r\nConnection: close\r\nContent-Length: {mib<<20}\r\n\r\n".encode())
for _ in range(mib): s.sendall(block)
sent=time.time()-t
b=b""
while d:=s.recv(65536): b+=d
total=time.time()-t
for _ in range(mib): h.update(block)
r=json.loads(b.split(b"\r\n\r\n",1)[1])
print(f"{path} {mib}MiB sha_ok={r['sha256']==h.hexdigest()} chunks={r.get('chunks')} largest={r.get('largest')} rss {before} -> peak {field('VmHWM')} MiB (+{field('VmHWM')-before}) sent {sent:.2f}s total {total:.2f}s")
