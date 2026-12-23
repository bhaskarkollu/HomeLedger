// Live totals check on the purchase form: items − discounts + tax + tip vs the total.
(function () {
  function num(v) { var n = parseFloat(String(v || "").replace(/[$,]/g, "")); return isNaN(n) ? 0 : n; }
  function fmt(n) { return "$" + n.toFixed(2).replace(/\B(?=(\d{3})+(?!\d))/g, ","); }
  function form() { return document.querySelector("[data-live-totals]") && document.querySelector("[data-live-totals]").closest("form"); }
  function update() {
    var f = form(); if (!f) return;
    var out = document.getElementById("live-totals");
    var rows = {}, lines = 0, itemDisc = 0, food = 0, taxable = 0, flagged = false;
    f.querySelectorAll("input[name^='items-']").forEach(function (el) {
      var m = el.name.match(/^items-(\d+)-(\w+)$/); if (!m) return;
      rows[m[1]] = rows[m[1]] || {};
      if (el.type === "checkbox") { rows[m[1]][m[2]] = el.checked; } else if (el.type !== "hidden") { rows[m[1]][m[2]] = el.value; }
    });
    Object.keys(rows).forEach(function (k) {
      var r = rows[k]; if (!r.name) return;
      var qty = num(r.qty) || 1, net = qty * num(r.unit_price) - Math.abs(num(r.discount));
      lines += net; itemDisc += Math.abs(num(r.discount));
      if (r.taxable === false) { flagged = true; } else { taxable += net; }
    });
    f.querySelectorAll("input[name^='food_items-'][name$='-paid']").forEach(function (el) { food += num(el.value); });
    var receiptDisc = Math.max(0, Math.abs(num(f.discount_total && f.discount_total.value)) - itemDisc);
    var tax = num(f.tax && f.tax.value), tip = num(f.tip && f.tip.value);
    var computed = lines + food - receiptDisc + tax + tip;
    if (!lines && !food) { out.textContent = ""; return; }
    var base = (flagged ? taxable : lines) - receiptDisc;
    var rate = tax && base > 0 ? " · tax " + (tax / base * 100).toFixed(2) + "%" : "";
    var typed = f.total && f.total.value ? num(f.total.value) : null;
    var msg = "Items " + fmt(lines + food) + (receiptDisc ? " − coupons " + fmt(receiptDisc) : "") +
      " + tax " + fmt(tax) + (tip ? " + tip " + fmt(tip) : "") + " = " + fmt(computed) + rate;
    out.classList.remove("warn");
    if (typed !== null && Math.abs(typed - computed) > 0.02) {
      msg += " · differs from the total by " + fmt(Math.abs(typed - computed));
      out.classList.add("warn");
    }
    out.textContent = msg;
  }
  document.addEventListener("input", function (e) { if (e.target.closest && e.target.closest("form") === form()) update(); });
  document.addEventListener("change", update);
  document.addEventListener("DOMContentLoaded", update);
  document.addEventListener("htmx:afterSwap", update);
})();
