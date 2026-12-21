# Dellivery NDR Rescue rules

- Stack: Python 3.11+, FastAPI, SQLite; React + Vite in Stage 5.
- Keep environment settings in `config/settings.py`, model IDs and pricing in `config/models.yaml`, brand policies in `config/brands.yaml`, and prompts/templates in `prompts/`.
- Never hardcode prompts, model names, or service URLs inside `app/`.
- Never send customer phone numbers or street addresses to an LLM or write them to AI logs. Mask before model calls and log writes.
- TMS traffic must stay at or below 30 requests/minute. Retry `5xx`; include `Idempotency-Key` on every write.
- Re-attempt dates are Today through +3 days in IST, excluding Sundays. Slots: `morning`, `afternoon`, `evening`.
- Stage 4 eval endpoints are `POST /api/eval/conversations` and `POST /api/eval/conversations/{id}/messages`; expose them only when `ENABLE_EVAL_API` is enabled.
- Do not add dependencies on local-only hardware. Cloud deployment must work without specialized devices.
