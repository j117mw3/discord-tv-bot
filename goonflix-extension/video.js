function currentVideoUrl(rawUrl) {
  try {
    const url = new URL(rawUrl);
    if (url.origin !== "https://www.youtube.com") return null;
    const video = url.pathname === "/watch"
      ? url.searchParams.get("v")
      : /^\/shorts\/([A-Za-z0-9_-]{11})\/?$/.exec(url.pathname)?.[1];
    if (video && /^[A-Za-z0-9_-]{11}$/.test(video)) {
      return "https://www.youtube.com/watch?v=" + video;
    }
  } catch {
    // An inaccessible or missing tab does not have a usable URL.
  }
  return null;
}
