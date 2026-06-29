# streetview-pipeline runtime image.
#   ffmpeg + ffprobe   : stream probe, frame extraction, VFR repack
#   exiftool           : GPMF GPS extraction + spherical metadata
#   ImageMagick v7     : nadir polar-warp (the pipeline calls `magick`, not v6 `convert`)
#   max2sphere         : EAC -> equirectangular (built from source)
FROM python:3.11-slim-bookworm

ENV DEBIAN_FRONTEND=noninteractive PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg \
        libimage-exiftool-perl \
        build-essential git ca-certificates wget \
        libjpeg-dev \
    && rm -rf /var/lib/apt/lists/*

# --- ImageMagick v7 -------------------------------------------------------
# Debian's `imagemagick` package is v6 (`convert`, no `magick`). nadir.py calls
# `magick`, so install the official static v7 binary. Pin/bump the URL if the
# release moves; `magick -version` must report 7.x.
# The distributed `magick` is an AppImage; containers have no FUSE, so extract
# it at build time (--appimage-extract needs no FUSE) and expose its AppRun.
RUN cd /opt \
    && wget -qO magick.appimage \
        https://download.imagemagick.org/archive/binaries/magick \
    && chmod +x magick.appimage \
    && ./magick.appimage --appimage-extract >/dev/null \
    && mv squashfs-root magick \
    && rm magick.appimage \
    && ln -s /opt/magick/AppRun /usr/local/bin/magick \
    && magick -version | grep -q "ImageMagick 7"

# --- max2sphere (trek-view) ----------------------------------------------
# EAC->equirect stitcher. This is the ONE step stitch.py shells out to that we
# couldn't run in the dev box; if the build layout changes, adjust stitch._stitch_pair.
# NOTE: the repo commits a prebuilt macOS/arm64 max2sphere.o; `make clean` first
# so it's rebuilt from source for this arch (otherwise the link fails with
# "file format not recognized").
RUN git clone --depth 1 https://github.com/trek-view/max2sphere /opt/max2sphere \
    && make -C /opt/max2sphere clean \
    && make -C /opt/max2sphere \
    && ln -s /opt/max2sphere/max2sphere /usr/local/bin/max2sphere

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .

# Default: run the folder watcher. Override for one-off runs, e.g.
#   docker compose run --rm pipeline python pipeline.py /data/in/GS010042.360
ENTRYPOINT ["python", "watch.py"]
