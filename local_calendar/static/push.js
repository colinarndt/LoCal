// Settings → "Alerts on this device": subscribe this browser to Web Push and
// register it with the server (web.py /push/web/*). The server's public key is
// on #push-card as data-key; the card is plain text when push isn't configured.
(() => {
  const card = document.getElementById("push-card");
  if (!card || !card.dataset.key) return;
  const status = document.getElementById("push-status");
  const on = document.getElementById("push-on");
  const off = document.getElementById("push-off");
  const test = document.getElementById("push-test");

  const show = (text, state) => {
    status.textContent = text;
    on.hidden = state !== "off";
    off.hidden = test.hidden = state !== "on";
  };

  if (!("serviceWorker" in navigator) || !("PushManager" in window) || !("Notification" in window)) {
    show("This browser can't receive alerts. On iPhone, add LoCal to the Home Screen first.", "none");
    return;
  }

  const keyBytes = (() => {
    const b64 = card.dataset.key.replace(/-/g, "+").replace(/_/g, "/");
    const raw = atob(b64 + "=".repeat((4 - (b64.length % 4)) % 4));
    return Uint8Array.from(raw, (c) => c.charCodeAt(0));
  })();

  const post = async (path, body) => {
    const response = await fetch(path, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    let data = {};
    try { data = await response.json(); } catch { /* empty body */ }
    if (!response.ok) throw new Error(data.error || `server answered ${response.status}`);
    return data;
  };

  const sameKey = (subscription) => {
    const key = subscription.options && subscription.options.applicationServerKey;
    if (!key) return true;  // browsers that don't expose it: assume it matches
    const bytes = new Uint8Array(key);
    return bytes.length === keyBytes.length && bytes.every((b, i) => b === keyBytes[i]);
  };

  const busy = (flag) => { on.disabled = off.disabled = test.disabled = flag; };

  async function refresh() {
    const registration = await navigator.serviceWorker.ready;
    const subscription = await registration.pushManager.getSubscription();
    if (Notification.permission === "denied") {
      show("Notifications are blocked for LoCal. Allow them in the browser's site settings, then reload.", "none");
    } else if (subscription && sameKey(subscription)) {
      // Re-register on every visit: heals a server that lost the row.
      await post("/push/web/subscribe", subscription.toJSON()).catch(() => {});
      show("On: this browser gets tour-date alerts.", "on");
    } else {
      show("Off: this browser doesn't get alerts.", "off");
    }
  }

  on.addEventListener("click", async () => {
    busy(true);
    try {
      if (await Notification.requestPermission() !== "granted") {
        await refresh();
        return;
      }
      const registration = await navigator.serviceWorker.ready;
      const stale = await registration.pushManager.getSubscription();
      if (stale && !sameKey(stale)) await stale.unsubscribe();
      const subscription = await registration.pushManager.subscribe({
        userVisibleOnly: true,
        applicationServerKey: keyBytes,
      });
      await post("/push/web/subscribe", subscription.toJSON());
      await refresh();
    } catch (error) {
      show(`Couldn't turn alerts on: ${error.message}`, "off");
    } finally {
      busy(false);
    }
  });

  off.addEventListener("click", async () => {
    busy(true);
    try {
      const registration = await navigator.serviceWorker.ready;
      const subscription = await registration.pushManager.getSubscription();
      if (subscription) {
        await post("/push/web/unsubscribe", { endpoint: subscription.endpoint }).catch(() => {});
        await subscription.unsubscribe();
      }
      await refresh();
    } catch (error) {
      show(`Couldn't turn alerts off: ${error.message}`, "on");
    } finally {
      busy(false);
    }
  });

  test.addEventListener("click", async () => {
    busy(true);
    try {
      const registration = await navigator.serviceWorker.ready;
      const subscription = await registration.pushManager.getSubscription();
      if (!subscription) throw new Error("this browser isn't subscribed");
      await post("/push/web/test", { endpoint: subscription.endpoint });
      show("Test sent. It should appear within a few seconds.", "on");
    } catch (error) {
      show(`Test failed: ${error.message}`, "on");
    } finally {
      busy(false);
    }
  });

  refresh().catch((error) => show(`Couldn't check alerts: ${error.message}`, "none"));
})();
