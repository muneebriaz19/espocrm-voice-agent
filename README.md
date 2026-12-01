# EspoCRM voice guide

This is a voice agent that teaches someone to **create a contact** in EspoCRM by doing it on the live
demo (https://demo.us.espocrm.com) while it talks. You can speak to it, give it the details, correct
it mid-way or ask questions. It points at each control as it talks about it, clicks only once it has
finished the sentence, and reports only what it reads back from the screen.

It runs in two ways: **locally**, in a browser window on your machine, or **hosted**, as a web page
anyone with the link can open (see [Hosted mode](#hosted-mode)).

## Run it

You need Python 3.11+, a microphone and an OpenAI API key with Realtime access.

```bash
python -m venv .venv
.venv\Scripts\activate            # macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
python -m playwright install chromium
cp .env.example .env              # then set OPENAI_API_KEY
python -m voice_agent
```

A Chromium window opens on the demo, already logged in. In the panel at the bottom right, press
**Start**, then talk. Headphones give the cleanest interruptions, though echo cancellation handles
laptop speakers. You can also type into the panel. Typed messages go into the same live session and
interrupt the agent the same way speech does.

## Things to try

| Try | What should happen |
|---|---|
| "Show me how to add a new contact." | It explains where Contacts is, opens it, clicks **Create Contact** and asks for the details. |
| "Jane Cooper, jane at acme dot com, works at AFP Supply." | It types the fields, links the existing account and asks before saving. |
| "Her phone is 415 555 0132." | It reads the number back in digit groups and types it only after you say yes. |
| "Actually her last name is Cowper, with a W." | Only the last name changes, and it says the new value. |
| "The last name is Müller." (after "Muller") | It treats this as a correction, types "Müller" and spells it back: "M, u with umlaut, l, l, e, r". |
| Type the details in the text box | Names, emails and numbers are used exactly as typed, with no spelling questions or read-back. |
| Interrupt while it says "I'll save it now…" | The save doesn't happen. The step shows ⏸ and the agent answers what you said. |
| "Wait, what's the Accounts field for?" | A short answer with Accounts highlighted, then an offer to carry on. The form keeps what's typed. |
| "Save it." | It clicks Save, waits for EspoCRM and reads the saved record back. The record stays open on screen. |
| Same name twice | EspoCRM's duplicate warning comes back and the agent asks whether to create it anyway. |
| "Send her an email." | It says it can't do that here and offers what it can do. |

## How it works

Local mode:

```
 Browser window (Playwright Chromium)                         OpenAI Realtime
 ┌──────────────────────────────────────────┐  WebRTC audio  ┌──────────────────┐
 │ EspoCRM demo (the real site)             │◄──────────────►│ gpt-realtime-2.1 │
 │ + overlay in shadow DOM: mic, speaker,   │  (mic, voice)  └────────▲─────────┘
 │   captions, step list, cursor, highlight │                         │ sideband WebSocket
 └──────▲──────────────────────┬────────────┘                         │ (events, tool calls)
        │ clicks and typing    │ vaBridge: SDP offer, typed text      │
 ┌──────┴──────────────────────▼──────────────────────────────────────┴──────┐
 │ Python  realtime.py  turn-taking, speech/action sync, interruptions        │
 │         espo.py      EspoCRM actions with read-back checks                 │
 │         tools.py     value checks before anything is typed                 │
 │         trace.py     console timeline + traces/session-*.jsonl             │
 └────────────────────────────────────────────────────────────────────────────┘
```

1. **Audio goes directly from the browser to OpenAI over WebRTC.** Python takes the browser's SDP
   offer, creates the call with the API key, then joins the same call over a sideband WebSocket to
   receive events and answer tool calls. The browser's echo cancellation works on the agent's
   voice, the key never reaches the page, and all decisions are made in one place in Python.
2. **The tools are EspoCRM actions, not raw clicks.** They are `open_new_contact_form`,
   `fill_contact_form`, `save_contact`, `edit_contact`, `open_contact`, `cancel_form`, `point_at`
   and `get_screen`. Each one checks it is on the right screen, points at the element, uses it with
   real clicks and keystrokes, then **reads the screen back** and returns what is there: field
   values, the saved record, validation errors or EspoCRM's duplicate dialog. The agent can't
   report success early because success is only ever something a tool read off the page.
3. **Speech and screen stay in step.** When the model says "I'll click Save" and calls
   `save_contact`, the tool call arrives before the audio has finished playing. The cursor and
   highlight move to Save at once, but the click waits until the sentence has played. Playback is
   tracked through `output_audio_buffer.*` events, which come from both the sideband and the browser.
4. **Interruptions: hold, then decide.** When the user starts talking, the agent's voice stops at
   once, but screen actions are only *held*. Typing pauses between keystrokes. When the transcript
   arrives, the app decides what it was:
   - **Noise** (a cough, empty audio, a short foreign fragment that isn't a name in the form) is
     dropped and the work carries on.
   - **Agreement** ("okay", "go ahead") lets the held action go ahead.
   - **Anything else is a real turn.** Held actions are cancelled and reported to the model as
     `not_executed`, a half-typed field gets its old value back, and a fill reports exactly which
     fields were set.

   Responses are created by the app, not automatically by voice detection, so the model answers
   only after the results of interrupted actions are in its context. This is why it can say "I
   hadn't saved yet. I've changed the last name to Cowper. Shall I save now?" and be right.
5. **It confirms before saving.** It reads back the key details and asks first, unless you already
   said "save it". That gives a natural window for corrections without slowing the rest down.
6. **Values come only from the user.** The prompt forbids invented values. The tool layer also
   rejects placeholder-looking values ("please provide", "N/A") and phone numbers without digits
   before anything is typed. A spoken phone number must be read back and confirmed; a typed one is
   used exactly as typed. Names keep their exact letters, umlauts and accents included. The voice
   model hears sound, not spelling, so when the transcript shows special letters ("Müller"), the app
   passes it to the model as a spelling hint.

### Tracing a failed interaction

Every run writes `traces/session-*.jsonl` and prints a timeline:

```
[  12.40s] USER       Jane Cooper, jane at acme dot com
[  13.10s] AGENT      I'll type her name and email.
[  15.02s] TOOL       fill_contact_form {"fields": {...}} -> ok (1460 ms)
[  18.75s] HOLD       user started speaking while agent was speaking; holding screen actions
[  19.30s] USER       Wait, don't save yet.
[  19.31s] CANCELLED  Click Save (user spoke first)
```

This separates the three ways things go wrong:

- **Misheard:** the `USER` transcript is wrong.
- **Wrong action:** the tool call or its arguments are wrong.
- **Misread screen:** the tool result, including what was on screen, doesn't match reality.

## Hosted mode

`python -m voice_agent --serve` runs the same agent as a web app, so someone can try it from a link
with nothing to install. The CRM runs in a headless Chromium on the server. The visitor's page shows
a live, **view-only** video of it next to the captions, step list, Start/Stop button and text box.

```bash
# in .env: OPENAI_API_KEY, and ACCESS_CODE set to a secret string you choose
python -m voice_agent --serve
# then open http://localhost:8000/?code=<ACCESS_CODE>
```

Browsers only allow the microphone on a secure page. `localhost` counts as secure; any other address
needs HTTPS.

| Setting (env var) | Default | Meaning |
|---|---|---|
| `ACCESS_CODE` | random per start | Visitors need `?code=...` in the link. If unset, a new code is printed at each start. |
| `PORT` | `8000` | The server listens on `0.0.0.0:PORT`. |
| `SESSION_MINUTES` | `10` | A call ends this long after Start. |
| `HEADLESS` | `true` | `false` also shows the server's browser window, for debugging. |
| `TRACE_DIR` | `traces` | Where trace files go. Each call gets its own. |

The model settings (`REALTIME_MODEL`, `REALTIME_VOICE` and the rest) are the same as in local mode.
See `.env.example`.

```
 Visitor's browser (static/index.html)                       OpenAI Realtime
 ┌─────────────────────────────────────────┐ WebRTC audio  ┌──────────────────┐
 │ live view (canvas, view only)           │◄─────────────►│ gpt-realtime-2.1 │
 │ captions, steps, Start/Stop, text box   │ (mic, voice)  └────────▲─────────┘
 └──────▲───────────────────────┬──────────┘                        │ sideband WebSocket
        │ JPEG frames,          │ POST /session: SDP offer          │ (events, tool calls)
        │ captions, steps       │ WS /ws: typed text, playback      │
 ┌──────┴───────────────────────▼───────────────────────────────────┴──────┐
 │ server.py      access code, one call at a time, limits, reset           │
 │ realtime.py, espo.py, tools.py, prompt.py: the same as local mode       │
 │ screencast.py  CDP Page.startScreencast of the headless browser         │
 │      │ clicks and typing                       ▲ frames                 │
 │ ┌────▼─────────────────────────────────────────┴──────┐                 │
 │ │ headless Chromium: EspoCRM demo + cursor overlay    │                 │
 │ └─────────────────────────────────────────────────────┘                 │
 └─────────────────────────────────────────────────────────────────────────┘
```

- **Live view.** The Chrome DevTools Protocol's `Page.startScreencast` sends JPEG frames of the
  headless page. The server forwards them over the visitor's WebSocket. Each frame is acknowledged
  only after a short wait, which caps the stream at about 8 frames per second, and a slow
  connection only ever gets the latest frame. Frames are captured only while someone is watching.
- **Voice works as in local mode.** The visitor's browser makes the WebRTC offer and posts it to
  `/session`. The server creates the call with the API key and joins the sideband. The key never
  leaves the server. The page sends playback events back over the WebSocket, so clicks still wait
  for the sentence.
- **Same agent code.** Only the UI routing differs: `HostedUI` sends captions and steps to the
  visitor's page instead of the in-page panel. The cursor and highlight still draw inside the CRM
  page, so they appear in the video.
- **Safety and cost.**
  - Every endpoint except `/health` checks the access code, in constant time. The code is masked
    in the server log. Without `ACCESS_CODE` the server makes up a random code, so it never runs open.
  - Anyone with the code can open the page and watch the live view. Only one voice call runs at a
    time: Start takes the lock. While a call runs, other visitors can watch and their Start button
    shows "In use". Captions and steps go only to the caller. A per-tab token ties `/session` to the
    tab's WebSocket.
  - The lock is released when the call ends: End, the tab closes, `SESSION_MINUTES` pass since
    Start, or 60 seconds go by without audio or messages. The page says why the call ended.
  - After every call any open form is cancelled and the browser returns to the CRM home page, so
    the next caller starts clean.
  - `/health` returns 200 once the browser is logged in and ready, and 503 before that.

## Deployment

*To be written.*

## Tests

- `python -m voice_agent --selftest [--headless]` runs the whole workflow against the live demo
  through the same tool layer, with no LLM. It covers:
  - navigation and filling;
  - a correction before saving;
  - a fill stopped between fields, and one stopped mid-field (the old value comes back);
  - names with special letters, typed and read back exactly;
  - an unknown account;
  - saving with read-back, editing and search;
  - duplicate detection and validation errors.
- `python tests/test_turn_taking.py` feeds simulated Realtime events into the session. It checks
  that:
  - actions wait for the sentence;
  - an interruption before Save means no save;
  - noise doesn't cancel anything, and agreement lets the action go ahead;
  - typing holds mid-field until the user's words are in;
  - a fill stopped part-way reports which fields were set;
  - typed values are used exactly as typed.
- `python tests/test_value_guards.py` checks that placeholders, phone numbers without digits and
  unconfirmed spoken phone numbers are rejected before anything is typed.

The two `tests/` files need no network, browser or API key.

## Where it falls short

- **Scope.** It handles contact creation, plus editing and finding contacts. It can't do other
  modules or bulk actions, and it says so.
- **Selectors are written for EspoCRM.** The driver relies on EspoCRM's stable `data-name`
  attributes. That makes it fast and exact, but it won't carry over to another product without a
  new driver. For many products I'd generate these maps from the accessibility tree, with a vision
  check as a fallback.
- **Each step takes a model round-trip** (about a second) so the narration can match the screen.
  That's right for teaching, but slow for "just do it". A faster mode could batch steps.
- **Noise filtering works on text.** A cough or a stray foreign word is ignored. But if the
  transcription model hears real English in background noise, that counts as a real turn. Waiting
  for the transcript also adds about 0.4 s before the agent answers an interruption. Headphones
  help most.
- **The value checks catch shapes, not lies.** "please provide" is caught; a made-up but realistic
  "Smith" is not. The prompt rules and the read-backs are the defence there.
- **Spelling names aloud is error-prone.** The agent asks you to spell unclear names, but
  transcription of single letters is still the weakest link. The text box is the fallback.
- **You and the agent can click at the same time** in local mode. The agent re-reads the screen
  and recovers through `get_screen`. In hosted mode the view is view-only.
- **One shared browser.** Hosted mode runs one call at a time. The demo is public and shared,
  so other people's test contacts trigger duplicate warnings.

## Layout

```
voice_agent/
  __main__.py        CLI: python -m voice_agent [--serve] [--selftest] [--model] [--voice]
  app.py             browser launch, login, overlay injection, page↔Python bridge (local mode)
  server.py          hosted mode: FastAPI app, access code, single visitor, time limit, reset
  screencast.py      live view: CDP screencast frames, rate-capped
  realtime.py        Realtime call and sideband, turn-taking, interruption handling
  espo.py            EspoCRM driver: verified actions and screen reader
  tools.py           tool dispatch, value checks, step labels
  prompt.py          agent instructions and tool schemas
  overlay.py         Python side of the overlay; HostedUI routes it to the visitor's page
  config.py          settings from env vars
  static/overlay.js  local panel, captions, cursor, highlight, WebRTC audio
  static/index.html  hosted page: live view, captions, steps, controls, WebRTC audio
  trace.py           JSONL trace and console timeline
  selftest.py        scripted workflow against the live demo
tests/
  test_turn_taking.py
  test_value_guards.py
```
