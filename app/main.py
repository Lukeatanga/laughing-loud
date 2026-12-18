import hashlib, os, secrets, sqlite3, time
from collections import defaultdict, deque
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

load_dotenv()
ROOT = Path(__file__).resolve().parent.parent
DB_PATH = os.getenv("DATABASE_PATH", str(ROOT / "freellmapi.db"))
app = FastAPI(title=os.getenv("APP_NAME", "FreeLLMAPI"), version="2.0.0")
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
hits: dict[str, deque] = defaultdict(deque)

class ChatRequest(BaseModel):
    model: str
    messages: list[dict[str, Any]] = Field(min_length=1)
    temperature: float | None = 0.7
    max_tokens: int | None = 1024
    stream: bool = False

class KeyCreate(BaseModel):
    name: str = Field(min_length=1, max_length=80)

def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    with db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS api_keys (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
            key_hash TEXT UNIQUE NOT NULL, prefix TEXT NOT NULL,
            created_at INTEGER NOT NULL, revoked INTEGER NOT NULL DEFAULT 0)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS usage (
            id INTEGER PRIMARY KEY AUTOINCREMENT, key_id INTEGER,
            model TEXT NOT NULL, status TEXT NOT NULL,
            created_at INTEGER NOT NULL, latency_ms INTEGER NOT NULL,
            FOREIGN KEY(key_id) REFERENCES api_keys(id))""")
init_db()

def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()

def admin_guard(token: str | None):
    expected = os.getenv("ADMIN_TOKEN", "").strip()
    if not expected:
        raise HTTPException(503, "Admin dashboard is disabled. Set ADMIN_TOKEN on the server.")
    if not token or not secrets.compare_digest(token, expected):
        raise HTTPException(401, "Invalid admin token")

def authenticate(authorization: str | None):
    raw = authorization.removeprefix("Bearer ").strip() if authorization else ""
    if not raw:
        legacy = os.getenv("FREELLMAPI_CLIENT_KEY", "").strip()
        if legacy:
            raise HTTPException(401, "Bearer API key required")
        return None, "anonymous"
    legacy = os.getenv("FREELLMAPI_CLIENT_KEY", "").strip()
    if legacy and secrets.compare_digest(raw, legacy):
        return None, "legacy"
    with db() as conn:
        row = conn.execute("SELECT id,name FROM api_keys WHERE key_hash=? AND revoked=0", (digest(raw),)).fetchone()
    if not row:
        raise HTTPException(401, "Invalid or revoked API key")
    return row["id"], str(row["id"])

def rate_limit(identity: str):
    now = time.time()
    q = hits[identity]
    while q and now - q[0] > 60:
        q.popleft()
    limit = int(os.getenv("RATE_LIMIT_PER_MINUTE", "30"))
    if len(q) >= limit:
        raise HTTPException(429, "Rate limit exceeded; try again shortly")
    q.append(now)

def log_usage(key_id, model, status, started):
    with db() as conn:
        conn.execute("INSERT INTO usage(key_id,model,status,created_at,latency_ms) VALUES(?,?,?,?,?)",
                     (key_id, model, status, int(time.time()), int((time.time()-started)*1000)))

async def provider_call(req: ChatRequest):
    if req.stream:
        raise HTTPException(400, "Streaming is not supported yet. Set stream=false.")
    if req.model.startswith("groq:"):
        key=os.getenv("GROQ_API_KEY"); model=req.model[5:]
        url="https://api.groq.com/openai/v1/chat/completions"
        headers={"Authorization":f"Bearer {key}"} if key else {}
        body={"model":model,"messages":req.messages,"temperature":req.temperature,"max_tokens":req.max_tokens}
    elif req.model.startswith("openrouter:"):
        key=os.getenv("OPENROUTER_API_KEY"); model=req.model[11:]
        url="https://openrouter.ai/api/v1/chat/completions"
        headers={"Authorization":f"Bearer {key}","HTTP-Referer":os.getenv("PUBLIC_APP_URL","http://localhost:8000"),"X-Title":"FreeLLMAPI"} if key else {}
        body={"model":model,"messages":req.messages,"temperature":req.temperature,"max_tokens":req.max_tokens}
    elif req.model.startswith("gemini:"):
        key=os.getenv("GEMINI_API_KEY"); model=req.model[7:]
        if not key: raise HTTPException(503,"Gemini provider is not configured")
        contents=[]; system=[]
        for m in req.messages:
            role=m.get("role","user"); content=m.get("content","")
            if role=="system": system.append(str(content)); continue
            contents.append({"role":"model" if role=="assistant" else "user","parts":[{"text":str(content)}]})
        payload={"contents":contents,"generationConfig":{"temperature":req.temperature,"maxOutputTokens":req.max_tokens}}
        if system: payload["systemInstruction"]={"parts":[{"text":"\n".join(system)}]}
        url=f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"
        async with httpx.AsyncClient(timeout=90) as client:
            response=await client.post(url,json=payload)
        if response.status_code>=400: raise HTTPException(response.status_code,"Gemini provider error: "+response.text[:1000])
        data=response.json()
        text="".join(p.get("text","") for p in data.get("candidates",[{}])[0].get("content",{}).get("parts",[]))
        return {"id":"freellmapi-gemini","object":"chat.completion","created":int(time.time()),"model":req.model,"choices":[{"index":0,"message":{"role":"assistant","content":text},"finish_reason":"stop"}]}
    else:
        raise HTTPException(400,"Unknown model. Prefix model with groq:, openrouter: or gemini:.")
    if not key:
        raise HTTPException(503,f"Provider for {req.model.split(':',1)[0]} is not configured")
    async with httpx.AsyncClient(timeout=90) as client:
        response=await client.post(url,headers=headers,json=body)
    if response.status_code>=400:
        raise HTTPException(response.status_code,"Provider error: "+response.text[:1000])
    return response.json()

@app.get("/")
async def home():
    return FileResponse(ROOT / "static" / "index.html")

@app.get("/health")
async def health():
    return {"status":"ok","service":"FreeLLMAPI","version":"2.0.0"}

@app.get("/v1/models")
async def models(request: Request, authorization: str | None = Header(default=None)):
    key_id, identity = authenticate(authorization)
    rate_limit(identity)
    data=[]
    for prefix, env, names in [
        ("groq","GROQ_API_KEY",["llama-3.3-70b-versatile"]),
        ("openrouter","OPENROUTER_API_KEY",["meta-llama/llama-3.3-70b-instruct:free"]),
        ("gemini","GEMINI_API_KEY",["gemini-2.0-flash"])]:
        if os.getenv(env):
            data += [{"id":prefix+":"+n,"object":"model","owned_by":prefix} for n in names]
    return {"object":"list","data":data}

@app.post("/v1/chat/completions")
async def chat(req: ChatRequest, request: Request, authorization: str | None = Header(default=None)):
    size=int(request.headers.get("content-length","0"))
    if size > int(os.getenv("MAX_REQUEST_BYTES","100000")):
        raise HTTPException(413,"Request too large")
    key_id, identity = authenticate(authorization)
    rate_limit(identity)
    started=time.time()
    try:
        result=await provider_call(req)
        log_usage(key_id, req.model, "success", started)
        return result
    except Exception:
        log_usage(key_id, req.model, "error", started)
        raise

@app.post("/admin/keys")
async def create_key(body: KeyCreate, x_admin_token: str | None = Header(default=None)):
    admin_guard(x_admin_token)
    raw="flapi_"+secrets.token_urlsafe(32)
    with db() as conn:
        cur=conn.execute("INSERT INTO api_keys(name,key_hash,prefix,created_at) VALUES(?,?,?,?)",
                         (body.name.strip(),digest(raw),raw[:14],int(time.time())))
        key_id=cur.lastrowid
    return {"id":key_id,"name":body.name.strip(),"api_key":raw,"prefix":raw[:14],
            "warning":"Copy this key now. It cannot be retrieved later."}

@app.get("/admin/keys")
async def list_keys(x_admin_token: str | None = Header(default=None)):
    admin_guard(x_admin_token)
    with db() as conn:
        rows=conn.execute("SELECT id,name,prefix,created_at,revoked FROM api_keys ORDER BY id DESC").fetchall()
    return {"data":[dict(r) for r in rows]}

@app.delete("/admin/keys/{key_id}")
async def revoke_key(key_id: int, x_admin_token: str | None = Header(default=None)):
    admin_guard(x_admin_token)
    with db() as conn:
        cur=conn.execute("UPDATE api_keys SET revoked=1 WHERE id=? AND revoked=0",(key_id,))
    if not cur.rowcount:
        raise HTTPException(404,"Active API key not found")
    return {"success":True,"revoked_id":key_id}

@app.get("/admin/usage")
async def usage(x_admin_token: str | None = Header(default=None)):
    admin_guard(x_admin_token)
    since=int(time.time())-30*86400
    with db() as conn:
        total=conn.execute("SELECT COUNT(*) n FROM usage WHERE created_at>=?",(since,)).fetchone()["n"]
        success=conn.execute("SELECT COUNT(*) n FROM usage WHERE created_at>=? AND status='success'",(since,)).fetchone()["n"]
        by_model=conn.execute("SELECT model,COUNT(*) requests,SUM(CASE WHEN status='success' THEN 1 ELSE 0 END) successes FROM usage WHERE created_at>=? GROUP BY model ORDER BY requests DESC",(since,)).fetchall()
        by_key=conn.execute("SELECT COALESCE(api_keys.name,'Anonymous / legacy') name,COUNT(*) requests FROM usage LEFT JOIN api_keys ON api_keys.id=usage.key_id WHERE usage.created_at>=? GROUP BY usage.key_id ORDER BY requests DESC",(since,)).fetchall()
    return {"period_days":30,"total_requests":total,"successful_requests":success,
            "failed_requests":total-success,"by_model":[dict(r) for r in by_model],"by_key":[dict(r) for r in by_key]}

@app.exception_handler(httpx.RequestError)
async def network_error(request, exc):
    return JSONResponse(status_code=502,content={"detail":"Could not reach the AI provider"})
