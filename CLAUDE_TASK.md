# Uppdrag: GoPro Max → Street View — automatiserad pipeline

## Mål
Bygg en körbar pipeline som tar en rå `.360`-fil från en GoPro Max och
publicerar den som en "blå linje" på Google Street View, helt utan manuella
steg. En `.360` (+ ev. extern GPX) läggs i en mapp → sekvensen dyker upp på
Maps efter Googles processing (~1–3 dygn).

Körmiljö: Ubuntu (Docker) på en hemmaserver. Föredra container-baserad körning.
Vibe-coder-vänligt: tydlig CLI, bra loggning, lätt att felsöka.

**Ej i scope:** GoPro Labs-firmware (capture-side). Anta vanliga `.360`-filer
inspelade i standard videoläge. Stötta gärna även `.360` med inbäddad GPMF-GPS
*och* separat GPX-input (extern logger), användaren väljer.

## Befintliga moduler (redan skrivna — bygg vidare, skriv inte om)
- `gpx_validate.py` — GPS-gap-gate: överlapps-koll (video vs GPX via ffprobe),
  segmentering vid stora gap, linjär interpolation av små gap, en GPX per
  segment. Trösklar: `MAX_INTERVAL=4`, `SPLIT_THRESHOLD=15`.
- `nadir.py` — nadir-logga: `apply_nadir_video()` (platt overlay, mappar igenom
  datatrömmen) och `apply_nadir_frame()` (polär-warpad via ImageMagick DePolar).
- `pipeline_example.py` — wiring-skiss med placeholders för stegen nedan.

## Steg att implementera

### 1. Stitch: `.360` (EAC) → equirektangulär
- Använd `max2sphere` (trek-view) eller gopromax ffmpeg-fork.
- **Kritiskt:** detektera videoström-index med `ffprobe`, hårdkoda inte.
  I TimeWarp saknas audiospår → telemetri/video-strömmar förskjuts
  (video 0:0+0:4 istf 0:0+0:5; gpmd flyttar sig). Hantera båda fallen.
- Bevara GPMF-datatrömmen genom hela kedjan (`-copy_unknown -map 0:<gpmd>`).

### 2. Sampla frames per *distans* (inte per tid)
- En frame var N:e meter (default 3 m), beräknat från GPX/GPMF-positioner.
- Hanterar varierande fart och stopp → jämn punktspacing → snyggare blå linje.
- Referens: `Matsemann/matsemanns-streetview-tools` (gör exakt detta).

### 3. Nadir (om logga angiven)
- Per-frame med `apply_nadir_frame()` efter sampling, före repack.
- DePolar-orienteringen kan behöva en flip/rotate — gör den justerbar.

### 4. Repack frames → equirektangulär mp4
- Lägg till spherical-metadata (`spatial-media` eller ffmpeg) så filen läses
  som 360.

### 5. Telemetri-leverans (välj en, CAMM föredras)
- **CAMM-spår i mp4** (bäst): självbärande fil, `gpsSource=CAMERA_MOTION_METADATA_TRACK`,
  ingen rawGpsTimeline behövs, sekvensen går direkt till PROCESSING.
- **Fallback:** `rawGpsTimeline` (från segment-GPX) + `captureTimeOverride`
  = första GPX-timestamp.

### 6. GPS-gate
- Kör `gpx_validate.prepare(video, gpx, out)` → en upload-klar GPX/segment.
- Avbryt och logga tydligt om ett segment fortfarande har gap >5 s.

### 7. Upload: Street View Publish API
- `photoSequence:startUpload` → ladda upp video till `uploadUrl` → `photoSequence:create`
  (inputType=VIDEO).
- OAuth2, scope `https://www.googleapis.com/auth/streetviewpublish`.
- Engångs-interaktiv auth → spara refresh-token → tyst förnyelse sen.
- Kräver Google Cloud-projekt med API:t aktiverat. Dokumentera setup i README.

### 8. Status-poll
- `GetPhotoSequence` tills `PROCESSED` / `FAILED`. Logga `failureReason`
  (GPS_DATA_GAP, NO_OVERLAP_GPS, NOT_OUTDOORS, INSUFFICIENT_GPS).
- Persistera sekvens-ID → status i en liten SQLite/JSON så omstart funkar.

### 9. Orkestrering
- Watch-mapp (watchdog/inotify) → kör hela kedjan per ny `.360`.
- Idempotent: redan bearbetade filer hoppas över. Allt under `try/except`
  med per-fil-logg.
- Docker: en image med ffmpeg + exiftool + imagemagick v7 + max2sphere byggt.
  Compose-fil med volym-mount för in/ut-mappar.

## Referens att forka/läsa (gör inte allt från noll)
- `trek-view/gopro2gsv` — Apache 2.0, har `.360 → max2sphere → frames → video`
  + Publish API-upload + `--refresh_upload_status`. **Varning:** stöder inte
  TimeWarp/timelapse; litet projekt. Bra utgångspunkt, men läs koden.
- `trek-view/max2sphere` — EAC→equirektangulär stitching.
- `Matsemann/matsemanns-streetview-tools` — distansbaserad sampling + nadir + EXIF/XMP.

## Hårda regler / fallgropar (testa mot dessa)
- GPS-gap >5 s → hela sekvensen FAILED. Gate före upload.
- Video/GPX-tid måste överlappa, annars NO_OVERLAP_GPS (ofta tidszons-bugg).
- Hela sekvensen faller om *en* frame underkänns (inomhus, GPS-glapp) — filtrera
  dåliga frames innan packning.
- TimeWarp: ström-index skiftar, samt frame-extraktion kräver egen logik
  (gopro2gsv stöder det inte — om TimeWarp ska in måste det implementeras).
- Filstorleks-/upload-tak finns; chaptering (>4 GB) ger flera `.360`-segment
  som måste slås ihop med bevarad telemetri innan stitch.

## Acceptanskriterier
1. `docker compose up` + lägg en `.360` i in-mappen → loggar visar varje steg.
2. En sekvens med ett konstgjort 8 s-gap → korrekt antingen interpolerad
   (<5 s) eller splittad, aldrig uppladdad med gap >5 s.
3. En fil med medvetet feltidszonad GPX → stoppas av `check_overlap()` före
   upload, inte av Google 3 dygn senare.
4. Nadir-logga hamnar rund och rättvänd i en 360-spelare.
5. Upload når PROCESSED för minst en testtur; status pollas och persisteras.
6. Omkörning av samma fil dubbel-laddar inte upp.

## Beslut att ta tidigt (fråga användaren om oklart)
- CAMM-injektion vs rawGpsTimeline som primär telemetri-väg.
- Forka gopro2gsv vs bygga rent ovanpå max2sphere + Matsemann.
- GPMF-GPS (kamerans egen) vs extern GPX som default-källa.

## Stack
Python 3.11+, ffmpeg, ffprobe, exiftool, ImageMagick v7, max2sphere,
google-api-python-client (eller rå REST), watchdog, SQLite. uv eller pip.
