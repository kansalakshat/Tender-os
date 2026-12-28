"""RAG for one tender: answer a question from that tender's own details and bid PDF.

    index  (once per tender, again when it changes)
      load    -> the tender's public details + the text of its bid PDF, page by page
      chunk   -> pieces of about RAG_CHUNK_WORDS words, overlapping, with page numbers
      embed   -> a Gemini embedding (a list of numbers that holds the meaning) per chunk
      store   -> one JSON file per tender in R2 (a local folder without R2)

    ask    (every question)
      retrieve -> the question's embedding, compared with every chunk of that tender,
                  plus a word match so exact terms (EMD, turnover) count
      generate -> system prompt + the best chunks + the question -> Gemini -> answer
                  with page numbers

Nothing here touches the database: Neon's compute is the scarce resource (rule from
25 Dec 2026), and one tender's 20 to 60 chunks need no vector database. Searching
across all tenders (pgvector) is the next step.

Rule #7 holds here too: chunk text is scrubbed of emails and phone numbers before it
is embedded, stored or sent anywhere. Only public tender data goes to Gemini.

Settings are environment variables (app/ai/config.py); tests use FakeEmbedder and
FakeGenerator, so they need no key and cost nothing.
"""
from .config import Settings, settings
from .errors import RagError
from .pipeline import Answer, ask, get_index, index_tender

__all__ = ["Answer", "RagError", "Settings", "ask", "get_index", "index_tender", "settings"]
