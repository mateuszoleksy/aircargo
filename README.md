# aircargo
On-flight transfer of your files —> a departures-board terminal app with end-to-end encryption.
No accounts, no cloud: computers on the same network find each other, phones join by scanning a QR code.

```
 ✈ AIRCARGO ─ LAN ─ GATE 20FF ─ OSPREY ─ 1 IN AIRSPACE ─ RUNWAY OPEN            00:13:58
┏ ARRIVALS ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┓
┃ FLIGHT  FROM     CARGO                SIZE  TIME      FLT TIME  STATUS                ┃
┃ AC001   KESTREL  boarding.txt         5B    00:13:57  0.0s      ARRIVED               ┃
┃ AC002   KESTREL  flight-recorder.bin  5.7M  ETA 0.4s  1.3s      LANDING ▓▓▓▓▓▓░░  78% ┃
```

# DEMO

<img width="1815" height="1092" alt="Screenshot 2026-12-05 at 16 46 00" src="https://github.com/user-attachments/assets/007cdb0d-7845-4896-878b-964c2dcd3437" />


![DEMO](image-1.png)

## Quick start

```sh
# on every computer on the same Wi-Fi — no server needed
uvx --from git+https://github.com/mateuszoleksy/aircargo aircargo
```

### Install

```sh
uv tool install git+https://github.com/mateuszoleksy/aircargo
aircargo
```

Enter the same **shared secret** everywhere. Your hostname is your callsign.

| Do | How |
|---|---|
| Chat | type and press Enter (or click **>**) |
| Send files | click **📎** and tick files, drag them onto the terminal, or `/send ~/Photos/*.jpg` |
| Add a phone | **F2** → scan the boarding pass → **📎** to send, tap an arrival to save (keep the screen on while transferring) |
| Open a received file | Enter on its row · **F5** opens the downloads folder |
| Colours | **F4** cycles amber / green / blue / white; **Ctrl+P** → *theme* for Textual's built-ins (tokyo-night, nord, dracula, …). Remembered in `~/.config/aircargo/config.json`; `--theme nord` overrides once. Phones mirror the station's colours live; tap the header to pick their own |
| Copy text | drag across the tower with the mouse — it's copied automatically |
| Quit | **F10** or **Ctrl+Q** (land) |

Received files land in `~/Downloads/aircargo/<sender>/`. Each flight shows **TIME** (ETA while in flight,
then the clock time it landed) and **FLT TIME**; the tower logs size and speed.

| Option | Meaning |
|---|---|
| `--peer HOST[:PORT]` | dial a station directly when the network blocks discovery |
| `--relay ws://HOST:8765` | go through a relay instead of the LAN (e.g. across the internet) |
| `aircargo relay --port 8765` | run a relay |
| `--name` · `--downloads` · `--port` · `--no-splash` | callsign · arrivals folder · listen port · skip the take-off screen |
| `AIRCARGO_SECRET` · `AIRCARGO_RELAY` · `AIRCARGO_DOWNLOADS` · `AIRCARGO_THEME` | environment equivalents |

### Docker

Images for amd64 and arm64 are published to `ghcr.io/mateuszoleksy/aircargo` on every push to `main`
(`:latest`) and every `v*` tag (`:1.2.3`). Or build your own with `docker build -t aircargo .`.

```sh
# relay — the best fit for a container: headless, put it on any server
docker run -d --restart unless-stopped -p 8765:8765 ghcr.io/mateuszoleksy/aircargo relay

# station — Linux only; host networking so beacons and phones reach it
docker run -it --network host --hostname kestrel \
  -v ~/Downloads/aircargo:/downloads ghcr.io/mateuszoleksy/aircargo
```

On macOS/Windows Docker runs inside a VM, so LAN discovery and the phone QR code can't reach the
container — run the station with `uvx` there, or point it at a relay with `--relay`.

## How it works

### Topology

On a LAN every station is both server and client and connects directly to every other one.
A phone can't run a server, so it joins as a **guest** of the station whose QR code it scanned;
that station forwards frames between its guests and the mesh (never mesh → mesh, so nothing loops).

```mermaid
flowchart LR
    subgraph LAN["same Wi-Fi · same secret"]
        K["KESTREL<br/>aircargo"]
        O["OSPREY<br/>aircargo"]
        H["HERON<br/>aircargo"]
        P["PHONE<br/>browser guest"]
        K <-->|"WebSocket :47475"| O
        O <--> H
        K <--> H
        P -->|"scan QR → page + WebSocket"| K
    end
    K -.->|"encrypted UDP beacons :47474"| O
```

