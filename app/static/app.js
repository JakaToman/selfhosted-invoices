document.addEventListener("DOMContentLoaded", () => {
  sessionStorage.removeItem("history-refreshing");
  setupQrActions();
  setupReadButtons();
  setupCardLinks();
  setupAutosave();
  setupAttachments();
  setupEmailFrame();
});

function setupCardLinks() {
  document.querySelectorAll("[data-card-link]").forEach((card) => {
    const link = card.querySelector("a.mail");
    if (!link) return;
    card.addEventListener("click", (event) => {
      if (event.target.closest("button, a")) return;
      window.location.href = link.href;
    });
  });
}

window.addEventListener("pageshow", (event) => {
  const navigation = window.performance?.getEntriesByType?.("navigation")?.[0];
  if ((event.persisted || navigation?.type === "back_forward") && !sessionStorage.getItem("history-refreshing")) {
    sessionStorage.setItem("history-refreshing", "1");
    window.location.reload();
  }
});

function setupAutosave() {
  const form = document.querySelector("[data-autosave]");
  if (!form) return;
  form.querySelectorAll("select").forEach((select) => {
    select.addEventListener("change", async () => {
      form.classList.remove("saved", "save-error");
      form.classList.add("saving");
      try {
        const response = await fetch(form.action, {
          method: "POST",
          body: new FormData(form),
          credentials: "same-origin",
          headers: { "X-Requested-With": "fetch" },
        });
        if (!response.ok) throw new Error("save failed");
        const result = await response.json();
        form.classList.remove("saving");
        form.classList.add("saved");
        window.setTimeout(() => form.classList.remove("saved"), 900);

        const paidTime = document.querySelector(".paid-time");
        if (paidTime) {
          paidTime.hidden = result.payment_status !== "paid" || !result.paid_at;
          paidTime.textContent = result.paid_at ? `Plačano ${result.paid_at}` : "";
        }
        const invoiceData = document.querySelector(".invoice-data");
        if (invoiceData) invoiceData.hidden = result.category !== "invoice";
      } catch (_) {
        form.classList.remove("saving");
        form.classList.add("save-error");
      }
    });
  });
}

function setupReadButtons() {
  document.querySelectorAll("[data-read-toggle]").forEach((button) => {
    button.addEventListener("click", async () => {
      try {
        const response = await fetch(button.dataset.readToggle, { method: "POST", credentials: "same-origin" });
        if (!response.ok) return;
        const result = await response.json();
        const wasRead = button.classList.contains("is-read");
        button.classList.toggle("is-read", result.is_read);
        button.textContent = result.is_read ? "Prebrano" : "Neprebrano";
        const counter = document.querySelector("[data-unread-count]");
        if (counter && wasRead !== result.is_read) {
          const current = Number.parseInt(counter.textContent || "0", 10) || 0;
          const next = Math.max(0, current + (result.is_read ? -1 : 1));
          counter.textContent = String(next);
          counter.classList.toggle("hidden", next === 0);
        }
      } catch (_) {
        // Ob začasni omrežni napaki gumb ostane v prejšnjem stanju.
      }
    });
  });
}

async function markAction(button) {
  const url = button.dataset.actionUrl;
  if (!url) return;
  try {
    const response = await fetch(url, { method: "POST", credentials: "same-origin" });
    if (response.ok) button.classList.add("is-used");
  } catch (_) {
    // Glavna akcija naj deluje tudi ob začasni napaki beleženja.
  }
}

function setupQrActions() {
  const modal = document.querySelector("#qr-modal");
  const image = modal?.querySelector("#qr-image");
  const title = modal?.querySelector("#qr-title");
  const loader = modal?.querySelector(".qr-loader");

  document.querySelectorAll("[data-qr-view]").forEach((button) => {
    button.addEventListener("click", () => {
      markAction(button);
      title.textContent = button.dataset.qrTitle || "UPN QR";
      loader.hidden = false;
      loader.textContent = "Pripravljam QR kodo …";
      image.hidden = true;
      image.onload = () => { loader.hidden = true; image.hidden = false; };
      image.onerror = () => { loader.textContent = "QR kode ni bilo mogoče pripraviti."; };
      image.src = `${button.dataset.qrUrl}?t=${Date.now()}`;
      modal.showModal();
    });
  });

  document.querySelectorAll("[data-qr-download]").forEach((button) => {
    button.addEventListener("click", () => {
      markAction(button);
      const link = document.createElement("a");
      link.href = button.dataset.downloadUrl;
      link.download = "";
      document.body.appendChild(link);
      link.click();
      link.remove();
    });
  });

  if (modal) {
    modal.querySelector(".modal-close").addEventListener("click", () => modal.close());
    modal.addEventListener("click", (event) => {
      if (event.target === modal) modal.close();
    });
  }
}

function triggerDownload(url) {
  const link = document.createElement("a");
  link.href = url;
  link.download = "";
  document.body.appendChild(link);
  link.click();
  link.remove();
}

function setupAttachments() {
  const modeInputs = document.querySelectorAll('input[name="attachment-mode"]');
  if (!modeInputs.length) return;
  const savedMode = localStorage.getItem("attachment-mode");
  if (savedMode) {
    const savedInput = document.querySelector(`input[name="attachment-mode"][value="${savedMode}"]`);
    if (savedInput) savedInput.checked = true;
  }
  modeInputs.forEach((input) => input.addEventListener("change", () => {
    if (input.checked) localStorage.setItem("attachment-mode", input.value);
  }));

  const modal = document.querySelector("#attachment-modal");
  const modalDownload = modal.querySelector(".download-attachment");
  document.querySelectorAll("[data-attachment]").forEach((link) => {
    link.addEventListener("click", (event) => {
      const mode = document.querySelector('input[name="attachment-mode"]:checked')?.value || "view";
      if (mode === "download") {
        event.preventDefault();
        triggerDownload(link.dataset.downloadUrl);
        return;
      }
      if (link.dataset.viewable !== "true") {
        event.preventDefault();
        modalDownload.href = link.dataset.downloadUrl;
        modal.showModal();
      }
    });
  });
  modal.querySelector(".modal-close").addEventListener("click", () => modal.close());
  modal.addEventListener("click", (event) => {
    if (event.target === modal) modal.close();
  });
}

function setupEmailFrame() {
  const frame = document.querySelector(".email-frame");
  if (!frame) return;
  const resize = () => {
    try {
      const doc = frame.contentDocument;
      if (!doc) return;
      const height = Math.max(doc.body?.scrollHeight || 0, doc.documentElement?.scrollHeight || 0);
      if (height) frame.style.height = `${height + 4}px`;
    } catch (_) {
      // Če brskalnik prepreči merjenje, ostane varna začetna višina.
    }
  };
  frame.addEventListener("load", () => {
    resize();
    [300, 1000, 2500].forEach((delay) => window.setTimeout(resize, delay));
  });
  window.addEventListener("resize", resize);
}
