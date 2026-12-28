import os, subprocess, statistics as st, sys
S=os.environ["SPIKE_DIR"]
servers={"baseA":9301,"spikeA":9302,"baseB":9303,"spikeB":9304}
pid={n:subprocess.run(["pgrep","-of",f"runbolt.*--port {p} "],capture_output=True,text=True).stdout.strip() for n,p in servers.items()}
kids=lambda p:[p]+subprocess.run(["pgrep","-P",p],capture_output=True,text=True).stdout.split()
cpu=lambda n:sum(int(x) for p in kids(pid[n]) for x in open(f"/proc/{p}/stat").read().rsplit(")",1)[1].split()[11:13])/os.sysconf("SC_CLK_TCK")
SECS=1.2
def run(n,path):
    c0=cpu(n)
    ps=[subprocess.Popen(["taskset","-c",c,sys.executable,os.path.join(os.path.dirname(__file__), "load.py"),str(SECS),str(servers[n]),path],stdout=subprocess.PIPE,text=True) for c in "23"]
    r=sum(int(p.communicate()[0]) for p in ps)
    return r,(cpu(n)-c0)/(r*SECS)*1e6
for path in ("/json","/json-await"):
    for n in servers: run(n,path)
    res={n:[] for n in servers}; order=list(servers)
    for i in range(7):
        for n in (order if i%2==0 else order[::-1]): res[n].append(run(n,path))
    for n in servers:
        rps=[a for a,_ in res[n]]; us=[b for _,b in res[n]]
        print(f"{path:12} {n:7} median rps {st.median(rps):8.0f} (min {min(rps)}, max {max(rps)})  cpu us/req {st.median(us):.2f}")
