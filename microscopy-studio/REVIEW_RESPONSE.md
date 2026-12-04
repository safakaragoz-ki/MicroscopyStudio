# Answer to the review of Microscopy Studio (kit v2.1)

The review audited the v1.1 zip. Most of its critical findings were already fixed in v2.0; v2.1 adds the rest.
"Test" means a check in `tests/run_tests.py` (65 checks, all passing on synthetic NGFF 0.4 and 0.5 plates).

One correction to the review's premise: it assumes a widefield plus confocal pair. The facility runs Opera/Operetta CLS
high-content systems with Harmony, writing plates to the OME-Zarr share. Advice about Leica LAS X, Nikon NIS or Zeiss ZEN
adapters does not apply. The architecture advice (acquisition PCs as endpoints, one GPU server, deterministic QC,
the LLM as orchestrator and not the source of truth) does apply, and the platform already follows it.

## The eight code findings

| # | Finding | Status | Where |
|---|---|---|---|
| 1 | Axes guessed from array shapes | **Fixed (v2.0, v2.1).** One reader, `common/omezarr_io.py`, takes axes, levels, pixel size (also Z) and channels from NGFF metadata. Local TIFFs take axes from the OME or ImageJ metadata; the app has Z and channel selectors. | Tests: 0.4/0.5 axes, Z spacing, ImageJ ZCYX, OME-TIFF pixel size |
| 2 | Viewer renders a whole plane | **Fixed (v2.0).** 512 px tiles from the right zoom level, reading only the chunks needed; JPEG, ETag/304, browser and server cache. | Tests: tile 200, 304, out-of-range 400 |
| 3 | Partial NGFF support, numeric field paths, cache ignores `zarr.json` | **Fixed.** NGFF 0.4 (Zarr v2) and 0.5/0.6 (Zarr v3 `ome`), scale transforms per level and global, any field name; the cache keys on `.zattrs` or `zarr.json`. Conformance tests for both versions. | Tests: v3 plate, fields "A"/"B", tile from field "A" at a Z plane |
| 4 | Shared `cbcs` account, password-free share mode | **Kept on purpose, with controls.** Safa chose an open `cbcs` account. Share mode only sees what the PC's Windows account can already read on the share. Every action is audited, accounts can be view-only, and `allow` limits which networks may connect. Recommended next step: personal accounts for anyone who starts analyses, and the allow list set to the KI/SciLifeLab networks. | `studio_gateway.py adduser`, `allow` |
| 5 | HTTP downgrade | **Fixed (v2.1).** The app refuses `http://` to anything but this computer, at start, in Settings and on every call. The certificate is pinned (the zip carries NX1's certificate). An institutional DNS name and certificate would allow hostname checks too. | Test: http to NX1 refused |
| 6 | Request id collisions | **Fixed (v2.1).** Ids are millisecond time + 64 random bits (time-ordered like UUIDv7), written with exclusive create (never overwrite), and an idempotency key makes a double click or retry produce one request. | Tests: double submit, unique ids |
| 7 | Uploads held in memory | **Fixed (v2.1).** Uploads stream to disk in 4 MB pieces (limit 8 GB, image types only); TIFFs are opened lazily and only the needed planes are read; a 400-megapixel limit for local analysis. | Test: lazy TIFF |
| 8 | Unpinned packages | **Fixed (v2.1).** `requirements.lock` pins 15 packages with 66 sha256 hashes (`--require-hashes`, wheels only); the portable Python download is checked against its published sha256; the zip has a `MANIFEST.json` with the sha256 of every file; the installed set is written to `runtime/INSTALLED.txt`. | Test: every pin hashed |
| + | Local Cellpose forced to CPU | **Fixed (v2.0).** Uses CUDA or Apple MPS when present. | |

## QC (section 4)

**Done in v2.1:** three levels, as suggested.
- *Acquisition QC:* missing wells, missing fields, inconsistent channel/Z/size, blank images, blank planes in a Z-stack, sharpest plane at the stack edge, missing pixel size or channel names.
- *Image QC:* focus, signal, **signal-to-noise**, **background**, saturation, illumination, edge effect, outlier wells.
- *Analysis QC:* empty or very dense fields, object-size outliers and border objects after segmentation (the worker's `analysis_qc.json`, from v2.0).
- **Modality-aware thresholds:** `qc_config.json` sets thresholds per plate path and per channel. Its sha256 is written into every `qc.json` and the worker's `provenance.json`, and QC reruns when it changes.

**Later:** debris/stripe artifact detection, row/column effects, control-well consistency (needs plate maps), an interactive QC dashboard.

## GPU scheduling (section 8)

**Done:** one job per GPU, a GPU whose memory is already over 85 % full is skipped, fair order (QC first, then the person with the fewest running jobs, then oldest), stale-job recovery after a restart.
**Later:** jobs declaring VRAM/RAM needs. With two 11 GB cards and one model per card, the memory check covers the real risk today.

## Validation (section 13)

**Done:** automated tests for missing wells, different numbers of fields, blank images, incomplete Z-stacks, NGFF 0.4 and 0.5, folder rules, path traversal, tile requests, double submits, and a full worker pass with provenance. (Re-queuing after a worker restart is in the code but not yet in the tests.)
**Later:** a benchmark set of real plates from both systems with timing (time to first image, QC per plate, images per minute), corrupted-chunk and storage-disconnect tests.

## Deferred to the next slices (agreed, not in this kit)

1. **Ingestion service** with dataset states (acquiring, transferred, converted, QC done, analysed) and notifications, starting from Harmony exports.
2. **Model plug-ins:** Cellpose-SAM, StarDist, micro-sam, BaSiC flat-field, each one a worker method with fixed checks and outputs, validated on your plates first. Later BioImage.IO models.
3. **Local assistant** (Ollama or vLLM on NX1) with tools that are the gateway's own functions under each user's folder rules, in the Arrhenius style.
4. **PostgreSQL** for plates, QC and results once the JSON files get slow; FastAPI and React later, one module at a time, after the APIs settle (as the review itself advises).
5. **Viv/Vizarr-style WebGL viewer:** only if the tile viewer proves too slow on real plates.

## Not applicable

- Widefield/confocal acquisition adapters for LAS X, NIS or ZEN: the systems are Opera/Operetta with Harmony.
- Fractal as a full platform: a useful reference for task design, but it would replace a working system; we borrow its ideas (tasks with fixed inputs and outputs, provenance) instead.
