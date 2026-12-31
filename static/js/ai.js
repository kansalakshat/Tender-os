// The tender page's AI: the synopsis in the AI Analysis tab, and Ask AI, a side
// panel for questions about this tender (app/ai/routes.py). The template draws
// these only while AI_FEATURES is on. Nothing is asked of the server until the
// visitor presses a button: each synopsis or answer can cost an AI call.
// Text from the server goes in with textContent; the synopsis comes as HTML that
// the server rendered and autoescaped (templates/_synopsis_body.html).
(function () {
  var OFFLINE = 'Could not reach Tenderleo. Check your connection and try again.';

  // The message to show for a refused request: the server's own words when it
  // sent them ({"detail": "..."}), else a plain one.
  function problem(r) {
    return r.json().then(function (d) {
      if (d && typeof d.detail === 'string' && d.detail !== 'Not found.') return d.detail;
      return r.status === 404 ? 'The AI assistant is not available for this tender.'
        : 'Something went wrong. Please try again in a minute.';
    }, function () { return 'Something went wrong. Please try again in a minute.'; });
  }

  function signInLink(el, login, what) {
    el.textContent = '';
    var a = document.createElement('a');
    a.href = login;
    a.textContent = 'Sign in';
    el.appendChild(a);
    el.appendChild(document.createTextNode(' ' + what));
  }

  // ---- the synopsis -------------------------------------------------------
  (function () {
    var box = document.getElementById('aiSynopsis');
    if (!box) return;
    var id = box.dataset.tender, signedIn = box.dataset.signedIn === 'true';
    var make = box.querySelector('[data-syn-make]');
    var download = box.querySelector('[data-syn-download]');
    var msg = box.querySelector('[data-syn-msg]');
    var body = box.querySelector('[data-syn-body]');
    var top = document.querySelector('[data-ai-synopsis]');
    var busy = false, done = false;

    function say(text) { msg.textContent = text; msg.hidden = !text; }

    function load() {
      if (busy || done) return;
      if (!signedIn) {
        signInLink(msg, box.dataset.login, 'to see the AI synopsis of this tender.');
        msg.hidden = false;
        return;
      }
      busy = true;
      make.disabled = true;
      box.setAttribute('aria-busy', 'true');
      say('Reading the tender documents. This can take up to a minute…');
      fetch('/ai/tenders/' + encodeURIComponent(id) + '/synopsis?view=part', {method: 'POST'})
        .then(function (r) {
          if (!r.ok) return problem(r).then(function (text) { throw new Error(text); });
          var kept = r.headers.get('X-Synopsis-Kept') === '1';
          return r.text().then(function (html) {
            body.innerHTML = html;
            done = true;
            make.hidden = true;
            download.hidden = !kept;
            say(kept ? '' : 'This is a short version. Press the button again in a few minutes for the full one.');
            if (!kept) { done = false; make.hidden = false; }
          });
        })
        .catch(function (e) { say(e && e.message && e.message !== 'Failed to fetch' ? e.message : OFFLINE); })
        .then(function () {
          busy = false;
          make.disabled = false;
          box.removeAttribute('aria-busy');
        });
    }

    make.addEventListener('click', load);
    // AI Synopsis beside Download: tender.js opens the AI Analysis tab and
    // scrolls here (data-tab-jump); this starts the synopsis.
    if (top) top.addEventListener('click', load);
  })();

  // ---- Ask AI ---------------------------------------------------------------
  (function () {
    var panel = document.getElementById('askPanel');
    var open = document.querySelector('[data-ask-open]');
    if (!panel || !open) return;
    var id = panel.dataset.tender, signedIn = panel.dataset.signedIn === 'true';
    var msgs = panel.querySelector('[data-ask-msgs]');
    var form = panel.querySelector('[data-ask-form]');
    var input = form.querySelector('input');
    var send = form.querySelector('[type=submit]');
    var busy = false;

    function show(on) {
      panel.hidden = !on;
      open.hidden = on;
      open.setAttribute('aria-expanded', String(on));
      if (on) input.focus(); else open.focus();
    }

    function bubble(cls, text) {
      var p = document.createElement('div');
      p.className = 'aimsg ' + cls;
      if (text) p.textContent = text;
      msgs.appendChild(p);
      msgs.scrollTop = msgs.scrollHeight;
      return p;
    }

    function answer(el, d) {
      el.textContent = '';
      var t = document.createElement('p');
      t.textContent = d.answer || 'This is not in the tender documents we have.';
      el.appendChild(t);
      var src = Array.isArray(d.sources) ? d.sources : [];
      if (src.length) {
        var ul = document.createElement('ul');
        ul.className = 'aisrc';
        src.forEach(function (s) {
          var li = document.createElement('li');
          li.textContent = '[' + s.n + '] ' + s.label;   // the label names its page ("Bid document, page 2")
          ul.appendChild(li);
        });
        el.appendChild(ul);
      }
    }

    function ask(q) {
      q = (q || '').trim();
      if (!q || busy) return;
      bubble('me', q);
      if (!signedIn) {
        signInLink(bubble('ai'), panel.dataset.login, 'to ask the AI about this tender.');
        return;
      }
      busy = true;
      send.disabled = true;
      input.value = '';
      var wait = bubble('ai wait', 'Reading the tender documents…');
      fetch('/ai/tenders/' + encodeURIComponent(id) + '/ask', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({question: q})
      })
        .then(function (r) {
          if (!r.ok) return problem(r).then(function (text) { throw new Error(text); });
          return r.json().then(function (d) { wait.classList.remove('wait'); answer(wait, d); });
        })
        .catch(function (e) {
          wait.classList.remove('wait');
          wait.classList.add('err');
          wait.textContent = e && e.message && e.message !== 'Failed to fetch' ? e.message : OFFLINE;
        })
        .then(function () {
          busy = false;
          send.disabled = false;
          msgs.scrollTop = msgs.scrollHeight;
        });
    }

    open.addEventListener('click', function () { show(true); });
    panel.querySelector('[data-ask-close]').addEventListener('click', function () { show(false); });
    panel.addEventListener('keydown', function (e) { if (e.key === 'Escape') show(false); });
    form.addEventListener('submit', function (e) { e.preventDefault(); ask(input.value); });
    panel.querySelectorAll('[data-ask-chip]').forEach(function (b) {
      b.addEventListener('click', function () { ask(b.textContent); });
    });
  })();
})();
