"""The tools the agent can call. Everything it may rely on is recorded in `Toolbox.evidence`."""
import io

from PIL import Image

from . import db, index
from .config import settings
from .extract import models_in

STR, NUM, INT = {"type": "string"}, {"type": "number"}, {"type": "integer"}


def _fn(name, description, required=(), **props):
    return {"name": name, "description": description,
            "parameters_json_schema": {"type": "object", "properties": props, "required": list(required)}}


DECLARATIONS = [
    _fn("search_manuals", "Search all product manuals and brochures. Returns passages (P ids) and drawings (F ids). Call it several "
        "times with different wording, or once per part of a multi-part question. Write the query in English.", ["query"],
        query=STR, product={**STR, "description": "Model number such as CMA-5400, if known"}),
    _fn("read_page", "Read everything on one page of a manual: use it when a passage is cut off or points to another page.",
        ["document_id", "page"], document_id=STR, page=INT),
    _fn("view_drawing", "Look at a drawing itself. Always do this before describing connections, terminals or labels shown in it.",
        ["figure_id"], figure_id={**STR, "description": "An F id returned by another tool"}),
    _fn("lookup_specs", "Engineer-checked specifications (S ids). Prefer these over manual text for wattage, impedance, voltage and "
        "part numbers.", ["product"], product=STR),
    _fn("list_manuals", "List the manuals available, with their document ids."),
    _fn("speaker_load", "Calculate total load for speakers on an amplifier (C id). Always use this instead of doing the arithmetic "
        "yourself.", ["system", "speakers", "watts_each"],
        system={**STR, "enum": ["line_100v", "line_70v", "low_impedance"]}, speakers=INT, watts_each=NUM,
        amplifier_watts={**NUM, "description": "Rated output, if known"},
        ohms_each={**NUM, "description": "Speaker impedance, for low_impedance"},
        connection={**STR, "enum": ["parallel", "series"]},
        amplifier_min_ohms={**NUM, "description": "Lowest load the amplifier allows, if known"}),
    _fn("submit_answer", "Finish. Call this alone, once you have what you need.", ["kind", "answer"],
        kind={**STR, "enum": ["answer", "question", "not_found", "chat"],
              "description": "answer: a sourced answer. question: you need one detail from the user first. not_found: the manuals do "
                             "not cover it. chat: a greeting or something unrelated to the products."},
        answer={**STR, "description": "In the user's own language and script. Put evidence ids in square brackets after each claim, "
                                      "for example [P12] or [S3]."},
        figures={"type": "array", "items": STR, "description": "F ids to show, most useful first, at most 3. Include every drawing "
                                                               "the answer refers to."},
        needs_engineer={"type": "boolean", "description": "True if a service engineer should follow up"},
        reason={**STR, "description": "Why an engineer is needed"}),
]


def speaker_load(system, speakers, watts_each, amplifier_watts=None, ohms_each=None, connection="parallel", amplifier_min_ohms=None):
    speakers, watts_each = int(speakers), float(watts_each)
    if not (1 <= speakers <= 10000 and 0 < watts_each <= 10000):
        return {"error": "speakers and watts_each must be positive and realistic"}
    total = speakers * watts_each
    out = {"total_watts": round(total, 1), "suggested_amplifier_watts": round(total * 1.25, 1), "problems": [],
           "note": "The suggested amplifier includes 25% headroom, a general rule and not a figure from the manuals."}
    if system in ("line_100v", "line_70v"):
        volts = 100 if system == "line_100v" else 70.7
        out["load_ohms"] = round(volts ** 2 / total, 1)
    elif system == "low_impedance":
        if not ohms_each or float(ohms_each) <= 0:
            return {"error": "ohms_each is required for low_impedance"}
        out["load_ohms"] = round(float(ohms_each) / speakers if connection == "parallel" else float(ohms_each) * speakers, 2)
        if amplifier_min_ohms:
            if out["load_ohms"] < float(amplifier_min_ohms):
                out["problems"].append(f"Load of {out['load_ohms']} ohm is below the amplifier's minimum of {amplifier_min_ohms} ohm")
        else:
            out["problems"].append("The amplifier's minimum load was not given, so impedance is not checked")
    else:
        return {"error": "system must be line_100v, line_70v or low_impedance"}
    if amplifier_watts:
        if total > float(amplifier_watts):
            out["problems"].append(f"Total of {round(total, 1)} W is more than the amplifier's {amplifier_watts} W")
    else:
        out["problems"].append("Amplifier output was not given, so capacity is not checked")
    return out


