// User-initiated single-page extraction only (runs exclusively on popup open/click).
function extractVisibleFields() {
  const txt = document.body ? document.body.innerText : "";
  const h1 = document.querySelector("h1");
  const ogImg = document.querySelector('meta[property="og:image"]');
  const priceMatch = txt.match(/₹\s*([0-9,]+(?:\.[0-9]{1,2})?)/);
  const ratingMatch = txt.match(/\b([1-5]\.[0-9])\s*(?:★|rating)/i);
  const reviewMatch = txt.match(/([0-9,]+)\s*Reviews?/i);
  return {
    meesho_url: location.href,
    name: h1 ? h1.innerText.trim() : document.title,
    supplier_price: priceMatch ? parseFloat(priceMatch[1].replace(/,/g, "")) : 0,
    rating: ratingMatch ? parseFloat(ratingMatch[1]) : null,
    review_count: reviewMatch ? parseInt(reviewMatch[1].replace(/,/g, ""), 10) : 0,
    image_url: ogImg ? ogImg.content : "",
  };
}

document.addEventListener("DOMContentLoaded", async () => {
  const statusEl = document.getElementById("status");
  try {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    if (tab && tab.id) {
      const [{ result }] = await chrome.scripting.executeScript({
        target: { tabId: tab.id },
        func: extractVisibleFields,
      });
      if (result) {
        document.getElementById("url").value = result.meesho_url || "";
        document.getElementById("name").value = result.name || "";
        document.getElementById("price").value = result.supplier_price || "";
        if (result.rating !== null) document.getElementById("rating").value = result.rating;
        document.getElementById("reviews").value = result.review_count || 0;
        document.getElementById("image_url").value = result.image_url || "";
      }
    }
  } catch (err) {
    statusEl.textContent = "Fill fields manually: " + err.message;
  }

  document.getElementById("send").addEventListener("click", async () => {
    const apiBase = document.getElementById("api_base").value.replace(/\/+$/, "");
    const payload = {
      meesho_url: document.getElementById("url").value.trim() || null,
      name: document.getElementById("name").value.trim(),
      category: document.getElementById("category").value.trim() || "kurtis",
      supplier_price: parseFloat(document.getElementById("price").value),
      rating: document.getElementById("rating").value ? parseFloat(document.getElementById("rating").value) : null,
      review_count: parseInt(document.getElementById("reviews").value || "0", 10),
      sizes: document.getElementById("sizes").value.trim() || null,
      image_url: document.getElementById("image_url").value.trim() || null,
      source: "extension",
    };
    try {
      const resp = await fetch(`${apiBase}/discovery/candidates`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await resp.json();
      if (!resp.ok) {
        statusEl.style.color = "#b91c1c";
        statusEl.textContent = "Error: " + JSON.stringify(data.detail || data);
        return;
      }
      statusEl.style.color = "#047857";
      statusEl.textContent = `Saved candidate #${data.id} (status: ${data.status})`;
    } catch (err) {
      statusEl.style.color = "#b91c1c";
      statusEl.textContent = "Network error: " + err.message;
    }
  });
});
