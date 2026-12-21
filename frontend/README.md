# Dellivery NDR Rescue

Run the API from the project root with `.venv/bin/uvicorn app.main:app --reload`. In another terminal, run `npm install` and `npm run dev` from `frontend/`. Vite forwards API traffic to port 8000. Use the role switcher to explore the three demo views and open a shipment’s customer chat from the NDR Desk.

For single-service hosting, run `npm run build` from `frontend/` and start or restart FastAPI after the build. FastAPI serves the generated assets and the deep links. Demo roles switch views. Protect the Ops API with deployment access controls before exposing it externally.

## Google Sheets webhook

Set `GOOGLE_SHEETS_SPREADSHEET_ID`, `GOOGLE_SHEETS_WEBHOOK_URL`, and `GOOGLE_SHEETS_WEBHOOK_TOKEN` in the root `.env`. The webhook must verify the bearer token, write the supplied snapshot to the intended spreadsheet, and return a successful HTTP status after saving. Dellivery sends a JSON object with `spreadsheet_id`, `headers`, and `rows`. Treat each sync as a replacement snapshot keyed by AWB to prevent duplicates. Keep the webhook token server-side. The desk can download the same snapshot as CSV without a webhook.
