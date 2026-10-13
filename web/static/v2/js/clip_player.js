// One short clip at a time, downloaded whole and played from memory.
//
// Played straight from the server, a clip is a range request that Chromium's
// media loader holds open while it buffers ahead. After a few clips its
// requests stopped going out at all -- the fourth sample on the Voices page
// never left the app, play() waited forever, and only a restart helped
// (2026-10-14; fetch() kept working in the same window). A blob: URL makes
// no request, so the media element never touches the network.
//
// play(url) resolves true once sound starts, false when a newer play() or
// stop() took over before it did; it rejects with the reason it could not.
// A clip is let go as soon as it stops -- stop(), its end, or the next clip:
// the player drops it, its blob: URL is revoked, and nothing stays held. It
// never touches the disk (no HTTP cache entry: cache "no-store").
export function clipPlayer(onEnded = () => {}) {
  const audio = new Audio();
  let objectUrl = null, turn = 0;
  function release() {
    audio.pause();
    if (!objectUrl) return;
    audio.removeAttribute("src");
    audio.load();                    // frees the decoded audio as well
    URL.revokeObjectURL(objectUrl);
    objectUrl = null;
  }
  audio.addEventListener("ended", () => { release(); onEnded(); });
  return {
    async play(url) {
      const mine = ++turn;
      release();
      const response = await fetch(url, { cache: "no-store" });
      if (!response.ok) throw new Error(`the server answered ${response.status}`);
      const blob = await response.blob();
      if (mine !== turn) return false;                                  // never given a URL: collected
      objectUrl = URL.createObjectURL(blob);
      audio.src = objectUrl;
      try {
        await audio.play();
      } catch (e) {
        if (e.name === "AbortError" || mine !== turn) return false;   // a newer clip or stop() took over
        release();
        throw e;
      }
      return mine === turn;
    },
    stop() { turn++; release(); },
  };
}