With `--relay`, stations connect to a relay instead. The relay only forwards frames; it can't read them.

```mermaid
flowchart LR
    K[KESTREL] --> R[("relay<br/>sees room id + ciphertext only")]
    O[OSPREY] --> R
    H[HERON] --> R
```

### Keys

One secret produces both the encryption key and the room id. Only the room id ever leaves the device
(to the relay, or as the multicast group). The phone gets the derived key in the QR code's URL fragment,
which browsers never send over the network.

```mermaid
flowchart LR
    S["shared secret"] --> D["PBKDF2-SHA256<br/>600 000 rounds"]
    D --> K["32-byte key<br/>AES-256-GCM"]
    D --> R["room id<br/>gate · multicast group"]
    K --> Q["QR boarding pass<br/>key in the URL fragment"]
```

### Joining

Whoever hears a beacon dials — so discovery only has to work one way (Android can send multicast but not receive it).
Both sides then prove they hold the key before any frame flows.

```mermaid
sequenceDiagram
    participant K as KESTREL
    participant O as OSPREY
    O-)K: UDP beacon {sid, name, port} — sealed
    K->>O: WebSocket connect
    K->>O: challenge cK
    O->>K: challenge cO
    K->>O: seal(auth, cO)
    O->>K: seal(auth, cK)
    Note over K,O: both proved the key → link up, ✈ ENTERED AIRSPACE
    K->>O: hello every 15 s
```

### A file's flight

Files go to everyone in the room, one after another, in 64 KB chunks.

```mermaid
sequenceDiagram
    participant S as Sender
    participant R as Every station in the room
    Note over S: BOARDING — hash the file (SHA-256)
    S->>R: offer {name, size, sha256}
    loop each 64 KB chunk
        S->>R: chunk i — IN FLIGHT / LANDING ▓▓▓░░ + ETA
    end
    S->>R: done
    Note over R: size + SHA-256 match → ARRIVED<br/>mismatch → DIVERTED (file discarded)
```

### Wire format

```
frame   = nonce(12) ‖ AES-256-GCM( len(4) ‖ JSON header ‖ payload ) ‖ tag(16)      AAD "aircargo/v1"
header  = {"t": "hello|chat|offer|chunk|done|cancel|bye", "sid": …, "from": …, …}
```

The phone page speaks the same format using the vendored [@noble](https://github.com/paulmillr/noble-ciphers)
libraries (WebCrypto is unavailable on plain-http LAN pages).

## Security

| Protected | How |
|---|---|
| File contents, names, chat, callsigns | AES-256-GCM end to end; the relay sees ciphertext only |
| Tampering | every frame authenticated; every file SHA-256 verified on arrival |
| Joining | requires the secret (LAN: mutual challenge-response; relay: frames don't decrypt) |
| Discovery | beacons are encrypted — strangers can't tell a room exists |

| Not protected | What it means |
|---|---|
| Weak secrets | a captured frame lets an attacker guess offline — use 4+ random words |
| Room members | everyone in the room is equally trusted: files auto-save, callsigns can be spoofed |
| Forward secrecy | if the secret leaks, recorded traffic can be decrypted |
| Replay | an eavesdropper can resend old frames (not read or alter them) |
| Phone page | served over plain HTTP — someone on the same Wi-Fi could tamper with it; the QR code is the full key |
| Metadata | IPs, timing and sizes are visible; the relay sees the room id |

Not audited. Fine for your own devices on your own network; don't rely on it against a determined attacker.

## Project layout

| Path | Role |
|---|---|
| `src/aircargo/cli.py` | command line |
| `src/aircargo/app.py` | Textual TUI: board, take-off screen, QR boarding pass |
| `src/aircargo/session.py` | protocol: links, handshake, forwarding, file transfer, HTTP for the phone page |
| `src/aircargo/discovery.py` | encrypted UDP beacons |
| `src/aircargo/crypto.py` | key derivation, frame sealing |
| `src/aircargo/config.py` | remembered preferences (theme) |
| `src/aircargo/relay.py` | optional relay |
| `src/aircargo/art.py` | take-off screen drawing |
| `src/aircargo/web/` | phone page + vendored crypto (`scripts/build-noble.sh` rebuilds it) |
| `Dockerfile` | one image: `aircargo relay` or a station |
| `.github/workflows/docker.yml` | builds and pushes the image to ghcr.io |


# Disclaimer
This project aims for localhost only
