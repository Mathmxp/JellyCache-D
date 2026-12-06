// Update read-only views. Keep keyboard focus and the user's scroll position.
const panel = document.getElementById("status");
async function refresh() {
    if (!document.hidden && !panel.contains(document.activeElement) && !window.getSelection().toString()) {
        try {
            const query = new URLSearchParams({ view: panel.dataset.view });
            const response = await fetch("/status?" + query, { cache: "no-store" });
            if (response.ok) panel.innerHTML = await response.text();
        } catch { /* Retry when the server is available again. */ }
    }
    window.setTimeout(refresh, 10000);
}
if (panel) window.setTimeout(refresh, 10000);
