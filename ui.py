"""Local web workbench for self-healing-system-agent (ZERO UI).

    python ui.py --port 8000 --no-browser

Standard library only: http.server + json + threading. It imports the real
HealingAgent / SimulatedSystem / Policy / SCENARIOS and drives the full
observe -> diagnose -> propose -> gate -> act -> verify loop against the
simulator, which is badged SAMPLE in the UI. No real machine is touched.

Routes
------
    GET  /                 the workbench (single static page, ZERO design system)
    GET  /api/capabilities the static capability table
    POST /api/run          run the loop for one SAMPLE scenario

The run body accepts: { "scenario": "memory_leak", "seed": 42, "ticks": 30,
"warmup": 14, "execute": false, "auto_remediate": false,
"allow_service": ["app-worker", "nginx", "postgres"] }.

XSS safety: the server only ever emits JSON. The browser builds the DOM with
textContent / createElement, never innerHTML.
"""

import argparse
import json
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from agent import HealingAgent
from cli import SCENARIOS
from monitor import SimulatedSystem
from safety import Policy, describe_capabilities

DEFAULT_SERVICES = ["app-worker", "nginx", "postgres"]


# --------------------------------------------------------------------------
# browser app (textContent / createElement only)
# --------------------------------------------------------------------------

_APP_JS = r"""
(function(){
  function el(tag, cls, text){
    var n = document.createElement(tag);
    if(cls) n.className = cls;
    if(text instanceof Node) n.appendChild(text);
    else if(text !== undefined && text !== null) n.textContent = text;
    return n;
  }
  var OUT = {"resolved":"act-auto","unresolved":"sev-critical",
             "observing":"act-accept","awaiting-approval":"sev-high","open":"act-accept"};
  var TIER = {"safe":"act-auto","disruptive":"sev-high","destructive":"sev-critical"};
  function kv(pairs){
    var g = el("div","kv"); g.style.setProperty("--n", pairs.length);
    pairs.forEach(function(p){
      var d = el("div");
      d.appendChild(el("div","k",p[0]));
      d.appendChild(el("div","v "+(p[2]||""), String(p[1])));
      g.appendChild(d);
    });
    return g;
  }
  function actionsTable(actions){
    var t = el("table","tbl");
    var head = el("tr");
    ["","action","target","tier","decision"].forEach(function(h){ head.appendChild(el("th",null,h)); });
    t.appendChild(head);
    (actions||[]).forEach(function(a){
      var tr = el("tr");
      tr.appendChild(el("td",null, el("span","tag "+(a.executed?"act-auto":"sev-high"),
        a.executed?"done":"blocked")));
      tr.appendChild(el("td",null,a.action));
      tr.appendChild(el("td","mono",a.target));
      tr.appendChild(el("td",null, el("span","tag "+(TIER[a.tier]||""), a.tier)));
      tr.appendChild(el("td",null, a.decision + (a.result?("  \u2014 "+a.result):"")));
      t.appendChild(tr);
    });
    return t;
  }
  function incidentCard(inc){
    var win = el("div","win"); win.style.marginBottom = "1px";
    var bar = el("div","bar");
    bar.appendChild(el("b",null, inc.id));
    bar.appendChild(el("span","mono mute", inc.trigger));
    var v = inc.verified;
    bar.appendChild(el("span","r tag "+(OUT[inc.outcome]||"act-accept"),
      inc.outcome + (v===null||v===undefined?"":(v?" \u2713":" \u2717"))));
    win.appendChild(bar);
    var body = el("div","body");
    if(inc.diagnosis){
      body.appendChild(el("p",null, inc.diagnosis.summary));
      body.appendChild(el("p","mono mute",
        "cause "+inc.diagnosis.cause+" \u00b7 confidence "+inc.diagnosis.confidence));
    }
    body.appendChild(actionsTable(inc.actions));
    if(inc.before && inc.after && Object.keys(inc.before).length){
      var parts = Object.keys(inc.before).filter(function(k){return k in inc.after;})
        .map(function(k){ return k+": "+Number(inc.before[k]).toFixed(1)+" -> "+Number(inc.after[k]).toFixed(1); });
      if(parts.length){ body.appendChild(el("p","mono mute","metrics  "+parts.join("  "))); }
    }
    win.appendChild(body);
    return win;
  }
  function capTable(rows){
    var t = el("table","tbl");
    var head = el("tr");
    ["action","tier","reversible","description"].forEach(function(h){ head.appendChild(el("th",null,h)); });
    t.appendChild(head);
    rows.forEach(function(r){
      var tr = el("tr");
      tr.appendChild(el("td",null,r.action));
      tr.appendChild(el("td",null, el("span","tag "+(TIER[r.tier]||""), r.tier)));
      tr.appendChild(el("td",null, r.reversible?"yes":"NO"));
      tr.appendChild(el("td",null,r.description));
      t.appendChild(tr);
    });
    return t;
  }

  function render(data){
    var s = data.summary;
    document.getElementById("tiles").textContent = "";
    document.getElementById("tiles").appendChild(kv([
      ["incidents", s.incidents],
      ["resolved", s.resolved, "act-auto"],
      ["unresolved", s.unresolved, "sev-critical"],
      ["observing", s.observing],
      ["awaiting approval", s.awaiting_approval, "sev-high"],
      ["executed", s.actions_executed],
      ["blocked", s.actions_blocked]
    ]));

    var wrap = document.getElementById("incidents");
    wrap.textContent = "";
    if((data.incidents||[]).length){
      data.incidents.forEach(function(i){ wrap.appendChild(incidentCard(i)); });
    } else {
      wrap.appendChild(el("p","empty","no incidents \u2014 nothing anomalous in this scenario"));
    }
    var causes = Object.keys(s.causes||{}).map(function(k){return k+"="+s.causes[k];}).join(", ");
    document.getElementById("runmeta").textContent =
      "SAMPLE \u00b7 " + data.scenario + " \u00b7 seed " + data.seed +
      " \u00b7 " + (data.dry_run?"dry run":"executing") + (causes?(" \u00b7 "+causes):"");
  }

  function run(){
    var btn = document.getElementById("runbtn");
    btn.disabled = true; btn.textContent = "Running\u2026";
    var services = document.getElementById("services").value.trim();
    var body = JSON.stringify({
      scenario: document.getElementById("scenario").value,
      seed: Number(document.getElementById("seed").value)||42,
      ticks: Number(document.getElementById("ticks").value)||30,
      warmup: Number(document.getElementById("warmup").value)||14,
      execute: document.getElementById("execute").checked,
      auto_remediate: document.getElementById("auto").checked,
      allow_service: services ? services.split(",").map(function(s){return s.trim();}) : null
    });
    fetch("/api/run", {method:"POST", headers:{"Content-Type":"application/json"}, body: body})
      .then(function(r){ return r.json(); })
      .then(function(j){ if(j.error){ alert("run failed: "+j.error); } else { render(j); } })
      .catch(function(e){ alert("run failed: " + e); })
      .finally(function(){ btn.disabled=false; btn.textContent="Run scenario"; });
  }

  function loadCaps(){
    fetch("/api/capabilities").then(function(r){return r.json();}).then(function(rows){
      var w = document.getElementById("caps"); w.textContent="";
      w.appendChild(capTable(rows));
    });
    fetch("/api/scenarios").then(function(r){return r.json();}).then(function(j){
      var sel = document.getElementById("scenario"); sel.textContent="";
      j.scenarios.forEach(function(s){
        var o = document.createElement("option"); o.value=s; o.textContent=s; sel.appendChild(o);
      });
    });
  }

  document.getElementById("runbtn").addEventListener("click", run);
  loadCaps();
  run();
})();
"""


