# EspoCRM voice guide

A voice agent that shows you how to create a contact in EspoCRM by doing it on the public demo
(https://demo.us.espocrm.com) while it talks. You tell it the details, it points at each field,
types, and asks before saving. You can interrupt it, correct it or ask a question at any point.

## Live demo

**https://voice-agent-l55rqzcjoa-ew.a.run.app/?code=Qhv2RUhIbMCUW_gN**

Open it in Chrome, Edge or Safari, press Start and allow the microphone. Headphones work best.
One person can talk at a time and others can watch. A call ends after 10 minutes or after a
minute of silence. If nobody has used it for a while, the first visit can take about 20 seconds
to load. It runs on Gemini's free tier, so it may be slow or say it's busy when many people use it.

## Run it on your machine

You need Python 3.11+, a microphone and an OpenAI API key with Realtime access.

```bash
python -m venv .venv
.venv\Scripts\activate            # macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
python -m playwright install chromium
cp .env.example .env              # then set OPENAI_API_KEY
python -m voice_agent
```

A browser window opens on the demo, already logged in. Press **Start** in the panel at the bottom
right and start talking. You can also type into the panel.

No OpenAI key? Google's Gemini Live has a free tier. Get a key at https://aistudio.google.com and
put `VOICE_PROVIDER=gemini` and `GEMINI_API_KEY=...` in `.env`. Everything else works the same.

To run the web version that the live demo uses, set `ACCESS_CODE` in `.env` and run
`python -m voice_agent --serve`, then open `http://localhost:8000/?code=<your code>`.
Other settings are listed in `.env.example`.

## Things to try

- "Show me how to add a new contact."
- "Jane Cooper, jane at acme dot com, works at AFP Supply."
- "Actually her last name is Cowper, with a W."
- Interrupt it while it says "I'll save it now". It won't save.
- "Wait, what's the Accounts field for?"
- Create the same person twice to see EspoCRM's duplicate warning.

## How it works

- Voice goes straight from the browser to OpenAI Realtime over WebRTC. The Python server joins the
  same call over a second connection, so it sees everything and runs the tool calls. The API key
  never reaches the browser.
- The model doesn't click freely. It gets a handful of CRM actions (open the form, fill fields,
  save, edit, point at something). Each one reads the page back afterwards, so the agent can only
  report what is really on screen.
- When the model says "I'll click Save", the cursor moves right away but the click waits until the
  sentence has finished playing.
- If you start talking, the voice stops and any pending click is held. A cough is ignored, "go
  ahead" lets the click happen, anything else cancels it.
- It only types values you gave it, and reads phone numbers back before typing them.

In the web version, a headless Chromium on the server runs the CRM and the page shows a live,
view-only video of it.

With Gemini, the audio goes through the Python server instead (Gemini has no WebRTC call to join
from the side). Gemini also cancels the pending click itself when you speak. If all you said was
"okay" or "go ahead", the guide does the click anyway and tells Gemini. If it asks "Shall I save
it?" and tries to save in the same breath, the save waits for your answer.

Every call writes a trace to `traces/`, with what was said, each tool call and what came back.
That's the first place to look when something goes wrong.

## Deploying

The `Dockerfile` builds the web version. `docker compose up` runs it locally with your `.env`.
The live demo runs on Google Cloud Run:

```bash
gcloud run deploy voice-agent --image <your image> --region europe-west1 \
  --env-vars-file env.yaml --allow-unauthenticated \
  --max-instances 1 --session-affinity --no-cpu-throttling --timeout 3600 \
  --cpu 1 --memory 2Gi
```

`env.yaml` holds `OPENAI_API_KEY` (or `VOICE_PROVIDER: gemini` and `GEMINI_API_KEY`) and
`ACCESS_CODE`, and is never committed. Keep one instance,
because the browser and the call lock live in memory. CPU throttling has to be off, or the browser
stalls between requests. The long timeout keeps the live view and calls from being cut off.
Deploying a new image keeps the same URL.

## Tests

```bash
python tests/test_turn_taking.py      # interruption and timing logic, no network needed
python tests/test_gemini_turns.py     # the same for Gemini
python tests/test_value_guards.py     # rejects made-up or unconfirmed values
python -m voice_agent --selftest      # full workflow against the live demo, no AI model
```

## Limits

- It only handles contacts: creating, editing and finding them.
- The selectors are written for EspoCRM and won't carry over to another product as they are.
- Each step waits for the model, about a second. That suits teaching but is slow if you just want
  it done.
- Background speech can still count as an interruption. Typing is the fallback for tricky names.
- The demo CRM is public, so other people's test contacts can trigger duplicate warnings.

Technical notes: [docs/technical-notes.pdf](docs/technical-notes.pdf)
