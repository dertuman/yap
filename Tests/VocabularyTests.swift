import Foundation

@main
enum VocabularyTests {
    static func main() {
        let words = "# comment\nAhorita\nVOKS\nahorita\n\naurita -> ahorita\nvox -> VOKS\nopen code -> OpenCode"
        let repos = "ahorita web -> ahorita-web\nvoks web app -> voks_webapp"
        let vocab = Vocabulary(words, repos)

        // Terms dedupe case-insensitively and form one sentence for Whisper's prompt.
        assert(vocab.terms == ["Ahorita", "VOKS"])
        assert(vocab.prompt() == "I talk about my projects: Ahorita and VOKS.")
        assert(vocab.prompt(before: "qué onda we") == "I talk about my projects: Ahorita and VOKS. qué onda we")
        assert(Vocabulary("").prompt(before: "qué onda") == "qué onda")

        // Mishears from real takes. A lowercase fix takes the capital of what it replaces.
        assert(vocab.apply("A promotion for Aurita.") == "A promotion for Ahorita.")
        assert(vocab.apply("aurita te marco") == "ahorita te marco")
        assert(vocab.apply("This is for Vox stuff") == "This is for VOKS stuff")
        assert(vocab.apply("try open code") == "try OpenCode")
        // Whole words only.
        assert(vocab.apply("Voxel and lauritas") == "Voxel and lauritas")
        // repos.txt runs after words.txt and keeps folder names exact.
        assert(vocab.apply("Maybe the Aurita web repo or Vox web app") == "Maybe the ahorita-web repo or voks_webapp")

        // Only the first terms reach the prompt.
        let many = (1...30).map { "Name\($0)" }.joined(separator: "\n")
        assert(Vocabulary(many).terms.count == Vocabulary.maxTerms)

        // The shipped defaults parse and fix the mishears that started this.
        let defaults = Vocabulary(Vocabulary.defaultWords)
        assert(defaults.terms.first == "Ahorita")
        assert(defaults.apply("Maybe the Aureta web repo") == "Maybe the Ahorita web repo")
        assert(defaults.apply("Hey TILOT open Anubis and check 10stack, tanset, genow") == "Hey Pilot open Anubix and check TanStack, TanStack, genau")
        assert(defaults.apply("Anubis vets is separate from Anubis") == "AnubisVets is separate from Anubix")

        // Voice profiles steer prompt terms and casual style skips repo-slug rewrites.
        let store = VoiceProfileStore.defaultStore()
        let casual = store.resolve("casual-friends")
        assert(casual.id == "casual-friends")
        assert(vocab.apply("Check ahorita web later.", profile: casual) == "Check ahorita web later")
        let deutsch = store.resolve("deutsch")
        assert(vocab.prompt(for: deutsch).contains("Genau"))
        print("Vocabulary tests passed")
    }
}