_PAGE = (
    '<!doctype html><html lang=en data-theme=light><head><meta charset=utf-8>'
    '<meta name=viewport content="width=device-width,initial-scale=1">'
    '<title>Self-healing system agent</title>'
    '<script>(function(){var t=localStorage.getItem("zero-theme")||"light";'
    'document.documentElement.setAttribute("data-theme",t);})();</script>'
    '<style>'
    '@import url("https://fonts.googleapis.com/css2?family=Geist+Mono:wght@400;500;600&family=Space+Grotesk:wght@400;500;700&display=swap");'
    ':root{--s-2:.382rem;--s-1:.618rem;--s0:1rem;--s1:1.618rem;--s2:2.618rem;--s3:4.236rem;--nav:3.33rem;--edge:3.33rem;--acc:#2547C9;--future:#E39B12;'
    '--grain:url("data:image/svg+xml,%3Csvg xmlns=\'http://www.w3.org/2000/svg\' width=\'180\' height=\'180\'%3E%3Cfilter id=\'n\'%3E%3CfeTurbulence type=\'fractalNoise\' baseFrequency=\'.85\' numOctaves=\'3\' stitchTiles=\'stitch\'/%3E%3CfeColorMatrix values=\'0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 .6 0\'/%3E%3C/filter%3E%3Crect width=\'100%25\' height=\'100%25\' filter=\'url(%23n)\'/%3E%3C/svg%3E");}'
    '[data-theme="light"]{--bg:#f2f1ee;--panel:#e9e8e4;--card:#faf9f7;--line:#d9d8d3;--ink:#16161F;--mute:#6b6a66;--inv:#f2f1ee;--acc-t:#2547C9;--ok:#168F3E;--bad:#D63031;}'
    '[data-theme="dark"]{--bg:#101014;--panel:#1a1a20;--card:#16161b;--line:#2a2a31;--ink:#f2f1ee;--mute:#8d8c88;--inv:#16161F;--acc-t:#8ea2f0;--ok:#4fbf72;--bad:#ef6b6c;}'
    '*{box-sizing:border-box;margin:0;padding:0;border-radius:0;}'
    'html{scroll-behavior:smooth;}'
    'body{background:var(--bg);color:var(--ink);font:400 var(--s0)/1.618 "Space Grotesk",ui-sans-serif,system-ui,sans-serif;overflow-x:hidden;transition:background .3s,color .3s;}'
    'body::after{content:"";position:fixed;inset:0;z-index:90;pointer-events:none;background:var(--grain);opacity:.06;mix-blend-mode:multiply;}'
    '[data-theme="dark"] body::after{opacity:.1;mix-blend-mode:overlay;}'
    'a{color:inherit;text-decoration:none;}button{font:inherit;color:inherit;background:none;border:0;cursor:pointer;}'
    '.mono{font:500 .786rem/1 "Geist Mono",ui-monospace,SFMono-Regular,Menlo,monospace;letter-spacing:.14em;text-transform:uppercase;}'
    '.mute{color:var(--mute);}'
    'nav.z-nav{position:fixed;inset:0 0 auto;height:var(--nav);z-index:40;display:flex;background:var(--bg);border-bottom:1px solid var(--line);}'
    'nav.z-nav .c{display:flex;align-items:center;padding:0 var(--s0);color:var(--mute);transition:color .2s;white-space:nowrap;}'
    'nav.z-nav .c:hover{color:var(--ink);}'
    'nav.z-nav .home{width:var(--edge);justify-content:center;padding:0;border-right:1px solid var(--line);color:var(--ink);}'
    'nav.z-nav .home svg{width:1.6rem;height:1.6rem;}'
    'nav.z-nav .act{background:var(--ink);color:var(--inv);margin:auto var(--s-1) auto var(--s0);padding:.3rem .486rem;}'
    'nav.z-nav .fill{flex:1;}'
    'nav.z-nav .ic{width:var(--nav);justify-content:center;padding:0;border-left:1px solid var(--line);}'
    'nav.z-nav .ic svg{width:1rem;height:1rem;}'
    'nav.z-nav .bl{border-left:1px solid var(--line);}'
    '.frame{margin:0 var(--edge);padding-top:var(--nav);border-left:1px solid var(--line);border-right:1px solid var(--line);min-height:100vh;}'
    'section{border-bottom:1px solid var(--line);}'
    '.shead{display:flex;align-items:center;gap:var(--s-1);padding:0 var(--s1);min-height:var(--nav);border-bottom:1px solid var(--line);color:var(--mute);}'
    '.shead b{font-weight:500;color:var(--ink);}.shead .r{margin-left:auto;}'
    '.in{padding:var(--s2);}'
    'h1{font-size:var(--s3);letter-spacing:-.04em;line-height:1.02;}'
    '.lead{color:var(--mute);margin-top:var(--s-1);max-width:46rem;}'
    '.toolbar{display:flex;gap:var(--s-1);align-items:flex-end;flex-wrap:wrap;margin-top:var(--s1);}'
    '.toolbar label{display:flex;flex-direction:column;gap:.25rem;}'
    '.toolbar input[type=number]{width:6rem;}'
    '.toolbar input[type=text]{width:16rem;}'
    '.toolbar .chk{flex-direction:row;align-items:center;gap:.4rem;}'
    'select{width:14rem;}'
    '.kv{display:grid;grid-template-columns:repeat(var(--n,4),1fr);gap:1px;background:var(--line);border:1px solid var(--line);}'
    '.kv>div{background:var(--card);padding:var(--s0);}'
    '.k{font:500 .618rem/1 "Geist Mono",monospace;letter-spacing:.14em;text-transform:uppercase;color:var(--mute);}'
    '.v{font:700 var(--s1)/1.1 "Space Grotesk",sans-serif;letter-spacing:-.03em;margin-top:.382rem;}'
    '.btn{display:inline-flex;align-items:center;justify-content:center;padding:.786rem var(--s1);background:var(--ink);color:var(--inv);border:1px solid var(--ink);font:600 .68rem/1 "Geist Mono",monospace;letter-spacing:.14em;text-transform:uppercase;transition:background .2s,color .2s,transform .2s;}'
    '.btn:hover:not(:disabled){background:var(--acc);border-color:var(--acc);color:#fff;transform:translateY(-2px);}'
    '.btn:disabled{opacity:.5;cursor:not-allowed;}'
    'label.z-lbl{display:flex;flex-direction:column;gap:.382rem;font:500 .618rem/1 "Geist Mono",monospace;letter-spacing:.14em;text-transform:uppercase;color:var(--mute);}'
    'label.z-lbl.chk{flex-direction:row;align-items:center;}'
    'input[type=checkbox]{accent-color:var(--acc);}'
    'input[type=text],input[type=number],input[type=search],textarea,select{background:var(--card);color:var(--ink);border:1px solid var(--line);padding:.618rem .786rem;font:400 .9rem/1.45 "Space Grotesk",sans-serif;text-transform:none;letter-spacing:0;outline:none;border-radius:0;}'
    'input:focus,textarea:focus,select:focus{border-color:var(--acc-t);}'
    '.win{border:1px solid var(--line);background:var(--card);overflow-x:auto;}'
    '.win .bar{display:flex;align-items:center;gap:var(--s-1);padding:.618rem .786rem;border-bottom:1px solid var(--line);color:var(--mute);flex-wrap:wrap;}'
    '.win .bar b{color:var(--ink);letter-spacing:-.02em;}'
    '.win .bar .r{margin-left:auto;}'
    '.win .body{padding:var(--s0);}'
    '.tbl{width:100%;border-collapse:collapse;font-size:.82rem;}'
    '.tbl th{font:500 .618rem/1 "Geist Mono",monospace;letter-spacing:.14em;text-transform:uppercase;color:var(--mute);text-align:left;padding:.618rem .786rem;border-bottom:1px solid var(--line);background:var(--panel);}'
    '.tbl td{padding:.618rem .786rem;border-bottom:1px solid var(--line);vertical-align:top;}'
    '.tbl tr:last-child td{border-bottom:0;}'
    '.tag{font:500 .618rem/1 "Geist Mono",monospace;letter-spacing:.1em;text-transform:uppercase;padding:.3rem .382rem;border:1px solid currentColor;display:inline-block;}'
    '.sev-critical{color:var(--bad);}.sev-high{color:var(--future);}.act-auto{color:var(--ok);}.act-accept{color:var(--acc-t);}'
    '.empty{color:var(--mute);padding:var(--s1) 0;}'
    '.block{margin-top:var(--s2);}'
    'footer{margin:0 var(--edge);padding:var(--s1) var(--s2);color:var(--mute);font-size:.78rem;}'
    '@media(max-width:1000px){.kv{grid-template-columns:repeat(2,1fr);}}'
    '@media(max-width:760px){:root{--edge:0rem;}nav.z-nav .hide{display:none;}.in{padding:var(--s1) var(--s0);}.kv{grid-template-columns:1fr;}}'
    '@media(prefers-reduced-motion:reduce){*{transition:none!important;}}'
    '</style></head><body id=top>'
    '<nav class="z-nav">'
    '<a class="home" href="#top" title="ZERO">'
    '<svg class="brand-feather" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 593 680" width="24" height="28" style="width:24px;height:28px;display:block;flex-shrink:0;" aria-hidden="true"><path d="M0 0C4 1 6 3 9 5C10 6 11 6 11 7C12 7 12 7 14 9C14 9 15 10 16 11C18 12 19 13 21 14C23 16 24 17 26 18C38 27 49 38 59 48C62 50 65 53 68 55C76 63 85 71 92 80C95 83 97 85 100 88C104 92 108 96 111 100C114 103 116 105 118 108C129 119 139 131 149 143C150 145 152 147 153 149C159 155 164 162 170 169C170 170 172 172 173 173C186 190 198 206 210 223C210 224 211 224 212 225C229 250 246 275 261 301C263 304 265 307 267 310C275 324 283 337 290 351C292 354 294 357 295 360C302 372 309 385 316 398C320 405 324 412 328 419C330 424 333 429 336 434C354 467 374 504 404 529C405 530 406 530 407 531C418 542 431 549 445 557C446 558 447 558 448 558C448 559 449 559 450 560C452 561 453 562 455 564C448 562 441 560 434 556C433 556 432 556 431 555C418 549 408 541 397 532C396 531 395 531 395 530C390 526 385 521 381 516C380 515 379 514 378 513C354 486 338 452 320 420C318 416 315 412 313 408C307 397 302 387 296 377C291 367 285 357 279 347C276 342 273 336 270 331C262 317 254 303 245 289C243 286 241 284 240 281C234 271 227 262 221 252C220 251 220 250 220 250C212 239 204 228 197 217C195 215 193 213 192 210C184 200 177 190 169 180C168 179 168 178 167 178C160 168 152 158 144 148C142 146 140 144 138 142C125 126 112 110 98 95C96 93 94 91 92 89C91 88 90 87 89 86C89 85 88 85 88 84C84 80 80 76 77 73C75 71 75 71 75 69C74 69 74 69 73 69C71 67 71 67 70 65C67 62 64 59 61 56C60 56 60 55 59 54C56 52 54 49 50 46C46 42 42 38 38 34C34 30 28 25 23 20C22 19 21 18 20 17C14 12 8 7 2 2C1 2 0 1 0 1C0 1 0 0 0 0Z" fill="currentColor" transform="translate(123,101)"/><path d="M0 0C3 0 6 0 9 0C10 0 10 0 12 1C12 1 12 1 15 1C16 1 16 1 17 1C20 1 22 1 24 2C30 2 35 2 41 2C43 2 46 2 48 2C52 2 55 2 59 2C62 2 66 2 69 2C70 2 70 2 72 2C78 3 83 3 88 6C84 8 80 7 76 6C76 6 75 6 74 6C72 6 71 5 69 5C70 5 71 6 72 6C73 6 75 6 76 7C76 7 77 7 78 7C83 9 83 9 85 11C88 14 92 15 96 17C96 17 96 18 96 18C93 18 93 18 76 19C78 19 80 19 82 20C90 21 96 24 103 28C103 29 103 29 103 30C95 29 86 28 78 27C77 27 76 27 75 26C72 26 69 26 66 25C66 25 66 24 66 24C69 24 72 23 75 23C74 23 72 23 71 22C65 22 59 21 54 20C51 20 49 20 46 20C24 17 4 13 -16 6C-16 5 -15 5 -15 4C-14 4 -13 4 -12 5C-2 7 8 9 19 10C20 10 20 10 21 10C37 12 52 13 67 14C73 14 78 14 84 15C70 12 57 10 43 8C32 6 32 6 27 5C21 4 16 3 10 3C10 3 9 3 8 3C7 2 7 2 6 2C4 2 2 1 0 0Z" fill="#BB3130" transform="translate(348,514)"/><path d="M0 0C4 2 8 4 12 6C20 11 28 15 36 19C38 20 40 21 42 22C44 23 45 24 46 24C49 26 52 27 55 28C61 32 68 34 76 36C79 37 83 39 86 40C87 40 88 40 89 40C91 41 93 42 95 43C98 44 102 45 105 46C106 46 106 46 107 47C112 48 117 50 122 52C132 55 143 59 154 63C155 63 156 64 156 64C157 64 158 65 159 65C159 65 159 65 161 66C163 67 163 67 164 69C162 69 161 69 159 69C162 70 165 72 168 73C164 74 163 74 160 72C158 72 157 72 156 71C155 71 154 71 153 70C152 70 151 70 150 69C145 68 140 66 135 64C129 62 123 60 117 58C76 45 34 29 0 1C0 1 0 0 0 0ZM132 59C136 60 136 60 136 60ZM136 60C139 62 141 62 144 63C144 62 144 62 144 61C141 61 139 60 136 60Z" fill="#22853C" transform="translate(40,115)"/><path d="M0 0C0 0 0 0 2 1C36 13 71 18 108 20C111 20 115 20 118 20C119 20 120 20 121 20C131 20 142 21 152 22C153 23 154 23 155 23C158 23 161 24 164 26C155 26 146 26 137 26C147 27 156 28 166 29C166 30 166 30 166 31C155 31 145 31 134 30C132 30 130 29 127 29C126 29 124 29 122 29C117 28 111 28 106 27C88 26 72 24 55 21C54 21 54 21 53 20C34 17 17 10 0 2C0 1 0 1 0 0Z" fill="#168F3E" transform="translate(148,289)"/><path d="M0 0C4 1 7 3 11 4C33 14 59 17 83 19C82 19 82 19 81 19C78 18 74 18 71 17C71 17 71 17 68 17C67 16 66 16 64 16C64 16 63 16 62 16C59 15 59 15 56 13C61 13 65 13 69 14C77 15 86 16 94 16C108 17 122 19 135 24C136 25 138 25 139 25C141 26 144 27 146 28C146 29 146 29 146 30C146 30 146 30 144 30C136 29 128 29 120 29C80 27 36 24 1 2C1 1 0 1 0 0ZM85 23C85 23 85 24 85 24C89 24 93 24 97 24C97 24 97 23 97 23C93 23 89 23 85 23ZM97 24C97 24 97 25 97 25C99 25 101 25 103 25C103 25 103 24 103 24C101 24 99 24 97 24Z" fill="#2447C8" transform="translate(246,408)"/><path d="M0 0C3 1 6 2 9 4C22 10 36 15 50 20C51 20 52 21 53 21C78 29 103 33 129 37C142 40 154 42 167 46C167 47 166 47 166 48C111 45 46 36 1 2C1 1 0 1 0 0ZM53 24C56 26 59 26 63 27C60 25 57 24 53 24Z" fill="currentColor" transform="translate(99,208)"/><path d="M0 0C1 0 2 0 3 1C12 3 21 5 30 7C42 9 54 11 65 14C66 14 66 14 68 14C74 16 79 17 85 18C82 17 80 16 77 15C77 15 77 14 77 14C104 17 128 23 154 31C154 32 154 32 154 33C141 32 127 30 114 29C113 29 113 29 110 29C78 25 46 18 15 7C14 7 14 7 13 6C11 6 9 5 7 4C6 4 5 4 4 3C1 2 1 2 0 0ZM92 23C92 23 92 24 92 24C94 24 95 24 97 24C97 24 97 23 97 23C95 23 94 23 92 23Z" fill="#2447C8" transform="translate(86,190)"/><path d="M0 0C0 0 0 0 2 1C2 1 2 1 1 2C-34 35 -52 74 -62 120C-64 126 -65 132 -67 138C-67 138 -68 138 -68 138C-69 131 -69 125 -68 119C-68 118 -68 117 -68 116C-63 73 -40 31 -6 4C-4 3 -2 1 0 0Z" fill="#2344BD" transform="translate(454,258)"/><path d="M0 0C4 1 8 2 11 3C44 15 80 17 115 18C129 18 143 19 157 24C157 24 157 25 157 25C155 25 153 25 151 25C150 25 150 25 147 25C144 25 144 25 142 24C139 24 137 24 134 24C126 25 118 25 111 25C110 25 110 25 108 25C92 25 77 24 61 21C60 21 59 21 58 21C38 18 18 11 0 1C0 1 0 0 0 0Z" fill="#C83030" transform="translate(212,374)"/><path d="M0 0C1 0 1 1 2 1C2 1 2 1 -1 4C-18 21 -45 58 -45 84C-43 81 -41 77 -39 74C-38 78 -38 79 -40 82C-40 83 -40 84 -41 85C-41 86 -42 87 -42 88C-43 90 -44 92 -45 94C-45 94 -45 95 -46 96C-50 107 -54 118 -56 129C-56 130 -57 131 -57 132C-57 132 -57 133 -57 134C-58 136 -58 136 -60 139C-61 94 -48 50 -17 17C-11 11 -6 6 0 0ZM-29 37C-28 39 -28 39 -28 39ZM-30 39C-39 52 -47 66 -49 82C-47 80 -46 78 -45 76C-45 75 -44 74 -44 73C-44 72 -43 71 -43 70C-40 62 -36 54 -32 46C-31 45 -30 43 -29 41C-29 40 -30 40 -30 39Z" fill="#168E3D" transform="translate(437,244)"/><path d="M0 0C1 0 1 1 2 1C1 2 1 3 0 4C-7 12 -13 21 -18 30C-18 30 -18 30 -19 32C-24 41 -28 50 -32 60C-32 61 -32 61 -33 62C-42 88 -44 114 -47 141C-48 141 -48 141 -49 141C-55 100 -44 56 -19 22C-13 14 -7 7 0 0Z" fill="#2343B4" transform="translate(344,126)"/><path d="M0 0C0 0 0 0 2 1C1 2 1 2 0 2C-40 34 -61 78 -76 126C-76 126 -77 126 -77 126C-78 104 -70 82 -59 63C-59 62 -58 62 -58 61C-44 37 -25 13 0 0Z" fill="#D52F30" transform="translate(528,388)"/><path d="M0 0C0 4 0 4 -3 6C-17 22 -27 43 -35 63C-35 64 -36 64 -36 65C-43 85 -46 106 -49 126C-49 127 -49 128 -49 129C-50 130 -50 132 -50 134C-50 135 -51 137 -51 139C-52 139 -52 140 -53 140C-57 97 -45 53 -18 19C-12 12 -6 6 0 0Z" fill="#C72E2F" transform="translate(371,158)"/><path d="M0 0C0 3 0 3 -1 4C-2 5 -3 6 -3 6C-25 27 -38 56 -48 84C-48 84 -48 84 -49 86C-55 104 -59 123 -62 142C-63 142 -63 142 -64 142C-66 97 -49 51 -18 18C-13 11 -7 5 0 0ZM-60 107C-61 111 -61 115 -61 119C-61 119 -60 119 -60 119C-59 115 -59 111 -59 107C-59 107 -60 107 -60 107Z" fill="currentColor" transform="translate(423,213)"/><path d="M0 0C0 0 0 0 2 1C1 2 0 2 0 3C-2 4 -3 5 -4 6C-4 7 -5 7 -5 8C-9 11 -12 14 -15 17C-16 18 -16 18 -17 19C-24 25 -29 33 -35 40C-36 41 -36 42 -37 43C-52 63 -63 87 -72 110C-73 115 -75 120 -77 124C-78 124 -78 124 -79 124C-78 113 -76 103 -72 92C-72 91 -71 90 -71 88C-64 72 -56 56 -45 42C-44 41 -44 40 -43 39C-31 24 -16 11 0 0Z" fill="#168A3D" transform="translate(540,407)"/><path d="M0 0C0 0 1 0 2 0C7 2 13 4 19 6C20 6 21 7 22 7C24 8 26 8 28 9C28 10 28 10 28 11C45 15 45 15 52 15C52 15 53 14 53 14C55 14 58 14 60 14C62 14 64 15 66 15C68 15 70 15 72 15C80 16 88 16 95 16C96 16 96 16 98 16C102 16 106 16 110 16C127 17 145 18 162 21C162 22 162 22 162 23C28 26 28 26 1 1C1 1 0 0 0 0Z" fill="currentColor" transform="translate(180,335)"/><path d="M0 0C0 0 0 0 2 1C2 2 1 2 0 2C-29 31 -45 70 -56 109C-57 112 -58 115 -59 118C-59 120 -60 121 -60 123C-61 127 -63 131 -64 135C-64 135 -65 135 -65 135C-68 95 -46 50 -20 20C-14 13 -7 6 0 0ZM-59 100C-58 103 -58 103 -58 103ZM-60 103C-62 108 -62 111 -62 116C-60 113 -60 111 -59 107C-59 106 -59 106 -59 105C-59 104 -59 104 -59 103C-59 103 -60 103 -60 103ZM-63 116C-62 120 -62 120 -62 120Z" fill="#C32F2F" transform="translate(470,294)"/><path d="M0 0C0 0 0 0 2 0C40 12 78 18 118 21C145 23 145 23 148 26C144 26 140 27 135 27C134 27 133 27 132 27C88 31 39 22 0 1C0 1 0 0 0 0Z" fill="#C22F2F" transform="translate(126,258)"/><path d="M0 0C7 2 14 5 21 7C49 17 76 25 105 31C116 33 128 36 139 40C139 41 138 41 138 42C137 42 136 42 136 42C127 41 127 41 122 41C118 41 115 40 111 39C109 38 109 38 107 39C103 39 100 38 97 38C96 37 95 37 94 37C92 36 90 36 88 35C87 35 86 35 85 35C55 27 27 16 0 1C0 1 0 0 0 0Z" fill="#D42F30" transform="translate(64,151)"/><path d="M0 0C0 0 0 0 3 1C14 3 24 4 36 4C36 4 36 4 38 4C50 5 62 5 74 5C75 5 75 5 78 5C84 5 90 5 95 5C108 5 120 5 132 9C132 9 132 9 134 11C119 16 98 13 82 13C81 13 80 13 79 13C60 12 42 11 24 8C23 7 22 7 20 7C14 6 7 4 0 2C0 1 0 1 0 0ZM58 7C58 7 58 8 58 8C61 8 63 8 66 8C66 8 66 7 66 7C63 7 61 7 58 7Z" fill="#2547C9" transform="translate(188,317)"/><path d="M0 0C0 0 0 0 2 1C0 2 -1 4 -2 5C-3 6 -3 6 -5 8C-7 10 -10 11 -12 13C-28 27 -40 44 -51 62C-52 63 -52 65 -53 66C-63 83 -70 102 -77 120C-78 120 -78 120 -79 120C-77 90 -62 59 -42 37C-41 36 -40 35 -39 34C-37 31 -34 28 -31 25C-31 25 -31 25 -29 22C-21 14 -10 5 0 0ZM-61 71C-62 73 -63 76 -64 78C-65 78 -65 79 -65 80C-69 87 -69 87 -70 90C-70 91 -69 92 -69 93C-68 90 -66 87 -64 84C-64 83 -64 82 -63 81C-63 80 -62 79 -62 78C-62 78 -61 77 -61 76C-60 74 -60 74 -61 71Z" fill="#168E3D" transform="translate(507,349)"/><path d="M0 0C0 4 -1 4 -3 7C-15 24 -22 42 -29 61C-29 61 -30 61 -30 61C-30 59 -30 57 -30 55C-31 59 -32 63 -33 67C-32 66 -32 65 -31 64C-32 69 -32 74 -34 79C-36 91 -38 102 -39 114C-39 115 -40 116 -40 116C-40 118 -40 119 -40 121C-40 123 -41 124 -41 126C-41 126 -41 126 -43 127C-48 89 -38 48 -15 17C-10 11 -5 5 0 0Z" fill="#2143A7" transform="translate(370,183)"/><path d="M0 0C1 1 2 1 2 2C5 4 7 6 8 9C4 8 0 6 -4 4C-5 4 -6 3 -7 3C-8 2 -9 2 -10 1C-43 -16 -78 -25 -115 -27C-115 -28 -115 -28 -115 -29C-78 -36 -30 -24 0 0ZM-66 -24C-66 -23 -65 -23 -65 -22C-62 -21 -60 -21 -57 -20C-56 -20 -56 -20 -55 -20C-51 -19 -49 -19 -45 -20C-52 -22 -59 -24 -66 -24Z" fill="#2446C6" transform="translate(131,111)"/><path d="M0 0C5 1 9 2 14 3C24 6 35 8 45 10C46 10 47 10 47 10C56 11 65 12 74 13C74 13 74 13 76 14C81 14 85 15 90 15C103 16 117 19 129 26C129 27 128 27 128 28C85 26 40 17 0 1C0 1 0 0 0 0Z" fill="#2344B6" transform="translate(123,210)"/><path d="M0 0C0 0 0 0 1 3C-1 6 -2 8 -4 10C-25 37 -40 68 -50 100C-52 106 -54 112 -57 117C-63 96 -44 63 -35 46C-28 33 -20 21 -10 10C-8 8 -7 6 -5 4C-3 2 -3 2 0 0ZM-42 67C-41 69 -41 69 -41 69ZM-43 69C-44 71 -45 73 -46 75C-46 76 -46 77 -47 78C-48 81 -48 82 -47 85C-46 83 -45 81 -44 79C-44 78 -44 76 -43 75C-42 72 -42 72 -43 69Z" fill="currentColor" transform="translate(470,322)"/><path d="M0 0C0 1 0 2 0 3C-2 4 -2 4 -4 6C-15 14 -25 25 -33 37C-33 38 -34 38 -34 39C-47 58 -57 78 -65 99C-67 104 -68 108 -70 112C-70 112 -71 112 -71 112C-72 93 -64 75 -55 59C-55 58 -54 58 -54 57C-49 48 -43 39 -36 31C-36 30 -35 30 -34 29C-28 21 -20 14 -11 8C-10 7 -9 6 -8 6C-5 4 -3 2 0 0Z" fill="#2446C8" transform="translate(507,372)"/><path d="M0 0C0 4 0 4 -3 6C-26 37 -35 76 -41 113C-41 114 -41 114 -41 116C-42 117 -42 118 -42 120C-42 123 -43 125 -45 128C-48 125 -47 115 -47 111C-46 71 -28 28 0 0Z" fill="currentColor" transform="translate(383,196)"/><path d="M0 0C0 4 -1 4 -3 7C-24 40 -30 81 -31 118C-31 123 -31 128 -32 133C-42 118 -37 89 -34 72C-29 48 -20 24 -4 5C-3 3 -1 2 0 0ZM-34 89C-34 92 -34 92 -35 104C-35 104 -35 104 -33 105C-33 100 -33 94 -33 89C-33 89 -34 89 -34 89Z" fill="currentColor" transform="translate(304,103)"/><path d="M0 0C0 0 1 0 2 0C28 9 54 14 81 17C87 18 94 19 100 20C100 20 101 20 102 20C113 22 124 24 135 26C135 27 135 27 135 28C117 28 99 28 81 25C80 25 79 25 78 24C52 20 24 14 0 2C0 1 0 1 0 0Z" fill="currentColor" transform="translate(147,247)"/><path d="M0 0C4 1 8 1 12 2C14 2 15 2 17 3C19 3 21 3 23 4C24 4 25 4 26 4C30 5 34 6 37 8C40 8 40 8 42 9C43 9 43 9 45 9C46 9 47 9 48 9C49 9 50 9 51 9C53 10 56 10 58 10C56 10 56 10 49 8C49 8 49 7 49 7C55 7 62 7 68 7C70 7 72 7 75 7C85 8 96 8 106 9C106 9 106 9 108 9C119 10 130 15 140 19C140 20 140 20 140 21C137 20 134 20 130 20C130 20 130 20 128 19C123 19 118 18 113 17C107 16 101 16 95 15C93 15 91 15 89 15C88 15 86 15 85 15C58 14 33 10 6 4C5 3 4 3 3 3C1 2 1 2 0 0Z" fill="#1B8C3D" transform="translate(244,405)"/><path d="M0 0C0 4 -1 5 -3 8C-27 40 -35 80 -42 119C-43 119 -43 119 -44 119C-45 101 -44 85 -39 68C-39 68 -39 68 -38 66C-32 42 -18 17 0 0ZM-41 85C-43 93 -43 93 -43 98C-41 95 -41 94 -40 90C-40 89 -40 88 -40 87C-40 86 -40 86 -40 85C-40 85 -41 85 -41 85Z" fill="#D52F30" transform="translate(412,248)"/><path d="M0 0C1 0 1 0 2 1C29 9 58 13 87 16C103 17 119 20 134 25C134 25 134 26 134 26C109 25 85 23 60 19C60 19 60 19 58 19C37 15 37 15 33 11C30 10 28 10 25 10C19 9 13 7 8 5C7 5 6 4 6 4C1 2 1 2 0 0ZM39 12C39 12 39 13 39 13C41 13 42 13 44 13C44 13 44 12 44 12C42 12 41 12 39 12Z" fill="#173D29" transform="translate(271,438)"/><path d="M0 0C1 0 1 0 2 1C9 2 15 4 22 6C23 6 24 6 24 6C43 10 61 12 80 13C113 15 113 15 125 20C125 20 125 20 126 22C126 22 126 22 124 22C118 21 112 21 105 21C104 21 104 21 103 21C101 21 100 21 98 21C65 20 29 18 0 1C0 1 0 0 0 0ZM60 15C60 15 60 16 60 16C68 17 76 17 84 18C77 14 68 15 60 15Z" fill="#2547C9" transform="translate(292,464)"/><path d="M0 0C1 0 1 1 2 1C1 2 1 2 0 3C-27 32 -43 67 -55 104C-56 104 -56 104 -57 104C-54 62 -31 27 0 0ZM-46 65C-45 67 -45 67 -45 67ZM-48 70C-47 72 -47 72 -47 72Z" fill="currentColor" transform="translate(533,453)"/><path d="M0 0C0 1 1 1 1 2C0 4 0 4 -1 6C-0 5 1 5 2 4C1 7 0 10 -2 13C-13 35 -20 58 -25 81C-25 82 -26 83 -26 84C-26 85 -26 86 -27 88C-28 93 -28 93 -29 95C-30 95 -30 95 -31 95C-33 63 -20 27 -1 1C-1 1 0 0 0 0Z" fill="currentColor" transform="translate(426,318)"/><path d="M0 0C0 4 -1 6 -3 9C-16 37 -15 71 -10 102C-10 105 -10 109 -10 112C-10 114 -10 115 -10 116C-10 117 -10 118 -10 119C-15 114 -15 107 -15 101C-15 99 -15 98 -15 96C-15 93 -15 90 -16 87C-16 91 -16 95 -16 99C-26 79 -21 48 -15 28C-11 18 -7 8 0 0Z" fill="#BE2D2E" transform="translate(249,81)"/><path d="M0 0C7 1 13 1 20 2C36 4 51 5 67 6C80 6 92 7 105 9C106 9 107 9 108 10C109 10 110 10 111 10C112 10 113 10 114 10C115 11 115 11 116 11C116 11 116 11 117 13C81 21 35 10 0 1C0 1 0 0 0 0Z" fill="#168A3C" transform="translate(185,288)"/><path d="M0 0C1 3 1 4 0 8C-6 35 0 63 3 90C3 91 4 92 4 93C4 94 4 96 4 97C5 102 5 106 5 110C4 110 4 110 3 110C-2 96 -5 83 -7 69C-7 68 -7 66 -8 65C-10 44 -8 22 -1 1C-1 1 0 0 0 0Z" fill="#2344B7" transform="translate(224,78)"/><path d="M0 0C1 0 1 1 2 1C9 5 16 9 24 12C24 12 25 13 26 13C37 18 48 23 60 28C77 35 95 43 111 52C107 54 102 51 97 50C96 49 95 49 94 49C82 45 70 40 59 35C59 35 59 35 57 34C40 26 23 17 8 7C6 6 4 4 2 3C1 3 1 2 0 2C0 1 0 1 0 0Z" fill="currentColor" transform="translate(64,100)"/><path d="M0 0C0 3 0 4 -2 6C-3 7 -3 8 -4 9C-4 9 -5 10 -5 11C-13 22 -18 34 -22 47C-23 49 -23 51 -24 53C-30 74 -34 97 -38 119C-39 119 -39 119 -40 119C-40 102 -41 86 -36 70C-36 69 -36 68 -35 68C-28 43 -17 19 0 0Z" fill="#187D39" transform="translate(389,221)"/><path d="M0 0C1 0 1 1 2 1C1 2 1 2 0 2C-12 14 -22 28 -30 43C-30 43 -30 43 -31 45C-41 62 -47 80 -53 98C-53 98 -54 98 -54 98C-56 74 -44 47 -28 28C-28 28 -28 28 -26 26C-25 25 -25 24 -24 24C-20 19 -15 14 -11 10C-10 9 -10 9 -9 8C-6 5 -3 2 0 0ZM-23 24C-23 27 -23 27 -23 27ZM-26 28C-25 30 -25 30 -25 30Z" fill="#2242AF" transform="translate(538,474)"/><path d="M0 0C1 0 1 0 2 0C20 2 37 4 55 4C82 5 82 5 95 6C96 6 96 6 98 6C105 7 113 8 120 10C120 10 120 11 120 11C112 12 105 12 97 12C96 12 96 12 95 12C78 12 62 11 45 9C44 9 44 9 43 9C11 5 11 5 1 2C1 1 0 1 0 0ZM104 9C108 10 108 10 108 10Z" fill="currentColor" transform="translate(212,332)"/><path d="M0 0C0 0 1 0 1 0C1 1 1 1 1 2C4 36 13 64 27 95C28 96 28 96 28 97C29 98 29 100 30 101C31 103 31 104 32 106C32 107 31 107 31 108C8 79 -3 43 -1 6C-1 4 0 2 0 0Z" fill="#D63031" transform="translate(127,16)"/><path d="M0 0C3 0 6 0 9 0C10 0 10 0 12 1C12 1 12 1 15 1C16 1 16 1 17 1C20 1 22 1 24 2C30 2 35 2 41 2C43 2 46 2 48 2C52 2 55 2 59 2C62 2 66 2 69 2C70 2 70 2 72 2C78 3 83 3 88 6C84 8 80 7 76 6C76 6 75 6 74 6C72 6 71 5 69 5C70 5 71 6 72 6C73 6 75 6 76 7C76 7 77 7 78 7C83 9 83 9 85 11C88 14 92 15 96 17C96 17 96 18 96 18C84 18 73 18 62 17C61 16 60 16 58 16C57 16 56 16 55 16C54 16 53 16 52 16C52 15 51 15 50 15C50 15 50 15 49 13C73 14 73 14 84 15C70 12 57 10 43 8C32 6 32 6 27 5C21 4 16 3 10 3C10 3 9 3 8 3C7 2 7 2 6 2C4 2 2 1 0 0Z" fill="#175F33" transform="translate(348,514)"/><path d="M0 0C1 0 1 1 2 1C2 2 1 2 1 3C-8 24 -11 48 -11 71C-11 72 -11 73 -11 74C-11 82 -11 89 -10 96C-10 102 -10 108 -10 114C-11 114 -11 113 -12 113C-13 107 -13 101 -14 96C-14 95 -14 94 -14 93C-14 90 -14 88 -14 86C-14 90 -15 93 -15 97C-15 97 -16 97 -16 97C-23 63 -16 30 0 0Z" fill="#D63031" transform="translate(261,98)"/><path d="M0 0C29 1 60 9 82 30C85 34 88 37 90 42C85 39 79 35 74 32C54 17 28 6 3 2C2 2 2 2 1 2C1 1 0 1 0 0Z" fill="#CE2E30" transform="translate(54,68)"/><path d="M0 0C0 3 0 4 -2 6C-2 7 -3 8 -3 8C-4 10 -5 11 -6 13C-7 14 -8 16 -9 18C-9 19 -8 20 -8 21C-9 23 -10 25 -11 27C-21 44 -26 62 -32 81C-33 81 -33 82 -33 83C-34 84 -34 86 -35 88C-36 91 -36 91 -38 93C-37 59 -22 26 0 0ZM-11 20C-10 22 -10 22 -10 22Z" fill="#287A39" transform="translate(458,363)"/><path d="M0 0C1 2 1 2 0 4C0 5 -0 5 0 6C-1 7 -1 8 -1 9C-2 10 -2 10 -2 11C-7 26 -11 42 -12 58C-12 59 -12 60 -12 60C-12 70 -12 80 -13 90C-13 92 -13 93 -13 95C-13 100 -13 104 -13 109C-14 109 -14 108 -15 108C-16 105 -16 102 -16 99C-16 99 -16 99 -16 97C-17 95 -17 93 -17 91C-17 91 -18 91 -18 91C-24 65 -16 37 -6 13C-4 10 -3 6 -2 3C-1 1 -1 1 0 0Z" fill="#178B43" transform="translate(276,117)"/><path d="M0 0C1 2 1 2 0 4C0 4 0 4 0 6C-1 7 -1 7 -2 8C-2 9 -2 10 -3 11C-11 31 -16 52 -18 74C-18 74 -18 75 -18 76C-19 80 -19 83 -20 87C-20 88 -20 89 -20 89C-20 91 -20 93 -20 95C-21 98 -21 98 -23 100C-31 67 -18 31 -2 3C-1 1 -1 1 0 0Z" fill="#192A47" transform="translate(330,182)"/><path d="M0 0C1 0 2 0 4 1C23 3 42 5 62 5C77 6 91 8 106 13C106 13 106 14 106 14C96 14 85 14 74 13C72 13 70 13 67 13C57 12 47 11 37 10C37 10 37 9 37 9C40 9 40 9 53 8C51 8 50 8 48 8C32 9 14 9 0 1C0 1 0 0 0 0Z" fill="#188D3E" transform="translate(351,541)"/><path d="M0 0C1 3 1 6 0 10C-3 35 5 62 14 86C16 92 17 97 18 103C17 103 17 103 16 103C8 88 2 73 -2 57C-2 56 -2 55 -3 55C-7 37 -6 17 0 0ZM2 60C3 67 4 73 7 79C8 79 8 80 9 80C8 73 6 67 3 60C3 60 2 60 2 60Z" fill="#178E3D" transform="translate(182,56)"/><path d="M0 0C1 4 0 4 -1 8C-6 19 -7 31 -9 43C-9 44 -9 45 -10 46C-10 51 -10 56 -10 61C-11 62 -11 63 -11 64C-11 67 -11 71 -11 74C-11 76 -11 78 -11 81C-12 86 -12 92 -12 97C-13 97 -13 96 -14 96C-24 66 -16 32 -2 4C-1 3 -1 1 0 0Z" fill="#168F3E" transform="translate(297,156)"/><path d="M0 0C2 0 2 0 4 1C19 4 34 5 49 6C64 7 78 8 93 14C94 14 94 14 95 15C98 15 100 16 102 17C102 18 102 18 102 19C94 18 86 18 78 16C77 16 76 16 75 16C72 15 68 15 65 14C64 14 63 14 61 14C46 12 31 9 16 6C16 6 15 6 14 6C3 3 3 3 -1 1C-1 1 0 0 0 0Z" fill="currentColor" transform="translate(297,433)"/><path d="M0 0C0 0 1 0 1 0C1 1 1 1 1 2C1 35 10 66 18 98C18 98 18 98 16 99C1 69 -7 33 0 0Z" fill="currentColor" transform="translate(197,74)"/><path d="M0 0C1 0 2 0 3 0C11 1 19 2 28 3C29 3 30 3 31 4C35 4 39 4 43 5C72 8 72 8 81 12C82 12 84 13 86 13C88 14 90 14 92 15C92 16 92 16 92 17C11 11 11 11 0 0Z" fill="currentColor" transform="translate(381,568)"/><path d="M0 0C0 1 0 2 0 3C0 3 0 3 -3 6C-13 16 -20 29 -27 42C-27 43 -28 43 -28 44C-35 57 -39 70 -44 84C-45 88 -47 91 -48 95C-48 95 -49 95 -49 95C-50 75 -43 56 -32 39C-31 39 -31 40 -30 40C-29 39 -29 38 -28 37C-26 33 -24 30 -21 26C-20 24 -19 23 -18 21C-13 13 -7 6 0 0Z" fill="#4A2326" transform="translate(493,404)"/><path d="M0 0C3 1 6 2 9 4C31 15 56 24 81 28C83 29 83 29 85 31C87 32 87 32 89 33C90 33 90 33 91 33C92 34 92 34 93 34C93 34 93 35 93 35C88 35 84 35 79 33C76 33 76 33 73 33C67 33 62 31 56 29C56 29 56 29 53 28C6 12 6 12 0 0ZM53 24C56 26 59 26 63 27C60 25 57 24 53 24Z" fill="#2446C8" transform="translate(99,208)"/><path d="M0 0C7 0 13 1 20 2C29 3 38 3 47 4C80 4 80 4 93 9C94 9 95 9 96 9C98 10 101 11 104 12C104 13 104 13 104 14C97 14 91 14 84 13C84 13 83 13 82 13C79 12 76 12 73 12C71 12 69 11 68 11C63 10 58 10 53 9C51 9 49 9 47 8C36 7 26 6 15 4C14 4 13 4 12 3C11 3 10 3 9 3C8 3 7 3 6 2C4 2 2 1 0 0Z" fill="#2C813B" transform="translate(258,376)"/><path d="M0 0C0 0 0 0 3 0C15 2 26 2 38 3C72 4 72 4 86 8C87 9 87 9 89 9C91 10 93 10 95 11C95 11 95 11 96 13C87 13 78 13 68 12C67 12 66 12 64 12C52 10 40 9 29 7C28 7 27 7 26 6C23 6 21 6 18 5C17 5 16 5 16 5C10 4 5 3 0 2C0 1 0 1 0 0Z" fill="currentColor" transform="translate(281,401)"/><path d="M0 0C1 0 1 0 2 0C14 1 26 2 38 2C56 3 70 7 87 13C86 13 85 14 84 14C84 15 84 15 84 16C79 16 75 15 70 14C63 12 55 11 48 10C47 10 46 9 44 9C40 8 35 8 30 7C26 6 23 6 19 5C18 5 17 5 16 4C10 4 5 3 0 1C0 1 0 0 0 0Z" fill="#B72D2E" transform="translate(326,463)"/><path d="M0 0C1 0 1 0 2 0C19 2 36 2 53 2C84 3 84 3 99 9C99 9 99 10 99 10C83 10 67 10 51 8C48 8 44 7 41 7C27 6 14 4 0 2C0 1 0 1 0 0Z" fill="#421E24" transform="translate(254,364)"/><path d="M0 0C3 0 6 1 10 1C22 3 34 5 46 6C47 6 48 6 49 6C53 7 57 7 62 7C70 8 78 9 86 11C87 12 87 12 88 12C94 13 98 16 103 18C103 18 103 19 103 19C95 19 88 18 80 17C79 17 78 16 77 16C66 14 56 12 45 10C35 8 24 6 14 4C9 4 4 3 0 1C0 1 0 0 0 0Z" fill="currentColor" transform="translate(124,189)"/><path d="M0 0C4 1 8 2 13 4C13 4 13 4 15 5C16 5 18 6 20 6C22 7 24 8 27 9C40 14 53 19 65 26C65 26 65 27 65 27C56 27 49 24 41 22C40 21 40 21 39 21C7 10 7 10 -6 2C-3 1 -2 2 1 2C2 3 2 3 4 3C5 4 5 4 6 4C4 3 2 2 0 1C0 1 0 0 0 0Z" fill="#16853B" transform="translate(128,145)"/><path d="M0 0C0 0 0 0 2 0C11 1 19 1 28 1C28 1 28 1 31 1C36 1 40 1 45 1C48 1 52 1 55 1C56 1 56 1 58 1C65 2 70 3 76 6C77 6 78 7 79 8C80 8 81 8 82 9C82 9 83 10 84 10C84 10 84 10 86 11C82 12 81 12 77 11C71 10 66 10 60 9C60 9 60 9 58 9C56 9 54 8 52 8C35 7 18 5 0 2C0 1 0 1 0 0Z" fill="#168F3E" transform="translate(348,503)"/><path d="M0 0C0 3 0 3 -1 4C-2 5 -3 6 -3 6C-19 22 -31 43 -40 63C-41 63 -41 63 -42 63C-43 64 -43 66 -44 67C-46 66 -46 66 -47 65C-47 66 -47 67 -47 68C-48 68 -48 68 -49 68C-47 62 -45 56 -42 51C-42 50 -41 49 -41 49C-37 41 -32 35 -27 28C-26 27 -26 26 -25 25C-18 16 -9 8 0 0Z" fill="#188D3D" transform="translate(423,213)"/><path d="M0 0C0 1 1 1 1 2C-1 5 -2 8 -4 12C-6 15 -6 15 -6 18C-7 22 -8 25 -10 29C-14 37 -17 46 -20 55C-21 56 -22 58 -22 60C-23 63 -25 67 -26 71C-26 71 -27 71 -27 71C-28 46 -16 19 0 0Z" fill="#188B41" transform="translate(496,474)"/><path d="M0 0C1 0 2 0 3 0C6 1 9 1 12 1C13 1 14 1 15 2C16 2 18 2 19 2C21 2 24 2 27 2C31 2 35 2 39 2C59 3 77 5 96 13C96 13 96 14 96 14C85 14 74 12 63 10C48 8 32 5 17 5C11 4 6 3 0 1C0 1 0 0 0 0Z" fill="currentColor" transform="translate(329,485)"/><path d="M0 0C27 3 52 9 77 17C77 18 77 18 77 19C71 18 66 18 60 17C58 17 56 17 54 17C52 17 49 16 46 16C45 16 44 16 43 16C37 15 37 15 35 13C38 13 40 12 43 12C42 12 42 12 41 12C32 10 24 8 15 5C14 5 13 5 12 4C10 4 9 4 8 4C7 4 7 4 5 3C2 2 2 2 0 0Z" fill="currentColor" transform="translate(163,204)"/><path d="M0 0C1 0 1 1 2 1C2 1 2 1 -1 4C-20 23 -33 50 -43 75C-44 75 -44 75 -45 75C-44 71 -43 68 -41 64C-41 63 -40 62 -40 61C-39 60 -39 58 -38 57C-37 55 -36 53 -35 51C-34 50 -34 49 -33 48C-32 45 -32 45 -31 42C-32 43 -32 44 -33 45C-34 47 -34 48 -35 50C-36 50 -36 50 -37 52C-38 54 -39 55 -40 57C-41 57 -41 57 -42 57C-35 34 -16 16 0 0ZM-29 37C-28 39 -28 39 -28 39Z" fill="#168F3E" transform="translate(437,244)"/><path d="M0 0C1 0 2 0 3 0C4 0 5 0 7 0C8 0 8 0 9 1C14 1 19 1 24 1C40 1 54 3 69 10C69 11 69 11 69 12C56 11 43 9 30 7C27 6 24 6 21 6C19 5 17 5 15 5C14 4 14 4 12 4C8 4 4 3 0 2C0 1 0 1 0 0Z" fill="#1F4D8F" transform="translate(396,557)"/><path d="M0 0C2 0 3 0 5 0C6 0 6 1 7 1C9 1 11 1 13 2C17 2 20 2 24 2C26 2 28 3 29 3C32 3 34 3 37 3C39 3 42 3 44 3C45 3 46 4 47 4C52 4 56 5 61 6C63 6 64 7 66 7C67 7 68 7 68 8C69 8 70 8 71 8C72 8 73 8 74 9C76 9 78 10 80 10C80 10 80 11 80 11C54 12 25 10 0 1C0 1 0 0 0 0Z" fill="#206786" transform="translate(347,493)"/><path d="M0 0C1 1 2 1 3 2C3 2 3 2 3 4C2 7 2 10 2 12C1 13 1 14 1 15C0 27 -1 39 -2 50C-2 57 -2 63 -3 69C-9 60 -8 47 -8 37C-7 38 -6 39 -5 40C-5 39 -5 38 -5 37C-6 26 -5 11 0 0Z" fill="#175B44" transform="translate(275,167)"/><path d="M0 0C2 3 3 5 3 8C6 20 12 31 17 42C19 45 20 49 21 53C22 57 24 61 26 65C27 67 27 67 26 70C13 50 -1 25 0 0Z" fill="currentColor" transform="translate(148,66)"/><path d="M0 0C5 0 9 0 13 1C21 2 30 3 38 3C51 4 64 5 76 10C76 11 76 11 76 12C75 12 74 12 72 12C70 11 67 11 64 10C62 10 61 10 60 10C59 10 59 10 58 10C55 9 52 9 49 8C47 8 45 8 43 7C41 7 40 7 39 7C38 7 38 7 37 7C6 4 6 4 0 0Z" fill="#184C43" transform="translate(302,421)"/><path d="M0 0C0 0 1 0 1 0C1 6 0 12 -2 18C-3 21 -3 24 -3 27C-3 32 -4 36 -5 41C-6 43 -6 45 -7 47C-7 48 -7 49 -7 50C-8 53 -9 56 -9 59C-10 59 -10 59 -11 59C-11 51 -11 44 -10 36C-10 35 -10 34 -10 33C-9 27 -8 22 -6 16C-6 15 -6 14 -5 14C-4 12 -4 10 -3 7C-2 7 -2 6 -2 5C-1 4 -1 2 0 0ZM-7 24C-8 28 -8 32 -8 36C-8 36 -7 36 -7 36C-6 32 -6 28 -6 24C-6 24 -7 24 -7 24Z" fill="#5A543A" transform="translate(370,296)"/><path d="M0 0C0 0 1 0 2 0C7 2 13 4 19 6C20 6 21 7 22 7C24 8 26 8 28 9C28 10 28 10 28 11C45 15 45 15 52 15C52 15 53 14 53 14C56 14 58 14 61 14C62 14 63 14 63 15C65 15 67 15 69 15C69 16 69 17 69 18C68 18 68 18 67 18C66 18 65 18 64 18C63 18 62 19 61 19C58 19 58 19 55 20C53 20 53 20 50 19C49 19 48 18 47 18C46 18 44 18 43 17C42 17 41 17 40 17C26 13 13 8 0 1C0 1 0 0 0 0Z" fill="#204C9F" transform="translate(180,335)"/><path d="M0 0C1 0 1 1 2 1C1 5 0 8 -2 12C-2 13 -3 14 -3 15C-3 15 -3 15 -5 18C-8 25 -12 32 -14 39C-15 42 -17 43 -20 44C-20 43 -19 41 -19 40C-19 39 -19 38 -18 37C-18 35 -18 35 -17 32C-16 32 -16 32 -15 32C-15 31 -16 30 -16 29C-16 28 -15 28 -15 27C-14 27 -14 27 -13 27C-13 26 -13 25 -13 24C-12 18 -9 14 -6 9C-6 8 -5 7 -4 6C-4 5 -4 5 -3 4C-2 4 -2 4 -1 4C-1 3 0 1 0 0Z" fill="#1D4B7A" transform="translate(501,493)"/><path d="M0 0C21 1 43 2 62 12C62 12 62 13 62 13C60 13 59 13 58 13C57 13 56 13 55 13C53 13 53 13 51 11C41 8 31 7 20 5C17 5 14 4 10 4C10 4 9 4 8 4C5 3 2 2 0 1C0 1 0 0 0 0Z" fill="#D63031" transform="translate(165,195)"/><path d="M0 0C7 0 14 0 21 2C22 2 22 2 23 2C26 2 28 3 30 3C30 4 30 4 30 5C23 5 16 5 8 6C6 6 3 6 1 6C-3 6 -6 6 -10 6C-11 6 -12 6 -13 6C-14 6 -15 6 -16 6C-17 6 -18 6 -19 6C-19 6 -19 6 -21 6C-22 5 -22 4 -23 3C-15 2 -8 2 0 1C0 1 0 0 0 0Z" fill="#2547C9" transform="translate(312,353)"/><path d="M0 0C1 4 1 4 0 8C0 9 -1 10 -1 11C-1 12 -2 13 -2 14C-5 25 -8 36 -9 47C-10 48 -10 49 -10 49C-11 54 -11 58 -12 62C-13 62 -13 62 -14 62C-14 59 -14 56 -14 53C-14 52 -14 51 -14 50C-14 44 -13 40 -11 34C-10 34 -10 34 -9 34C-9 33 -9 32 -9 30C-8 25 -7 20 -5 14C-5 13 -4 12 -4 11C-3 7 -2 4 0 0Z" fill="#442526" transform="translate(382,305)"/><path d="M0 0C6 1 11 2 16 3C17 3 18 3 18 3C21 4 23 4 26 5C26 5 26 5 28 5C41 8 53 11 65 15C65 16 64 16 64 17C59 17 55 16 51 15C46 13 42 12 38 11C37 11 37 11 35 11C33 10 30 9 27 9C18 6 9 4 0 1C0 1 0 0 0 0Z" fill="currentColor" transform="translate(138,176)"/><path d="M0 0C24 0 47 1 70 4C70 5 70 5 70 6C59 6 48 6 37 5C35 4 32 4 30 4C29 4 27 4 26 4C22 3 18 3 14 3C14 3 13 3 12 3C10 2 8 2 6 2C3 2 3 2 0 0Z" fill="#164D2D" transform="translate(244,314)"/><path d="M0 0C2 4 2 4 1 7C0 9 0 10 -1 12C-4 19 -7 26 -10 34C-11 40 -14 45 -16 50C-17 46 -16 42 -16 38C-15 37 -15 36 -15 36C-15 34 -14 32 -14 30C-13 30 -13 30 -12 30C-11 25 -9 20 -8 15C-7 15 -7 15 -6 15C-4 10 -2 5 0 0Z" fill="#1C813D" transform="translate(429,389)"/><path d="M0 0C0 1 1 1 1 2C0 4 0 4 -1 6C-0 5 1 5 2 4C1 7 -1 11 -2 14C-3 15 -3 16 -4 16C-4 18 -5 20 -6 22C-9 27 -11 32 -13 38C-13 38 -14 38 -14 38C-16 31 -14 28 -11 22C-10 19 -10 19 -10 16C-9 12 -7 10 -5 7C-4 6 -4 5 -3 4C-1 1 -1 1 0 0Z" fill="#2547C9" transform="translate(426,318)"/><path d="M0 0C1 3 1 5 -1 8C-1 9 -1 10 -2 11C-2 12 -2 12 -3 14C-4 16 -5 18 -6 19C-6 20 -6 21 -7 22C-10 30 -14 38 -15 46C-16 48 -16 49 -16 50C-16 50 -16 50 -18 51C-17 45 -16 39 -15 32C-14 32 -14 31 -14 30C-11 19 -6 10 0 0Z" fill="currentColor" transform="translate(398,318)"/><path d="M0 0C9 1 18 10 24 16C24 17 25 18 25 19C19 17 14 15 9 12C8 11 7 11 6 10C4 9 1 8 -1 7C-1 6 -1 6 -1 5C0 5 0 4 1 4C1 3 0 1 0 0Z" fill="#2240B0" transform="translate(114,101)"/><path d="M0 0C0 1 0 2 0 3C0 3 0 3 -3 6C-15 18 -24 35 -31 50C-32 52 -32 52 -34 53C-35 53 -35 53 -36 53C-32 42 -26 32 -19 23C-18 21 -17 20 -16 18C-14 15 -12 12 -10 10C-9 9 -8 8 -7 7C-5 5 -2 2 0 0Z" fill="#2F4034" transform="translate(493,404)"/><path d="M0 0C11 0 20 3 30 6C30 7 30 7 30 8C25 8 19 7 13 6C11 6 9 6 8 6C5 6 2 5 -1 5C-1 5 -1 5 -3 5C-10 4 -10 4 -12 2C-10 2 -8 2 -6 1C-3 1 -3 0 0 0Z" fill="#168E3D" transform="translate(210,215)"/><path d="M0 0C0 3 0 4 -2 6C-3 7 -3 8 -4 9C-4 9 -5 10 -5 11C-11 19 -16 28 -19 37C-20 41 -22 44 -24 47C-25 47 -26 47 -27 47C-22 30 -11 14 0 0Z" fill="#D63031" transform="translate(389,221)"/><path d="M0 0C2 2 3 4 4 7C4 8 4 8 6 10C6 11 6 12 6 12C7 14 8 16 9 18C10 20 10 22 11 23C11 24 11 24 12 25C14 31 15 36 15 42C12 39 11 36 10 32C8 29 7 25 6 22C3 14 1 8 0 0Z" fill="#BD3831" transform="translate(170,103)"/><path d="M0 0C1 3 1 5 -1 8C-1 9 -1 10 -2 11C-2 12 -3 13 -3 14C-6 21 -10 29 -12 37C-13 39 -13 40 -14 42C-14 42 -14 42 -16 43C-16 40 -16 38 -16 35C-15 35 -15 35 -14 35C-14 34 -14 34 -14 33C-14 27 -12 23 -9 18C-8 16 -7 13 -6 11C-5 10 -5 8 -4 7C-4 7 -4 7 -3 4C-2 4 -2 4 -1 4C-1 3 0 1 0 0Z" fill="currentColor" transform="translate(452,441)"/><path d="M0 0C1 0 1 0 2 0C9 3 16 4 24 6C25 6 26 7 28 7C34 8 41 10 48 10C50 11 50 11 52 14C51 14 49 14 48 14C47 14 47 14 45 14C43 14 43 14 41 13C39 13 39 13 37 14C36 14 36 13 36 13C32 10 29 10 25 10C19 9 13 7 8 5C7 5 6 4 6 4C1 2 1 2 0 0Z" fill="#B92C2E" transform="translate(271,438)"/><path d="M0 0C1 0 1 1 2 1C8 5 15 8 22 11C22 12 22 12 22 13C25 15 29 16 32 18C33 18 34 19 35 19C40 22 44 24 49 25C49 26 49 26 48 28C43 27 38 25 33 22C33 22 33 22 31 21C23 16 15 11 7 6C5 5 4 4 2 3C1 3 1 2 0 2C0 1 0 1 0 0Z" fill="#1B646E" transform="translate(64,100)"/><path d="M0 0C0 6 -6 12 -10 16C-12 18 -12 18 -14 18C-14 19 -14 20 -15 20C-16 24 -18 28 -20 31C-23 36 -26 42 -29 47C-30 43 -29 42 -28 39C-27 38 -27 37 -27 37C-26 36 -26 35 -26 34C-19 22 -10 10 0 0Z" fill="#1A2B58" transform="translate(370,183)"/><path d="M0 0C6 1 12 2 18 4C26 6 34 8 43 9C44 9 46 10 48 10C48 10 48 10 49 12C39 15 27 10 18 7C16 7 15 6 14 6C9 4 5 3 0 1C0 1 0 0 0 0Z" fill="#183945" transform="translate(123,210)"/><path d="M0 0C0 0 1 0 1 0C1 6 2 11 2 17C2 19 2 20 2 22C3 33 3 44 3 55C2 55 2 54 1 54C-0 49 0 43 -1 38C-1 37 -1 36 -1 36C-1 28 -1 21 -1 14C-1 13 -1 12 -1 11C-1 10 -1 9 -1 8C-1 7 -1 6 -1 5C-1 3 -1 3 0 0Z" fill="currentColor" transform="translate(248,157)"/><path d="M0 0C35 0 35 0 48 2C48 3 48 3 48 4C32 4 16 3 0 1C0 1 0 0 0 0Z" fill="currentColor" transform="translate(308,392)"/><path d="M0 0C2 3 2 5 3 8C3 9 3 10 3 10C3 11 3 12 3 13C3 14 3 16 4 18C4 18 4 19 4 20C4 22 4 24 5 26C5 29 5 33 5 36C5 38 5 39 5 40C5 41 5 42 5 43C0 38 0 30 0 23C0 20 0 18 0 15C0 13 0 12 0 10C0 7 0 4 0 0Z" fill="#7B352D" transform="translate(234,157)"/><path d="M0 0C0 0 1 0 1 0C1 1 1 1 1 2C1 15 2 27 4 39C5 42 5 42 4 45C4 45 4 45 2 46C1 39 0 32 -1 25C-1 25 -2 25 -2 25C-2 16 -2 8 0 0Z" fill="#2447BF" transform="translate(197,74)"/><path d="M0 0C1 0 1 1 2 1C2 1 1 2 1 2C-6 8 -11 15 -16 22C-17 22 -18 21 -19 21C-15 12 -7 6 0 0Z" fill="#AE3031" transform="translate(457,281)"/><path d="M0 0C5 2 10 4 14 6C20 9 26 11 31 13C33 14 33 14 34 16C21 15 11 8 0 1C0 1 0 0 0 0Z" fill="#17884A" transform="translate(85,126)"/><path d="M0 0C0 1 -1 1 -1 2C-11 2 -22 2 -32 2C-32 2 -32 1 -32 1C-10 -2 -10 -2 0 0Z" fill="#D63031" transform="translate(291,285)"/><path d="M0 0C0 4 -1 5 -4 8C-9 13 -13 18 -17 24C-17 23 -18 23 -18 22C-16 17 -12 13 -8 9C-8 8 -8 8 -7 7C-5 5 -2 2 0 0Z" fill="#6A6438" transform="translate(519,448)"/><path d="M0 0C1 0 1 1 2 1C0 3 -2 5 -4 7C-5 7 -5 6 -6 6C-4 4 -2 2 0 0Z" fill="currentColor" transform="translate(481,312)"/><path d="M0 0C1 0 1 1 2 1C0 3 -1 5 -3 7C-3 4 -2 3 0 0Z" fill="#A94534" transform="translate(472,347)"/><path d="M0 0C0 3 0 3 -2 5C-2 5 -2 6 -3 6C-4 6 -4 5 -5 5C-3 3 -2 2 0 0Z" fill="#168F3E" transform="translate(479,341)"/><path d="M0 0C2 0 4 0 6 0C6 1 7 1 7 2C5 2 3 2 1 2C1 1 0 1 0 0Z" fill="#17884A" transform="translate(205,191)"/><path d="M0 0C0 1 1 2 1 3C0 4 -2 6 -3 7C-1 2 -1 2 0 0Z" fill="#2547C9" transform="translate(334,175)"/><path d="M0 0C0 1 1 1 1 2C0 5 0 5 -2 7C-2 6 -3 6 -3 5C-2 2 -2 2 0 0Z" fill="#168F3E" transform="translate(302,147)"/><path d="M0 0C0 1 0 2 0 3C0 3 0 3 -2 4C-1 3 -1 1 0 0Z" fill="#367F3B" transform="translate(461,359)"/><path d="M0 0C0 3 0 3 0 3Z" fill="#168F3E" transform="translate(451,379)"/><path d="M0 0C2 1 2 1 2 1Z" fill="#168F3E" transform="translate(509,348)"/><path d="M0 0C2 1 2 1 2 1Z" fill="#2547C9" transform="translate(214,346)"/><path d="M0 0C2 1 2 1 2 1Z" fill="#D63031" transform="translate(122,188)"/><path d="M0 0C2 1 2 1 2 1Z" fill="#2547C9" transform="translate(126,144)"/></svg></a>'
    '<span class="c act mono">HEAL</span>'
    '<a class="c mono hide" href="#overview">Overview</a>'
    '<a class="c mono hide" href="#incidents">Incidents</a>'
    '<a class="c mono hide" href="#capabilities">Capabilities</a>'
    '<span class="fill"></span>'
    '<button class="ic" title="toggle light/dark" onclick="var h=document.documentElement;'
    'var t=h.getAttribute(\'data-theme\')===\'light\'?\'dark\':\'light\';'
    'h.setAttribute(\'data-theme\',t);localStorage.setItem(\'zero-theme\',t);">'
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="4.5"/></svg></button>'
    '<span class="c mono bl" id=runmeta>SAMPLE</span></nav>'
    '<div class="frame">'
    '<section id=overview>'
    '<div class="shead"><span>01</span><span>/</span><b>Overview</b>'
    '<span class="r mono">observe \u2192 diagnose \u2192 gate \u2192 act \u2192 verify</span></div>'
    '<div class="in"><h1>Self-healing system agent</h1>'
    '<p class="lead">Watches a simulated machine, diagnoses anomalies against rolling '
    'baselines, proposes the least drastic remediation, gates it through a static '
    'capability table, acts, then re-measures. Destructive actions need approval no '
    'flag grants. This machine is simulated and badged SAMPLE.</p>'
    '<div class="toolbar">'
    '<label class="z-lbl">scenario<select id=scenario></select></label>'
    '<label class="z-lbl">seed<input type="number" id=seed value=42></label>'
    '<label class="z-lbl">ticks<input type="number" id=ticks value=30></label>'
    '<label class="z-lbl">warmup<input type="number" id=warmup value=14></label>'
    '<label class="z-lbl">services<input type="text" id=services value="app-worker, nginx, postgres"></label>'
    '<label class="z-lbl chk"><input type="checkbox" id=execute> execute (dry run off)</label>'
    '<label class="z-lbl chk"><input type="checkbox" id=auto> auto-remediate</label>'
    '<button class="btn" id=runbtn>Run scenario</button>'
    '</div>'
    '<div id=tiles style="margin-top:var(--s1)"></div>'
    '</div></section>'
    '<section id=incidents>'
    '<div class="shead"><span>02</span><span>/</span><b>Incidents</b>'
    '<span class="r mono">one per pass, verified</span></div>'
    '<div class="in" id=incidents></div>'
    '</section>'
    '<section id=capabilities>'
    '<div class="shead"><span>03</span><span>/</span><b>Capability table</b>'
    '<span class="r mono">the whole defence</span></div>'
    '<div class="in" id=caps></div>'
    '</section></div>'
    '<footer>Generated by self-healing-system-agent against a SAMPLE simulated machine. '
    'Standard library only &mdash; RealSystem (psutil) is read-only and never executed here.</footer>'
    '<script>' + _APP_JS + '</script></body></html>'
)


