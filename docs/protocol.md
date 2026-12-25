# Psycho TV protocol, version 1

How a Psycho TV (an Android TV launcher) and Home Assistant talk to each other on the home network. "TV" is the launcher, "HA" is the `psychotv` integration.

- Plain HTTP on the home network. Requests and answers are **signed, not encrypted**: nobody without the key can send, change or repeat a message, but someone listening on the network can read them.
- JSON bodies are UTF-8. No JSON body is larger than 64 KiB; the picture from `GET /art.jpg` is at most 2 MiB. Unknown fields are ignored.
- The TV listens on TCP port **8765**, only while its pairing screen is open and after it is paired.
- A TV has one connection at a time.

## Test vectors

`protocol-vectors.json` holds example keys, signatures and answers. Both sides must reproduce it exactly in an automatic test.

## Discovery

The TV announces `_psychotv._tcp.local.` on port 8765 while the pairing screen is open, and all the time once paired (so HA can follow a new address). TXT records:

| Key | Value |
| --- | --- |
| `id` | the TV's id: 32 lower-case hex characters, random, made once per TV |
| `name` | the TV's name, at most 60 bytes of UTF-8 |
| `v` | `1` |
| `pairing` | `1` while the pairing screen is open, otherwise `0` |

Announcements are not proof of anything: any device can send them. HA must
- ask the user before connecting to a discovered TV, and use `id` as the unique id, never the address;
- for a TV that is already paired, accept a new address only after a signed `GET /v1/hello` to that address gave a correctly signed answer with the same `id`. The old address stays until then.

## Pairing

The TV shows a code of 7 characters from `acdefhjkmnprtwxy3467`, for at most 5 minutes. Before use, both sides normalize it: lower case, only the characters of that alphabet kept.

Both pairing calls are accepted only while the pairing screen is open, only from a site-local or link-local address, and never from the TV itself. Otherwise the TV answers 403.

**1. `POST /v1/pair/start`** (not signed)

    {"v": 1, "ha_pub": "<base64>"}

    200 {"v": 1, "id": "...", "name": "...", "session": "<32 hex>", "tv_pub": "<base64>"}

`ha_pub` and `tv_pub` are new P-256 public keys for this pairing only, as uncompressed points (65 bytes, first byte 04), standard base64 with padding. Each side must check that the other's point is on the curve. HA stops if `id` is not the id it discovered. A session works for one `finish`, for 60 seconds; the TV keeps at most 4 (the oldest goes first). HA asks the user for the code before `start`, so the two calls follow each other at once.

**2. Both sides compute the key**

    transcript = SHA-256( "psychotv-pair-v1" 0x00 id 0x00 session 0x00 ha_pub_bytes tv_pub_bytes )
    Z          = ECDH shared secret (32 bytes, the x coordinate)
    P          = PBKDF2-HMAC-SHA256( password = code, salt = transcript, iterations = 100000, 32 bytes )
    root       = HKDF-SHA256( ikm = Z, salt = P, info = "psychotv-root-v1" transcript, 32 bytes )
    key_ha     = HMAC-SHA256( root, "ha-to-tv" )     signs what HA sends: its requests and its answers
    key_tv     = HMAC-SHA256( root, "tv-to-ha" )     signs what the TV sends: its requests and its answers

Texts are ASCII without a terminating zero; `0x00` is one zero byte; `id` and `session` are their hex text.

**3. `POST /v1/pair/finish?session=<session>`** (signed by HA as below, with the new key)

    {"ha_name": "...", "ha_url": "http://<address>:8123", "webhook_id": "<64 hex>"}

    200 {"ok": true}   (signed by the TV)

A correct signature proves that HA knows the code; the signed answer proves it for the TV. HA must check the answer's signature and wait at most 15 seconds, and must not save anything otherwise. `ha_url` is `http://` or `https://`, a host and an optional port, without a path; the TV answers 400 to anything else.

Only after a correct `finish` does the TV store the key, replace an earlier connection (also one made with the package file) and close the pairing screen. A `finish` with a wrong signature gets 401 and counts as a wrong code: after 5 the code stops working and the TV must show a new one. An unknown or used session gets 404 and does not count. A signed `time` error does not use up the session, so HA can try once more.

