import os, time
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
app = FastAPI(title=os.getenv("APP_NAME", "FreeLLMAPI"), version="1.0.0")
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")

class ChatRequest(BaseModel):
    model: str
    messages: list[dict[str, Any]] = Field(min_length=1)
    temperature: float | None = 0.7
    max_tokens: int | None = 1024
    stream: bool = False

hits: dict[str, deque] = defaultdict(deque)

def guard(client_key: str, authorization: str | None):
    expected = os.getenv("FREELLMAPI_CLIENT_KEY", "").strip()
    if expected and (not authorization or authorization.removeprefix("Bearer ").strip() != expected):
        raise HTTPException(401, "Invalid or missing API key")
    now = time.time(); q = hits[client_key]
    while q and now - q[0] > 60: q.popleft()
    limit = int(os.getenv("RATE_LIMIT_PER_MINUTE", "30"))
    if len(q) >= limit: raise HTTPException(429, "Rate limit exceeded; try again shortly")
    q.append(now)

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
        if system: payload["systemInstruction"]={"parts":[{"text":"\\n".join(system)}]}
        url=f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"
        async with httpx.AsyncClient(timeout=90) as client:
            response=await client.post(url,json=payload)
        if response.status_code>=400: raise HTTPException(response.status_code, "Gemini provider error: "+response.text[:1000])
        data=response.json(); text="".join(p.get("text","") for p in data.get("candidates",[{}])[0].get("content",{}).get("parts",[]))
        return {"id":"freellmapi-gemini","object":"chat.completion","created":int(time.time()),"model":req.model,"choices":[{"index":0,"message":{"role":"assistant","content":text},"finish_reason":"stop"}]}
    else:
        raise HTTPException(400,"Unknown model. Prefix model with groq:, openrouter: or gemini:.")
    if not key: raise HTTPException(503,f"Provider for {req.model.split(':',1)[0]} is not configured")
    async with httpx.AsyncClient(timeout=90) as client:
        response=await client.post(url,headers=headers,json=body)
    if response.status_code>=400: raise HTTPException(response.status_code,"Provider error: "+response.text[:1000])
    return response.json()

@app.get("/")
async def home(): return FileResponse(ROOT / "static" / "index.html")

@app.get("/health")
async def health(): return {"status":"ok","service":"FreeLLMAPI"}

@app.get("/v1/models")
async def models(authorization: str | None = Header(default=None), request: Request = None):
    guard(request.client.host if request and request.client else "unknown", authorization)
    data=[]
    for prefix, env, names in [("groq","GROQ_API_KEY",["llama-3.3-70b-versatile"]),("openrouter","OPENROUTER_API_KEY",["meta-llama/llama-3.3-70b-instruct:free"]),("gemini","GEMINI_API_KEY",["gemini-2.0-flash"])]:
        if os.getenv(env): data += [{"id":prefix+":"+n,"object":"model","owned_by":prefix} for n in names]
    return {"object":"list","data":data}

@app.post("/v1/chat/completions")
async def chat(req: ChatRequest, request: Request, authorization: str | None = Header(default=None)):
    size=int(request.headers.get("content-length","0"))
    if size > int(os.getenv("MAX_REQUEST_BYTES","100000")): raise HTTPException(413,"Request too large")
    guard(request.client.host if request.client else "unknown", authorization)
    return await provider_call(req)

@app.exception_handler(httpx.RequestError)
async def network_error(request, exc): return JSONResponse(status_code=502,content={"detail":"Could not reach the AI provider"})
