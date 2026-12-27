import os,subprocess,time,urllib.request,webbrowser
R=os.path.dirname(os.path.abspath(__file__))
os.chdir(R)
NW=0x08000000
def up(u):
 try:
  urllib.request.urlopen(u,timeout=1);return 1
 except:return 0
if not up("http://127.0.0.1:11434"):
 subprocess.Popen(["ollama","serve"],creationflags=NW)
if not up("http://127.0.0.1:8920/api/health"):
 subprocess.Popen([os.path.join(R,".venv","scripts","pythonw.exe"),"run.py"],cwd=R,creationflags=NW)
if not up("http://localhost:5174"):
 subprocess.Popen("npm run dev",cwd=os.path.join(R,"frontend"),shell=True,creationflags=NW)
for _ in range(15):
 if up("http://localhost:5174"):break
 time.sleep(0.5)
webbrowser.open("http://localhost:5174")
