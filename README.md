# Tablo → Plex Live TV bridge

Makes a Tablo (legacy local API, gen 1–3, port 8885) show up in **Plex Live TV & DVR** as a
network tuner, with a full program guide built from the Tablo's own guide data. This bridge also works with
Jellyfin and probably works with Emby, though Emby has not been tested. It can also copy new
Tablo recordings into Plex libraries, with deletes kept in sync both ways.

## How it works

Plex removed its channel/plugin framework years ago, and Live TV only accepts tuners that look like
an **HDHomeRun**. This bridge is a small server that pretends to be one:

| Endpoint | Purpose |
|---|---|
| `/discover.json`, `/lineup_status.json`, `/lineup.json`, `/device.xml` | HDHomeRun emulation Plex uses to find the tuner and its channels |
| `/auto/v<major>.<minor>` | Live stream for one channel (e.g. `/auto/v6.1`) |
| `/xmltv.xml` | XMLTV guide (~2 weeks, with descriptions, genres, episode numbers, artwork) |
| `/lineup.post?scan=start` | Plex's **Scan channels** button (see below) |
| `/status.json` | Diagnostics: Tablo info, tuner usage, active streams, recording sync |
| UDP 65001, UDP 1900 | Auto-discovery: HDHomeRun's own discovery protocol, and SSDP/UPnP |

To play a channel, the bridge asks the Tablo to start a live session (`POST /guide/channels/{id}/watch`),
sends keepalives to it (`POST /player/sessions/{token}/keepalive`), ends it when Plex disconnects, and uses `ffmpeg` to repackage the
Tablo's HLS stream as MPEG-TS for Plex. Nothing is re-encoded (H.264 + AC3 pass straight through).
The tuner count is the Tablo's own (4 here). If every tuner is busy, or the Tablo can't get a signal
lock, the bridge answers `503` the same way a real HDHomeRun does.

**Auto-discovery.** The bridge answers HDHomeRun discovery broadcasts (UDP 65001) and SSDP searches
(UDP 1900), so Plex can find it without a typed-in address. Its device ID is derived from the Tablo's serial
number and passes the HDHomeRun ID checksum, so it stays the same across restarts and rebuilds.

**Channel scan.** Plex's **Scan channels** re-reads the Tablo's channel list and then rebuilds the guide,
so new channels get listings. It doesn't rescan the antenna, which would change the Tablo's own lineup. To
pick up new stations, run a channel scan in the Tablo app first, then scan in Plex. The bridge also re-reads
the channel list on its own every 30 minutes.

