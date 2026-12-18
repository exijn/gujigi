from gujigi.feedback import (
    MIN_FEEDBACK_SAMPLES,
    personalization_note,
    technology_feedback_counts,
)


def test_technology_feedback_counts_splits_positive_and_negative_signals():
    jobs = [
        (["Java", "Spring"], "positive"),
        (["Java"], "positive"),
        (["Python"], "negative"),
        (["Python"], "negative"),
        (["Go"], "unrelated"),  # ignored: neither positive nor negative
    ]
    positive, negative = technology_feedback_counts(jobs)
    assert positive == {"java": 2, "spring": 1}
    assert negative == {"python": 2}


def test_personalization_note_requires_minimum_sample_size():
    """No over-generalization from a single favorite or one not-interested posting."""
    below_threshold = {"java": MIN_FEEDBACK_SAMPLES - 1}
    assert personalization_note(["Java"], below_threshold, {}) == (None, None)

    at_threshold = {"java": MIN_FEEDBACK_SAMPLES}
    note, signal = personalization_note(["Java"], at_threshold, {})
    assert note is not None
    assert "Java" in note
    assert signal == "positive"


def test_personalization_note_reports_a_negative_signal_distinctly():
    """V2.2 Phase 5: the signal is structured (not re-parsed from the Korean note text)
    so policy.delivery_priority can deprioritize without ever suppressing anything."""
    at_threshold = {"python": MIN_FEEDBACK_SAMPLES}
    note, signal = personalization_note(["Python"], {}, at_threshold)
    assert note is not None
    assert "Python" in note
    assert signal == "negative"


def test_personalization_note_never_mixes_mixed_positive_and_negative_signals():
    """If the same technology has both strong positive and strong negative history, the
    signal is genuinely ambiguous -- say nothing rather than guess which one wins."""
    positive = {"java": MIN_FEEDBACK_SAMPLES}
    negative = {"java": MIN_FEEDBACK_SAMPLES}
    assert personalization_note(["Java"], positive, negative) == (None, None)


def test_personalization_note_is_none_without_any_matching_technology():
    assert personalization_note(["Rust"], {"java": 10}, {}) == (None, None)
