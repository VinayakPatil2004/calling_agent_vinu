cd "D:\Calling Agent New"


.\venv\Scripts\python.exe -m uvicorn backend.app.main:app --host 0.0.0.0 --port 8000 --reload


cloudflared tunnel --url http://127.0.0.1:8000


http://localhost:8000
