"""Rodrigo, 2026-12-10: "I'll be straight with you" and its family never reach an agent or broker."""
from titan.filler import filler_problems, strip_filler
from titan.outreach.compose import format_paragraphs, tone_problems


def test_filler_is_caught_and_cut():
    for bad in ["I'll be straight with you: the numbers don't work.", "To be honest, the roof is the issue.",
                "Let me level with you. The seller is high.", "Frankly, it needs a roof.", "I want to be upfront with you, it's high."]:
        body = f"Hey Ana,\n\n{bad}\n\nBest regards,\nCharles Grant"
        assert filler_problems(body) and tone_problems(body)
        out = strip_filler(body)
        assert not filler_problems(out), out
        assert out.startswith("Hey Ana,\n\n") and out.endswith("Best regards,\nCharles Grant")
    assert strip_filler("Hey Ana,\n\nI'll be straight with you: the numbers don't work.") == "Hey Ana,\n\nThe numbers don't work."
    assert "straight" not in format_paragraphs("Hey Ana, I'll be honest with you, the numbers don't work. Is the seller flexible?")


def test_plain_words_pass():
    body = "Hey Ana,\n\nIs it a direct sale? Is the title clear? Is the roof straight?\n\nBest regards,\nCharles Grant"
    assert not filler_problems(body) and strip_filler(body) == body
