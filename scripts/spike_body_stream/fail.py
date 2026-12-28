"""Raw-socket failure modes against body_stream.py. LIMIT must be >= 20 MB."""
import socket, sys, time, threading, httpx
port=int(sys.argv[1])
def conn(): s=socket.create_connection(("127.0.0.1",port)); s.settimeout(4); return s
def read_head(s):
    b=b""
    try:
        while b"\r\n\r\n" not in b:
            d=s.recv(65536)
            if not d: return b, "EOF"
            b+=d
    except Exception as e: return b, repr(e)
    return b,"ok"
def head(path,extra): return f"POST {path} HTTP/1.1\r\nHost: x\r\n{extra}\r\n\r\n".encode()
def summary(b):
    h=b.split(b"\r\n\r\n")[0].decode(errors="replace").split("\r\n")
    return h[0], [x for x in h if x.lower().startswith("connection")]
def reuse(s):
    try: s.sendall(b"GET /health HTTP/1.1\r\nHost: x\r\n\r\n")
    except Exception as e: return "closed "+repr(e)
    b,st=read_head(s); return summary(b)[0] or "closed "+st
for path in ("/early","/raise"):
    for mode in ("length","chunked"):
        for size in (10_000, 10_000_000):
            s=conn(); block=b"x"*10_000; sent=0; err=None
            s.sendall(head(path, f"Content-Length: {size}" if mode=="length" else "Transfer-Encoding: chunked"))
            try:
                while sent<size:
                    s.sendall(block if mode=="length" else b"2710\r\n"+block+b"\r\n"); sent+=len(block)
                if mode=="chunked": s.sendall(b"0\r\n\r\n")
            except Exception as e: err=repr(e)
            b,st=read_head(s)
            print(path,mode,size,"sent",sent,err,"->",summary(b),st,"| reuse:",reuse(s))
# slow client, longer than the 5 s request-head timeout
s=conn(); s.settimeout(20); s.sendall(head("/stream","Content-Length: 14")); lat=[]
c=httpx.Client(base_url=f"http://127.0.0.1:{port}")
t0=time.time()
for _ in range(14):
    s.sendall(b"x"); t=time.time(); c.get("/health"); lat.append(time.time()-t); time.sleep(0.6)
b,st=read_head(s); print("slow: %.1fs"%(time.time()-t0), summary(b), "max health latency ms %.1f"%(1000*max(lat)))
