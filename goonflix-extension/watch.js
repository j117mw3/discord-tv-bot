(() => {
  const api = globalThis.browser ?? chrome;
  const control = document.createElement("span");
  control.className = "goonflix-control";
  const button = document.createElement("button");
  button.type = "button";
  button.textContent = "GF";
  button.title = "Send to Goonflix";
  button.setAttribute("aria-label", "Send to Goonflix");
  const status = document.createElement("span");
  status.className = "goonflix-status";
  status.setAttribute("role", "status");
  control.append(button, status);

  let feedbackTimer;
  button.addEventListener("click", async (event) => {
    if (!event.isTrusted) return;
    const url = currentVideoUrl(location.href);
    if (!url || button.disabled) return;
    button.disabled = true;
    clearTimeout(feedbackTimer);
    status.textContent = "Sending...";
    try {
      status.textContent = await api.runtime.sendMessage({ type: "send-to-goonflix", url });
    } catch {
      status.textContent = "Couldn't send. Try reloading YouTube.";
    } finally {
      button.disabled = false;
      feedbackTimer = setTimeout(() => { status.textContent = ""; }, 5000);
    }
  });

  function placeButton() {
    const shorts = location.pathname.startsWith("/shorts/");
    if (!currentVideoUrl(location.href)) {
      if (control.isConnected) control.remove();
      return;
    }
    control.classList.toggle("goonflix-shorts", shorts);
    if (shorts) {
      if (document.body && control.parentElement !== document.body) document.body.append(control);
      return;
    }
    const actions = document.querySelector("ytd-watch-flexy:not([hidden]) ytd-watch-metadata #top-level-buttons-computed");
    if (!actions) {
      if (control.isConnected) control.remove();
      return;
    }
    // YouTube can use either renderer on desktop. The label is localized.
    const share = actions.querySelector(
      "ytd-button-renderer#share-button, #share-button, [target-id='watch-share-button'], " +
      "button[aria-label='Share']"
    );
    const anchor = share && Array.from(actions.children).find(child => child.contains(share));
    if (anchor?.parentElement === actions) {
      if (anchor.nextElementSibling !== control) anchor.after(control);
    } else if (control.parentElement !== actions) {
      actions.append(control);
    }
  }

  let scheduled = false;
  function schedulePlacement() {
    if (scheduled) return;
    scheduled = true;
    requestAnimationFrame(() => {
      scheduled = false;
      placeButton();
    });
  }
  document.addEventListener("yt-navigate-finish", schedulePlacement);
  new MutationObserver(schedulePlacement).observe(document.documentElement, { childList: true, subtree: true });
  placeButton();
})();
