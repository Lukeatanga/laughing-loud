# FreeLLMAPI

A self-hostable, OpenAI-compatible gateway for free-tier and low-cost LLM providers. Configure your own provider keys; this project does not bundle keys or promise unlimited free inference.

## Features
- OpenAI-compatible `POST /v1/chat/completions` and `GET /v1/models`
- Provider routing for Groq, OpenRouter and Google Gemini
- Simple browser playground at `/`
- Server-side API key protection, optional client API key, request-size limits and basic in-memory rate limiting
- Docker-ready deployment

## Quick start
1. Copy `.env.example` to `.env` and add at least one provider key.
2. Install Python 3.11+, then run:
   ```bash
   python -m venv .venv
   source .venv/bin/activate  # Windows: .venv\\Scripts\\activate
   pip install -r requirements.txt
   uvicorn app.main:app --reload
   ```
3. Open http://localhost:8000.

## Provider model names
Use a provider prefix in the model field:
- `groq:llama-3.3-70b-versatile`
- `openrouter:meta-llama/llama-3.3-70b-instruct:free`
- `gemini:gemini-2.0-flash`

The available model catalogue depends on your provider account and current provider policies. Verify model availability and pricing with each provider.

## API example
```bash
curl http://localhost:8000/v1/chat/completions \\
  -H "Content-Type: application/json" \\
  -H "Authorization: Bearer $FREELLMAPI_CLIENT_KEY" \\
  -d '{"model":"groq:llama-3.3-70b-versatile","messages":[{"role":"user","content":"Explain hope in one paragraph."}]}'
```

If `FREELLMAPI_CLIENT_KEY` is blank, client authentication is disabled. Set a strong random value before exposing the service publicly.

## Environment
See `.env.example`. Never commit real API keys. Provider usage limits, free tiers and terms are controlled by the providers.

## Deployment
Run with Docker Compose:
```bash
cp .env.example .env
# edit .env
docker compose up --build -d
```
Put the service behind HTTPS using a trusted reverse proxy before public deployment. For multiple workers or production-scale usage, replace the in-memory limiter with Redis and add persistent usage accounting.

## License
MIT
