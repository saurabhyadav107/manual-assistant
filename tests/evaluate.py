"""Search quality on the real sample manuals, without the LLM: python -m tests.evaluate"""
import sys

from app import index

# question, file prefix, acceptable figure pages (empty = no figure needed), acceptable passage pages
CASES = [
    ("How do I connect speakers to the CMA-5400?", "CM-5000", {10}, set()),
    ("Show the interconnection wiring diagram for CM-5000", "CM-5000", {10}, set()),
    ("How to use junction box CB-45?", "CM-5000", {12}, {12}),
    ("junction box circuit diagram", "CM-5000", {12}, set()),
    ("DC injection box CB-54 connection for long cables", "CM-5000", {14}, {14}),
    ("board room conference setup", "CM-5000", {11}, set()),
    ("8 pin connector pin configuration", "CM-5000", {13}, {13}),
    ("rear panel of CMA-5400, what is the battery terminal strip for", "CM-5000", {6}, {6}),
    ("front panel controls MIC-1 volume bass treble", "CM-5000", {5}, {5}),
    ("dimensions of chairman unit CMC-5100", "CM-5000", {15}, {15, 16}),
    ("remote control battery replacement", "CM-5000", {9}, {9}),
    ("What is the power output of CMA-5400?", "CM-5000", set(), {16}),
    ("AIP-8000 system diagram control room remote area", "AIP-8000", {7}, set()),
    ("AIP-P25HS horn speaker", "AIP-8000", {6}, {6}),
    ("AIP-804IC intercom unit", "AIP-8000", {4}, {4}),
    ("AIP-805AI alarm interface", "AIP-8000", {4}, {4}),
    ("emergency intercom panel yellow telephone AIP-807IP", "AIP-8000", {5}, {5}),
    # Added after ranking was tuned; do not tune on these.
    ("where do I plug in a wireless microphone receiver and CD player", "CM-5000", {10}, set()),
    ("convention centre seating layout with podium microphone", "CM-5000", {5, 11}, set()),
    ("how do I pair my phone over bluetooth", "CM-5000", set(), {9}),
    ("which way to insert USB pen drive and SD card", "CM-5000", {8}, {8}),
    ("CMD-5200 delegate unit parts", "CM-5000", {7}, {7}),
    ("4 pin plug pin numbers for DC supply cable", "CM-5000", {13}, {13}),
    ("AIP-801NM paging mic console", "AIP-8000", {3}, {3}),
    ("column speaker with PoE", "AIP-8000", {6}, {6}),
    ("how many units can one line support before splitting", "CM-5000", {11, 14}, {14}),
    # Second batch of manuals; written from the pages before looking at any results.
    ("how to connect video processor DCW-8504VP with camera and host unit", "DCW-8504", {6}, {6}),
    ("DCW-8504VP rear panel ports", "DCW-8504", {5}, {5}),
    ("video processor RF settings screen", "DCW-8504", {12}, {12}),
    ("DCW-8503R antenna connection", "DCW-8500", {7}, {7}),
    ("connect DCW-8503R host unit to amplifier sound system", "DCW-8500", {4, 8}, {8}),
    ("DCW-8500 microphone unit can not be charged", "DCW-8500", set(), {15}),
    ("how to set room number on DCW-8500 host unit", "DCW-8500", {8, 11, 12}, {11, 12}),
    ("DSP software equaliser DCW-8500", "DCW-8500", {14}, {14}),
    ("DCS-9000 schematic diagram with expansion unit 64 delegates", "DCS-9000", {4, 15}, set()),
    ("DCS-9300M rear panel RS485 pin configuration", "DCS-9000", {6, 11}, {6, 11}),
    ("simultaneous interpretation headphone connection DCS-9000", "DCS-9000", {14}, {14}),
    ("DCS-9400E expansion unit output input", "DCS-9000", {3, 8}, {3, 8}),
    ("how does voting work on DCS-9200D", "DCS-9000", {13, 7}, {13, 7, 5}),
    ("AIP-8000 server configuration IP address", "AIP-8000_OM", {4, 5}, {4, 5}),
    ("AIP-8000 software install PC client", "AIP-8000_OM", {8}, {8}),
    ("web login server port 81", "AIP-8000_OM", {9, 7}, {9, 7}),
    ("backup and recovery of the broadcast server", "AIP-8000_OM", {30}, {30}),
]
NOT_FOUND = ["What is the capital of France?", "best biryani recipe"]


bad = asked = shown = 0
for q, doc, figs, pages in CASES:
    r = index.search(q, max_figures=3, strict=True)
    f = [x["page"] for x in r["figures"] if x["name"].startswith(doc)]
    p = [x["page"] for x in r["passages"] if x["name"].startswith(doc)]
    ok = (not figs or bool(f[:1] and f[0] in figs)) and (not pages or bool(pages & set(p[:2])))
    bad += not ok
    asked += bool(figs)
    shown += bool(figs & set(f))
    if not ok:
        print("FAIL", q, "| figures", [(x["page"], x["title"][-40:]) for x in r["figures"]], "| pages", p)
for q in NOT_FOUND:
    r = index.search(q, strict=True)
    if r["passages"] or r["figures"]:
        bad += 1
        print("FAIL", q, "| expected nothing")
if index.search("wiring for XYZ-9999")["unknown_products"] != ["XYZ-9999"]:
    bad += 1
    print("FAIL unknown model is not flagged")
total = len(CASES) + len(NOT_FOUND) + 1
print(f"{total - bad} of {total} passed; right diagram among the 3 shown: {shown} of {asked}")
sys.exit(bool(bad))
