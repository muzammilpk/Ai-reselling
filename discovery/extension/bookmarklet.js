// Bookmarklet alternative (single-click on a product page you are actively viewing).
// Install: copy the minified URL from GET /discovery/extension/bookmarklet into a browser bookmark.
(function () {
  var q = function (s) {
    var e = document.querySelector(s);
    return e ? e.innerText.trim() : "";
  };
  var img = document.querySelector('meta[property="og:image"]');
  var payload = {
    meesho_url: location.href,
    name: q("h1") || document.title,
    supplier_price:
      parseFloat(
        (document.body.innerText.match(/₹\s*([0-9,]+)/) || ["", "0"])[1].replace(/,/g, "")
      ) || 0,
    category: prompt("Category (e.g. sarees, kurtis):", "kurtis") || "kurtis",
    sizes: prompt("Sizes (comma-separated, optional):", "") || null,
    rating:
      parseFloat((document.body.innerText.match(/([1-5]\.[0-9])\s*★?/) || ["", ""])[1]) ||
      null,
    review_count:
      parseInt(
        (document.body.innerText.match(/([0-9,]+)\s*Reviews?/i) || ["", "0"])[1].replace(
          /,/g,
          ""
        ),
        10
      ) || 0,
    image_url: img ? img.content : null,
    source: "extension",
  };
  fetch("http://127.0.0.1:8000/discovery/candidates", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  })
    .then(function (r) {
      return r.json().then(function (d) {
        alert(r.ok ? "Saved candidate #" + d.id : "Error: " + JSON.stringify(d));
      });
    })
    .catch(function (e) {
      alert("Failed: " + e);
    });
})();
