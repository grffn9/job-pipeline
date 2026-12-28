"""The fit scale: how likely the person's own experience is to get them an interview for a job,
as the AI rates it from the posting's qualifications (llm.rate_fit)."""

from __future__ import annotations

TOP = 5  # scores run 1 (out of reach) to this (a strong candidate); 0 = not rated
# A scan doesn't add a job rated lower. 2 is kept: the AI, told to be strict, gives it to most
# jobs an early-career person could still apply for, and the score ranks those last instead.
LOWEST_KEPT = 2
NEUTRAL = 3  # where a job not rated ranks: neither helped nor sunk by it
TOO_FAR = "too far from your experience"  # why a scan left one out

ASK = (
    "5 = meets every minimum qualification and most preferred ones, with direct experience of "
    "the same work; 4 = meets every minimum qualification, or all but a minor one; 3 = meets "
    "most of them, with a gap they could make a credible case for; 2 = misses a qualification "
    "the job is built around, or the job is clearly for someone more senior; 1 = misses most of "
    "them.\n"
)


def too_far(score: int) -> bool:
    """Whether a job with this score is left out: only on a rating, never for want of one."""
    return 0 < score < LOWEST_KEPT
