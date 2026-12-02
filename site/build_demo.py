#!/usr/bin/env python3
"""Bakes the real Cortex page and the real API responses for the bundled demo corpus into one static file, site/demo.html.
No server needed to view it, so the showcase page can embed it. Re-run after changing notes/ or brain_app.py:
    python3 site/build_demo.py
"""
import json, sys, tempfile, urllib.parse
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import brain, brain_app

QUERIES = ["when does the Lichen Atlas go to press", "who is Marisol Quenby", "what paper do we use for the interior",
           "who handles distribution", "what came out of the press check"]
J = "const j=async u=>{const r=await fetch(u);if(!r.ok)throw new Error(u+' '+r.status);return r.json()};"
SHIM = ("const j=async u=>{const k=u.replace(/[?&]since=.*/,'');if(k in DATA)return DATA[k];"
        "if(k.startsWith('/api/recall'))return{q:'',sources:[]};if(k.startsWith('/api/pulse'))return DATA['/api/pulse'];throw new Error(u)};")
EMBED_CSS = ("<style>header,#hud-bm,#modes,#stats{display:none!important}#ttl{top:14px!important;left:16px!important}"
             "#ttl b{font-size:15px!important;letter-spacing:.35em!important}#ttl span{display:none!important}"
             "#res{top:14px!important;right:12px!important;left:auto!important;width:min(300px,calc(100vw - 24px))!important;max-height:45vh!important}"
             "@media(max-width:600px){#res{top:40px!important;left:12px!important;right:12px!important;width:auto!important;max-height:26%!important}}</style>")
DRIVER = """
addEventListener('message',e=>{if(e.data&&e.data.cortexRecall){manual=Date.now();NEURAL.recall(e.data.cortexRecall)}});
let manual=0,qi=0;const QS=Object.keys(DATA).filter(k=>k.startsWith('/api/recall')).map(k=>decodeURIComponent(k.split('q=')[1]));
setTimeout(function loop(){if(Date.now()-manual>30000&&NEURAL.isLoaded())NEURAL.recall(QS[qi++%QS.length]);setTimeout(loop,16000)},2500);
"""

with tempfile.TemporaryDirectory() as td:
    brain.configure(db=Path(td) / "d.db")
    brain.ingest(brain_app.db())
    data = {"/api/graph": brain_app.api_graph_all(), "/api/stats": brain_app.api_stats(), "/api/pulse": {"now": 0, "events": []}}
    for q in QUERIES:
        data["/api/recall?q=" + urllib.parse.quote(q, safe="")] = brain_app.api_recall(q)

page = brain_app.PAGE
assert J in page and "addEventListener('hashchange',route);route();" in page and "cam.s=Math.min(W,H*1.4)/1150" in page
page = page.replace(J, "const DATA=" + json.dumps(data, separators=(",", ":")) + ";" + SHIM)
page = page.replace("addEventListener('hashchange',route);route();", "NEURAL.show();" + DRIVER)  # neural view only, no note pages in the embed
page = page.replace("cam.s=Math.min(W,H*1.4)/1150", "cam.s=Math.min(W*1.5,H*1.7)/(W<600?430:620)")
page = page.replace("</head>", EMBED_CSS + "</head>", 1)
(HERE / "demo.html").write_text(page)
print(f"site/demo.html written: {len(page)//1024} KB, {len(data['/api/graph']['nodes'])} nodes, {len(QUERIES)} baked recalls")
for q in QUERIES:
    r = data["/api/recall?q=" + urllib.parse.quote(q, safe="")]["sources"]
    print(f"  {q!r} -> {[x['title'] for x in r[:2]]}")
