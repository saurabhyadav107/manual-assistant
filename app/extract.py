"""PDF -> text chunks + figure crops.

Diagrams in these manuals are vector drawings, so pulling embedded images misses them.
Instead each page is rendered, known text is masked out, and the remaining ink is
grouped into figure regions. Pages without a text layer are read with OCR.
"""
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import fitz
import numpy as np
import pytesseract
from PIL import Image
from scipy import ndimage

DPI = 100          # analysis resolution
CROP_DPI = 200     # saved figure resolution
OCR_DPI = 300
MODEL_RE = re.compile(r"\b([A-Z]{2,5})[- ]?([A-Z]?\d{2,5}[A-Z0-9]{0,4})\b")
FIG_REF_RE = re.compile(r"(?:figure|fig\.?|diagram)[^.]{0,30}?\bpage\s*(?:no\.?\s*)?(\d{1,3})", re.I)

FIG_NO_RE = re.compile(r"\bfig(?:ure)?s?\.?\s*(?:no\.?\s*)?(\d{1,2})\b", re.I)
CAPTION_RE = re.compile(r"^\W*fig(?:ure)?\.?\s*(\d{1,2})\b\W*(.*)$", re.I)
BOILERPLATE = re.compile(r"subject to change|Okhla", re.I)
OCR_WORKERS = min(8, max(1, (os.cpu_count() or 2) // 2))
os.environ.setdefault("OMP_THREAD_LIMIT", "1")  # one core per page; pages run in parallel
NOT_MODELS = re.compile(r"^(RJ|CR|IEEE|LINE|DC|AC|MP|USB|PIN|TRACK|MIC|PAGE|IP|TCP|WITH|FROM|INPUT)\d")

_tess = Path(os.environ.get("TESSERACT_CMD") or r"C:\Program Files\Tesseract-OCR\tesseract.exe")
if _tess.exists():  # elsewhere tesseract is expected on PATH
    pytesseract.pytesseract.tesseract_cmd = str(_tess)


def models_in(text):
    """Model numbers without separators: 'CMA-5400' -> 'CMA5400'.

    I/L/1 and O/0 are folded together because OCR confuses them (AIP-805AI / 805Al).
    """
    found = (a + b for a, b in MODEL_RE.findall(text.upper()))
    return {m.translate(str.maketrans("ILO", "110")) for m in found if not NOT_MODELS.match(m)}


def _render(page, dpi):
    p = page.get_pixmap(dpi=dpi, alpha=False)
    return Image.frombytes("RGB", (p.width, p.height), p.samples)


def _lines(page):
    """Lines from the PDF text layer (bbox in points), or None if the page needs OCR."""
    out = []
    for b, block in enumerate(page.get_text("dict")["blocks"]):
        for line in block.get("lines", []):
            text = "".join(s["text"] for s in line["spans"]).strip()
            if text:
                out.append({"box": tuple(line["bbox"]), "text": text, "block": b,
                            "size": max(s["size"] for s in line["spans"])})
    if sum(len(l["text"]) for l in out) >= 50:
        return out
    return None


def _ocr(image):
    """Normal layout OCR, plus a sparse pass that catches headings the first one skips."""
    lines = _ocr_pass(image, "")
    for l in _ocr_pass(image, "--psm 11"):
        if not any(_inter(l["box"], o["box"]) > .3 * _area(l["box"]) for o in lines):
            # Insert in reading position, before the first line that starts lower down and overlaps it.
            at = next((i for i, o in enumerate(lines) if o["box"][1] >= l["box"][1] - 2
                       and min(o["box"][2], l["box"][2]) > max(o["box"][0], l["box"][0])), len(lines))
            lines.insert(at, {**l, "block": ("sparse", l["block"])})
    # Line art read as text gives tall or stretched "lines" that would hide the drawing.
    return [l for l in lines if l["size"] < 45
            and l["box"][2] - l["box"][0] < 4 * len(l["text"]) * l["size"]]


def _ocr_pass(image, config):
    data = pytesseract.image_to_data(image, config=config, output_type=pytesseract.Output.DICT)
    k, groups = 72 / OCR_DPI, {}
    for i, word in enumerate(data["text"]):
        if word.strip() and (float(data["conf"][i]) >= 40 or (float(data["conf"][i]) >= 25 and models_in(word))):
            groups.setdefault((data["block_num"][i], data["par_num"][i], data["line_num"][i]), []).append(i)
    out = []
    for (b, p, _), ids in groups.items():
        x0 = min(data["left"][i] for i in ids); y0 = min(data["top"][i] for i in ids)
        x1 = max(data["left"][i] + data["width"][i] for i in ids)
        y1 = max(data["top"][i] + data["height"][i] for i in ids)
        out.append({"box": (x0 * k, y0 * k, x1 * k, y1 * k), "block": (b, p),
                    "text": " ".join(data["text"][i].strip() for i in ids), "size": (y1 - y0) * k})
    return out


def _ocr_cached(image, cache):
    if cache.exists():
        return json.loads(cache.read_text("utf-8"))
    lines = _ocr(image)
    cache.write_text(json.dumps(lines), "utf-8")
    return lines


def _read_pages(doc, out_dir):
    """Yield (number, page, lines, used_ocr); pages without text are OCRed in parallel."""
    with ThreadPoolExecutor(OCR_WORKERS) as pool:
        for start in range(0, len(doc), OCR_WORKERS):
            batch = []
            for i in range(start, min(start + OCR_WORKERS, len(doc))):
                lines = _lines(doc[i])
                job = pool.submit(_ocr_cached, _render(doc[i], OCR_DPI), out_dir / f"ocr_p{i + 1}.json") if lines is None else None
                batch.append((i, lines, job))
            for i, lines, job in batch:
                yield i + 1, doc[i], job.result() if job else lines, bool(job)


def _area(b):
    return max(0, b[2] - b[0]) * max(0, b[3] - b[1])


def _inter(a, b):
    return _area((max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])))


