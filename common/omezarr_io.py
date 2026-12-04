#!/usr/bin/env python3
"""omezarr_io.py - one metadata-aware image reader for the whole platform.

Every part (gateway, QC, worker, the app's local analysis) reads images through this module,
so axes, pixel sizes and channels are taken from the metadata, never guessed from array shapes.

OME-Zarr (NGFF 0.4 with Zarr v2, and 0.5/0.6 with Zarr v3 'ome' attributes):
    img = open_image("/mnt/omezarr/.../plate.zarr/B/3/0")
    img.axes            ['t','c','z','y','x']   (from multiscales.axes)
    img.levels          ['0','1','2']
    img.shapes          [(1,4,1,2160,2160), ...]
    img.pixel_size(0)   {'y': 0.65, 'x': 0.65, 'unit': 'micrometer'}  (from coordinateTransformations)
    img.channels        [{'label':'DAPI','color':'0000FF','window':(lo,hi) or None}, ...]
    img.read(level=0, c=0, z=None, t=0, y=(0,512), x=(0,512))  -> 2-D numpy array, only the needed chunks

Plates:
    plate = open_plate(".../plate.zarr"); plate.rows, plate.columns, plate.wells, plate.fields(well)

Local files (TIFF / OME-TIFF / ImageJ TIFF / PNG / JPG) for the app:
    arr, axes, meta, closer = open_local(path)   -> LAZY array (TIFF via tifffile.aszarr: nothing is read yet),
                                                    axes from the file's own metadata
    cyx = to_cyx(arr, axes, z='middle'|'max'|int, t=0)   -> reads only the planes it needs
    (read_local(name, bytes) is kept for small files)
"""
VERSION = "2.1.0"
import io, json, os

DEFAULT_COLORS = ["0000FF", "00FF00", "FF0000", "FF00FF", "00FFFF", "FFFF00"]


# ----------------------------------------------------------------------------- attributes
def read_attrs(path):
    """OME attributes of a zarr group (v2 .zattrs, or v3 zarr.json 'attributes'/'ome'), or {}."""
    p2 = os.path.join(path, ".zattrs")
    if os.path.isfile(p2):
        with open(p2, encoding="utf-8") as f:
            return json.load(f)
    p3 = os.path.join(path, "zarr.json")
    if os.path.isfile(p3):
        with open(p3, encoding="utf-8") as f:
            a = json.load(f).get("attributes", {})
        if "ome" in a:  # NGFF 0.5+: everything under "ome"
            o = dict(a["ome"])
            return o
        return a
    return {}


