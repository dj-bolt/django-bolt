import httpx, sys, time
port=sys.argv[1]
def chunks(n):
    for _ in range(n//10000): yield b"x"*10000
for path in ("/buffered","/stream"):
    for total in (1_100_000, 2_000_000, 8_000_000):
        with httpx.Client(base_url=f"http://127.0.0.1:{port}",timeout=3) as c:
            try:
                r=c.post(path,content=chunks(total)); a=(r.status_code, r.headers.get("connection"))
            except Exception as e: a=repr(e)
            try: b=c.get("/health").status_code
            except Exception as e: b=repr(e)
        print(path,total,a,"next request on the pool:",b)
