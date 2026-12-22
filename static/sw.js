self.addEventListener("push", (event) => {
  const data = event.data ? event.data.json() : {};
  const title = data.title || "Attendance Reminder";
  const options = {
    body: data.body || "Mark your class attendance.",
    requireInteraction: true,
    data: {
      subject: data.subject || "Unknown",
      class_type: data.class_type || "Theory",
      action_token: data.action_token || "",
    },
    actions: [
      { action: "Present", title: "✅ Present" },
      { action: "Absent", title: "❌ Absent" },
      { action: "Cancelled", title: "🚫 Cancelled" },
    ],
  };
  event.waitUntil(self.registration.showNotification(title, options));
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const { subject, class_type, action_token } = event.notification.data || {};
  const action = event.action;

  if (["Present", "Absent", "Cancelled"].includes(action)) {
    if (!action_token) {
      event.waitUntil(clients.openWindow("/"));
      return;
    }
    event.waitUntil(
      fetch("/api/mark-from-push", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action_token, status: action }),
      })
        .then(async (res) => {
          if (!res.ok) {
            let msg = "Server error";
            try {
              const err = await res.json();
              if (err && err.detail) msg = err.detail;
            } catch (_) {}
            throw new Error(msg);
          }
          return self.registration.showNotification("Attendance Logged ✅", {
            body: `${subject} (${class_type}) marked as ${action}`,
          });
        })
        .catch((err) =>
          self.registration.showNotification("Logging Failed ⚠️", {
            body: err.message || `Could not log ${subject}. Open the app to mark manually.`,
          })
        )
    );
  } else {
    event.waitUntil(clients.openWindow("/"));
  }
});