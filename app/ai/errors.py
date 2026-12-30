"""The errors the AI code raises to its callers. Every message is fit for the user;
`status` is the HTTP code the API answers with."""


class RagError(Exception):
    """A question that cannot be answered right now (Gemini busy, no text yet)."""
    status = 503


class QuestionError(RagError):
    """Something wrong with the question itself: empty, too long, refused."""
    status = 400


class LimitReached(RagError):
    """A daily limit, the person's own or the whole site's."""
    status = 429
