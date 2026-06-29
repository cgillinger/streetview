# streetview-pipeline — setup

Automatiserad kedja: GoPro Max `.360` → equirektangulär video med telemetri →
Google Street View ("blå linje"). Lägg en fil i in-mappen, sekvensen hamnar på
Maps efter Googles processing (~1–3 dygn).

Se `CLAUDE_TASK.md` för full byggspec. Detta dokument täcker bara setup.

## 1. Beroenden

Körs i container (rekommenderat) eller direkt på Ubuntu. Systemverktyg som
måste finnas i PATH:

```
ffmpeg ffprobe exiftool   magick (ImageMagick v7)   max2sphere
```

Verifiera: `ffmpeg -version`, `magick -version`, `exiftool -ver`.

## 2. Docker

### Dockerfile (skiss)
```dockerfile
FROM python:3.11-slim
RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg libimage-exiftool-perl imagemagick build-essential git \
    && rm -rf /var/lib/apt/lists/*
# max2sphere byggs från källa (libjpeg krävs)
RUN apt-get update && apt-get install -y libjpeg-dev \
    && git clone https://github.com/trek-view/max2sphere /opt/max2sphere \
    && make -C /opt/max2sphere -f Makefile \
    && ln -s /opt/max2sphere/max2sphere /usr/local/bin/max2sphere
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
ENTRYPOINT ["python", "watch.py"]
```

ImageMagick v7: baserar imagen på en distro där `magick` finns. Om paketet ger
v6 (`convert`), installera v7 från AppImage/källa eller använd en image som har
det. Pipelinen anropar `magick`, inte `convert`.

### compose.yaml (skiss)
```yaml
services:
  pipeline:
    build: .
    volumes:
      - ./in:/data/in          # lägg .360 (+ ev. .gpx) här
      - ./out:/data/out        # mellanfiler + loggar
      - ./state:/data/state    # SQLite/JSON: sekvens-ID → status
      - ./secrets:/data/secrets:ro   # OAuth-token (se nedan)
    environment:
      - FRAME_DISTANCE_M=3
      - NADIR_LOGO=/data/secrets/logo_square.png   # valfritt
      - GSV_TOKEN=/data/secrets/gsv_token.json
    restart: unless-stopped
```

Långa körningar (stitch av flera minuter 5.6K) är CPU-tunga — ge containern
ordentligt med kärnor.

## 3. Google Cloud + OAuth (engångssetup, kräver manuella klick)

Publish API har inget API-nyckel-läge; det kräver OAuth2 i användarens namn.

1. **Skapa projekt:** console.cloud.google.com → nytt projekt.
2. **Aktivera API:t:** sök "Street View Publish API" → Enable.
3. **OAuth consent screen:** External, lägg dig själv som test-användare
   (räcker — appen behöver inte verifieras för privat bruk).
4. **Credentials:** skapa OAuth client ID, typ **Desktop app**. Ladda ner
   `client_secret.json` → lägg i `./secrets/`.
5. **Scope:** `https://www.googleapis.com/auth/streetviewpublish`.
6. **Första auth (interaktiv, en gång):** kör ett litet `auth.py` som öppnar
   webbläsar-flödet, godkänn, och spara den resulterande **refresh-token** till
   `./secrets/gsv_token.json`. Därefter förnyas access-token tyst i varje körning.

Gränser: 2000 queries/dygn, gratis. Räcker gott för privat bruk.

> Enda manuella steget i hela systemet. Allt efter att `gsv_token.json` finns
> är helautomatiskt.

## 4. Användning

```bash
# bygg
docker compose build

# kör watcher (loopar, plockar nya .360 ur ./in)
docker compose up

# engångskörning av en fil (utan watcher), för felsökning:
docker compose run --rm pipeline python pipeline.py /data/in/GS010042.360

# kolla status på pågående uppladdningar
docker compose run --rm pipeline python pipeline.py --refresh-status
```

Med extern GPX (rekommenderas — bättre kvalitet än Max inbyggda GPS): lägg
`GS010042.360` **och** `GS010042.gpx` (samma basnamn) i `./in/`. Saknas GPX
används kamerans GPMF.

## 5. Felsökning — vanliga FAILED-orsaker

| failureReason       | Trolig orsak                          | Åtgärd |
|---------------------|---------------------------------------|--------|
| `GPS_DATA_GAP`      | lucka >5 s (tunnel, broar, stillastående) | gate borde ha splittat/interpolerat — höj loggnivå, kolla `gpx_validate` |
| `NO_OVERLAP_GPS`    | video/GPX-tid överlappar inte (tidszon/klockdrift) | `check_overlap()` ska fånga före upload; kontrollera GPX-tid i UTC |
| `NOT_OUTDOORS`      | inomhus-frames                        | klipp bort start/slut inomhus före packning |
| `INSUFFICIENT_GPS`  | för få/inga GPS-punkter               | kontrollera att GPMF/GPX faktiskt innehåller fixar |
| PENDING i evighet   | felaktig `captureTimeOverride`        | verifiera att första GPX-timestamp matchar video |

Tips: börja med en kort testtur (1–2 min, öppen himmel, ingen tunnel) för att
verifiera hela kedjan innan du kör skarpa, långa filer.

## 6. Filer i repot
```
CLAUDE_TASK.md      # byggspec (lämna till Claude Code)
README.md           # detta dokument
gpx_validate.py     # GPS-gap-gate (klar)
nadir.py            # nadir-logga (klar)
pipeline.py         # orkestrering per fil  (att bygga)
watch.py            # mapp-watcher           (att bygga)
auth.py             # OAuth engångsflöde     (att bygga)
uploader.py         # Publish API + poll     (att bygga)
stitch.py           # max2sphere + sampling  (att bygga)
```