# ----------------------------------------------------------------------------- images
class Image:
    def __init__(self, path):
        self.path = path
        a = read_attrs(path)
        if "multiscales" not in a:
            raise ValueError(f"not an OME-Zarr image: {path}")
        ms = a["multiscales"][0]
        self.ngff_version = ms.get("version") or a.get("version") or "?"
        axes = ms.get("axes") or ["t", "c", "z", "y", "x"]
        self.axes = [ax["name"] if isinstance(ax, dict) else ax for ax in axes]
        self.axis_units = {(ax["name"] if isinstance(ax, dict) else ax): (ax.get("unit") if isinstance(ax, dict) else None)
                           for ax in axes}
        self.levels = [d["path"] for d in ms["datasets"]]
        self._transforms = [d.get("coordinateTransformations", []) for d in ms["datasets"]]
        self._global = ms.get("coordinateTransformations", [])
        self._arrays = {}
        self.shapes = [tuple(self.array(i).shape) for i in range(len(self.levels))]
        self.dtype = str(self.array(0).dtype)
        self.chunks = tuple(self.array(0).chunks)
        om = a.get("omero", {})
        chans = om.get("channels", [])
        n_c = self.size("c")
        self.channels = []
        for i in range(n_c):
            c = chans[i] if i < len(chans) else {}
            w = c.get("window") or {}
            win = (w.get("start"), w.get("end")) if w.get("start") is not None and w.get("end") is not None else None
            self.channels.append(dict(label=c.get("label") or f"ch{i}",
                                      color=(str(c.get("color") or DEFAULT_COLORS[i % 6]) + "000000")[:6],
                                      window=win, active=c.get("active", True)))

    def array(self, level):
        if level not in self._arrays:
            import zarr
            self._arrays[level] = zarr.open_array(os.path.join(self.path, self.levels[level]), mode="r")
        return self._arrays[level]

    def size(self, axis, level=0):
        return self.shapes[level][self.axes.index(axis)] if axis in self.axes else 1

    def yx(self, level=0):
        return self.size("y", level), self.size("x", level)

    def downsample(self, level):
        """How many full-resolution pixels one pixel of this level covers (y, x)."""
        h0, w0 = self.yx(0)
        h, w = self.yx(level)
        return h0 / h, w0 / w

    def pixel_size(self, level=0):
        """Physical pixel size at a level, from the 'scale' transformations; None where unknown."""
        def scales(tr):
            for t in tr:
                if t.get("type") == "scale" and "scale" in t:
                    return t["scale"]
            return None
        s = scales(self._transforms[level]) if level < len(self._transforms) else None
        g = scales(self._global)
        out = {}
        for ax in ("z", "y", "x"):
            if ax in self.axes:
                i = self.axes.index(ax)
                v = (s[i] if s and i < len(s) else 1.0) * (g[i] if g and i < len(g) else 1.0)
                out[ax] = float(v) if (s or g) else None
        out["unit"] = self.axis_units.get("x") or ("micrometer" if (s or g) else None)
        return out

    def level_for(self, max_side):
        """Smallest level whose larger side is still >= max_side (level 0 if none is that big)."""
        pick = 0
        for i in range(len(self.levels)):
            if max(self.yx(i)) >= max_side:
                pick = i
        return pick

    def read(self, level=0, c=0, z=None, t=0, y=None, x=None):
        """One 2-D plane (or a y/x window of it) as a numpy array, reading only the chunks needed.
        z: int, None (= middle plane), 'max' (maximum projection) or 'middle'."""
        import numpy as np
        arr = self.array(level)
        idx = []
        for ax, n in zip(self.axes, arr.shape):
            if ax == "t":
                idx.append(min(int(t or 0), n - 1))
            elif ax == "c":
                idx.append(min(int(c), n - 1))
            elif ax == "z":
                if z == "max":
                    idx.append(slice(None))
                elif z in (None, "middle"):
                    idx.append(n // 2)
                else:
                    idx.append(min(int(z), n - 1))
            elif ax == "y":
                idx.append(slice(*y) if y else slice(None))
            elif ax == "x":
                idx.append(slice(*x) if x else slice(None))
            else:
                idx.append(0)
        data = np.asarray(arr[tuple(idx)])
        if z == "max" and "z" in self.axes:
            data = data.max(axis=0)
        return data

    def describe(self):
        return dict(axes=self.axes, levels=self.levels, shapes=[list(s) for s in self.shapes], dtype=self.dtype,
                    chunks=list(self.chunks), ngff=self.ngff_version, channels=self.channels,
                    pixel_size=[self.pixel_size(i) for i in range(len(self.levels))],
                    size=dict(t=self.size("t"), c=self.size("c"), z=self.size("z"), y=self.yx(0)[0], x=self.yx(0)[1]))


_image_cache = {}


def open_image(path, cache=True):
    """Image at path; a bioformats2raw container (path/0) is followed automatically."""
    if cache and path in _image_cache:
        return _image_cache[path]
    a = read_attrs(path)
    if "multiscales" not in a and os.path.isdir(os.path.join(path, "0")) and "multiscales" in read_attrs(os.path.join(path, "0")):
        path0 = os.path.join(path, "0")
    else:
        path0 = path
    img = Image(path0)
    if cache:
        if len(_image_cache) > 512:
            _image_cache.clear()
        _image_cache[path] = img
    return img


# ----------------------------------------------------------------------------- plates
class Plate:
    def __init__(self, path):
        self.path = path
        a = read_attrs(path)
        if "plate" not in a:
            raise ValueError(f"not an OME-Zarr plate: {path}")
        p = a["plate"]
        self.name = p.get("name") or os.path.basename(path)
        self.rows = [r["name"] for r in p.get("rows", [])]
        self.columns = [c["name"] for c in p.get("columns", [])]
        self.wells = [w["path"] for w in p.get("wells", [])]
        self.field_count = p.get("field_count")
        self.acquisitions = p.get("acquisitions", [])
        self._fields = {}

    def fields(self, well):
        if well not in self._fields:
            imgs = read_attrs(os.path.join(self.path, well)).get("well", {}).get("images", [])
            self._fields[well] = [i["path"] for i in imgs]
        return self._fields[well]

    def image(self, well, field):
        return open_image(os.path.join(self.path, well, str(field)))

    def first_image(self):
        for w in self.wells:
            f = self.fields(w)
            if f:
                return self.image(w, f[0]), w, f[0]
        return None, None, None

    @staticmethod
    def well_name(well_path):
        return well_path.replace("/", "")


def open_plate(path):
    return Plate(path)


# ----------------------------------------------------------------------------- local files (the app)
def read_local(name, data):
    """(array, axes, meta) for an image file given as bytes. Axes come from the file's metadata."""
    import numpy as np
    low = name.lower()
    meta = {}
    if low.endswith((".tif", ".tiff", ".btf")):
        import tifffile
        with tifffile.TiffFile(io.BytesIO(data)) as tf:
            s = tf.series[0]
            arr = s.asarray()
            axes = s.axes.upper()
            meta["source"] = "OME-TIFF" if tf.is_ome else "ImageJ TIFF" if tf.is_imagej else "TIFF"
            try:
                if tf.is_ome:
                    import xml.etree.ElementTree as ET
                    root = ET.fromstring(tf.ome_metadata)
                    px = root.find(".//{*}Pixels")
                    if px is not None:
                        meta["pixel_size"] = {"x": float(px.get("PhysicalSizeX") or 0) or None,
                                              "y": float(px.get("PhysicalSizeY") or 0) or None,
                                              "unit": px.get("PhysicalSizeXUnit", "µm")}
                        meta["channels"] = [c.get("Name") or f"ch{i}" for i, c in enumerate(px.findall("{*}Channel"))]
                elif tf.is_imagej and tf.imagej_metadata:
                    meta["imagej"] = {k: v for k, v in tf.imagej_metadata.items() if isinstance(v, (int, float, str))}
            except Exception:
                pass
    else:
        from PIL import Image as PILImage
        im = PILImage.open(io.BytesIO(data))
        arr = np.asarray(im)
        axes = "YXS" if arr.ndim == 3 else "YX"
        meta["source"] = im.format
    return arr, _axes_fix(axes), meta


def _axes_fix(axes):
    axes = axes.upper()
    axes = axes.replace("S", "C") if "C" not in axes else axes.replace("S", "")
    for unk in ("Q", "I"):
        if unk in axes and "C" not in axes:
            axes = axes.replace(unk, "C", 1)
    return axes


def open_local(path):
    """(lazy array, axes, meta, close_function) for an image file on disk. TIFFs are not loaded into memory:
    only the planes that to_cyx() asks for are read."""
    import numpy as np
    low = path.lower()
    meta = {}
    if low.endswith((".tif", ".tiff", ".btf")):
        import tifffile
        import zarr
        tf = tifffile.TiffFile(path)
        s = tf.series[0]
        axes = s.axes
        meta["source"] = "OME-TIFF" if tf.is_ome else "ImageJ TIFF" if tf.is_imagej else "TIFF"
        meta["shape"] = list(s.shape)
        meta["series"] = len(tf.series)
        try:
            if tf.is_ome:
                import xml.etree.ElementTree as ET
                root = ET.fromstring(tf.ome_metadata)
                px = root.find(".//{*}Pixels")
                if px is not None:
                    meta["pixel_size"] = {"x": float(px.get("PhysicalSizeX") or 0) or None,
                                          "y": float(px.get("PhysicalSizeY") or 0) or None,
                                          "z": float(px.get("PhysicalSizeZ") or 0) or None,
                                          "unit": px.get("PhysicalSizeXUnit", "µm")}
                    meta["channels"] = [c.get("Name") or f"ch{i}" for i, c in enumerate(px.findall("{*}Channel"))]
            elif tf.is_imagej and tf.imagej_metadata:
                meta["imagej"] = {k: v for k, v in tf.imagej_metadata.items() if isinstance(v, (int, float, str))}
        except Exception:
            pass
        z = zarr.open(s.aszarr(), mode="r")
        if not hasattr(z, "shape"):          # pyramidal TIFF: a group of levels, take the full resolution
            z = z["0"]
        return z, _axes_fix(axes), meta, tf.close
    from PIL import Image as PILImage
    im = PILImage.open(path)
    arr = np.asarray(im)
    meta["source"] = im.format
    return arr, ("YXS" if arr.ndim == 3 else "YX").replace("S", "C"), meta, (lambda: None)


def to_cyx(arr, axes, z="middle", t=0):
    """(channels, y, x) float32 from an array with explicit axes (e.g. 'TZCYX'). Works on lazy arrays:
    only the selected time point and Z plane(s) are read; a maximum projection reads one plane at a time."""
    import numpy as np
    axes = list(axes.upper())
    if len(axes) != len(arr.shape):
        raise ValueError(f"axes {''.join(axes)} do not match the array's {len(arr.shape)} dimensions")
    base, zi = [], None
    for i, ax in enumerate(axes):
        n = arr.shape[i]
        if ax in "CYX":
            base.append(slice(None))
        elif ax == "T":
            base.append(min(int(t or 0), n - 1))
        elif ax == "Z":
            zi = i
            base.append(n // 2 if z in (None, "middle") else 0 if z == "max" else min(int(z), n - 1))
        else:
            base.append(0)
    if z == "max" and zi is not None:
        out = None
        for k in range(arr.shape[zi]):
            idx = list(base)
            idx[zi] = k
            plane = np.asarray(arr[tuple(idx)])
            out = plane if out is None else np.maximum(out, plane)
        a = out
    else:
        a = np.asarray(arr[tuple(base)])
    kept = [ax for ax in axes if ax in "CYX"]
    if "C" not in kept:
        a = a[None]
        kept.insert(0, "C")
    a = np.moveaxis(a, [kept.index("C"), kept.index("Y"), kept.index("X")], [0, 1, 2])
    return a.astype(np.float32)
