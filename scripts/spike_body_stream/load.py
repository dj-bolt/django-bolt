"""load.py SECONDS PORT PATH : 16 keep-alive connections, one in flight each, epoll client."""
import socket, sys, time, selectors
secs, port, path = float(sys.argv[1]), int(sys.argv[2]), sys.argv[3]
body=b'{"name":"x"}'
req=f"POST {path} HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n".encode()+body
sel=selectors.DefaultSelector()
for _ in range(16):
    s=socket.create_connection(("127.0.0.1",port)); s.setsockopt(6,1,1); sel.register(s,1); s.sendall(req)
n=0; end=time.perf_counter()+secs; t0=time.perf_counter()
while time.perf_counter()<end:
    for k,_ in sel.select():
        d=k.fileobj.recv(4096); assert d.startswith(b"HTTP/1.1 200"), d[:200]
        n+=1; k.fileobj.sendall(req)
print(int(n/(time.perf_counter()-t0)))