**Channel logos.** Legacy Tablos don't provide channel logos, so the guide takes them from the open-source
[tv-logos](https://github.com/tv-logo/tv-logos) collection, served by jsDelivr and pinned to one version
so files can't change or disappear. For each channel the bridge uses, in order:

1. your override, if you've set one (see below);
2. the station's own logo, matched by call sign (e.g. WABC-DT → "ABC 7 WABC");
3. the network or subchannel logo (e.g. NBC, PBS, MeTV, Bounce).

To change one, make a JSON file keyed by channel number or call sign, with an image URL or `"none"`, and set
`LOGOS_FILE` to its path:

```json
{"7.1": "https://example.com/abc.png", "WABC": "none"}
```

Plex picks up logo changes when it next refreshes the guide (**Settings → Live TV & DVR → (the tuner) →
Refresh guide**).

When Plex's DVR records, it does the recording itself (to its own library), using the Tablo as the tuner.
Recordings made by the Tablo itself are handled by the optional [recording sync](#tablo-recordings-in-plex).
Nothing in this bridge changes the Tablo's schedules or channels.

## Tablo recordings in Plex

Plex can only show recordings that exist as files in a library, so if `RECORDINGS_DIR` is set the bridge
**copies** Tablo recordings there:

```
<RECORDINGS_DIR>/
├── TV Shows/My Show/Season 02/My Show - S02E04 - Episode Title.mkv
├── TV Shows/The News/Season 2026/The News - 2026-11-24.mkv      (no episode number: date-based)
├── Movies/Fort Apache (1948)/Fort Apache (1948).mkv
└── .tablo-sync/            sync state and partial copies (hidden from Plex)
```

- **New recordings only.** On its first run the bridge notes every recording already on the Tablo and
  leaves those alone. After that, each recording is copied once the Tablo marks it finished. Failed
  recordings are skipped.
- **Copies are exact.** Video and audio are copied without re-encoding into `.mkv`. A copy only appears in 
  the library once it's complete and its length checks out. The Tablo's watched status isn't changed.
- **Deletes sync both ways**, but only for files the bridge copied:
  - Deleting a copied episode or movie in Plex deletes that recording on the Tablo.
  - Deleting a recording on the Tablo (by hand or by the Tablo's auto-delete) deletes the Plex copy.
- **Safeguards.** A file must be missing on two sync passes in a row (5–10 minutes) before its Tablo recording
  is deleted, so a moved or briefly missing file is safe. **Protected** Tablo recordings are never deleted.
  Only single recordings are ever deleted, never a whole series. Nothing is deleted when the Tablo's drive
  isn't ready or it reports no recordings. If one pass would delete more than `RECORDINGS_MAX_DELETES` (5), or
  finds *every* copy (or every copied recording) gone at once, it deletes nothing and logs an error instead.
- **Don't rename or move the copies.** To the bridge, a renamed file looks deleted, and its Tablo recording
  would be deleted. Plex doesn't rename files, so this only matters if you do it by hand.
- **Disk space.** Each copy is the full recording (about 1 GB per 30 minutes of 720p, 2 GB of 1080p). The
  Tablo's copy stays until you delete one side.
- **Disabling this feature** Don't set --recordings-dir empty on the command line, or leave RECORDINGS_DIR blank 
  in the docker-compose.yml file.

To set it up in Plex:

1. Add a **TV Shows** library pointing at `<RECORDINGS_DIR>/TV Shows`, and a **Movies** library pointing at
   `<RECORDINGS_DIR>/Movies`. Create the two folders first.
2. Turn on **Settings → Library → Allow media deletion**, so you can delete from Plex.
3. Optionally, turn on **Scan my library automatically** so new copies show up without a manual scan.
4. Plex needs permission to delete files in the folder (see the Synology notes below).

**Note:** This works best if the bridge is running on the same machine that Plex is running on.

## Requirements

- Python 3.9+ (standard library only)
- `ffmpeg` on PATH
- The bridge host must be able to reach the Tablo, and the Plex server must be able to reach the bridge.

## Run

```bash
python3 -m tablo_bridge --tablo <tablo-ip-address>
```

Options (each also has an environment variable):

| Flag | Env | Default |
|---|---|---|
| `--tablo` | `TABLO_HOST` | required |
| `--port` | `BRIDGE_PORT` | `5004` |
| `--advertise-host` | `BRIDGE_ADVERTISE_HOST` | auto-detected LAN IP. Set this if Plex reaches the bridge at a different address |
| `--guide-hours` | `GUIDE_REFRESH_HOURS` | `6` |
| `--xmltv-file` | `XMLTV_FILE` | off. Also writes the guide to a file |
| `--recordings-dir` | `RECORDINGS_DIR` | off. Folder to copy new Tablo recordings into |
| `--recordings-interval` | `RECORDINGS_INTERVAL_MINUTES` | `5` |
| `--recordings-max-deletes` | `RECORDINGS_MAX_DELETES` | `5`. Most deletes one sync pass may make |
| `--no-delete-sync` | `RECORDINGS_DELETE_SYNC=false` | deletes sync both ways. Set to copy only |
| | `UMASK` | `002`. Copies are group-writable so Plex can delete them |
| | `TZ` | system time zone. Used for date-based episode names |
| `--no-discovery` | `DISCOVERY=false` | discovery on. Set to stop answering on UDP 65001 and 1900 |
| `--no-logos` | `LOGOS=false` | logos on. Set to leave channel logos out of the guide |
| `--logos-file` | `LOGOS_FILE` | none. JSON of per-channel logo overrides |
| `--device-id` | `DEVICE_ID` | derived from the Tablo. 8 hex digits. Must pass the HDHomeRun checksum (the log suggests a valid one if not) |
| `--ffmpeg` | `FFMPEG` | `ffmpeg` |
| `-v` | | verbose logging |

The first guide build takes about 90 seconds, because it reads thousands of airings from the Tablo.

## Run with Docker

On the Plex server, copy this folder over, edit `TABLO_HOST` in `docker-compose.yml`, then:

```bash
docker compose up -d --build
```

The compose file uses **host networking**. That way the bridge advertises the server's real LAN IP to
Plex, and port 5004 is open on the host.

The image holds only Python and ffmpeg. The code isn't built in: the compose file mounts `./tablo_bridge`
into the container read-only, so the container always runs the files in this folder. To update, replace the
files in `tablo_bridge/` and run `docker compose restart`. Rebuild (`--build`) only when the `Dockerfile`
changes. If the mount is missing, the container stops at once with `No module named tablo_bridge`.

Without Compose:

```bash
docker build -t tablo-bridge .
```

```bash
docker run -d --name tablo-bridge --restart unless-stopped --init --network host -e TABLO_HOST=<tablo-ip-address> -e TZ=America/New_York -e RECORDINGS_DIR=/recordings -v "$PWD/tablo_bridge:/app/tablo_bridge:ro" -v /path/to/DVR:/recordings tablo-bridge
```

Leave out `RECORDINGS_DIR` and the `/recordings` volume (or remove `RECORDINGS_DIR` and the `/recordings` volume line
from `docker-compose.yml`) for live TV only. Run `docker run` from this folder, so that `$PWD/tablo_bridge` is the
code; after updating the files, `docker restart tablo-bridge`.

If you can't use host networking (Docker Desktop on Windows/macOS, for example), publish the port and tell the
bridge the address Plex should use. Discovery broadcasts don't reach a container without host networking,
so enter the address in Plex manually:

```bash
docker run -d --name tablo-bridge --restart unless-stopped --init -p 5004:5004 -e TABLO_HOST=<tablo-ip-address> -e BRIDGE_ADVERTISE_HOST=<plex-server-lan-ip> -v "$PWD/tablo_bridge:/app/tablo_bridge:ro" tablo-bridge
```

Logs: `docker logs -f tablo-bridge`.

## Run on a Synology NAS (Container Manager)

Needs DSM 7.2 or later. Container Manager's **Project** feature reads `docker-compose.yml` and builds the image
on the NAS. It works on both Intel and ARM models.

1. In **File Station**, create `/docker/tablo-bridge` (on disk, `/volume1/docker/tablo-bridge`) and upload the
   project into it:

   ```
   /volume1/docker/tablo-bridge/
   ├── .dockerignore
   ├── Dockerfile
   ├── docker-compose.yml
   └── tablo_bridge/
       ├── __init__.py
       ├── __main__.py
       ├── discovery.py
       ├── guide.py
       ├── logos.py
       ├── recordings.py
       ├── server.py
       └── tablo.py
   ```

   File Station hides dot-files, so `.dockerignore` may not appear after upload. The build works without it.
   `tests/` is optional.
2. For recording sync, create the folder the copies go in: `/video/DVR` by default (`/volume1/video/DVR`
   on disk), with `TV Shows` and `Movies` folders inside. Then, in **Control Panel → Shared Folder → video →
   Edit → Permissions**, choose **System internal user** from the drop-down and give **PlexMediaServer**
   **Read/Write**, so Plex can delete copies. For live TV only, remove `RECORDINGS_DIR` and the `/recordings` volume
   line from the compose file instead. Keep the `./tablo_bridge` line.
3. Check `TABLO_HOST`, `TZ` and the volume path in `docker-compose.yml` (you can also edit them in the next step).
4. **Container Manager → Project → Create**:
   - **Project name:** `tablo-bridge`
   - **Path:** `/docker/tablo-bridge`
   - **Source:** "Use existing docker-compose.yml"
   - Skip the Web Station / web portal page, then click **Done**. The first build takes a few minutes, then the
     container starts.
5. Check it in **Container → tablo-bridge → Log**. You should see
   `listening on 0.0.0.0:5004 (advertised as http://<NAS-IP>:5004)`, and about 90 seconds later `Guide built`.
   With recording sync on, you'll also see `Recording sync initialised: N existing recordings left on the
   Tablo only`. `http://<NAS-IP>:5004/discover.json` should open in a browser.
6. Add it to Plex using the NAS IP (see below). This works whether Plex is the Synology package or a container.
   For recordings, add the libraries described in [Tablo recordings in Plex](#tablo-recordings-in-plex), using
   `/volume1/video/DVR/TV Shows` and `/volume1/video/DVR/Movies`.

Notes:

- **Firewall:** if the DSM firewall is on (Control Panel → Security → Firewall), allow TCP 5004, UDP 65001 and
  UDP 1900 from your LAN.
- **Discovery and port 1900:** DSM and Plex can also use UDP 1900. The bridge shares the port where the system
  allows it. If it can't, the log says `SSDP discovery disabled` and HDHomeRun discovery on UDP 65001 still works.
- **Port:** stock DSM doesn't use 5004 (DSM is on 5000/5001). If another app does, set `BRIDGE_PORT` in the
  compose file.
- **Several network ports:** if the advertised IP in the log isn't the one Plex uses, set
  `BRIDGE_ADVERTISE_HOST` in the compose file.
- **Container user:** the compose file runs the container as root (`user: "0:0"`) so it can write to the
  shared folder. To use a DSM account instead, set `user:` to its `UID:GID` (run `id` over SSH) and give that
  account Read/Write on the folder.
- **Recording copies fail with "Permission denied":** the container can't write to the folder. See the
  container user note above.
- **Plex can't delete a copy:** PlexMediaServer is missing Read/Write on the shared folder (step 2).
- **Updating:** upload the changed files over the old ones, then **Project → tablo-bridge → Action → Stop**, then **Start**.
  No rebuild is needed: the image doesn't contain the code, and the compose file mounts `tablo_bridge/` into
  the container, so it always runs the files in the folder. Build again only when the `Dockerfile` changes.
  To check what's running, use the container's terminal: `ls -l /app/tablo_bridge/` should show the same
  file sizes as the folder.

## Set up in Plex

1. Plex Web → **Settings → Live TV & DVR → Set Up Plex DVR**.
2. Plex should find the bridge on its own (shown as **Tablo Library Tablo**). If it doesn't, click
   **"Don't see your HDHomeRun device? Enter its network address manually"** and enter `<bridge-ip>:5004`,
   e.g. `192.168.0.143:5004`.
3. Continue. Plex will list the Tablo channels.
4. When asked for a guide, choose **"Have an XMLTV guide on your server? Click here to use it"** and enter
   `http://<bridge-ip>:5004/xmltv.xml`.
5. Plex should match the channels automatically (the XMLTV channel IDs are the same `6.1`-style numbers as the lineup).
   Finish setup. Live TV then appears in the Plex sidebar.

Later, **Settings → Live TV & DVR → (the tuner) → Scan channels** picks up channel changes made on the Tablo. Reminder: 
Channel scan on Plex/Jellyfin/Emby only fetches the active channels on the Tablo. It does not trigger a whole antenna rescan.
That would have to be done through the Tablo UI.

## Tests

```bash
python3 -m unittest -v tests.test_guide tests.test_recordings tests.test_discovery tests.test_logos
```

The recording, discovery and logo tests use fake data and never contact or delete anything on a real one. They need `ffmpeg`.

## Known limitations

- **Tuner release takes ~30 s.** When Plex stops a stream, the bridge ends the Tablo player session
  (`DELETE /player/sessions/{token}`). Even so, the Tablo
  keeps the tuner for about 30 seconds after video stops flowing, the same as if the session had just been
  abandoned. Quickly flipping through 4+ channels can briefly use up all the tuners.
- **Legacy API only.** Tablo 4th-gen devices use a different, cloud-authenticated API and are not supported.
- **Recordings already on the Tablo aren't copied.** Only ones that finish after the first run are.
- **Recording deletes have not been tried on a real Tablo.** They use the documented
  `DELETE /recordings/.../<id>` call and are covered by tests against a fake Tablo. Watch the log the first
  time you delete something.
- **Logos are network-level for most channels.** The collection only has station logos for some stations.
  Its only CBS logo is white, which shows on Plex's default dark theme but not on a light one. Use
  `LOGOS_FILE` to replace any you don't like.
- **Logos need internet access** for the station list when the guide is built, and for Plex to download
  the images. Without it, the guide falls back to network logos or none.
- Channels report `no_signal_lock` (503) when reception is poor. That error comes from the Tablo, not the bridge.
