"use strict";

self.addEventListener("install", (event) => event.waitUntil(self.skipWaiting()));

self.addEventListener("push", (event) => {
  event.waitUntil(self.registration.showNotification("Sky Watch", {
    body: "Open Sky Watch to review the latest weather.",
    icon: "/assets/skywatch-icon.png",
    tag: "skywatch-weather",
  }));
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const url = new URL("/#tonight", self.location.origin).href;
  event.waitUntil((async () => {
    const windows = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
    const existing = windows.find((client) => new URL(client.url).origin === self.location.origin);
    if (existing) {
      const focused = await existing.navigate(url);
      if (focused) return focused.focus();
    }
    return self.clients.openWindow(url);
  })());
});
