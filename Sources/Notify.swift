import Foundation
import UserNotifications

/// A macOS notification that stays in Notification Centre: for outcomes the owner must not miss
/// (a message that never reached Pushkin), unlike the panel, which fades.
enum Notify {
    static func post(title: String, body: String) {
        let center = UNUserNotificationCenter.current()
        center.requestAuthorization(options: [.alert, .sound]) { granted, _ in
            guard granted else { return }
            let content = UNMutableNotificationContent()
            content.title = title
            content.body = body.count > 200 ? String(body.prefix(200)) + "\u{2026}" : body
            content.sound = .default
            center.add(UNNotificationRequest(identifier: UUID().uuidString, content: content, trigger: nil))
        }
    }
}
