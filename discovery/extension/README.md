# Amina Product Clipper (User-Initiated Only)

This helper reads visible product details **only when you click it** on a single Meesho product page you are currently viewing. It does **not** crawl, paginate, run in the background, or auto-order.

## Option A: Chrome Extension (Manifest V3)
1. Start the local FastAPI server (`uvicorn main:app --reload`).
2. Open Chrome and navigate to `chrome://extensions`.
3. Enable **Developer mode**.
4. Click **Load unpacked** and select `reseller-ai/discovery/extension/`.
5. Open a Meesho product page, click **Send to Amina**, review/edit fields, and click **Send Candidate**.

## Option B: One-Click Bookmarklet
1. Open `http://127.0.0.1:8000/discovery/extension/bookmarklet`.
2. Copy the `bookmarklet` string and save it as a new browser bookmark URL.
3. Click the bookmark while viewing a product page.
