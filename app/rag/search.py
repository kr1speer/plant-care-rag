"""Document ranking on top of BM25 fragments and the public retrieve()."""

from collections.abc import Sequence
from functools import cache

from .bm25 import K1, B, BM25Index, Tokenizer
from .corpus import Fragment, load_fragments
from .text import tokenize

DEFAULT_K = 3
FRAGMENTS_PER_DOC = 3


class Retriever:
    """Rank documents by the BM25 score of their best fragment."""

    def __init__(
        self,
        fragments: Sequence[Fragment],
        tokenizer: Tokenizer = tokenize,
        k1: float = K1,
        b: float = B,
    ) -> None:
        """Index fragment search texts.

        Args:
            fragments: Fragments to search; order breaks ties inside a document.
            tokenizer: Function that turns text into tokens.
            k1: BM25 term frequency saturation parameter.
            b: BM25 length normalization parameter.
        """
        self.fragments = list(fragments)
        self.index = BM25Index(
            [fragment.search_text for fragment in self.fragments], tokenizer, k1, b
        )

    def search(self, question: str, k: int = DEFAULT_K) -> list[dict]:
        """Return the top-k documents for a question.

        Args:
            question: User question.
            k: Maximum number of documents to return.

        Returns:
            Up to ``k`` result dicts with ``doc_id``, ``title``, ``section``,
            ``fragment``, ``url`` and ``score`` of the best fragment, sorted
            by score descending and then by ``doc_id``; empty if nothing
            matches. ``fragments`` lists up to ``FRAGMENTS_PER_DOC`` matching
            fragments, best first, as ``section``, ``text`` and ``score``.

        Raises:
            ValueError: If ``k`` is less than 1.
        """
        if k < 1:
            raise ValueError("k must be at least 1")
        matches: dict[str, list[tuple[float, Fragment]]] = {}
        scores = self.index.scores(question)
        for index in sorted(scores, key=lambda i: (-scores[i], i)):
            fragment = self.fragments[index]
            matches.setdefault(fragment.doc_id, []).append((scores[index], fragment))
        ranked = sorted(matches.items(), key=lambda item: (-item[1][0][0], item[0]))
        results = []
        for doc_id, parts in ranked[:k]:
            best_score, best = parts[0]
            results.append(
                {
                    "doc_id": doc_id,
                    "title": best.title,
                    "section": best.section,
                    "fragment": best.text,
                    "url": best.url,
                    "score": best_score,
                    "fragments": [
                        {"section": part.section, "text": part.text, "score": score}
                        for score, part in parts[:FRAGMENTS_PER_DOC]
                    ],
                }
            )
        return results


@cache
def get_default_retriever() -> Retriever:
    """Build the corpus index on first use and reuse it afterwards.

    Returns:
        Retriever over all fragments of ``data/``.
    """
    return Retriever(load_fragments())


def retrieve(question: str, k: int = DEFAULT_K) -> list[dict]:
    """Find the top-k corpus documents for a question with BM25.

    Args:
        question: User question.
        k: Maximum number of documents to return.

    Returns:
        Up to ``k`` results, one per document with its best fragments; see
        ``Retriever.search`` for fields and order.

    Raises:
        ValueError: If ``k`` is less than 1 or the corpus registry is invalid.
    """
    return get_default_retriever().search(question, k)
