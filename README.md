# Coast narration library

The spoken narrations of Coast, served by GitHub Pages at
`https://invertedworld.github.io/coast-narration/narrations.json`, from which the game reads them.

- `narrations.json` is the index: each entry gives the narration's clip, its text, its caption cues, the trigger at
  which it may be played and the conditions on it.
- `clips/` holds the recordings, one MP3 per narration, normalised to −18 LUFS.
- `triggers.json` lists the places and situations the game recognises. It must be kept in step with `NARR_TRIGGERS`
  in the game's `index.html`.
- `tools/narr.py` is the production pipeline: it renders a script with ElevenLabs (voice `fjnwTZkKtQOJaYzGLa6n`),
  times the captions from ElevenLabs' character alignment, records the proposed trigger and conditions, and deploys
  approved narrations by committing them here and pushing.
- `staging/` holds rendered narrations awaiting approval. It is not tracked and is never published.

## Index entry

| Field | Meaning |
|---|---|
| `id` | Unique name; the clip is `clips/<id>.mp3`. |
| `trigger` | One of the triggers in `triggers.json`. |
| `text` | The whole text spoken. |
| `cues` | Caption phrases, each with its start `t` and end `e` in seconds from the start of the clip. |
| `duration` | Length of the clip in seconds. |
| `priority` | Of the narrations whose trigger holds, the one with the highest priority is chosen. Default 0. |
| `once` | Whether the narration is heard only once. Default true. |
| `again` | For a narration that may repeat, the minutes that must pass before it is heard again. Default 60. |
| `when` | Further conditions: `night` (true or false), `hours` ([from, to] on the island's clock), `minPlayMinutes`, `after` (ids already heard). |
| `note` | Why the narration was placed where it is. The game ignores it. |

`gap` at the top level is the least number of seconds between the end of one narration and the start of the next
(the narration on arrival excepted).

## Pipeline

```
tools/narr.py render  arrival-01 --text "I find myself in a place familiar yet somehow unreal."
tools/narr.py propose arrival-01 --trigger arrive --priority 10 --note "The first words the player hears."
tools/narr.py play    arrival-01
tools/narr.py deploy  arrival-01
tools/narr.py list | check | retract <id>
```
