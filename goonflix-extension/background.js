const api = globalThis.browser ?? chrome;
if (typeof importScripts === "function") importScripts("video.js");
const webhookPattern = /^https:\/\/discord\.com\/api\/webhooks\/[0-9]{17,20}\/[A-Za-z0-9_-]+$/;
const canonicalWatch = /^https:\/\/www\.youtube\.com\/watch\?v=[A-Za-z0-9_-]{11}$/;
let lastSend = -Infinity;

const videoPatterns = ["https://www.youtube.com/watch*", "https://www.youtube.com/shorts/*"];
const linkMenu = "goonflix-video-link";
const pageMenu = "goonflix-current-video";

api.runtime.onInstalled.addListener(() => {
  api.contextMenus.create({
    id: linkMenu,
    title: "Send to Goonflix",
    contexts: ["link"],
    targetUrlPatterns: videoPatterns
  });
  api.contextMenus.create({
    id: pageMenu,
    title: "Send to Goonflix",
    contexts: ["page", "video"],
    documentUrlPatterns: videoPatterns
  });
});

api.contextMenus.onClicked.addListener((info, tab) => {
  if (info.menuItemId !== linkMenu && info.menuItemId !== pageMenu) return;
  const url = currentVideoUrl(info.menuItemId === linkMenu ? info.linkUrl : info.pageUrl);
  send(url)
    .catch(() => "Couldn't reach Discord. Try again.")
    .then(result => {
      if (tab?.id === undefined) return;
      return Promise.all([
        api.action.setBadgeText({tabId: tab.id, text: result === "Sent to Goonflix" ? "OK" : "!"}),
        api.action.setTitle({tabId: tab.id, title: result})
      ]);
    })
    .catch(() => {}); // The tab may have closed while the request was in flight.
});

api.runtime.onMessage.addListener((message, sender, respond) => {
  if (message?.type !== "send-to-goonflix") return false;
  const watchPage = sender.frameId === 0 && sender.url?.startsWith("https://www.youtube.com/");
  const popup = sender.url === api.runtime.getURL("popup.html");
  if (!watchPage && !popup) return false;
  send(message.url).then(respond, () => respond("Couldn't reach Discord. Try again."));
  return true;
});

async function send(url) {
  if (typeof url !== "string" || !canonicalWatch.test(url)) {
    return "Open a YouTube video first.";
  }
  const { goonflixWebhookUrl = "" } = await api.storage.local.get("goonflixWebhookUrl");
  const webhook = goonflixWebhookUrl;
  if (!webhook || !webhookPattern.test(webhook)) return "This build has no Goonflix webhook configured.";
  if (performance.now() - lastSend < 3000) return "Wait a few seconds before sending again.";
  lastSend = performance.now();
  const response = await fetch(webhook + "?wait=true", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      username: "GF1_" + new URL(url).searchParams.get("v") + "_" + crypto.randomUUID().replaceAll("-", ""),
      content: "GF playback request",
      allowed_mentions: { parse: [] },
      flags: 4100
    }),
    credentials: "omit",
    redirect: "error",
    signal: AbortSignal.timeout(10000)
  });

  if (response.ok) return "Sent to Goonflix";
  if (response.status === 429) return "Discord is rate limiting requests. Try again shortly.";
  if ([401, 403, 404].includes(response.status)) return "Webhook access failed. Check your GF settings.";
  return "Discord couldn't accept the request.";
}
