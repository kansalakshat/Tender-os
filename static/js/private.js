// Private tenders. On the access page: upload each paper as it is chosen (the
// same raw-body upload as the documents page), keep count, and send the request
// as JSON. On the tender form: show only the chosen state's districts.
// No HTML is built here; every message goes in through textContent.
(function () {
  "use strict";

  function say(el, msg) { if (el) el.textContent = msg || ""; }

  async function problem(res) {
    try { return (await res.json()).detail || "Something went wrong."; }
    catch (e) { return "Something went wrong."; }
  }

  // ---- the tender form: districts follow the state ----------------------------
  var state = document.getElementById("pvstate");
  var district = document.getElementById("pvdistrict");
  if (state && district) {
    var narrow = function () {
      var st = state.value;
      Array.prototype.forEach.call(district.querySelectorAll("optgroup"), function (g) {
        var on = !st || g.label === st;
        g.hidden = !on;
        g.disabled = !on;
      });
      var chosen = district.selectedOptions[0];
      if (chosen && chosen.parentElement.tagName === "OPTGROUP" && chosen.parentElement.disabled) {
        district.value = "";
      }
    };
    state.addEventListener("change", narrow);
    narrow();
  }

  // ---- the access request -----------------------------------------------------
  var form = document.getElementById("pvaccess");
  if (!form) return;
  var err = document.getElementById("pverr");
  var rows = Array.prototype.slice.call(form.querySelectorAll(".pvpaper"));
  var MAX = 4000000;

  function count() {
    var need = rows.filter(function (r) { return r.dataset.required === "yes"; });
    var done = need.filter(function (r) { return r.dataset.docId; });
    say(document.getElementById("pvdone"), String(done.length));
    var bar = document.getElementById("pvbar");
    if (bar) bar.value = done.length;
    need.forEach(function (r) {
      var li = document.querySelector('[data-todo="' + r.dataset.kind + '"]');
      if (li) li.classList.toggle("done", !!r.dataset.docId);
    });
    var left = need.length - done.length;
    say(document.getElementById("pvleft"), left ? left + " required paper" + (left === 1 ? "" : "s") + " left" : "");
  }

  rows.forEach(function (row) {
    var input = row.querySelector("input[type=file]");
    var stateEl = row.querySelector(".pvstate");
    var act = row.querySelector(".pvact");
    var bar = row.querySelector("progress");
    input.addEventListener("change", async function () {
      var file = input.files[0];
      if (!file) return;
      say(err, "");
      if (file.size > MAX) { say(stateEl, "Too big. The limit is 4 MB."); return; }
      if (["application/pdf", "image/jpeg", "image/png"].indexOf(file.type) < 0) {
        say(stateEl, "Upload a PDF, JPG or PNG file."); return;
      }
      row.classList.remove("done");
      row.classList.add("busy");
      say(stateEl, "Uploading " + file.name);
      bar.hidden = false;
      bar.removeAttribute("value");          // indeterminate while it goes
      input.disabled = true;
      try {
        var res = await fetch("/profile/documents", {
          method: "POST",
          headers: { "Content-Type": file.type, "X-Doc-Type": row.dataset.docType,
                     "X-Filename": encodeURIComponent(file.name) },
          body: file
        });
        if (!res.ok) throw new Error(await problem(res));
        var doc = await res.json();
        if (row.dataset.docType === "other") {
          // Names it on the documents page; a failure here changes nothing.
          fetch("/profile/documents/" + doc.id, {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ fields: { label: row.dataset.label } })
          }).catch(function () {});
        }
        row.dataset.docId = String(doc.id);
        row.classList.add("done");
        say(stateEl, "✓ " + doc.filename);
        say(act, "Change");
      } catch (e) {
        say(stateEl, e && e.message && e.message !== "Failed to fetch" ? e.message
                                                   : "Could not upload. Check your connection.");
      }
      row.classList.remove("busy");
      bar.hidden = true;
      input.disabled = false;
      input.value = "";
      count();
    });
  });
  count();

  form.addEventListener("submit", async function (ev) {
    ev.preventDefault();
    say(err, "");
    var papers = {};
    rows.forEach(function (r) { if (r.dataset.docId) papers[r.dataset.kind] = Number(r.dataset.docId); });
    var kinds = Array.prototype.map.call(form.querySelectorAll("input[name=work_kinds]:checked"),
                                         function (i) { return i.value; });
    var yearly = form.querySelector("input[name=yearly]:checked");
    var body = {
      gstin: form.gstin.value.trim().toUpperCase(),
      contact_name: form.contact_name.value.trim(),
      contact_role: form.contact_role.value.trim(),
      phone: form.phone.value.trim(),
      work_kinds: kinds,
      yearly: yearly ? yearly.value : "",
      papers: papers,
      agree: form.agree.checked
    };
    var btn = form.querySelector("button[type=submit]");
    btn.disabled = true;
    try {
      var res = await fetch("/private/access", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body)
      });
      if (res.ok) { location.href = (await res.json()).next || "/private/access"; return; }
      say(err, await problem(res));
    } catch (e) { say(err, "Could not send. Check your connection."); }
    btn.disabled = false;
  });
})();