class Toolbox:
    def __init__(self):
        self.evidence = {}   # id -> what the model was shown
        self.viewed = []     # drawings opened with view_drawing
        self._calcs = 0

    def _show(self, view, limit=1500):
        self.evidence[view["id"]] = view
        return {"id": view["id"], "manual": view["name"], "document_id": view["doc"], "page": view["page"], "title": view["title"],
                "text": view["text"][:limit]}

    def _split(self, views):
        return {"passages": [self._show(v) for v in views if v["kind"] != "figure"],
                "drawings": [self._show(v, 400) for v in views if v["kind"] == "figure"]}

    def run(self, name, args):
        """Returns (result, image bytes or None). Problems come back as data so the model can adjust."""
        handler = getattr(self, f"_t_{name}", None)
        if not handler:
            return {"error": f"There is no tool called {name}"}, None
        try:
            result = handler(**args)
        except TypeError:
            return {"error": "Wrong or missing arguments"}, None
        return result if isinstance(result, tuple) else (result, None)

    def _t_search_manuals(self, query, product=""):
        r = index.search(str(query)[:500], product=str(product)[:60])
        out = self._split(r["passages"] + r["figures"])
        if r["unknown_products"]:
            out["warning"] = f"No manual covers {', '.join(r['unknown_products'])}. These results are for other products."
        return out

    def _t_read_page(self, document_id, page):
        found = index.page(str(document_id), int(page))
        return self._split(found) if found else {"error": "No such page"}

    def _t_view_drawing(self, figure_id):
        v = self.evidence.get(str(figure_id))
        if not v or v.get("kind") != "figure":
            return {"error": "Use an F id returned by search_manuals or read_page"}
        if v["id"] not in self.viewed:
            self.viewed.append(v["id"])
        return {"id": v["id"], "title": v["title"], "manual": v["name"], "page": v["page"]}, image_bytes(v)

    def _t_lookup_specs(self, product):
        keys = models_in(str(product))
        found = [r for k in keys for r in db.rows("SELECT id, product, name, value, source FROM specs WHERE product_key = :k ORDER BY name", k=k)]
        for r in found:
            self.evidence[f"S{r['id']}"] = {"id": f"S{r['id']}", "kind": "spec", "name": "Checked specifications", "page": None,
                                            "title": r["product"], "text": f"{r['product']} {r['name']}: {r['value']}"}
        return {"specs": [{"id": f"S{r['id']}", **{k: r[k] for k in ("product", "name", "value", "source")}} for r in found],
                **({} if found else {"note": "No checked specifications for this product. Use the manual and cite it."})}

    def _t_list_manuals(self):
        return {"manuals": index.documents()}

    def _t_speaker_load(self, **args):
        r = speaker_load(**args)
        if "error" not in r:
            self._calcs += 1
            r = {"id": f"C{self._calcs}", **r}
            self.evidence[r["id"]] = {"id": r["id"], "kind": "calculation", "name": "Load calculation", "page": None,
                                      "title": "Speaker load", "text": f"Input {args}. Result {r}"}
        return r


def image_bytes(view, limit=1600):
    """The drawing as a JPEG small enough to send to the model."""
    path = settings().storage_dir / "files" / view["doc"] / view["url"].rsplit("/", 1)[1]
    with Image.open(path) as im:
        im = im.convert("RGB")
        im.thumbnail((limit, limit))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=88)
    return buf.getvalue()
