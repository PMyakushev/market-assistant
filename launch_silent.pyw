import os, subprocess, time, urllib.request, webbrowser

R = os.path.dirname(os.path.abspath(__file__))
os.chdir(R)
NW = 0x08000000


def up(u):
    try:
        urllib.request.urlopen(u, timeout=1)
        return 1
    except Exception:
        return 0


def start(cmd, cwd=None, shell=False):
    """Запуск, который НЕ убивает лаунчер: если ollama нет в PATH или npm
    не нашёлся — остальное всё равно стартует (урок 28.12: клякса на
    subprocess.Popen(['ollama','serve']) валила ЗАПУСК.bat целиком, фронтенд
    не поднимался, браузер открывал мёртвый 5174 — «чёрный экран»)."""
    try:
        subprocess.Popen(cmd, cwd=cwd, shell=shell, creationflags=NW)
        return True
    except Exception as exc:
        print("не запустилось:", cmd, exc)
        return False


def find_ollama():
    import shutil
    p = shutil.which("ollama")
    if p:
        return p
    for cand in (os.path.expandvars(r"%LOCALAPPDATA%\Programs\Ollama\ollama.exe"),
                 r"C:\Program Files\Ollama\ollama.exe",
                 r"C:\Program Files (x86)\Ollama\ollama.exe"):
        if os.path.exists(cand):
            return cand
    return None


if not up("http://127.0.0.1:11434"):
    ollama = find_ollama()
    if ollama:
        start([ollama, "serve"])
    else:
        print("Ollama не найдена — LLM будет недоступна, остальное работает")

if not up("http://127.0.0.1:8920/api/health"):
    start([os.path.join(R, ".venv", "scripts", "pythonw.exe"), "run.py"], cwd=R)

if not up("http://localhost:5174"):
    start("npm run dev", cwd=os.path.join(R, "frontend"), shell=True)

for _ in range(30):
    if up("http://localhost:5174"):
        break
    time.sleep(1)
webbrowser.open("http://localhost:5174")