def _figures(page, lines):
    """Figure regions as (bbox in points, kind) where kind is 'figure' or 'table'."""
    k = DPI / 72
    img = np.asarray(_render(page, DPI)).astype(np.int16)
    H, W = img.shape[:2]
    # Ink is whatever differs from the page colour, which is not always white.
    shades, counts = np.unique((img[::4, ::4] // 8).reshape(-1, 3), axis=0, return_counts=True)
    ink = np.abs(img - (shades[counts.argmax()] * 8 + 4)).max(axis=2) > 48
    for l in lines:
        x0, y0, x1, y1 = (int(v * k) for v in l["box"])
        ink[max(0, y0 - 1):y1 + 2, max(0, x0 - 1):x1 + 2] = False
    ink[:6] = ink[-6:] = False
    ink[:, :6] = ink[:, -6:] = False  # trim edges
    # Header bars, page borders and full-width rules would glue unrelated regions together.
    lab, _ = ndimage.label(ink)
    for i, s in enumerate(ndimage.find_objects(lab), 1):
        h, w = s[0].stop - s[0].start, s[1].stop - s[1].start
        filled = (lab[s] == i).mean() > .5
        border = h > .9 * H and (lab[s] == i).mean() < .1
        if border or (w > .55 * W and (h < 6 or (filled and h < .16 * H))):
            ink[s][lab[s] == i] = False
    # A placed picture (photo, screenshot) is one unit even where it is mostly white.
    for m in page.get_image_info():
        x0, y0, x1, y1 = (max(0, int(v * k)) for v in fitz.Rect(m["bbox"]) & page.rect)
        if y1 - y0 > .9 * H:  # page-high shadows and backgrounds
            continue
        part = img[y0:y1, x0:x1]
        if .004 < part.shape[0] * part.shape[1] / (W * H) < .6 and min(part.shape[:2]) > 28 and part.std() > 12:
            ink[y0:y1, x0:x1] = True
    lab, _ = ndimage.label(ndimage.binary_dilation(ink, iterations=7))
    boxes, small = [], np.zeros_like(ink)
    for s in ndimage.find_objects(lab):
        b = [s[1].start, s[0].start, s[1].stop, s[0].stop]
        if _area(b) > .012 * W * H:
            boxes.append(b)
        elif _area(b) > .001 * W * H and min(b[2] - b[0], b[3] - b[1]) > 28:  # skips bullets
            small[s] = True
    # Small neighbours (connector pin-outs, side views) only make sense as a group.
    lab, _ = ndimage.label(ndimage.binary_dilation(small, iterations=16))
    groups = [[s[1].start + 16, s[0].start + 16, s[1].stop - 16, s[0].stop - 16]
              for s in ndimage.find_objects(lab)]
    boxes += groups
    merged = True
    while merged:
        merged = False
        for i in range(len(boxes)):
            for j in range(i + 1, len(boxes)):
                if _inter(boxes[i], boxes[j]) > .04 * min(_area(boxes[i]), _area(boxes[j])):
                    a, b = boxes[i], boxes.pop(j)
                    boxes[i] = [min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])]
                    merged = True
                    break
            if merged:
                break
    out = []
    for b in boxes:
        w, h, share = b[2] - b[0], b[3] - b[1], _area(b) / (W * H)
        if share < .012 or share > .92 or min(w, h) < 45 or h > 7 * w or b[3] < .17 * H:
            continue  # specks, whole covers, spine bars, header logos
        r = [v / k for v in b]
        if ink[b[1]:b[3], b[0]:b[2]].mean() < .02 and not any(_inter(r, l["box"]) > 0 for l in lines):
            continue  # empty frame
        text = sum(.5 * len(l["text"]) * l["size"] ** 2 for l in lines if _inter(r, l["box"]) > .5 * _area(l["box"])) / _area(r)
        # Pull in short labels printed right next to the drawing (not numbered list items).
        g = (r[0] - 10, r[1] - 12, r[2] + 10, r[3] + 12)
        for l in lines:
            if len(l["text"]) < 40 and not re.match(r"\d+\.", l["text"]) and _inter(g, l["box"]) > .1 * _area(l["box"]):
                r = [min(r[0], l["box"][0]), min(r[1], l["box"][1]), max(r[2], l["box"][2]), max(r[3], l["box"][3])]
        kind = "table" if text > .13 and b not in groups else "figure"
        if kind == "table" and h < .1 * H:  # a heading bar, not a table
            continue
        out.append((r, kind))
    return out


