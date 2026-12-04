# Microscopy platform v2.1: build guide (first vertical slice, hardened after the review)

This is the first slice of the plan, built through every layer: acquisition data on the share,
a metadata-aware reader, QC, the GPU worker, and the app. Every script below is a whole file in this kit.
v1 keeps running until you run the install step. v2.1 adds the review fixes: see REVIEW_RESPONSE.md.

## What is in the kit

| File | Layer | What it does |
|---|---|---|
| `common/omezarr_io.py` | 2 data | The one reader for everything. Axes, levels, pixel size, channels, colours, windows and Z come from the OME-Zarr metadata (NGFF 0.4 to 0.6, Zarr v2 and v3), and it reads only the chunks needed. Local OME-TIFF and ImageJ TIFF files take their axes and pixel size from the file. |
| `qc/qc_plate.py` | 3 QC | QC 2.1. Acquisition QC: missing wells or fields, inconsistent images, blank images, Z-stack completeness, focus at the stack edge, missing metadata. Image QC: focus, empty or dim fields, signal-to-noise, background, saturation, outlier wells (robust z, 8 or more wells), edge effect, illumination. Levels problem / check / info. Writes heatmaps, `qc.json` and `qc.html`. |
| `qc/qc_config.example.json` | 3 QC | Thresholds per plate path and per channel. Copy to `/data/omezarr/qc_config.json` to use. The config's sha256 goes into every `qc.json`, and QC reruns when it changes. |
| `tests/run_tests.py` | ops | 65 automated checks on synthetic NGFF 0.4 (Zarr v2) and 0.5 (Zarr v3) plates with planted defects: reader, local TIFF, QC, config, gateway security, tiles, double submits, worker, provenance. |
| `worker/nx1_request_worker.py` | 4 analysis | The worker as a service: picks up a request in about 15 s, runs one job per GPU in parallel, plus 2 CPU jobs. Every result gets live progress, `analysis_qc.json` and `provenance.json`. Methods: cellpose, classic, qc. |
| `server/studio_gateway.py` | 6 delivery | Gateway 2.1: tiled delivery (512 px JPEG tiles of the right zoom level, browser cache with ETag), per-channel contrast windows, `/api/field`, `/api/system`, analysis parameters, request ids that cannot collide (ms time + 64 random bits, never overwrites), double-submit protection (idempotency key). |
| `app/run_app.py`, `app/ui/index.html`, `app/install.py`, `app/requirements.lock` | 6 delivery | App 2.1, with tabs for Experiments (QC filter), Image Explorer (zoom and pan to full resolution, channel contrast, Z, scale bar), Quality Control, Analysis (advanced settings), Results (live progress, analysis QC, provenance) and On this computer (large TIFFs read lazily, uploads streamed to disk). Only https to NX1. Packages installed from a lock file with sha256 hashes; the portable Python download is checked against its sha256. |
| `start_gateway.sh`, `start_worker.sh` | ops | Run each service in screen; each restarts itself. |
| `install_v2.sh` | ops | Installs or updates everything on NX1 in one go, and can be run again. |
| `build_app.py` | ops | Makes `MicroscopyStudio.zip` with a `MANIFEST.json` (sha256 of every file). |

Principles carried over from Arrhenius:
- Deterministic code does every scientific operation (QC, segmentation, measurement).
- Every result records what ran, with which code (sha256), packages, GPU and plate metadata (`provenance.json`).
- Analysis QC never changes a result; it only flags.

## Stage 1: copy the kit to NX1 (laptop, PowerShell)

```
scp -i .\1777 $HOME\Downloads\studio-kit-v2.1.tgz gauss@130.237.251.219:~/
```

## Stage 2: unpack and install (NX1)

```
md5sum ~/studio-kit-v2.1.tgz
cd ~/studio && tar -xzf ~/studio-kit-v2.1.tgz && ./install_v2.sh
```

Expected: seven steps, each with `OK`; `worker 2.1.1 up: 2 GPU(s) usable by PyTorch`; `zip in /mnt/omezarr/_apps`; and at the end `65 passed, 0 failed`.
If it says `0 GPU(s)`, the driver issue is back. Cellpose then runs on the CPU (slow) until the GPUs return; the
worker re-checks every 10 minutes.

## Stage 3: QC for every plate, once (NX1)

```
screen -dmS qcall bash -c '~/miniconda3/envs/analysis/bin/python ~/bin/qc_plate.py --all >> /data/omezarr/logs/qc.txt 2>&1'
tail -f /data/omezarr/logs/qc.txt          # Ctrl+C to stop watching; QC keeps running
```

Each plate prints `QC <plate>: ok / check / problem`. After this, it runs every night at 02:45 for new or changed plates, and for every plate again when you change `qc_config.json`.

To tune the thresholds (for example a looser signal threshold for a sparse-cell assay):

```
cp /data/omezarr/qc_config.example.json /data/omezarr/qc_config.json
nano /data/omezarr/qc_config.json
~/miniconda3/envs/analysis/bin/python ~/bin/qc_plate.py --print-config      # checks the file and shows what is in force
```

## Stage 4: update the app on the PCs

On each PC, copy the zip again and unzip it over the old folder. The `runtime` folder is kept, so it starts in seconds:

```
Copy-Item "\\storage3.ad.scilifelab.se\cbcs-ki-op\OME-Zarr\_apps\MicroscopyStudio.zip" $HOME\
Expand-Archive $HOME\MicroscopyStudio.zip $HOME\ -Force
start "$HOME\MicroscopyStudio\Start Microscopy Studio (Windows).bat"
```

## Stage 5: test

1. The header shows **NX1 · 2 GPUs · 0 running · 0 waiting** with a green dot.
2. **Experiments**: QC badges on the plates, and the QC filter works.
3. **Image Explorer**: open a plate, then scroll to zoom to full resolution and drag to pan. Only visible tiles load. Move a channel's white point and check the scale bar.
4. **Quality Control**: the plates sorted with problems first, each with its wells to look at and a report.
5. **Analysis**: Cellpose on 4 wells. In **Results** you should see `running · GPU0` with a progress bar. Start a second one at once: it should run on `GPU1` at the same time.
6. When it's done, open **analysis QC** and **provenance**.

## Re-run the tests at any time (NX1)

```
~/miniconda3/envs/analysis/bin/python ~/studio/tests/run_tests.py
```

They build their own plates in a temp folder and never touch the share.

## Undo

```
cd ~/studio && ./start_worker.sh stop
crontab ~/.crontab.before_v2                         # the old cron, including the 5-minute worker
cp ~/bin/nx1_request_worker.v1.py ~/bin/nx1_request_worker.py
```
The gateway 2.1 also works with app 1.x.

## What comes next (the following slices)

1. **Ingestion service:** detect a finished acquisition on either microscope PC, then convert, register, run QC and notify, so a plate shows up with its QC within minutes.
2. **Model plug-ins:** Cellpose-SAM (cpsam), StarDist, micro-sam and BaSiC flat-field. Each one is a worker method with checks, fixed outputs and provenance, and is offered only after it passes validation on your own plates.
3. **Local assistant:** Ollama or vLLM on NX1, with an orchestrator and Imaging Scientist, Analysis Specialist and Skeptic/Verifier agents. Their tools are the gateway's own functions under each user's folder rules, they keep a decision log, and every number is checked against the result files.
4. **Metadata database:** PostgreSQL for plates, QC and results, once the JSON files get slow. Later, FastAPI and React for the app, moved one module at a time.
