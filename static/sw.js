self.addEventListener("push", (event) => {
  const data = event.data ? event.data.json() : {};
  const title = data.title || "Attendance Reminder";
  const options = {
    body: data.body || "Mark your class attendance.",
    requireInteraction: true,
    data: {
      subject: data.subject || "Unknown",
      class_type: data.class_type || "Theory",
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
  const { subject, class_type } = event.notification.data || {};
  const action = event.action;

  if (["Present", "Absent", "Cancelled"].includes(action)) {
    event.waitUntil(
      fetch("/api/mark", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ subject, class_type, status: action }),
      })
        .then((res) => {
          if (!res.ok) throw new Error("Server error");
          return self.registration.showNotification("Attendance Logged ✅", {
            body: `${subject} (${class_type}) marked as ${action}`,
          });
        })
        .catch(() =>
          self.registration.showNotification("Logging Failed ⚠️", {
            body: `Could not log ${subject}. Open the app to mark it manually.`,
          })
        )
    );
  } else {
    event.waitUntil(clients.openWindow("/"));
  }
});