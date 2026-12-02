"""
MonitorController — remote control web server (phone access over the local network).
Servidor de controle remoto do MonitorController (acesso pelo celular na rede local).

NOTICE / AVISO
    This project was developed with the help of AI (Claude, by Anthropic).
    Este projeto foi desenvolvido com a ajuda de IA (Claude, da Anthropic).

Standard library only. The server never talks to the monitor by itself: it asks a
"backend" object (see RemoteBackend in monitor_controller.py), which must provide:

    state(idx, refresh=False) -> dict      what the page renders
    set_value(idx, code, value)            raises ValueError on invalid input
    apply_profile(idx, name)               raises ValueError on invalid input

Security model: every /api request needs the PIN in the X-Pin header (custom header,
so other websites cannot call it from a browser), wrong PINs are rate limited per IP,
and the traffic is plain HTTP, so use it only on a network you trust.
"""
from __future__ import annotations

import hmac
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

MAX_BODY = 4096
FAIL_LIMIT = 5      # wrong PINs allowed ...
LOCK_SECONDS = 60   # ... before that IP is blocked for this long


def local_ips():
    """LAN addresses of this PC, the one used for the default route first."""
    ips = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))  # no packet is sent, it only picks the interface
        ips.append(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
            if not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    return [ip for ip in ips if not ip.startswith("127.") and not ip.startswith("169.254.")]


class _Handler(BaseHTTPRequestHandler):
    srv = None  # set per server in RemoteServer.start
    server_version = "MonitorController"

    def log_message(self, *args):  # keep the console / exe silent
        pass

    # ---- helpers
    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def _auth(self):
        result = self.srv.check_pin(self.client_address[0], self.headers.get("X-Pin"))
        if result == "ok":
            return True
        self._json(429 if result == "locked" else 401, {"error": result})
        return False

    # ---- routes
    def do_GET(self):
        u = urlparse(self.path)
        if u.path in ("/", "/index.html"):
            return self._send(200, PAGE, "text/html; charset=utf-8")
        if u.path == "/api/state":
            if not self._auth():
                return
            q = parse_qs(u.query)
            try:
                idx = int(q.get("m", ["0"])[0])
            except ValueError:
                idx = 0
            refresh = q.get("refresh", ["0"])[0] == "1"
            try:
                data = self.srv.backend.state(idx, refresh)
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            except Exception as e:
                return self._json(500, {"error": str(e)})
            return self._json(200, data)
        self._json(404, {"error": "not found"})

    def do_POST(self):
        u = urlparse(self.path)
        if u.path not in ("/api/set", "/api/profile"):
            return self._json(404, {"error": "not found"})
        if not self._auth():
            return
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if n < 0 or n > MAX_BODY:
                raise ValueError("body too large")
            body = json.loads(self.rfile.read(n) or b"{}")
            if not isinstance(body, dict):
                raise ValueError("bad body")
        except Exception:
            return self._json(400, {"error": "bad request"})
        try:
            if u.path == "/api/set":
                self.srv.backend.set_value(int(body["m"]), int(body["code"]), int(body["value"]))
            else:
                self.srv.backend.apply_profile(int(body["m"]), str(body["name"]))
        except (KeyError, ValueError, TypeError) as e:
            return self._json(400, {"error": str(e) or "bad request"})
        except Exception as e:
            return self._json(500, {"error": str(e)})
        self._json(200, {"ok": True})


class RemoteServer:
    def __init__(self, backend, pin, port=8765, host="0.0.0.0"):
        self.backend = backend
        self.pin = str(pin)
        self.port = int(port)
        self.host = host
        self.httpd = None
        self.thread = None
        self._fails = {}  # ip -> (wrong attempts, blocked until)
        self._flock = threading.Lock()

    @property
    def running(self):
        return self.httpd is not None

    def check_pin(self, ip, supplied):
        now = time.time()
        with self._flock:
            count, until = self._fails.get(ip, (0, 0.0))
            if until > now:
                return "locked"
            if hmac.compare_digest(str(supplied or "").encode(), self.pin.encode()):
                self._fails.pop(ip, None)
                return "ok"
            count += 1
            self._fails[ip] = (0, now + LOCK_SECONDS) if count >= FAIL_LIMIT else (count, 0.0)
            return "bad"

    def start(self):
        if self.httpd is not None:
            return
        server = self

        class Handler(_Handler):
            srv = server

        httpd = ThreadingHTTPServer((self.host, self.port), Handler)  # OSError if the port is busy
        httpd.daemon_threads = True
        self.httpd = httpd
        self.thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        httpd, self.httpd = self.httpd, None
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()


# ------------------------------------------------------------------ phone page
PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#060a12">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<title>MonitorController</title>
<style>
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
:root{--bg:#060a12;--card:#0c121d;--card2:#111a2a;--hover:#17233a;--border:#1a2538;--text:#e6edf7;
--muted:#7b8798;--accent:#2b86ff;--accent2:#4a9bff;--danger:#ff5d6c;--ok:#3ddc97}
html,body{margin:0;background:var(--bg);color:var(--text);
font:15px/1.4 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
body{padding:env(safe-area-inset-top) 12px calc(28px + env(safe-area-inset-bottom))}
.wrap{max-width:560px;margin:0 auto}
header{display:flex;align-items:center;gap:8px;padding:14px 2px 6px}
header h1{font-size:19px;margin:0}
.sub{color:var(--muted);font-size:12px;margin-top:1px}
.grow{flex:1;min-width:0}
select,button,input{font:inherit;color:inherit}
select{background:var(--card2);border:1px solid var(--border);border-radius:10px;padding:8px;max-width:130px;min-height:40px}
.btn{background:var(--card2);border:1px solid var(--border);border-radius:10px;padding:9px 12px;
min-height:40px;cursor:pointer}
.btn:active{background:var(--hover)}
.btn.on{background:var(--accent);border-color:var(--accent2);color:#fff}
.tabs{display:flex;gap:6px;overflow-x:auto;padding:8px 0 10px;position:sticky;top:0;background:var(--bg);
z-index:5;scrollbar-width:none}
.tabs::-webkit-scrollbar{display:none}
.tabs .btn{white-space:nowrap}
.card{background:var(--card);border:1px solid var(--border);border-radius:14px;padding:14px 16px;margin:10px 0}
.card h2{margin:0 0 6px;font-size:11px;letter-spacing:.08em;text-transform:uppercase;color:var(--muted)}
.row{margin:12px 0}
.top{display:flex;justify-content:space-between;align-items:center}
.pill{background:var(--card2);border-radius:8px;padding:2px 10px;min-width:48px;text-align:center;
font-weight:600;font-size:13px}
.bar{display:flex;align-items:center;gap:8px;margin-top:6px}
.bar .btn{width:46px;padding:0;font-size:22px;font-weight:700}
input[type=range]{flex:1;min-width:0;height:36px;accent-color:var(--accent);background:transparent}
.tiles{display:grid;grid-template-columns:repeat(auto-fill,minmax(110px,1fr));gap:8px}
.sw{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:8px 0}
input[type=checkbox]{appearance:none;-webkit-appearance:none;width:50px;height:30px;border-radius:15px;
background:#253148;position:relative;flex:none;margin:0;outline:none}
input[type=checkbox]::after{content:"";position:absolute;top:3px;left:3px;width:24px;height:24px;
border-radius:50%;background:#e8f1ff;transition:left .15s}
input[type=checkbox]:checked{background:var(--accent)}
input[type=checkbox]:checked::after{left:23px}
.muted{color:var(--muted);font-size:13px}
.err{color:var(--danger);margin:8px 0 0;min-height:1.2em}
#pin{width:100%;background:var(--card2);border:1px solid var(--border);border-radius:10px;padding:12px;
font-size:22px;letter-spacing:.3em;text-align:center;margin:12px 0}
#toast{position:fixed;left:12px;right:12px;bottom:calc(14px + env(safe-area-inset-bottom));max-width:536px;
margin:0 auto;background:var(--card2);border:1px solid var(--border);border-radius:12px;padding:11px 14px;
font-size:14px;opacity:0;pointer-events:none;transition:opacity .2s;z-index:10}
#toast.show{opacity:1}
#toast.bad{border-color:var(--danger);color:var(--danger)}
</style>
</head>
<body>
<div class="wrap" id="app"></div>
<div id="toast"></div>
<script>
(function () {
'use strict';
var PT = (navigator.language || 'en').toLowerCase().indexOf('pt') === 0;
var S = PT ? {
  pin: 'Digite o PIN mostrado no programa do PC', enter: 'Entrar', bad: 'PIN incorreto.',
  locked: 'Muitas tentativas. Aguarde 1 minuto.', reading: 'Lendo o monitor…', refresh: 'Atualizar',
  confirmInput: 'Se a entrada escolhida não tiver sinal, o monitor pode ficar sem imagem e parar de aceitar comandos do PC. Continuar?',
  err: 'Erro: ', profiles: 'Perfis', noProf: 'Nenhum perfil salvo. Crie um no programa do PC (aba Perfis).',
  apply: 'Aplicar o perfil', applied: 'Perfil aplicado', none: 'O monitor não respondeu via DDC/CI.',
  offline: 'Sem conexão com o PC.', monitor: 'Monitor'
} : {
  pin: 'Enter the PIN shown in the PC app', enter: 'Sign in', bad: 'Wrong PIN.',
  locked: 'Too many attempts. Wait 1 minute.', reading: 'Reading monitor…', refresh: 'Refresh',
  confirmInput: 'If the chosen input has no signal, the monitor may show nothing and stop accepting commands from the PC. Continue?',
  err: 'Error: ', profiles: 'Profiles', noProf: 'No saved profiles. Create one in the PC app (Profiles tab).',
  apply: 'Apply profile', applied: 'Profile applied', none: 'The monitor did not respond over DDC/CI.',
  offline: 'Cannot reach the PC.', monitor: 'Monitor'
};
document.documentElement.lang = PT ? 'pt' : 'en';

var app = document.getElementById('app');
var toastEl = document.getElementById('toast');
var pin = '';
try { pin = localStorage.getItem('mc_pin') || ''; } catch (e) {}
var st = null, mon = 0, tab = null, toastTimer = null;

function h(tag, props) {
  var el = document.createElement(tag);
  props = props || {};
  Object.keys(props).forEach(function (k) {
    var v = props[k];
    if (k === 'class') el.className = v;
    else if (k === 'text') el.textContent = v;
    else if (k.slice(0, 2) === 'on') el.addEventListener(k.slice(2), v);
    else el.setAttribute(k, v);
  });
  for (var i = 2; i < arguments.length; i++) {
    var c = arguments[i];
    if (c == null) continue;
    el.appendChild(typeof c === 'string' ? document.createTextNode(c) : c);
  }
  return el;
}

function clear() { while (app.firstChild) app.removeChild(app.firstChild); }

function toast(msg, bad) {
  toastEl.textContent = msg;
  toastEl.className = 'show' + (bad ? ' bad' : '');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(function () { toastEl.className = ''; }, bad ? 4000 : 1500);
}

function api(path, body) {
  var o = { headers: { 'X-Pin': pin } };
  if (body) {
    o.method = 'POST';
    o.headers['Content-Type'] = 'application/json';
    o.body = JSON.stringify(body);
  }
  return fetch(path, o).then(function (r) {
    return r.json().catch(function () { return {}; }).then(function (j) {
      if (r.status === 401) {
        pin = '';
        try { localStorage.removeItem('mc_pin'); } catch (e) {}
        var e1 = new Error('auth'); e1.code = 401; throw e1;
      }
      if (r.status === 429) { var e2 = new Error('locked'); e2.code = 429; throw e2; }
      if (!r.ok) throw new Error(j.error || ('HTTP ' + r.status));
      return j;
    });
  });
}

function fail(e) {
  if (e && e.code === 401) return pinScreen(S.bad);
  if (e && e.code === 429) return pinScreen(S.locked);
  if (e instanceof TypeError) return toast(S.offline, true);
  toast(S.err + (e && e.message ? e.message : e), true);
}

function pinScreen(msg) {
  clear();
  var input = h('input', { id: 'pin', type: 'password', inputmode: 'numeric', autocomplete: 'off', maxlength: '12' });
  var err = h('p', { class: 'err', text: msg || '' });
  function go() {
    var v = input.value.trim();
    if (!v) return;
    pin = v;
    try { localStorage.setItem('mc_pin', pin); } catch (e) {}
    load(false);
  }
  input.addEventListener('keydown', function (ev) { if (ev.key === 'Enter') go(); });
  app.appendChild(h('div', { class: 'card' },
    h('h2', { text: 'MonitorController' }),
    h('div', { class: 'muted', text: S.pin }),
    input,
    h('button', { class: 'btn on', style: 'width:100%', onclick: go, text: S.enter }),
    err));
  input.focus();
}

function load(refresh) {
  if (!pin) return pinScreen('');
  clear();
  app.appendChild(h('div', { class: 'card', text: S.reading }));
  api('/api/state?m=' + mon + (refresh ? '&refresh=1' : '')).then(function (j) {
    st = j;
    mon = j.monitor;
    render();
  }).catch(function (e) {
    if (e && (e.code === 401 || e.code === 429)) return fail(e);
    clear();
    app.appendChild(h('div', { class: 'card' },
      h('div', { class: 'muted', text: (e instanceof TypeError) ? S.offline : (S.err + e.message) }),
      h('p', null, h('button', { class: 'btn', onclick: function () { load(true); }, text: S.refresh }))));
  });
}

// ---- controls
function slider(c) {
  var pill = h('span', { class: 'pill', text: String(c.value) });
  var rng = h('input', { type: 'range', min: '0', max: String(c.max), step: '1' });
  rng.value = c.value;
  var busy = false, pending = null;
  function flush() {
    if (pending === null) return;
    var v = pending; pending = null; busy = true;
    api('/api/set', { m: mon, code: c.code, value: v }).catch(fail).then(function () {
      busy = false;
      if (pending !== null) setTimeout(flush, 40);
    });
  }
  function set(v) {
    v = Math.max(0, Math.min(c.max, v));
    rng.value = v; pill.textContent = v; c.value = v;
    pending = v;
    if (!busy) flush();
  }
  rng.addEventListener('input', function () { set(parseInt(rng.value, 10)); });
  function stepBtn(label, d) {
    return h('button', { class: 'btn', text: label, onclick: function () { set(parseInt(rng.value, 10) + d); } });
  }
  return h('div', { class: 'row' },
    h('div', { class: 'top' }, h('span', { text: c.label }), pill),
    h('div', { class: 'bar' }, stepBtn('−', -1), rng, stepBtn('+', 1)));
}

function choice(c) {
  var box = h('div', { class: 'tiles' });
  var btns = {};
  function paint() {
    Object.keys(btns).forEach(function (k) {
      btns[k].className = 'btn' + (String(c.value) === k ? ' on' : '');
    });
  }
  c.options.forEach(function (o) {
    var b = h('button', { class: 'btn', text: o.label, onclick: function () {
      if (c.value === o.value) return;
      if (c.danger && !confirm(S.confirmInput)) return;
      var prev = c.value;
      c.value = o.value; paint();
      api('/api/set', { m: mon, code: c.code, value: o.value }).then(function () {
        toast(o.label);
      }).catch(function (e) { c.value = prev; paint(); fail(e); });
    } });
    btns[String(o.value)] = b;
    box.appendChild(b);
  });
  paint();
  return h('div', { class: 'row' }, box);
}

function toggle(c) {
  var cb = h('input', { type: 'checkbox' });
  cb.checked = !!c.value;
  cb.addEventListener('change', function () {
    var want = cb.checked;
    api('/api/set', { m: mon, code: c.code, value: want ? c.on : c.off }).then(function () {
      c.value = want;
    }).catch(function (e) { cb.checked = !want; fail(e); });
  });
  return h('label', { class: 'sw' }, h('span', { text: c.label }), cb);
}

function profilesView() {
  var wrap = h('div');
  if (!st.profiles.length) {
    wrap.appendChild(h('div', { class: 'card muted', text: S.noProf }));
    return wrap;
  }
  var tiles = h('div', { class: 'tiles' });
  st.profiles.forEach(function (name) {
    tiles.appendChild(h('button', { class: 'btn', text: name, onclick: function () {
      if (!confirm(S.apply + ' "' + name + '"?')) return;
      clear();
      app.appendChild(h('div', { class: 'card', text: S.reading }));
      api('/api/profile', { m: mon, name: name }).then(function () {
        toast(S.applied);
        load(false);
      }).catch(function (e) { fail(e); if (e && e.code !== 401 && e.code !== 429) load(false); });
    } }));
  });
  wrap.appendChild(h('div', { class: 'card' }, h('h2', { text: S.profiles }), tiles));
  return wrap;
}

function render() {
  clear();
  var head = h('header', null,
    h('div', { class: 'grow' },
      h('h1', { text: 'MonitorController' }),
      h('div', { class: 'sub', text: st.model || '' })));
  if (st.monitors.length > 1) {
    var sel = h('select');
    st.monitors.forEach(function (label, i) {
      var o = h('option', { value: String(i), text: label });
      if (i === mon) o.selected = true;
      sel.appendChild(o);
    });
    sel.addEventListener('change', function () { mon = parseInt(sel.value, 10); tab = null; load(false); });
    head.appendChild(sel);
  }
  head.appendChild(h('button', { class: 'btn', title: S.refresh, text: '⟳', onclick: function () { load(true); } }));
  app.appendChild(head);

  var pages = st.pages.concat([{ key: 'profiles', label: S.profiles }]);
  if (!tab || !pages.some(function (p) { return p.key === tab; })) tab = pages[0].key;
  var tabs = h('div', { class: 'tabs' });
  pages.forEach(function (p) {
    tabs.appendChild(h('button', { class: 'btn' + (p.key === tab ? ' on' : ''), text: p.label,
      onclick: function () { tab = p.key; render(); } }));
  });
  app.appendChild(tabs);

  if (tab === 'profiles') { app.appendChild(profilesView()); return; }
  if (!st.controls.length) { app.appendChild(h('div', { class: 'card muted', text: S.none })); return; }

  var groups = [], byName = {};
  st.controls.forEach(function (c) {
    if (c.page !== tab) return;
    if (!byName[c.group]) {
      byName[c.group] = { name: c.group, items: [] };
      groups.push(byName[c.group]);
    }
    byName[c.group].items.push(c);
  });
  groups.forEach(function (g) {
    var card = h('div', { class: 'card' }, h('h2', { text: g.name }));
    g.items.forEach(function (c) {
      card.appendChild(c.kind === 'slider' ? slider(c) : c.kind === 'choice' ? choice(c) : toggle(c));
    });
    app.appendChild(card);
  });
}

load(false);
})();
</script>
</body>
</html>
"""
