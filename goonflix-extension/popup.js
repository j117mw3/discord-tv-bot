const api = globalThis.browser ?? chrome;
const webhookInput = document.querySelector("#webhook");
const saveButton = document.querySelector("#save-webhook");
const button = document.querySelector("#send");
const status = document.querySelector("#status");
const webhookPattern = /^https:\/\/discord\.com\/api\/webhooks\/[0-9]{17,20}\/[A-Za-z0-9_-]+$/;

api.storage.local.get("goonflixWebhookUrl").then(({goonflixWebhookUrl = ""}) => {
  webhookInput.value = goonflixWebhookUrl;
});

saveButton.addEventListener("click", async () => {
  const value = webhookInput.value.trim();
  if (value && !webhookPattern.test(value)) {
    status.textContent = "Enter a Discord webhook URL or clear the field.";
    return;
  }
  await api.storage.local.set({goonflixWebhookUrl: value});
  status.textContent = value ? "Webhook saved in this browser." : "Webhook cleared.";
});

button.addEventListener("click", async () => {
  button.disabled = true;
  status.textContent = "Sending...";
  try {
    const [tab] = await api.tabs.query({active: true, currentWindow: true});
    status.textContent = await api.runtime.sendMessage({
      type: "send-to-goonflix",
      url: currentVideoUrl(tab?.url)
    });
  } catch {
    status.textContent = "Couldn't send. Try again.";
  } finally {
    button.disabled = false;
  }
});