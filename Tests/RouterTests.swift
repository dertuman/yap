import Foundation

// Pushkin's grammar fast path: which phrasings take which lane, with no model call.
@main
struct RouterTests {
    static var failures = 0

    static func check(_ ok: Bool, _ what: String) {
        if !ok { failures += 1; print("FAIL: \(what)") }
    }

    static func main() {
        typealias C = Conversation
        let n = C.normalize
        check(n("Pushkin, do I have any meetings today?") == "do i have any meetings today", "normalize strips wake and punctuation: \(n("Pushkin, do I have any meetings today?"))")
        for s in ["do I have any meetings?", "What's next?", "Any meetings tomorrow?", "what's on my calendar", "how many calls do I have today", "Am I free?"] {
            check(C.matches(C.meetingsRE, n(s)), "meetings: \(s)")
        }
        for s in ["open my next meeting", "join the call", "Open it", "join"] {
            check(C.matches(C.openMeetingRE, n(s)), "open meeting: \(s)")
        }
        let both = n("Hey Pushkin, do I have any meetings? If so, open my next meeting.")
        check(C.matches(C.meetingsRE, both) && C.matches(C.openMeetingRE, both), "meetings + open in one turn")
        check(!C.matches(C.meetingWordRE, n("open my Downloads folder")), "a folder is not a meeting")
        check(!C.matches(C.meetingsRE, n("open Finder")), "open Finder is not a meetings question")
        check(C.timerSeconds(n("set a timer for 5 minutes")) == 300, "timer 5 minutes")
        check(C.timerSeconds(n("Set a timer for ten seconds.")) == 10, "timer ten seconds")
        check(C.timerSeconds(n("a two minute timer")) == 120, "two minute timer")
        check(C.timerSeconds(n("remind me in half an hour")) == 1800, "half an hour")
        check(C.timerSeconds(n("what time is it")) == nil, "time is not a timer")
        check(C.matches(C.timeRE, n("What time is it?")), "time")
        check(C.capture(C.tabRE, n("switch to the GitHub tab"), raw: nil) == "github", "tab: \(String(describing: C.capture(C.tabRE, n("switch to the GitHub tab"), raw: nil)))")
        check(C.capture(C.tabRE, n("go to tab gmail"), raw: nil) == "gmail", "tab 2")
        check(C.capture(C.folderRE, n("open my Downloads folder"), raw: nil) == "downloads", "folder")
        check(C.capture(C.folderRE, n("Open the yap folder in Finder"), raw: nil) == "yap", "folder in finder")
        check(C.capture(C.doorRE, n("Tell the door to fix the paywall spacing"), raw: "Tell the door to fix the paywall spacing") == "fix the paywall spacing", "door: \(String(describing: C.capture(C.doorRE, n("Tell the door to fix the paywall spacing"), raw: "Tell the door to fix the paywall spacing")))")
        check(C.capture(C.openAppRE, n("Open TextEdit."), raw: nil) == "textedit", "open app")
        check(C.matches(C.stopRE, n("Stop.")), "stop")
        check(!C.matches(C.stopRE, n("stop the music in spotify")), "stop with an object goes to the agent")
        check(C.matches(C.yesRE, n("Yes, send it.")), "yes")
        check(C.matches(C.noRE, n("No, don't.")), "no")
        check(C.matches(C.buyRE, n("Buy the cheapest USB C cable on Amazon in Chrome.")), "buy")
        check(!C.matches(C.buyRE, n("open the buyer dashboard")), "buyer is not buy")
        check(C.spokenDuration(300) == "5 minutes", "spoken 5 minutes")
        print(failures == 0 ? "Router tests passed" : "Router tests: \(failures) failed")
        exit(failures == 0 ? 0 : 1)
    }
}