`root` (or the two keys) is a secret on both sides: never in logs, diagnostics, exports or backups.

## Signatures

Every request after `start`, in both directions, has these headers:

| Header | Value |
| --- | --- |
| `X-PsychoTV-Time` | sender's time, Unix seconds, decimal |
| `X-PsychoTV-Nonce` | 32 lower-case hex characters, random, new for every request (also for a retry) |
| `X-PsychoTV-Signature` | lower-case hex of the HMAC below |

    HMAC-SHA256( sender's key, "psychotv-req-v1\n" METHOD "\n" TARGET "\n" TIME "\n" NONCE "\n" hex(SHA-256(body)) )

`TARGET` is the path with its query exactly as sent in the request line. For the webhook it is `/api/webhook/<webhook_id>`. An empty body has the SHA-256 of nothing.

Answers to a request with a correct signature are signed too, whatever their status:

    X-PsychoTV-Time, X-PsychoTV-Signature
    HMAC-SHA256( answering side's key, "psychotv-res-v1\n" STATUS "\n" TIME "\n" NONCE OF THE REQUEST "\n" hex(SHA-256(body)) )

The receiver checks, in this order, and compares signatures in constant time:
1. Headers missing or malformed, or a wrong signature: `401`, **not** signed. Nothing else is said and nothing in the body is used.
2. Time more than 300 seconds from its own clock: `401` signed, body `{"error": "time"}`. `X-PsychoTV-Time` holds its own time.
3. Nonce already seen in the last 600 seconds: `401` signed, body `{"error": "repeat"}`. A nonce is also remembered when the time was refused, and until 600 seconds after the later of its arrival and the time in the message, on the receiver's clock: otherwise a refused message could fit once that clock was corrected or caught up.

A sender that gets a correctly signed `time` error may remember the difference between the clocks and try **once** more with a new nonce. The clock of a TV can be wrong after a power cut.

**Times inside a body** (`position_ts`, `ends_at`) are on the sender's own clock, uncorrected, and so is `clock`, which the sender adds to every body that holds such a time: its own Unix time when it made the body. The receiver works with the difference to `clock`, never with its own clock: the age of a position is `clock - position_ts` plus the time since the message arrived, and the sleep timer has `ends_at - clock` seconds left on arrival.

A sender may use the content of an answer only when its signature is correct. An unsigned `401` from the paired TV means that the TV no longer knows this connection: HA asks the user to pair again. No answer at all only means that the TV is off or away.

## HA to TV

All signed. `200 {"ok": true}` unless stated otherwise. Bad body: `400 {"error": "body"}`. Unknown path: `404 {"error": "path"}`.

- **`GET /v1/hello`**: `{"v": 1, "id": "...", "name": "...", "app_version": "1.6.0", "screen_on": true, "overlay": true, "speak": false, "playing": {"state": "idle"}}`. `screen_on`: the TV is in use, not in standby. `overlay`: it may draw cards over other apps. `speak`: reading aloud is turned on. `playing`: what is playing now, with the fields of the `playing` message below except `type` and `screen_on`, `clock` made for this answer; `{"state": "idle"}` when nothing plays. HA uses it as if that message had arrived, so it knows what is playing after a restart. `playing` is missing when the TV could not read its player in time. HA then keeps what it knew, except a `playing` or `buffering` state that no message has confirmed for more than 3 minutes: the TV repeats `playing` every minute and `buffering` does not last that long, so it counts as `idle`.
- **`POST /v1/update`** with `{"ha_name", "ha_url"}` (rules as in `finish`): HA's name or address changed. The TV uses the new one from now on. HA sends it when what it told the TV last is no longer right.
- **`POST /v1/unpair`** with `{}`: HA removed the TV. The TV answers, then forgets the key.
- **`POST /notify`**: a card over any app. `{"title", "message", "image": "http(s)://...", "duration": 10, "speak": true or "text", "actions": [{"id", "label"}]}`. Title or message is needed. At most 120 / 500 characters, 3 to 120 seconds, two actions (id 32, label 24 characters). The picture is fetched by the TV from its address, without a signature, 8 MB at most. `503 {"error": "overlay"}` when the TV may not draw over other apps.
- **`POST /status`**: a chip in the top bar. `{"id", "text", "level": "ok|warn|alert"}`. Empty text removes it. At most 4 chips, 40 characters. Hidden 40 minutes after the last update, so HA repeats it.
- **`POST /media`**: `{"action": "play|pause|play_pause|stop|next|previous|seek|forward|rewind", "position": 0, "seconds": 10}`. `409 {"error": "nothing playing"}` when nothing plays.
- **`POST /home`**: the whole Home panel, each time: `{"items": [{"id", "name", "kind": "climate|switch|light|cover|info", "on": true, "text", "level": "ok|warn|alert", "icon"}], "sleep": {"ends_at": 0}, "clock": 1766620800}`. At most 12 items; id 32, name 40, text 80 characters. `icon` is optional: `climate switch light cover info lamp pc tv fan plug door boiler thermometer`. `light` means dimmable; a light that is only on/off is a `switch`. `ends_at`: Unix seconds, 0 = no sleep timer.
  - An item of kind `switch` may have `"buttons": [{"id": "hibernate", "label": "Hibernate", "confirm": true}]`: 1 or 2, id at most 32 and label at most 16 characters. The TV shows them instead of the switch. `confirm` is optional, default false: the TV asks "Sure?" before it sends the press. The field is only there while the buttons are to be shown: HA sends it while the device is on, and leaves it out when it is off or unavailable. The TV then shows the normal switch, and OK turns the device on. A TV that doesn't know the field shows the switch, so `toggle` always works.
- **`GET /art.jpg`**: the picture of what is playing (JPEG, signed like any answer), or 404.

## TV to HA

`POST <ha_url>/api/webhook/<webhook_id>`, signed. HA answers `200 {"ok": true}` (signed), or `400 {"error": "body"}` (signed) for a body it can't read or a type it doesn't know. HA's webhook is reachable from the home network only, and answers a wrong signature with an unsigned `401`.

- **What is playing**: `{"type": "playing", "state": "playing|paused|buffering|idle", "screen_on": true, "app", "app_name", "title", "artist", "album", "duration", "position", "position_ts", "clock", "image", "can_seek", "can_next", "can_previous"}`. Sent on every change and every minute while playing, and when the screen goes on or off. Times are in seconds. With `idle`, the other fields can be missing. `image` is an address, empty, or `local:<version>`: fetch `GET /art.jpg` when the version changes.
- **Commands from the TV**: `{"type": "command", "cmd": ...}`
  - `toggle` `{"id"}`
  - `temp` `{"id", "delta": 1}`: degrees
  - `bright` `{"id", "delta": 20}`: percent
  - `cover` `{"id", "move": "open|stop|close"}`
  - `press` `{"id", "button"}`: a button of an item, by the ids of both. Allowed only for a button that is shown right now, so not when the device is off or unavailable
  - `sleep` `{"minutes": 30}`: 0 turns the timer off
  - `refresh`: send `/home` again
  - `action` `{"id"}`: a button on a card was pressed
  - `test`: send a test card and `/home`
  - HA acts only on ids the user chose, and only in the way their kind allows. For anything else it answers 200, does nothing and sends `/home`, so the TV shows the real state.
- **`{"type": "hello", "id", "name", "app_version", "screen_on"}`**: after pairing and when the TV's app starts. HA answers and sends `/home` and the chips.
- **`{"type": "unpair"}`**: the user disconnected on the TV. HA stops sending and asks the user to pair again or remove the TV. The TV forgets the key at once, whether or not HA answered; when HA missed the message, the TV looks switched off to it, so HA must let the user enter a new code for a known TV at any time.

## What this protects against

- Another device on the network that sends, changes or repeats messages: it lacks the key.
- Someone who listens, also during pairing: they can read messages but do not learn the key.
- Someone in between during pairing, pretending to be the TV: they would have to find the code from HA's signature within 15 seconds; PBKDF2 makes each guess slow.
- Not against: reading the messages on the network, or someone who sees the code on the screen during those 5 minutes.
