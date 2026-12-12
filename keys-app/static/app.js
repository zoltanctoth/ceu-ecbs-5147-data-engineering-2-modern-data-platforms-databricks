// Tells the server log what happened here. Never send field values or the address, they hold secrets.
const base = location.pathname.startsWith("/de2-admin/") ? "/de2-admin" : "";
const report = (what, detail = "") =>
  navigator.sendBeacon(`${base}/client-log`, new URLSearchParams({ what, detail, page: document.title }));
addEventListener("error", (e) => report("script_error", `${e.message} at line ${e.lineno}`));
addEventListener("unhandledrejection", (e) => report("script_error", String(e.reason)));

// The plate on the board shows your name as you type it.
const plate = document.querySelector("[data-plate]");
document.querySelector("[data-engrave]")?.addEventListener("input", (e) => {
  plate.textContent = e.target.value.trim().split("@")[0] || "your name";
});

document.addEventListener("submit", (e) => {
  const form = e.target;
  if (form.dataset.confirm && !confirm(form.dataset.confirm)) return e.preventDefault();
  if (form.dataset.busy) {
    const button = form.querySelector("button");
    button.dataset.label = button.textContent;
    button.textContent = form.dataset.busy;
    button.disabled = true;
  }
});

// Back button: restore buttons left in their busy state.
addEventListener("pageshow", () => {
  for (const b of document.querySelectorAll("button[data-label]")) {
    b.textContent = b.dataset.label;
    b.disabled = false;
  }
});

document.addEventListener("click", async (e) => {
  const copy = e.target.closest("[data-copy]");
  if (copy) {
    const input = document.getElementById(copy.dataset.copy);
    const label = copy.textContent;
    try {
      await navigator.clipboard.writeText(input.value);
      copy.textContent = "Copied";
      report("copied", label);
      setTimeout(() => (copy.textContent = label), 1500);
    } catch (error) {
      input.select();
      report("copy_failed", `${label}: ${error.name}`);
    }
  }

  const reveal = e.target.closest("[data-reveal]");
  if (reveal) {
    const input = document.getElementById(reveal.dataset.target);
    const copyButton = reveal.nextElementSibling;
    if (copyButton.hidden) {
      const r = await fetch(reveal.dataset.reveal, { method: "POST" });
      if (!r.ok) return void (reveal.textContent = "Couldn't load it, reload the page");
      input.value = (await r.json()).token;
      reveal.textContent = "Hide token";
    } else {
      input.value = "••••••••••••••••";
      reveal.textContent = "Show token";
    }
    copyButton.hidden = !copyButton.hidden;
  }
});

// A check that is still running: look again every few seconds.
const refresh = document.querySelector("[data-refresh]");
if (refresh) setTimeout(() => location.reload(), refresh.dataset.refresh * 1000);
