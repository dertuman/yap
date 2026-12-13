# Product

<!-- impeccable:product-schema 1 -->

Scope: the Call Copilot command center (`callpilot/ui`), the web surface Yap opens during a call. Written from the repository and the redesign request of 2026-11-12, without an interview. Facts marked (inferred) were not confirmed by the owner.

## Platform

web

## Users

Alex, a solo developer who sells and builds software for clients (clinics, small businesses), on a live voice or video call in Mexican Spanish and English, often mixed. The command center sits in a window beside the call. He glances at it for a second or two at a time while talking, and decides with one key. After the call, and days later, he comes back to find what was agreed.

## Product Purpose

Turn a live call into work without taking notes. Yap captures both sides locally, transcribes with local Whisper, a brain pass groups the transcript into topics and raises a checkpoint whenever something is decided. Each checkpoint is approved or skipped mid-call. Approved agent tasks open a chat in T3 Code and run while the call continues. Decisions and personal to-dos ride in an end-of-call recap that records the call in memory. Success: by the time the call ends, the agreed work is already running and nothing agreed is lost.

## Positioning

The transcript never leaves the machine as audio, and the output is not a summary: it is approved work, dispatched to coding agents during the call, with the decision that caused it attached.

## Operating Context

- Opened by the Yap menu bar app, served from `callpilot/server.mjs` on 127.0.0.1.
- Used on a laptop or second monitor next to Meet, Zoom or WhatsApp. Attention is on the other person (inferred).
- A floating panel in Yap shows the newest pending checkpoint with Go and Skip, so the web surface is the full record and control room, not the only way to answer.
- Past calls are stored as `call.json` plus `transcript.md` under `~/Library/Application Support/Yap/calls`.

## Capabilities and Constraints

- Two speakers only: "me" (mic) and "them" (system audio, any number of people, not separated).
- Transcription is machine made and error prone, bilingual.
- Checkpoint kinds: agent (dispatched to T3 Code), note (decision kept), human (to-do for Alex). Statuses: pending, sending, queued, running, done, failed, skipped, kept, superseded.
- Topics ("islands") are open or concluded, each with a summary and up to five points.
- Mood per side is a score from -1 to 1 with a one or two word label, plus a one-line note.
- No build step, no framework, no network assets: plain HTML, CSS and ES modules served by a dependency-free Node server.
- Yap's Swift side reads `/api/state` and posts to `/api/audio`, `/api/capture`, `/api/calls/start|end`, `/api/checkpoints/:id/go|skip`. Those contracts must not change.

## Brand Commitments

- Name: Yap, Call Copilot. Mark: `callpilot/ui/logo.svg` (orange speech bubble).
- Copy in a plain register. No emoji, no em dashes, no decorative labels.

## Evidence on Hand

- Six recorded calls in the data folder, all from the scripted clinic simulation (`callpilot/simulate.mjs`). No real client call recorded yet.

## Product Principles

1. One glance, one key. Anything that needs a decision is readable in under two seconds and answerable without the mouse.
2. The call is the timeline. Everything hangs off when it was said, and every claim links back to the words that caused it.
3. Nothing agreed is lost. Skipped, replaced and failed items stay visible and recoverable.
4. Quiet until it matters. The surface stays still while people talk and moves only when state changes.
5. Local and honest. Machine transcription is shown as what it is, and the pipeline's health is always visible.

## Semantic color

Color describes the user's next step, with text and icons carrying the same meaning:

- Orange: a pending decision or an unfinished personal to-do needs the user.
- Blue: a task is sending, queued or running; processing is in progress.
- Green: an agreement is recorded, a bookmark is saved, or work is complete.
- Red: a failure needs repair. Live capture retains the conventional red recording indicator, explicitly labelled On air.
- Gray: skipped, replaced, or informational content without an active action.

Item kind (agent task, decision, personal to-do) is shown with its name and icon rather than another competing color palette. Topics derive their color from related decisions: failure, then user attention, then running work, then recorded/completed work. A concluded discussion alone does not imply work is done. Its summary and linked outcomes explain what happened.
