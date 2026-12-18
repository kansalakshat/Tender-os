// The bid page (private_bid.html). Without this file the page still works,
// except uploading. It uploads cover documents and the filled BOQ CSV as raw
// bodies, and shows the BOQ total as rates are typed (the server works out
// the real one). No HTML strings: elements are made with createElement.
(function () {
  "use strict";

  var form = document.getElementById("bidform");
  if (!form) return;
  var pid = form.dataset.pid;
  var MAX = 4000000;

  function say(el, msg) { if (el) el.textContent = msg || ""; }
  async function problem(res) {
    try { return (await res.json()).detail || "Something went wrong."; }
    catch (e) { return "Something went wrong."; }
  }

  // ---- live total ---------------------------------------------------------------
  // Same as the server: paise only when there are any (₹2,08,002 / ₹1,250.50).
  var whole = new Intl.NumberFormat("en-IN", { style: "currency", currency: "INR",
                                              maximumFractionDigits: 0 });
  var paise = new Intl.NumberFormat("en-IN", { style: "currency", currency: "INR",
                                              minimumFractionDigits: 2 });
  var inr = { format: function (n) { return (Math.round(n * 100) % 100 ? paise : whole).format(n); } };
  var rates = form.ownerDocument.querySelectorAll("input[name^='rate_']");
  var totalEl = document.getElementById("bidtotal");
  function retotal() {
    var total = 0, all = true;
    Array.prototype.forEach.call(rates, function (inp) {
      var cell = inp.closest("tr").querySelector(".pvbamt");
      var v = Number(String(inp.value).replace(/[,\s₹]/g, ""));
      if (!inp.value || !isFinite(v) || v <= 0) { all = false; say(cell, ""); return; }
      var amt = Math.round(v * Number(inp.dataset.qty) * 100) / 100;
      total += amt;
      say(cell, inr.format(amt));
    });
    say(totalEl, all && rates.length ? inr.format(total) : "Fill every rate");
  }
  Array.prototype.forEach.call(rates, function (inp) { inp.addEventListener("input", retotal); });

  // ---- instrument boxes only when the fee or EMD is paid ------------------------------
  ["fee", "emd"].forEach(function (prefix) {
    var box = document.querySelector("[data-pay='" + prefix + "']");
    var radios = document.querySelectorAll("input[name='" + prefix + "_mode']");
    if (!box || !radios.length) return;
    var sync = function () {
      var exempt = document.querySelector("input[name='" + prefix + "_mode'][value=exempt]");
      box.hidden = Boolean(exempt && exempt.checked);
    };
    Array.prototype.forEach.call(radios, function (r) { r.addEventListener("change", sync); });
    sync();
  });

  // ---- cover documents -------------------------------------------------------------
  Array.prototype.forEach.call(document.querySelectorAll(".pvbdocs input[type=file]"), function (inp) {
    inp.addEventListener("change", async function () {
      var f = inp.files[0];
      if (!f) return;
      var row = inp.closest("li");
      var state = row.querySelector(".pvbstate");
      if (f.size > MAX) { say(state, "Too big. The limit is 4 MB."); inp.value = ""; return; }
      if (["application/pdf", "image/jpeg", "image/png"].indexOf(f.type) < 0) {
        say(state, "Upload a PDF, JPG or PNG file."); inp.value = ""; return;
      }
      say(state, "Uploading " + f.name);
      inp.disabled = true;
      try {
        var res = await fetch("/private/" + pid + "/bid/doc", {
          method: "POST",
          headers: { "Content-Type": f.type, "X-Slot": inp.dataset.slot,
                     "X-Filename": encodeURIComponent(f.name) },
          body: f
        });
        if (!res.ok) throw new Error(await problem(res));
        var doc = await res.json();
        row.classList.add("ok");
        state.textContent = "";
        var a = document.createElement("a");
        a.href = "/private/" + pid + "/bid/doc/" + encodeURIComponent(doc.slot);
        a.textContent = doc.name;
        state.append("✓ ", a, " · " + Math.round(doc.size / 1024) + " KB");
      } catch (e) {
        say(state, e && e.message && e.message !== "Failed to fetch" ? e.message
                                                   : "Could not upload. Check your connection.");
      }
      inp.disabled = false;
      inp.value = "";
    });
  });

  // ---- the filled BOQ CSV ---------------------------------------------------------------
  var csvLabel = document.getElementById("bidcsvlabel"), csv = document.getElementById("bidcsv");
  var csvState = document.getElementById("bidcsvstate");
  if (csv && csvLabel) {
    csvLabel.hidden = false;
    csv.addEventListener("change", async function () {
      var f = csv.files[0];
      if (!f) return;
      if (f.size > 200000) { say(csvState, "That file is too big for a BOQ."); csv.value = ""; return; }
      say(csvState, "Reading " + f.name);
      try {
        var res = await fetch("/private/" + pid + "/bid/boq", {
          method: "POST", headers: { "Content-Type": "text/csv" }, body: f
        });
        if (!res.ok) throw new Error(await problem(res));
        var out = await res.json();
        say(csvState, "✓ Rates read. Total " + out.total + ". Showing them now.");
        window.location.reload();
      } catch (e) {
        say(csvState, e && e.message && e.message !== "Failed to fetch" ? e.message
                                                      : "Could not upload. Check your connection.");
      }
      csv.value = "";
    });
  }
})();