# --------------------------------------------------------------------------
# server
# --------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "SHAAUI/1.0"

    def log_message(self, *args):
        pass

    def _send(self, code, body, ctype):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code, payload):
        self._send(code, json.dumps(payload, default=str), "application/json")

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            self._send(200, _PAGE, "text/html; charset=utf-8")
        elif path == "/api/capabilities":
            self._json(200, describe_capabilities())
        elif path == "/api/scenarios":
            self._json(200, {"scenarios": sorted(SCENARIOS)})
        else:
            self._json(404, {"error": "not found", "path": path})

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path != "/api/run":
            self._json(404, {"error": "not found", "path": path})
            return

        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            req = json.loads(raw or b"{}")
        except ValueError:
            self._json(400, {"error": "invalid JSON body"})
            return

        scenario = req.get("scenario", "memory_leak")
        if scenario not in SCENARIOS:
            self._json(400, {"error": f"unknown scenario {scenario!r}",
                             "scenarios": sorted(SCENARIOS)})
            return
        # A non-integer field used to raise here, and the handler dropped the
        # connection with no response. Bad input is a 400.
        try:
            seed = int(req.get("seed", 42))
            ticks = max(1, min(200, int(req.get("ticks", 30))))
            warmup = max(0, min(60, int(req.get("warmup", 14))))
        except (TypeError, ValueError, AttributeError):
            self._json(400, {"error": "seed, ticks and warmup must be integers"})
            return
        execute = bool(req.get("execute", False))
        auto = bool(req.get("auto_remediate", False))
        services = req.get("allow_service") or DEFAULT_SERVICES

        try:
            system = SimulatedSystem(seed=seed)
            agent = HealingAgent(system, Policy(
                dry_run=not execute, auto_remediate=auto,
                allowed_services=set(services)))

            for _ in range(warmup):
                agent.observe()
                system.advance()

            injector, kwargs = SCENARIOS[scenario]
            if injector:
                getattr(system, injector)(**kwargs)

            for _ in range(ticks):
                system.advance()
                agent.step()

            payload = {
                "scenario": scenario,
                "seed": seed,
                "dry_run": not execute,
                "ticks": ticks,
                "summary": agent.summary(),
                "incidents": [i.to_dict() for i in agent.incidents],
                "sample": True,
            }
            self._json(200, payload)
        except Exception as exc:
            self._json(500, {"error": f"{type(exc).__name__}: {exc}"})


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--no-browser", action="store_true",
                    help="do not open a browser window")
    args = ap.parse_args(argv)

    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    url = f"http://{args.host}:{args.port}/"
    print(f"self-healing-system-agent workbench on {url}  (SAMPLE machine)")
    print("ctrl-c to stop")
    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())