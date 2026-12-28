import httpx, sys
p=sys.argv[1]
def body(n):
    for _ in range(n//65536): yield b"x"*65536
for path in sys.argv[2:]:
    with httpx.Client(base_url=f"http://127.0.0.1:{p}",timeout=8) as c:
        try: r=c.post(path,content=body(20<<20)); print(path,r.status_code,r.text[:160].replace("\n"," "))
        except Exception as e: print(path,repr(e))
        try: print("   next:",c.get("/health").status_code)
        except Exception as e: print("   next:",repr(e))
