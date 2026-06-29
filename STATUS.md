# Status & nästa steg

Kort lägesnotering för pipelinen (`.360` → Street View). För hur den används,
se `README.md`; för byggspecen, se `CLAUDE_TASK.md`.

## Var vi är (2026-06-29)

Hela pipelinen är implementerad och mergad till `main` (PR #1). Alla moduler
finns och fungerar:

`stitch.py` · `gpmf.py` (+ `gpx.fmt`) · `uploader.py` · `auth.py` ·
`state.py` · `pipeline.py` · `watch.py` · `Dockerfile` / `compose.yaml` /
`requirements.txt` — ovanpå de förskrivna `gpx_validate.py` och `nadir.py`.

### Verifierat mot en riktig `.360` och i den byggda Docker-imagen
- Ström-detektering (codec, ej hårdkodat index — klarar TimeWarp-skift)
- GPMF-GPS-extraktion (136 fixar ur testfilen)
- Distansbaserad sampling (1 frame / 3 m)
- **max2sphere-stitch:** 4096×1344 EAC ×2 → 4096×2048 equirektangulär
- Nadir-polärwarp (ImageMagick v7)
- VFR-repack med spherical-metadata (frame-PTS = verklig fångsttid)
- GPS-grind (split/interpolation/overlap)
- Telemetri-bygge (`rawGpsTimeline`)

### Designval ur riktig data
- **Tidsankare = första GPS-fixen**, inte `creation_time` (Max taggar den i
  lokal tid vid klippets slut → fick `check_overlap()` att felaktigt underkänna
  en korrekt fil). Se README §7.
- **`rawGpsTimeline`** som primär telemetri (mappar 1:1 mot segment-GPX).
  CAMM finns som dokumenterad utbytespunkt (`uploader.Camm`).

## Nästa steg

1. **Skarp OAuth-uppladdning — enda otestade biten.** Kräver ett Google
   Cloud-projekt med Street View Publish API aktiverat + engångs-consent
   (README §3) som skapar `secrets/gsv_token.json`. Kör sedan en kort testtur
   hela vägen till `PROCESSED`:
   ```bash
   python auth.py                                    # en gång, interaktivt
   docker compose run --rm pipeline \
       python pipeline.py /data/in/GS012509.360 --poll
   ```
2. **Validera mot acceptanskriterierna** i `CLAUDE_TASK.md` (särskilt #2 gap-test,
   #3 feltidszonad GPX, #5 PROCESSED, #6 ingen dubbeluppladdning).
3. **Ev. CAMM** som telemetri om man vill ha självbärande filer som går direkt
   till PROCESSING — implementera `uploader.Camm` (resten av uploadern orörd).

## Att hålla koll på
- `max2sphere`-anropet är isolerat i `stitch._stitch_batch` om CLI:t ändras.
- Lokal testfil `exempelvideo/GS012509.360` (~1,1 GB) är gitignorerad — finns
  inte i en färsk klon.