def extract(pdf_path, out_dir):
    """Yield one dict per page: number, label, ocr, section, chunks, figures, image."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    for old in out_dir.glob("p*_f*.png"):
        old.unlink()
    section = ""
    with fitz.open(pdf_path) as doc:
        for n, page, lines, ocr in _read_pages(doc, out_dir):
            H = page.rect.height
            label = next((int(l["text"]) for l in lines
                          if l["text"].isdigit() and len(l["text"]) < 4 and l["box"][1] > .9 * H), n)
            body = [l for l in lines if l["box"][1] < .93 * H and re.search(r"\w{2}", l["text"])]
            top = [l for l in body if l["box"][1] < .16 * H]
            typical = float(np.median([l["size"] for l in body])) if body else 0
            big = max(top, key=lambda l: l["size"], default=None)
            if big and big["size"] > 1.2 * typical and len(big["text"]) < 90:
                section = " ".join(big["text"].strip("• .").split())
            elif ocr:  # OCR may simply have missed the heading, so do not assume the last one continues
                section = ""
            figs = _figures(page, lines)

            def is_head(l):
                t = l["text"].strip("•*=■ ")
                return (len(t) < 45 and t[:1].isupper() and not t.endswith((".", ",", ";"))
                        and len(re.findall(r"\b[a-z]{2,}", t)) == 0 and bool(models_in(t)))

            def is_title(l):
                words = re.findall(r"[A-Za-z][\w-]*", l["text"])
                return is_head(l) or (1 < len(words) < 9 and ":" not in l["text"] and not l["text"].endswith((".", ","))
                                      and all(w[0].isupper() or len(w) < 4 or w in ("with",) for w in words)
                                      and words[-1][0].isupper())

            page_img = f"p{n}.jpg"
            _render(page, 130).save(out_dir / page_img, quality=85)
            figures = []
            for i, (r, kind) in enumerate(figs, 1):
                clip = fitz.Rect(r) + (-6, -6, 6, 6)
                clip &= page.rect
                name = f"p{n}_f{i}.png"
                page.get_pixmap(dpi=CROP_DPI, clip=clip, alpha=False).save(str(out_dir / name))
                inside = [l["text"] for l in lines if _inter(r, l["box"]) > .5 * _area(l["box"])]
                if BOILERPLATE.search(" ".join(inside)):
                    continue
                caption = next((c for l in sorted(lines, key=lambda l: abs(l["box"][1] - r[3]))
                                if -25 < l["box"][1] - r[3] < 30 and l["box"][0] < r[2] and l["box"][2] > r[0]
                                and len(l["text"]) < 80 and (c := CAPTION_RE.match(l["text"]))), None)
                near = min((l for l in body if is_title(l) and l["box"][1] < r[3]
                            and (l["box"][3] <= r[1] + 15 or is_head(l))),
                           key=lambda l: max(0, r[1] - l["box"][3]) + max(0, l["box"][1] - r[1])
                           + (0 if is_head(l) else 25), default=None)
                title = " ".join(near["text"].strip("• .").split()) if near else section
                if caption:
                    kind = "figure"
                    title = caption[2].strip() if len(caption[2]) > 3 else title
                figures.append({"file": name, "kind": kind, "box": r, "title": title,
                                "fig": int(caption[1]) if caption else None,
                                "text": " ".join(inside)[:1500]})
            # Text that sits inside a drawing belongs to the figure, not to a passage.
            prose = [l for l in body if not any(f["kind"] == "figure" and
                     _inter(f["box"], l["box"]) > .7 * _area(l["box"]) for f in figures)]
            chunks, cur, head = [], [], ""

            def flush():
                text = " ".join(l["text"] for l in cur).strip()
                if len(text) > 25:
                    xs = [l["box"] for l in cur]
                    chunks.append({"text": text, "head": head,
                                   "box": (min(b[0] for b in xs), min(b[1] for b in xs),
                                           max(b[2] for b in xs), max(b[3] for b in xs)),
                                   "refs": [int(x) for x in FIG_REF_RE.findall(text)],
                                   "figrefs": sorted({int(x) for x in FIG_NO_RE.findall(text)})})
                cur.clear()

            for l in prose:
                size = sum(len(c["text"]) for c in cur)
                if is_head(l):
                    flush()
                    head = l["text"].strip("• ")
                elif size > 700 or (size > 350 and cur and l["block"] != cur[-1]["block"]):
                    flush()
                cur.append(l)
            flush()
            yield {"page": n, "label": label, "ocr": ocr, "section": section,
                   "chunks": chunks, "figures": figures, "image": page_img}
