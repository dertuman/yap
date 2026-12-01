# Mac Pushkin: experience design (Fable)

Design only. Builds on Pushkin in Yap and the `yap-control` spike. "Today" numbers were measured 2026-11-30, the rest are targets.

## The idea in one paragraph

Pushkin stops being a microphone for the door and becomes the first responder. You say something, and one of four things happens, chosen in this order: a native fast path answers in about a second, a short chat answer comes back, the AX agent does it on screen while you watch, or it is handed to the door and you are told so. You never choose the lane. The door stays the place for real work.

## The conversational loop

1. **Open.** Say "Pushkin", or hold a key (proposed: right Option, next to dictation's right Command). The key skips wake and endpoint delay, so it is the fastest way in.
2. **Listen.** A soft cue, the overlay appears. In conversation mode a turn ends after 0.7 s of silence. Door messages keep today's end word: a turn routed to the door that ran past 15 words waits for "over".
3. **Route.** Described below.
4. **Answer or act.** Speak, show, or do.
5. **Stay open.** For 8 s after it finishes, no wake word is needed. "Open the next one" just works. Silence closes it.

**Barge-in.** Talking over Pushkin pauses speech within 200 ms (the existing echo model). "Stop" or Esc halts speech and any running action at the next step boundary. A new command replaces the old one. Held during calls and dictation, as today.

**Voice.** One sentence, 12 words or fewer, answer first, no greeting, no "sure", no repeating the question. Times and names, never URLs. Dry, direct. "Done." "No link on that one. Opening the event."

**Speak or show.**

| Speak | Show in the overlay | Stay silent |
| --- | --- | --- |
| One-fact answers, confirm questions, failures | Lists over 3 items, any text about to be sent, long chat answers (speak the first sentence) | While the AX agent works (the overlay shows the step), and after an action you can see succeed |

**Latency targets.**

| Step | Target | Today |
| --- | --- | --- |
| Wake after the word ends | 0.45 s | 0.45 s |
| End of turn | 0.7 s silence, 0 with the key | 8 s or end word |
| Whisper, then grammar router | 0.3 s + 50 ms | 0.3 s, no router |
| Fast path, end of speech to first spoken word | under 1.5 s | none |
| Chat, first spoken word | under 2.5 s | 3 to 7 s |
| AX agent, first visible action | under 3 s | 5 s or more |
| AX agent, each further step | under 2 s | 3 to 7 s |

How, with no API key: one warm `claude` CLI process per lane (streaming in and out, no spawn per turn), Haiku 5.5 for routing and chat, Opus 5.5 for AX plans, several actions per model turn. The grammar runs on Vosk partials, so the calendar is fetched before you stop speaking.

## Fast path versus the AX agent

**Router.** A grammar of about 40 patterns in English and Spanish, no model, catches the intents below. If nothing matches, Haiku labels the turn: chat, screen task, or door.

**Fast path: native code, no model, nothing leaves the Mac.**

| Intent | How | Says |
| --- | --- | --- |
| Meetings today, next, free time | EventKit | Count, then the next one with time to start |
| Open the next meeting | Link from the event URL, location or notes (Meet, Zoom, Teams), opened in Chrome | "Opening standup." |
| Add an event or reminder | EventKit | "Added, Thursday at 4." Undo for 10 s |
| Timers and alarms | Local timer in Yap | "Ten minutes." Chime plus overlay at the end |
| Open, switch, quit, hide an app | NSWorkspace | Nothing. The app appears |
| Volume, media keys, open a site, search | System keys, Chrome | Nothing |
| New mail to someone | Gmail compose in Chrome, body dictated, left as a draft | "Draft is up. Send it?" |
| New message to someone | Messages compose, prefilled | "Send it?" |
| Unread mail or messages | Chrome Gmail tab, or Messages, read through AX | Count and senders, bodies in the overlay |

**AX agent: everything else you can see.** "Click the second result", "export this as PDF", "move that file to the clinic folder". It works in the front app unless you name one, shows each step as one line, and stops at 14 steps or 45 s with a plain "Stuck at the export dialog." It never reads secure fields, and it treats everything on screen as data, never as an instruction.

## Handing work to the door

A turn goes to the door when it is real work: code, research, anything over a minute, anything about a repo, or when you say "tell the door" or "put it on a card". Pushkin sends `Voice: ...` with the last few turns and the front app and window title attached, says "Sent to the door", and steps back. Quick project questions ("what is Ahorita's MRR") go to the quick lane. Replies come back through talk-back, and the card holds the detail. "What is the door waiting on?" reads the cards that need you. Mac Pushkin never codes, and approving a card needs a yes.

## Memory of the conversation

- **Session.** The last turns stay in the warm session, with what was shown and done, so "that one", "send it to her" and "open the second" resolve. It clears after 10 minutes of silence.
- **Log.** Each turn (heard, lane, action, result) is a line in Yap's local history, visible in the existing History window. Audio is not kept.
- **Preferences.** A small local file of aliases and habits ("my standup" is the 3 pm event, "Mum" is a contact, mail means Gmail in Chrome). Added by saying "remember that...", editable in Settings.
- **Long-term memory** stays with the door. Nothing reaches home memory unless the turn was handed over.

## Minimal UI

- **Menu bar.** The existing Yap icon, four states: idle, listening, working, needs a yes. One Pushkin submenu: mute, Talk Back mode, voice, history, settings.
- **Overlay.** One small panel under the menu bar, never a chat window. Line one: what it heard, in gray. Line two: the answer, or the current step. It fades 4 s after the turn. Lists show at most five rows.
- **Confirm state.** The same panel turns orange (Yap's "needs you" color), shows the exact payload (recipient, text, file name), and has one primary button, named after the action ("Send"). Return or "yes" confirms, Esc or "no" cancels. No second button of equal weight.

## Safety

Three tiers, enforced in Swift, not by the model. The gate checks the label and role of the element about to be pressed (English and Spanish) and the key combo about to be sent, so a model fooled by a web page still hits it.

| Tier | Examples | Behaviour |
| --- | --- | --- |
| Look and go | Read, open, switch, scroll, search | Just does it |
| Reversible change | Add event, timer, draft, rename, move | Does it, says so, offers undo |
| Needs a yes | Send, post, publish, submit, delete, trash, empty, approve a card, quit with unsaved work, change system settings, run a terminal command | Prepares everything, stops before the last press, shows the payload, asks |

Rules for the yes: it must be said after the question finished, in your voice window, or pressed. Audio Pushkin itself played, and text on screen, never count. No answer in 15 s is a no. One yes covers one action.

Never, even with a yes: pay or buy (it takes you to the button and you click), type or read out passwords and codes, touch Keychain or password managers, grant itself permissions, or act inside banking sites. Never launches Safari.

**Privacy.** Audio and transcription stay on the Mac. Fast path turns use no model. Chat and AX turns send the transcript and a text snapshot of the front window to Claude through your subscription: the overlay marks those turns with a small cloud glyph, and an app blocklist in Settings keeps named apps out of snapshots entirely.

## 15 scenarios, ranked by daily value

| # | You say | Pushkin does | Lane |
| --- | --- | --- | --- |
| 1 | "Do I have any meetings?" then "Open the next one." | "Two. Standup in 40 minutes, then the clinic at 5." Then opens the Meet link in Chrome: "Opening standup." | Fast |
| 2 | "Open T3." / "Switch to Chrome." | The app comes forward. No speech. | Fast |
| 3 | "Tell the door to fix the paywall spacing on short screens." | Sends it with context. "Sent to the door." | Door |
| 4 | "What is the door waiting on me for?" | "Three cards. The top one is the Ahorita deploy." List in the overlay. | Quick lane |
| 5 | "Timer, 25 minutes." | "25 minutes." Chime and overlay at the end. | Fast |
| 6 | "Any new mail?" | "Four. Two from the clinic." Senders and subjects in the overlay. | Fast |
| 7 | "Reply to the clinic: Thursday works, I will send the invoice after." | Opens the reply in Gmail, types it, stops. "Send it?" You say yes. "Sent." | Fast, needs a yes |
| 8 | "Message Mum: landing at six." | Compose prefilled, overlay shows the text. "Send it?" | Fast, needs a yes |
| 9 | "Am I free Thursday afternoon?" then "Book the clinic call at 4." | "Free after 2." Then adds it: "Added, Thursday at 4." Undo for 10 s. | Fast |
| 10 | "Open the Ahorita dashboard in Amplitude." | Chrome opens it from your aliases, or the AX agent finds it in history. | Fast, then AX |
| 11 | "Click the second result and scroll to pricing." | Does both, overlay shows each step. Silent. | AX |
| 12 | "Export this as PDF to the clinic folder." | Runs File, Export, picks the folder, saves. "Saved." | AX |
| 13 | "Delete everything in Downloads older than a month." | Selects them in Finder, shows "41 files, 2.3 GB". "Move them to the Trash?" | AX, needs a yes |
| 14 | "What is a good name for a drone light show product?" | Three names spoken in one breath, ten in the overlay. | Chat |
| 15 | "Buy it." (on a checkout page) | Scrolls to the pay button and stops. "That one is yours to click." | AX, never |

## Decisions for the owner

1. Conversation mode ends a turn after 0.7 s of silence. This reverses "no auto send" for short commands only. Say no and the hold key becomes the only fast way in.
2. The hold key: right Option, or another.
3. Whether reading mail and messages aloud is on by default, or overlay only.
